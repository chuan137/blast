"""The pipeline: follow ``turn.extracted`` on the bus, gate each turn, write the kept ones.

    extract channel                     pipeline channel
    ───────────────                     ────────────────
    turn.extracted ──► Gate (light) ──► gate.decided    {turn_id, ref, keep, reason, engine, seconds}
                          │ yes
                          ▼
                       Writer (real) ─► memory.written  {turn_id, ref, memories: [{id, summary, ...}]}
                          │             write.empty     {turn_id, ref}         the writer found nothing
                          ▼             stage.failed    {turn_id, ref, stage, error}
                       Sink (LTM)

``ref`` is the id of the ``turn.extracted`` event, so a consumer of the pipeline channel
can fetch the turn itself. Progress is kept in a cursor (``bus/cursors/<consumer>.json``)
saved after each turn; a turn handled twice writes nothing new (ids derive from the turn).
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from ..bus import Bus, Cursor, Event
from .engines import EngineError
from .stages import Gate, Writer

log = logging.getLogger("blast.pipeline")


def _snip(text: Any, n: int = 160) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:n] + "..."

SOURCE_CHANNEL = "extract"
OUT_CHANNEL = "pipeline"
TURN_TYPE = "turn.extracted"
DEFAULT_EXTRACTORS = ("textstream",)


class Pipeline:
    def __init__(self, bus: Bus, gate: Gate, writer: Writer, sink: Any, *,
                 home: Optional[Union[str, Path]] = None, source: str = SOURCE_CHANNEL,
                 out: str = OUT_CHANNEL, consumer: str = "pipeline", related_k: int = 5,
                 extractors: Tuple[str, ...] = DEFAULT_EXTRACTORS):
        self.bus = bus
        self.gate = gate
        self.writer = writer
        self.sink = sink
        self.source = source
        self.out = out
        self.related_k = related_k
        # Which extractor's turn.extracted events are gated; the others are published for offline scoring only.
        # Events without an `extractor` field come from the old extractor ("turns").
        self.extractors = tuple(extractors)
        self.cursor = Cursor(home, consumer, source) if home is not None else None
        self.stats = {"turns": 0, "kept": 0, "written": 0, "failed": 0}

    def _emit(self, type_: str, data: Dict[str, Any]) -> None:
        try:
            self.bus.publish(self.out, type_, data, source="pipeline")
        except Exception as e:  # noqa: BLE001
            log.warning("pipeline: cannot publish %s: %s", type_, e)

    def _failed(self, base: Dict[str, Any], stage: str, err: BaseException) -> Dict[str, Any]:
        self.stats["failed"] += 1
        log.warning("pipeline %s: %s failed: %s", base.get("turn_id"), stage, err)
        self._emit("stage.failed", {**base, "stage": stage, "error": str(err)[:1000]})
        return {**base, "outcome": "failed", "stage": stage, "error": str(err)}

    def process(self, event: Event) -> Dict[str, Any]:
        """Run both stages on one ``turn.extracted`` event; what happened, as a dict."""
        turn = event.data or {}
        base = {"turn_id": turn.get("turn_id"), "ref": event.id, "session_id": turn.get("session_id"),
                "project": turn.get("project")}
        if not turn.get("turn_id"):
            return {**base, "outcome": "skipped", "reason": "event has no turn_id"}
        self.stats["turns"] += 1
        log.debug("pipeline %s: turn %s session=%s project=%s agent=%s model=%s steps=%s tools=%s incomplete=%s",
                  base["turn_id"], event.id, base["session_id"], base["project"], turn.get("agent"),
                  turn.get("model"), turn.get("steps"), turn.get("tools"), turn.get("incomplete"))
        log.debug("pipeline %s: user: %s", base["turn_id"], _snip(turn.get("user")))

        verdict = self.gate(turn)
        log.debug("pipeline %s: gate %s %s (%s, %.1fs)%s", base["turn_id"], verdict.engine,
                  "keep" if verdict.keep else "drop", _snip(verdict.reason), verdict.seconds,
                  f" error={verdict.error}" if verdict.error else "")
        self._emit("gate.decided", {**base, **verdict.to_dict()})
        if not verdict.keep:
            return {**base, "outcome": "dropped", "reason": verdict.reason}
        self.stats["kept"] += 1

        try:
            related = self.sink.related(turn, self.related_k)
        except Exception as e:  # noqa: BLE001 - lookup is advisory; write without it
            log.warning("pipeline %s: related-memory lookup failed: %s", base["turn_id"], e)
            related = []
        log.debug("pipeline %s: %d related memories", base["turn_id"], len(related))
        try:
            memories, secs = self.writer(turn, related, verdict)
        except (EngineError, ValueError) as e:
            return self._failed(base, "writer", e)
        log.debug("pipeline %s: writer %s proposed %d memories in %.1fs%s", base["turn_id"],
                  self.writer.engine.name, len(memories), secs,
                  "".join(f"\n    [{m.category}] {_snip(m.summary, 200)}" for m in memories))
        if not memories:
            self._emit("write.empty", {**base, "engine": self.writer.engine.name, "seconds": secs})
            return {**base, "outcome": "empty"}
        try:
            written = self.sink.write(turn, memories, verdict, ref=event.id)
        except Exception as e:  # noqa: BLE001
            return self._failed(base, "sink", e)
        self.stats["written"] += sum(1 for w in written if w.get("created"))
        log.debug("pipeline %s: wrote %s to %s", base["turn_id"], written, self.sink.name)
        self._emit("memory.written", {**base, "memories": written, "sink": self.sink.name,
                                      "engine": self.writer.engine.name, "seconds": secs})
        return {**base, "outcome": "written", "memories": written}

    def wants(self, data: Dict[str, Any]) -> bool:
        """Whether the gate reads this turn. Claude Code is the only agent with text-stream turns, so with
        ``textstream`` selected another agent's turns (Codex) still come from the old extractor. A turn the
        runner collected natively is always read: its run had no proxy, so no other copy exists."""
        ext = data.get("extractor", "turns")
        if ext == "native" and data.get("collector") == "runner":  # the run's only copy: no proxy captured it
            return True
        return ext in self.extractors or (ext == "turns" and "textstream" in self.extractors
                                          and data.get("agent") not in (None, "claude"))

    def run(self, stop: Optional[threading.Event] = None, since: Optional[int] = None,
            timeout: Optional[float] = None, limit: Optional[int] = None,
            until: Optional[int] = None) -> int:
        """Follow the source channel, from ``since``, else the saved cursor, else from now.
        Returns the number of turns handled, when ``stop`` is set, after ``timeout`` quiet
        seconds, after ``limit`` gated turns, or at the first event past id ``until``."""
        start = since if since is not None else (self.cursor.load() if self.cursor else None)
        n = 0
        if limit is not None and limit <= 0:
            return n
        for ev in self.bus.subscribe(self.source, since=start, types=[TURN_TYPE], stop=stop, timeout=timeout):
            if until is not None and ev.id > until:
                break
            if not self.wants(ev.data or {}):
                if self.cursor is not None:
                    self.cursor.save(ev.id)
                continue
            try:
                res = self.process(ev)
                log.info("pipeline %s: %s%s", res.get("turn_id"), res.get("outcome"),
                         f" ({res.get('reason')})" if res.get("reason") else "")
            except Exception as e:  # noqa: BLE001 - one bad turn must not stop the pipeline
                log.exception("pipeline: turn at %s failed", ev.id)
                self._failed({"turn_id": (ev.data or {}).get("turn_id"), "ref": ev.id}, "pipeline", e)
            if self.cursor is not None:
                self.cursor.save(ev.id)
            n += 1
            if limit is not None and n >= limit:
                break
        return n

    def backlog(self) -> Dict[str, Any]:
        """Where the cursor stands on the source channel: gated turns done and still pending."""
        cur = self.cursor.load() if self.cursor else None
        events, head = self.bus.read(self.source, 0, [TURN_TYPE])
        wanted = [ev for ev in events if self.wants(ev.data or {})]
        done = sum(1 for ev in wanted if cur is not None and ev.id <= cur)
        pending = [ev for ev in wanted if cur is None or ev.id > cur]
        return {"cursor": cur, "head": head, "total": len(wanted), "done": done, "pending": len(pending),
                "next": pending[0].id if pending else None}


class PipelineThread:
    """A pipeline running in a daemon thread (blast-server --learn)."""

    def __init__(self, pipeline: Pipeline):
        self.pipeline = pipeline
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="blast-pipeline", daemon=True)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.pipeline.run(stop=self.stop_event)
            except Exception:  # noqa: BLE001 - e.g. the bus file vanished; retry
                log.exception("pipeline: follower crashed; restarting in 5s")
                self.stop_event.wait(5)

    def start(self) -> "PipelineThread":
        self.thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        self.thread.join(timeout)


__all__ = ["DEFAULT_EXTRACTORS", "OUT_CHANNEL", "Pipeline", "PipelineThread", "SOURCE_CHANNEL", "TURN_TYPE"]
