"""The pipeline: follow ``turn.extracted`` on the bus, gate each turn, write the kept ones.

With an input of the ltm skill switched on, it first scans the session transcripts (extract/scan.py)
and reads only those turns. A turn that carries a credential never reaches a model.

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
can fetch the turn itself.

``run`` first registers every waiting event in the ledger (ledger.py), then runs one unit at a
time, saving each step, so a restart resumes where it stopped and a saved model answer is never
asked again. The cursor (``bus/cursors/<consumer>.json``) is the watermark: it moves over finished
units without a gap and never back. A turn handled twice writes nothing new (ids derive from the turn).

The prompts and the form are read from the ltm skill (skill.py) once per attempt; the retry settings
once, at the first run. A skill that cannot be loaded raises SkillError before an attempt is recorded.

A failed unit backs off and is retried. A bad answer counts towards ``max_attempts``; an engine
(or related-memory lookup) error counts only if the engine served another unit before the next
attempt; a failed write never counts. Three units failing in a row on one engine open its
circuit: one probe at a time, rotating over the units already tried, then new ones. Events on the pipeline channel go out
before the state they report is saved, so a crash may repeat one but does not lose it.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from ..bus import Bus, Cursor, Event
from ..memory import Memory
from ..setup.projects import default_home, list_projects
from ..extract.scan import COLLECTOR, LEAD, load_counts, scan_once
from ..extract.textstream import _redact, env_secrets, has_credential
from .engines import EngineError
from .form import PipelineForm
from .ledger import Ledger, Unit
from .skill import INPUTS, Skill, SkillError, load_skill
from .stages import Gate, Verdict, Writer, redact_memory

log = logging.getLogger("blast.pipeline")


def _snip(text: Any, n: int = 160) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:n] + "..."

SOURCE_CHANNEL = "extract"
OUT_CHANNEL = "pipeline"
TURN_TYPE = "turn.extracted"
DEFAULT_EXTRACTORS = ("textstream",)
SCAN_SECS = 30.0  # between transcript scans, and re-reads of the switches


def _carries_credential(value: Any) -> bool:
    if isinstance(value, str):
        return has_credential(value)
    if isinstance(value, dict):
        return any(map(_carries_credential, [*value, *value.values()]))
    return isinstance(value, list) and any(map(_carries_credential, value))


def _secret_turn(turn: Dict[str, Any], home: Optional[Path]) -> bool:
    """``credential`` is the adapter's mark: it saw one that clipping may since have cut out.
    The env values are read from ``home`` at each call, so a changed env counts at once."""
    with env_secrets(home):
        return bool(turn.get("credential")) or _carries_credential(turn)


def _silent(turn: Dict[str, Any]) -> Optional[str]:
    """Why a turn holds nothing to learn from: it has no reply, or not even a request; None if it has one."""
    if (turn.get("transcript") or "").strip():
        return None
    return "no_reply" if (turn.get("user") or "").strip() else "empty_turn"


def _input_of(turn: Dict[str, Any]) -> Optional[str]:
    """The input a transcript turn belongs to; None if none. A turn with no task is a person's, and a
    board run is never lead input, whatever its role is called."""
    if not turn.get("task"):
        return LEAD
    role = turn.get("role")
    return role if role in INPUTS and role != LEAD else None


def _no_input(turn: Dict[str, Any]) -> str:
    return "input_off" if turn.get("role") else "role_unknown"


def input_switches(skill: Skill, home: Union[str, Path],
                   include: Tuple[str, ...] = ()) -> Dict[str, Set[str]]:
    """input -> the registered projects open to it, for the inputs that are on (or included)."""
    configured = skill.config.get("inputs") or {}
    registered = {p.id for p in list_projects(default_home(str(home)))}
    out: Dict[str, Set[str]] = {}
    for kind in INPUTS:
        switch = configured.get(kind) or {}
        if not (kind in include or (not include and switch.get("enabled"))):
            continue
        if kind not in skill.inputs:  # included but not listed: never read with the root prompts
            raise SkillError(f"pipeline skill {skill.path}: no prompts in inputs/{kind}/")
        listed = switch.get("projects")
        out[kind] = set(registered) if listed is None else registered & set(listed)
    return out


class StageError(Exception):
    """A stage of a unit failed. ``kind``: "engine" (no answer), "output" (a bad one) or "sink"."""

    def __init__(self, stage: str, engine: Optional[str], kind: str, error: BaseException,
                 cost: Optional[float] = None):
        super().__init__(str(error))
        self.stage, self.engine, self.kind, self.error, self.cost = stage, engine, kind, error, cost


class _Blocked(Exception):
    """The next engine's circuit is open and no probe is due."""


