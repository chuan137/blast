"""The extractor: captured model calls in, events on the bus out.

    Extractor.capture(...)      one model call (request bytes, reply bytes); thread-safe
    Extractor.replay(path)      the same for a capture log (--log) or a proxy/logger_proxy.py log
    Extractor.flush_idle()      close turns whose agent went quiet; the proxy calls it periodically
    Extractor.close()           close whatever is still open

Events it publishes on its channel (default ``extract``):

    session.started   {session_id, run_id, agent, cwd, project, proxy, task?, item?}
    exchange.captured {session_id, run_id, provider, model, message_id, path, status, stop_reason, tools, usage, seconds,
                       kind: main | side_call | stale | no_tools}; a possible side call's is
                       published once the next request shows what it was
    turn.extracted    a ``Turn`` (see turns.py) + {project, cwd, agent, run_id, task?, item?, extractor="turns"}: the pipeline's input;
                      with ``textstream=True`` (Claude Code) also the text-stream extractor's turns at close, same
                      fields without ``steps``, extractor="textstream" 
    session.ended     {session_id, run_id, agent_session_ids, returncode}

``run_id`` is this extractor's session id (the wrapper's), on every event: turns and exchanges
carry the agent's own session id (Claude Code's session header) in ``session_id``, so ``run_id``
is what joins them with their session.started / session.ended.

Capture never raises into its caller: a proxy must keep serving the agent whatever the
extractor makes of the traffic.
"""
from __future__ import annotations

import json
import logging
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Union

from ..bus import Bus
from .apis import detect_provider, is_model_call, parse_response, request_messages
from . import textstream
from .turns import TurnAssembler

log = logging.getLogger("blast.extract")

CHANNEL = "extract"
IDLE_SECS = 300.0


def _decode(raw: bytes) -> str:
    if raw[:2] == b"\x1f\x8b":
        import gzip
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw.decode("utf-8", errors="replace")


def _token_count(raw: str) -> bool:
    """A /v1/messages/count_tokens reply (old logs don't record the path)."""
    try:
        d = json.loads(raw) if raw.lstrip().startswith("{") else None
    except ValueError:
        return False
    return isinstance(d, dict) and "input_tokens" in d and not ({"type", "content", "choices", "object"} & d.keys())