class _Attempt:
    """One pass over a turn's stages, kept in memory only (``process``)."""

    def __init__(self, gate_system: str, writer_system: str, form: PipelineForm):
        self.gate_system, self.writer_system, self.form = gate_system, writer_system, form
        self.result: Dict[str, Any] = {"gate": None, "context": {}, "outputs": None, "warnings": [], "costs": []}

    def guard(self, engine: str) -> None:
        pass

    def save(self) -> None:
        pass

    def ok(self, stage: str, engine: str, healthy: bool = True, **extra: Any) -> None:
        pass


class _Tracked(_Attempt):
    """An attempt on a ledger unit: every step is saved and reported."""

    def __init__(self, ledger: Ledger, unit: Unit, digest: str, gate_system: str, writer_system: str,
                 form: PipelineForm):
        super().__init__(gate_system, writer_system, form)
        self.ledger, self.unit = ledger, unit
        self.result.update(skill_digest=digest)
        self.result.update(ledger.load(unit.id, "result") or {})
        # A crash between saving a step and recording it: record it now, so it is scheduled right.
        r = self.result
        if r["gate"] and "gate" not in unit.stages:
            self.ok("gate", r["gate"]["engine"], healthy=False, keep=r["gate"]["keep"])
        if "related" in r["context"] and "related" not in unit.stages:
            self.ok("related", "related", healthy=False)
        if r["outputs"] is not None and "writer" not in unit.stages:
            self.ok("writer", r["outputs"]["engine"], healthy=False)

    def guard(self, engine: str) -> None:
        due = self.ledger.probe_at(engine)
        if due is not None and self.ledger.clock() < due:
            raise _Blocked(engine)

    def save(self) -> None:
        self.ledger.save(self.unit.id, "result", self.result)

    def ok(self, stage: str, engine: str, healthy: bool = True, **extra: Any) -> None:
        self.ledger.append("OK", unit=self.unit.id, ref=self.unit.ref, stage=stage, engine=engine,
                           healthy=healthy, **extra)


class Pipeline:
    def __init__(self, bus: Bus, gate: Gate, writer: Writer, sink: Any, *,
                 home: Optional[Union[str, Path]] = None, source: str = SOURCE_CHANNEL,
                 out: str = OUT_CHANNEL, consumer: str = "pipeline", related_k: int = 5,
                 extractors: Tuple[str, ...] = DEFAULT_EXTRACTORS, dry_run: bool = False,
                 clock: Callable[[], float] = time.time, max_attempts: Optional[int] = None,
                 backoff: Optional[Tuple[float, float]] = None, include: Tuple[str, ...] = ()):
        if include and not dry_run:
            raise ValueError("include is for dry runs only")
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
        self.dry_run = dry_run
        # Inputs a dry run reads whatever the switches say: every registered project, no start time, no scan.
        self.include = tuple(include)
        self.consumer = consumer
        self._switches: Optional[Dict[str, Set[str]]] = None  # input -> the projects open to it, when on
        self.clock = clock
        self.max_attempts = max_attempts  # None, like backoff: the skill's, read at the first run
        self.backoff = backoff
        self.home = home
        name = f"{consumer}.dry-run" if dry_run else consumer
        self.cursor = Cursor(home, name, source) if home is not None else None
        # A dry run starts where the real consumer stands.
        self._start_cursor = Cursor(home, consumer, source) if home is not None and dry_run else self.cursor
        state = Path(home) / "pipelines-state" / "ltm" / name if home is not None else None
        self.ledger = Ledger(state, clock=clock)  # creates nothing until it writes
        self.stats = {"turns": 0, "kept": 0, "written": 0, "failed": 0}

    def _skill(self) -> Skill:
        """The ltm skill as it is now; a pipeline without a home uses the built-in one."""
        return load_skill("ltm", home=self.home, builtin=self.home is None)

    def _systems(self, skill: Skill, turn: Dict[str, Any]) -> Tuple[str, str, str]:
        """(gate prompt, writer prompt, digest) for this turn: its input's, else the root pair."""
        own = skill.prompts(_input_of(turn) if turn.get("collector") == COLLECTOR else None)
        explicit = (self.gate.system, self.writer.system)
        digest = own.digest if explicit == (None, None) else hashlib.sha256(
            f"{own.digest}\0{explicit[0]}\0{explicit[1]}".encode()).hexdigest()
        return explicit[0] or own.gate_prompt, explicit[1] or own.main_prompt, digest[:16]

    def _configure(self) -> None:
        """Fail on a broken skill before anything is registered; fix the retry settings once."""
        skill = self._skill()
        if self.max_attempts is None:
            self.max_attempts = skill.max_attempts
        if self.backoff is None:
            self.backoff = skill.backoff
        self.ledger.backoff = self.backoff

    def _emit(self, type_: str, data: Dict[str, Any]) -> None:
        try:
            self.bus.publish(self.out, type_, data, source="pipeline")
        except Exception as e:  # noqa: BLE001
            log.warning("pipeline: cannot publish %s: %s", type_, e)

    def _failed(self, base: Dict[str, Any], stage: str, err: BaseException,
                cost: Optional[float] = None) -> Dict[str, Any]:
        self.stats["failed"] += 1
        log.warning("pipeline %s: %s failed: %s", base.get("turn_id"), stage, err)
        self._emit("stage.failed", {**base, "stage": stage, "error": str(err)[:1000],
                                    **({} if cost is None else {"cost_usd": cost})})
        return {**base, "outcome": "failed", "stage": stage, "error": str(err)}

    @staticmethod
    def _base(turn: Dict[str, Any], ref: int) -> Dict[str, Any]:
        return {"turn_id": turn.get("turn_id"), "ref": ref, "session_id": turn.get("session_id"),
                "project": turn.get("project")}

    def _refusal(self, turn: Dict[str, Any]) -> Optional[str]:
        """Why no model may be asked about this turn now; None if one may."""
        if _secret_turn(turn, self._projects_home()):
            return "credential"
        if turn.get("collector") == COLLECTOR and _input_of(turn) is None:
            return _no_input(turn)
        if turn.get("collector") == COLLECTOR and self.home is not None:  # never written unscoped
            if turn.get("project") not in {p.id for p in list_projects(default_home(str(self.home)))}:
                return "project_not_allowed"
        return _silent(turn)

    def _projects_home(self) -> Optional[Path]:
        return default_home(str(self.home)) if self.home is not None else None

    def process(self, event: Event) -> Dict[str, Any]:
        """Run both stages once on one ``turn.extracted`` event; what happened, as a dict.
        No ledger: nothing is saved or retried."""
        turn = event.data or {}
        base = self._base(turn, event.id)
        if not turn.get("turn_id"):
            return {**base, "outcome": "skipped", "reason": "event has no turn_id"}
        reason = self._refusal(turn)
        if reason:
            return {**base, "outcome": "skipped", "reason": reason}
        self.stats["turns"] += 1
        skill = self._skill()
        try:
            return self._stages(turn, base, _Attempt(*self._systems(skill, turn)[:2], skill.form))
        except StageError as e:
            return self._failed(base, e.stage, e.error, e.cost)

    def _ask(self, attempt: _Attempt, stage: str, engine: Any, call: Callable[[], Any]) -> Any:
        """``call`` one stage's model. What the call cost, if the engine says, is saved, failed or not."""
        priced = hasattr(engine, "last_cost")
        if priced:
            engine.last_cost = None  # not the previous call's
        error: Optional[Tuple[str, Exception]] = None
        try:
            out = call()
        except EngineError as e:
            error = ("engine", e)
        except Exception as e:  # noqa: BLE001 - an unreadable answer, or anything unexpected
            error = ("output", e)
        cost = engine.last_cost if priced else None
        if cost is not None:
            attempt.result.setdefault("costs", []).append({"stage": stage, "engine": engine.name, "cost_usd": cost})
            attempt.save()
        if error:
            raise StageError(stage, engine.name, error[0], error[1], cost) from error[1]
        return out

    @staticmethod
    def _cost(result: Dict[str, Any], stage: str) -> Dict[str, float]:
        """``cost_usd`` of the stage's latest priced call, as event data."""
        found = [c["cost_usd"] for c in result.get("costs") or () if c["stage"] == stage]
        return {"cost_usd": found[-1]} if found else {}

    def _checkpoint(self, name: str) -> None:
        """A point a crash may happen at; tests override it."""

    def _stages(self, turn: Dict[str, Any], base: Dict[str, Any], attempt: _Attempt) -> Dict[str, Any]:
        """Gate, related memories, writer, sink: each step the attempt already holds is not repeated."""
        tid, ref, result = base["turn_id"], base["ref"], attempt.result
        if result["gate"] is None:
            log.debug("pipeline %s: turn %s session=%s project=%s agent=%s model=%s steps=%s tools=%s incomplete=%s",
                      tid, ref, base["session_id"], base["project"], turn.get("agent"), turn.get("model"),
                      turn.get("steps"), turn.get("tools"), turn.get("incomplete"))
            log.debug("pipeline %s: user: %s", tid, _snip(turn.get("user")))
            engine = self.gate.engine.name
            attempt.guard(engine)
            verdict = self._ask(attempt, "gate", self.gate.engine,
                                lambda: self.gate(turn, system=attempt.gate_system))
            self._checkpoint("gate_returned")
            log.debug("pipeline %s: gate %s %s (%s, %.1fs)%s", tid, verdict.engine,
                      "keep" if verdict.keep else "drop", _snip(verdict.reason), verdict.seconds,
                      f" error={verdict.error}" if verdict.error else "")
            self._emit("gate.decided", {**base, **verdict.to_dict(), **self._cost(result, "gate")})
            result["gate"] = asdict(verdict)
            attempt.save()
            self._checkpoint("gate_saved")
            attempt.ok("gate", engine, healthy=not verdict.error and verdict.engine == engine, keep=verdict.keep)
            if verdict.keep:
                self.stats["kept"] += 1
        verdict = Verdict(**result["gate"])
        if not verdict.keep:
            return {**base, "outcome": "dropped", "reason": verdict.reason}

        if result["outputs"] is None:
            if "related" not in result["context"]:
                attempt.guard("related")
                try:
                    related = self.sink.related(turn, self.related_k)
                except Exception as e:  # noqa: BLE001 - writing without it would repeat what is known
                    raise StageError("related", "related", "engine", e) from e
                result["context"]["related"] = related
                attempt.save()
                self._checkpoint("context_saved")
                attempt.ok("related", "related")
            related = result["context"]["related"]
            visible = getattr(self.sink, "visible", None)
            if visible is not None:  # a lookup saved before the project boundary may name others' memories
                allowed = set(visible(turn, [m["id"] for m in related]))
                related = [m for m in related if m["id"] in allowed]
            log.debug("pipeline %s: %d related memories", tid, len(related))
            engine = self.writer.engine.name
            attempt.guard(engine)
            warnings: List[str] = []
            memories, secs = self._ask(attempt, "writer", self.writer.engine, lambda: self.writer(
                turn, related, verdict, system=attempt.writer_system, form=attempt.form, warnings=warnings))
            self._checkpoint("writer_returned")
            with env_secrets(self._projects_home()):  # the model's words are saved and logged from here on
                memories = [redact_memory(m) for m in memories]
                warnings = [_redact(w) for w in warnings]
            log.debug("pipeline %s: writer %s proposed %d memories in %.1fs%s", tid, engine, len(memories), secs,
                      "".join(f"\n    [{m.category}] {_snip(m.summary, 200)}" for m in memories))
            for note in warnings:
                log.warning("pipeline %s: %s", tid, note)
            result["warnings"].extend(warnings)
            result["outputs"] = {"memories": [m.to_dict() for m in memories], "engine": engine, "seconds": secs}
            attempt.save()
            self._checkpoint("outputs_saved")
            attempt.ok("writer", engine)

        out = result["outputs"]
        memories = [Memory(m["summary"], m["category"], list(m.get("tags") or []), list(m.get("supersedes") or []))
                    for m in out["memories"]]
        if not memories:
            self._emit("write.empty", {**base, "engine": out["engine"], "seconds": out["seconds"],
                                       **self._cost(result, "writer")})
            self._checkpoint("sink_written")
            return {**base, "outcome": "empty"}
        try:
            check = getattr(self.sink, "supersedable", None)
            if check is not None:
                for m in memories:
                    if m.supersedes:
                        kept = check(turn, m.supersedes)
                        for gone in sorted(set(m.supersedes) - set(kept)):
                            note = f"not superseding {gone}: not an older memory of this project"
                            if note not in result["warnings"]:
                                log.warning("pipeline %s: %s", tid, note)
                                result["warnings"].append(note)
                                attempt.save()
                        m.supersedes = kept
            written = self.sink.write(turn, memories, verdict, ref=ref)
        except Exception as e:  # noqa: BLE001
            raise StageError("sink", None, "sink", e) from e
        self.stats["written"] += sum(1 for w in written if w.get("created"))
        log.debug("pipeline %s: wrote %s to %s", tid, written, self.sink.name)
        self._emit("memory.written", {**base, "memories": written, "sink": self.sink.name,
                                      "engine": out["engine"], "seconds": out["seconds"],
                                      **self._cost(result, "writer")})
        self._checkpoint("sink_written")
        return {**base, "outcome": "written", "memories": written}

    def wants(self, data: Dict[str, Any]) -> bool:
        """Whether the gate reads this turn while every input is off. Claude Code is the only agent with
        text-stream turns, so with ``textstream`` selected another agent's turns (Codex) still come from the
        old extractor. A turn the runner collected natively is always read: its run had no proxy, so no
        other copy exists."""
        ext = data.get("extractor", "turns")
        if ext == "native" and data.get("collector") == "runner":  # the run's only copy: no proxy captured it
            return True
        return ext in self.extractors or (ext == "turns" and "textstream" in self.extractors
                                          and data.get("agent") not in (None, "claude"))

    # -- inputs --------------------------------------------------------------------------------

    def _reads(self, data: Dict[str, Any]) -> bool:
        """Whether this turn's source is read: with an input on, only the transcript scanner's turns."""
        return data.get("collector") == COLLECTOR if self._open_inputs() else self.wants(data)

    def _read_switches(self) -> Dict[str, Set[str]]:
        if self.home is None:
            return {}
        return input_switches(self._skill(), self.home, self.include)

    def _open_inputs(self) -> Dict[str, Set[str]]:
        if self._switches is None:
            try:
                self._switches = self._read_switches()
            except SkillError:  # status and retry still work with a broken skill
                return {}
        return self._switches

    def _refresh_inputs(self, stop: threading.Event) -> None:
        """Read the switches, record in the ledger what opened or closed, then scan the transcripts."""
        switches = self._read_switches()
        self._switches = switches
        if self.include:  # no start times, and no scan
            return
        now_open = {(kind, project) for kind, projects in switches.items() for project in projects}
        with self.ledger.lock(stop) as locked:
            if not locked:
                return
            for key in sorted(now_open ^ set(self.ledger.opened)):
                self.ledger.append("INPUT", input=key[0], project=key[1], on=key in now_open, ref=self._head())
        # A dry run, or another consumer, must not move the scanner on past turns the real one needs.
        if not switches or self.dry_run or self.consumer != "pipeline":
            return
        try:
            scan_once(default_home(str(self.home)), self.bus, switches,
                      {key: at for key, (at, _) in self.ledger.opened.items()}, clock=self.clock)
        except Exception as e:  # noqa: BLE001 - registered units go on; no text in the log
            log.warning("pipeline: transcript scan failed (%s)", type(e).__name__)

    def _input_skip(self, turn: Dict[str, Any], ref: int) -> Optional[str]:
        """Why a transcript turn is not read while an input is on; None if it is."""
        kind = _input_of(turn)
        if kind is None:
            return _no_input(turn)
        projects = self._open_inputs().get(kind)
        if projects is None:
            return "input_off"
        if turn.get("project") not in projects:  # also any unregistered one: never written unscoped
            return "project_not_allowed"
        if self.include:
            return None
        opened = self.ledger.opened.get((kind, turn["project"]))
        ended = turn.get("ended")
        if opened is None or (ended <= opened[0] if ended is not None else ref <= opened[1]):
            return "before_enabled"
        return None

    # -- registering ---------------------------------------------------------------------------

    def _skip_reason(self, unit_id: str, turn: Dict[str, Any],
                     ref: int) -> Tuple[Optional[str], List[Dict[str, Any]]]:
        """Why this event is not run (None: it is), with the memories found for ``already_written``."""
        tid = turn.get("turn_id")
        if not tid:
            return "no_turn_id", []
        if turn.get("collector") == COLLECTOR and not self._open_inputs():
            return "input_off", []
        if not self._reads(turn):
            return "extractor_mismatch", []
        if _secret_turn(turn, self._projects_home()):
            return "credential", []
        if self._open_inputs():
            reason = self._input_skip(turn, ref)
            if reason:
                return reason, []
        if any(u.turn_id == tid and u.id != unit_id and u.state != "skipped" for u in self.ledger.units.values()):
            return "duplicate_turn", []
        existing = getattr(self.sink, "existing", None)
        found = existing(turn) if existing is not None else []
        if found:
            return "already_written", found
        return _silent(turn), []

    def _register(self, ev: Event, rerun: bool) -> Optional[str]:
        """Put an event in the ledger; an explicit ``since`` (``rerun``) queues a finished unit again
        unless it has memories. The unit id if this settles or queues a turn the gate reads."""
        turn = ev.data or {}
        uid = f"ev{ev.id}"
        unit = self.ledger.units.get(uid)
        counted = uid if self._reads(turn) else None
        if unit is not None:
            if not rerun:
                return None
            if unit.state is None or (unit.memory_ids and not self.dry_run):
                return counted
        reason, found = self._skip_reason(uid, turn, ev.id)
        key = {"unit": uid, "ref": ev.id, "turn_id": turn.get("turn_id"),
               "project": str(turn.get("project") or "")}
        if reason is None:
            self.ledger.discard_result(uid)
            self.ledger.save(uid, "input", {"source": turn})
            self._checkpoint("input_saved")
            self.ledger.append("SEAL", **key)
            self._checkpoint("sealed")
        elif unit is None or unit.state != "skipped" or unit.reason != reason:
            if reason == "credential":
                self.ledger.discard(uid)
            if found:
                self._emit("memory.written", {**self._base(turn, ev.id), "memories": found,
                                              "sink": self.sink.name, "engine": self.writer.engine.name,
                                              "seconds": 0.0})
            self.ledger.append("STATE", **key, state="skipped", reason=reason)
        return counted

    # -- running -------------------------------------------------------------------------------

    def _engine_of(self, stage: Optional[str]) -> Optional[str]:
        if stage == "gate":
            return self.gate.engine.name
        if stage == "writer":
            return self.writer.engine.name
        return stage

    def _pick(self, allowed: Callable[[Unit], bool]) -> Optional[Unit]:
        now = self.clock()
        open_units = sorted((u for u in self.ledger.units.values() if u.state is None and allowed(u)),
                            key=lambda u: u.ref)
        # Only the engines in use count: the streak of a replaced gate or writer is never answered.
        broken = set(self.ledger.open_engines()) & {self.gate.engine.name, self.writer.engine.name, "related"}
        if not broken:
            return next((u for u in open_units if u.next_at <= now), None)
        # A circuit is open: finish what needs no broken engine, and probe.
        for u in open_units:
            if u.last_try and u.next_at <= now and self._engine_of(u.next_stage) not in broken:
                return u
        for engine in sorted(broken):
            if now < self.ledger.probe_at(engine):
                continue
            waiting = [u for u in open_units if self._engine_of(u.next_stage) == engine]
            new = next((u for u in open_units if not u.last_try and u.next_at <= now
                        and self._engine_of(u.next_stage) not in broken - {engine}), None)
            # Once every tried unit has probed and the circuit is still open, the fault may be theirs:
            # a new unit probes. Also when nothing waits for the engine (its units settled another way).
            opened = self.ledger.opened_at(engine)
            if new is not None and all(u.last_try > opened for u in waiting if u.last_try):
                return new
            if waiting:  # the least recently tried: a unit that breaks the engine must not hold it open
                return min(waiting, key=lambda u: (not u.last_try, u.last_try, u.ref))
        return None

    def _finish(self, unit: Unit, state: str, reason: Optional[str] = None,
                memory_ids: Optional[List[str]] = None) -> None:
        self.ledger.append("STATE", unit=unit.id, ref=unit.ref, turn_id=unit.turn_id, state=state,
                           reason=reason, memory_ids=memory_ids or [], project=unit.project)
        self._checkpoint("state_saved")

    def _execute(self, unit: Unit) -> bool:
        """One attempt at a unit (the caller holds the lock). False if a circuit stopped it."""
        ledger, key = self.ledger, {"unit": unit.id, "ref": unit.ref}
        saved = ledger.load(unit.id, "input")
        reason = self._refusal(saved["source"]) if saved is not None else None
        if reason is not None:  # sealed before the check existed, or its project is gone
            ledger.discard(unit.id)
            unit.project = str(saved["source"].get("project") or "")
            self._finish(unit, "skipped", reason)
            return True
        skill = self._skill()  # before TRY: a broken skill counts against no unit
        gate_system, writer_system, digest = self._systems(skill, saved["source"] if saved is not None else {})
        if unit.digest not in (None, digest) and (ledger.load(unit.id, "result") or {}).get("outputs") is None:
            ledger.requeue(unit.id)  # a changed skill: from the gate again, attempts reset
        ledger.append("TRY", **key, digest=digest)
        if unit.attempts >= self.max_attempts:
            self._finish(unit, "dead", "attempts")
            return True
        base: Dict[str, Any] = {"turn_id": unit.turn_id, "ref": unit.ref}
        try:
            turn = ledger.load(unit.id, "input")["source"]
            base = self._base(turn, unit.ref)
            res = self._stages(turn, base, _Tracked(ledger, unit, digest, gate_system, writer_system, skill.form))
        except _Blocked:
            return False
        except StageError as e:
            self._retry_later(unit, base, e)
            return True
        except Exception as e:  # noqa: BLE001 - one bad turn must not stop the pipeline
            log.exception("pipeline: turn at %s failed", unit.ref)
            self._retry_later(unit, base, StageError("pipeline", None, "output", e))
            return True
        log.info("pipeline %s: %s%s", res.get("turn_id"), res["outcome"],
                 f" ({res.get('reason')})" if res.get("reason") else "")
        if res["outcome"] == "dropped":
            self._finish(unit, "dropped", res.get("reason"))
        else:
            self._finish(unit, "done", res["outcome"], [m["id"] for m in res.get("memories", [])])
        return True

    def _retry_later(self, unit: Unit, base: Dict[str, Any], err: StageError) -> None:
        self._failed(base, err.stage, err.error, err.cost)
        self.ledger.append("FAIL", unit=unit.id, ref=unit.ref, stage=err.stage, engine=err.engine, kind=err.kind,
                           error=str(err)[:1000], next_at=self.clock() + self.ledger.delay(unit.fails + 1))
        if unit.attempts >= self.max_attempts:
            self._finish(unit, "dead", "attempts")

    def _advance(self) -> None:
        if self.cursor is None:
            return
        current = self.cursor.load()
        mark = self.ledger.watermark(current)
        if mark is not None and (current is None or mark > current):
            self.cursor.save(mark)

    def _head(self) -> int:
        head = getattr(self.bus, "head", None)
        return head(self.source) if head is not None else self.bus.read(self.source, 0)[1]

    def _open(self, since: Optional[int]) -> int:
        """Where to read the source from (the caller holds the lock). The first time, a consumer
        with no cursor starts at ``since``, else at the current end, which it saves at once."""
        cursor = self.cursor.load() if self.cursor else None
        if since is not None:
            self.bus.read(self.source, since, limit=1)  # a bad id raises before it reaches the ledger
        if self.ledger.base is None:
            base = cursor
            if base is None and self._start_cursor is not None:
                base = self._start_cursor.load()
            if base is None:
                base = since if since is not None else self._head()
            if self.cursor is not None and cursor is None and since is None:
                self.cursor.save(base)
            self.ledger.append("INIT", base=base)
        if since is not None:
            return since
        # A cursor past the last registered event: older code ran in between, those are consumed.
        return max(self.ledger.last_ref or self.ledger.base, cursor or 0)

    def run(self, stop: Optional[threading.Event] = None, since: Optional[int] = None,
            timeout: Optional[float] = None, limit: Optional[int] = None,
            until: Optional[int] = None) -> int:
        """Follow the source channel, from ``since``, else where this consumer stands, else from now.
        An explicit ``since`` also runs again the finished turns after it that have no memory.
        Returns the number of turns handled, when ``stop`` is set, after ``timeout`` quiet
        seconds, after ``limit`` gated turns, or past id ``until``. ``limit`` and ``until`` bound
        what is registered too. Units waiting out a backoff do not keep it running."""
        if limit is not None and limit <= 0:
            return 0
        self._configure()
        stop = stop if stop is not None else threading.Event()
        pos: Optional[int] = None
        rerun_to = 0
        handled: Set[str] = set()
        registered, closed = 0, False
        quiet_since = time.monotonic()
        refreshed: Optional[float] = None

        def allowed(u: Unit) -> bool:
            return (until is None or u.ref <= until) and (limit is None or u.id in handled or len(handled) < limit)

        while not stop.is_set():
            if pos is None:
                with self.ledger.lock(stop) as locked:
                    if not locked:
                        break
                    pos = self._open(since)
                rerun_to = self._head() if since is not None else 0
            if refreshed is None or time.monotonic() - refreshed >= SCAN_SECS:
                refreshed = time.monotonic()
                self._refresh_inputs(stop)  # before reading: a bounded run takes in what its own scan published
            if not closed:
                try:
                    events, nxt = self.bus.read(self.source, pos, [TURN_TYPE])
                except OSError as e:  # a blast-server that is away for a while
                    log.warning("pipeline: cannot read %s: %s", self.source, e)
                    events, nxt = [], pos
                if nxt != pos:
                    quiet_since = time.monotonic()
                if not events:
                    pos = nxt
                else:
                    with self.ledger.lock(stop) as locked:
                        if not locked:
                            break
                        for ev in events:
                            if until is not None and ev.id > until:
                                closed = True
                                break
                            uid = self._register(ev, rerun=ev.id <= rerun_to)
                            pos = ev.id
                            if uid is not None:
                                registered += 1
                                unit = self.ledger.units.get(uid)
                                if unit is None or unit.state is not None:
                                    handled.add(uid)
                                    self.stats["turns"] += 1
                            if stop.is_set() or (limit is not None and registered >= limit):
                                closed = True
                                break
                        else:
                            pos = nxt
                        self._advance()
            progressed = False
            with self.ledger.lock(stop) as locked:
                if not locked or stop.is_set():
                    break
                unit = self._pick(allowed)
                if unit is not None:
                    progressed = self._execute(unit)
                    if progressed and unit.id not in handled:
                        handled.add(unit.id)
                        self.stats["turns"] += 1
                self._advance()
            if limit is not None and len(handled) >= limit and closed and not progressed:
                break
            if progressed:
                quiet_since = time.monotonic()
                continue
            if closed or (timeout is not None and time.monotonic() - quiet_since >= timeout):
                break
            stop.wait(0.5 if timeout is None else max(0.01, min(0.5, timeout)))
        return len(handled)

    def summary(self) -> Dict[str, Any]:
        """Units by state, skips by reason, open circuits and dead units, from the ledger; per project,
        the turns collected and skipped, with what the scanner could not collect (``unreadable``)."""
        out = self.ledger.summary()
        projects: Dict[str, Dict[str, Any]] = {}

        def row(project: str) -> Dict[str, Any]:
            return projects.setdefault(project, {"collected": 0, "skipped": {}, "unreadable": {}})

        for u in self.ledger.units.values():
            if u.project is None:
                continue
            if u.state == "skipped":
                skipped = row(u.project)["skipped"]
                skipped[u.reason] = skipped.get(u.reason, 0) + 1
            else:
                row(u.project)["collected"] += 1
        if self.home is not None:
            for project, counts in load_counts(default_home(str(self.home))).items():
                if counts["skipped"]:
                    row(project)["unreadable"] = counts["skipped"]
        out["projects"] = projects
        return out

    def requeue(self, unit_id: str) -> None:
        """Run a unit (e.g. a dead one) again. KeyError for an unknown id."""
        self.ledger.refresh()
        if unit_id not in self.ledger.units:
            raise KeyError(unit_id)
        with self.ledger.lock():
            self.ledger.requeue(unit_id)

    def backlog(self) -> Dict[str, Any]:
        """Where the cursor stands on the source channel: gated turns done and still pending."""
        cur = self.cursor.load() if self.cursor else None
        events, head = self.bus.read(self.source, 0, [TURN_TYPE])
        wanted = [ev for ev in events if self._reads(ev.data or {})]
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


__all__ = ["DEFAULT_EXTRACTORS", "OUT_CHANNEL", "Pipeline", "PipelineThread", "SOURCE_CHANNEL", "StageError",
           "TURN_TYPE"]