class Extractor:
    def __init__(self, bus: Bus, *, channel: str = CHANNEL, session_id: str = "default",
                 project: Optional[str] = None, cwd: Optional[str] = None, agent: Optional[str] = None,
                 task: Optional[str] = None, item: Optional[str] = None,
                 log_path: Optional[Union[str, Path]] = None,
                 event_log_path: Optional[Union[str, Path]] = None, require_tools: bool = True,
                 idle_secs: float = IDLE_SECS, source: str = "extractor", textstream: bool = True):
        self.bus = bus
        self.channel = channel
        self.session_id = session_id
        self.project = project
        self.cwd = cwd
        self.agent = agent
        self.task = task
        self.item = item
        self.log_path = Path(log_path) if log_path else None
        self.event_log_path = Path(event_log_path) if event_log_path else None
        self.idle_secs = idle_secs
        self.source = source
        # Only Claude Code marks main-loop requests for caching the way the side-call rule expects,
        # and only its Stop hooks continue a finished turn.
        claude = agent in (None, "claude")
        self.turns = TurnAssembler(require_tools=require_tools, cache_mark=claude, hold_turns=claude)
        self.published = 0  # turn.extracted events from the turn assembler
        # Claude Code only: also read the exchange log as a text stream (blast.extract.textstream) when the
        # extractor closes, and publish its turns beside the assembler's; the two are told apart by `extractor`.
        self.textstream = textstream and claude
        self._capture_dir: Optional[tempfile.TemporaryDirectory] = None
        self.published_textstream = 0
        self._textstream_ids: set = set()
        self.agent_session_ids: List[str] = []  # the agent's session ids seen, in order
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()

    # -- publishing -----------------------------------------------------------------------

    def _publish(self, type_: str, data: Dict[str, Any]) -> None:
        try:
            event = self.bus.publish(self.channel, type_, data, source=self.source)
        except Exception as e:  # noqa: BLE001 - a dead bus must not take the agent down
            log.warning("extract: cannot publish %s: %s", type_, e)
            return
        if self.event_log_path is not None:
            try:
                self.event_log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.event_log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
            except OSError as e:
                log.warning("extract: cannot write session events %s: %s", self.event_log_path, e)

    def _publish_turn(self, turn) -> None:
        data = turn.to_dict()
        if not data["entrypoint"]:
            del data["entrypoint"]
        data.update(extractor="turns", project=self.project, cwd=self.cwd, agent=self.agent, run_id=self.session_id)
        data.update({key: value for key, value in (("task", self.task), ("item", self.item)) if value})
        self._publish("turn.extracted", data)
        self.published += 1
        log.debug("extract %s: turn %s published: steps=%s tools=%s incomplete=%s user=%s", self.channel,
                  data.get("turn_id"), data.get("steps"), data.get("tools"), data.get("incomplete"),
                  " ".join(str(data.get("user") or "").split())[:160])

    def session_started(self, **extra: Any) -> None:
        self._publish("session.started", {"session_id": self.session_id, "run_id": self.session_id,
                                          "agent": self.agent, "cwd": self.cwd, "project": self.project,
                                          **{key: value for key, value in (("task", self.task), ("item", self.item))
                                             if value}, **extra})

    def session_ended(self, **extra: Any) -> None:
        with self._lock:
            ids = list(self.agent_session_ids)
        self._publish("session.ended", {"session_id": self.session_id, "run_id": self.session_id,
                                        "agent_session_ids": ids, **extra})

    # -- capture --------------------------------------------------------------------------

    def _log(self, payload: Dict[str, Any], session_id: str) -> None:
        """One ``exchange`` line per model call, request and reply together: replay never has to
        pair them up, so concurrent calls cannot cross."""
        if self.log_path is None and not self.textstream:
            return
        line = json.dumps({"event": "exchange", "session_id": session_id, "data": payload}) + "\n"
        try:
            with self._log_lock:
                path = self.log_path
                if path is None:
                    if self._capture_dir is None:
                        self._capture_dir = tempfile.TemporaryDirectory(prefix="blast-textstream-")
                    path = Path(self._capture_dir.name) / "capture.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)
        except OSError as e:
            log.warning("extract: cannot write capture log: %s", e)

    def capture(self, *, method: str, path: str, status: int, request: bytes, response: bytes,
                session_id: Optional[str] = None, started: Optional[float] = None,
                ended: Optional[float] = None, agent_id: Optional[str] = None) -> None:
        try:
            self._capture(method, path, status, request, response, session_id or self.session_id,
                          started, ended, agent_id)
        except Exception:  # noqa: BLE001
            log.exception("extract: failed on %s %s", method, path)

    def _capture(self, method: str, path: str, status: int, request: bytes, response: bytes,
                 session_id: str, started: Optional[float], ended: Optional[float],
                 agent_id: Optional[str] = None) -> None:
        try:
            body = json.loads(_decode(request)) if request else None
        except ValueError:
            body = None
        if not is_model_call(method, path) or body is None:
            # Not logged either: plugin listings and telemetry were 70% of a session's log.
            log.debug("extract %s: %s %s -> %s not a model call, ignored", session_id, method, path, status)
            return
        raw = _decode(response)
        self._log({"request": body, "raw_sse": raw, "path": path, "status": status,
                   "started": started, "ended": ended, "agent_id": agent_id}, session_id)
        self._model_call(path, status, body, raw, session_id, started, ended)

    def _model_call(self, path: str, status: int, body: Any, raw: str, session_id: str,
                    started: Optional[float], ended: Optional[float]) -> None:
        provider = detect_provider(path, body, raw)
        if provider is None:
            log.debug("extract %s: %s -> %s provider not recognised, ignored", session_id, path, status)
            return
        reply = parse_response(raw, provider)
        messages, has_tools = request_messages(provider, body)
        log.debug("extract %s: %s %s -> %s model=%s messages=%d has_tools=%s stop=%s tool_uses=%s error=%s",
                  session_id, provider, path, status, reply.model or body.get("model"), len(messages),
                  has_tools, reply.stop_reason, [t.name for t in reply.tool_uses], reply.error)
        exchange = {
            "session_id": session_id, "run_id": self.session_id, "provider": provider, "model": reply.model or body.get("model"),
            "message_id": reply.message_id,
            "path": path, "status": status, "stop_reason": reply.stop_reason, "has_tools": has_tools,
            "tools": [t.name for t in reply.tool_uses], "usage": reply.usage, "error": reply.error,
            "seconds": round(ended - started, 3) if started and ended else None,
        }
        with self._lock:
            if session_id not in self.agent_session_ids:
                self.agent_session_ids.append(session_id)
            self.turns.add(session_id, provider, messages, has_tools, reply, status=status, at=ended,
                           exchange=exchange, thread=body.get("thread"),
                           entrypoint=textstream.entrypoint(body))
            ready = self.turns.take_ready()
        self._publish_ready(ready)

    def _publish_ready(self, ready) -> int:
        n = 0
        for kind, item in ready:
            if kind == "turn":
                self._publish_turn(item)
                n += 1
            else:
                self._publish("exchange.captured", item)
        return n

    def flush_idle(self, now: Optional[float] = None) -> int:
        with self._lock:
            self.turns.flush_idle(self.idle_secs, now)
            ready = self.turns.take_ready()
        return self._publish_ready(ready)

    def close(self) -> int:
        n = self._close_turns()
        with self._log_lock:
            path = self.log_path
            if path is None and self._capture_dir is not None:
                path = Path(self._capture_dir.name) / "capture.jsonl"
            try:
                self._publish_textstream(path)
            finally:
                if self._capture_dir is not None:
                    self._capture_dir.cleanup()
                    self._capture_dir = None
        return n

    def _close_turns(self) -> int:
        with self._lock:
            self.turns.flush_all()
            ready = self.turns.take_ready()
        return self._publish_ready(ready)

    def _publish_textstream(self, path: Optional[Path]) -> None:
        """The text-stream extractor's turns for a capture log, each published once. No `steps`."""
        if not self.textstream or path is None or not Path(path).exists():
            return
        try:
            turns = textstream.extract(path, project=self.project or "", cwd=self.cwd or "", agent=self.agent or "claude")
        except Exception:  # noqa: BLE001 - the old extractor's turns are already out
            log.exception("extract: text-stream extractor failed on %s", path)
            return
        for t in turns:
            if t["turn_id"] not in self._textstream_ids:
                self._textstream_ids.add(t["turn_id"])
                self._publish("turn.extracted", {**t, "run_id": self.session_id,
                                                 **{key: value for key, value in (("task", self.task),
                                                                                 ("item", self.item)) if value}})
                self.published_textstream += 1

    # -- replay ---------------------------------------------------------------------------

    def replay(self, path: Union[str, Path], path_hint: str = "") -> int:
        """Feed a capture log through the extractor; returns the turns published. A line is one
        model call (``{"event": "exchange", ...}``, written by ``--log``) or half of one
        (``agent_request`` / ``agent_response``, as proxy/logger_proxy.py and older ``--log``
        files write them; they pair up in order, per session)."""
        before = self.published
        pending: Dict[str, Deque[Any]] = {}
        with open(path, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                try:
                    rec = json.loads(line)
                except ValueError:
                    log.warning("replay %s:%d: not JSON, skipped", path, n)
                    continue
                sid = rec.get("session_id") or self.session_id
                data = rec.get("data") or {}
                if rec.get("event") == "exchange":
                    body = data.get("request")
                    if isinstance(body, dict):
                        self._replayed(path, n, sid, str(data.get("path") or "/v1/messages"),
                                       int(data.get("status") or 200), body, data.get("raw_sse") or "",
                                       data.get("started"), data.get("ended"))
                elif rec.get("event") == "agent_request":
                    pending.setdefault(sid, deque()).append(data)
                elif rec.get("event") == "agent_response":
                    queue = pending.get(sid)
                    if not queue:
                        continue
                    body = queue.popleft()
                    raw = data.get("raw_sse") or data.get("raw") or ""
                    req_path = data.get("path") or path_hint
                    if not req_path:
                        prov = detect_provider("", body, raw)
                        req_path = {"chat": "/v1/chat/completions", "responses": "/v1/responses"}.get(
                            prov or "", "/v1/messages")
                    if "count_tokens" in req_path or not isinstance(body, dict) or _token_count(raw):
                        continue
                    self._replayed(path, n, sid, req_path, int(data.get("status") or 200), body, raw, None, None)
        self._close_turns()
        self._publish_textstream(Path(path))
        return self.published - before

    def _replayed(self, path, n: int, sid: str, req_path: str, status: int, body: Dict[str, Any], raw: str,
                  started: Optional[float], ended: Optional[float]) -> None:
        try:
            self._model_call(req_path, status, body, raw, sid, started, ended)
        except Exception:  # noqa: BLE001
            log.exception("replay %s:%d: failed", path, n)


__all__ = ["CHANNEL", "Extractor"]
