"""The ledger of one pipeline consumer: which units exist, how far each got, and why.

    $BLAST_HOME/pipelines-state/<pipeline>/<consumer>/
        units.jsonl               append-only, fsynced; the state is the fold of these records
        units/<unit>.input.json   {v, source}: the sealed input, never changed afterwards
        units/<unit>.result.json  filled stage by stage: {v, skill_digest, stages: {<name>: output}, warnings},
                                  for ltm {v, skill_digest, gate, context, outputs, warnings}
        lock                      flock held while one unit runs

A unit belongs to one stream and covers either a window ``[from, to]`` of it or a ``trigger_key``. A
trigger_key unit never moves the stream's watermark. An ltm unit is one ``turn.extracted`` event
(``ev<event id>``) of its single stream, "": its records name no stream. Records: INIT, SEAL, TRY, OK, FAIL, RESET,
STATE, INPUT (an input opened or closed for a project; ``ref`` is where the channel ended then) and START
(when a pipeline over boards first started). A state other than None is terminal: ``done``, ``dropped``, ``skipped``, ``dead``.
With no directory the ledger lives in memory (a pipeline without a home).
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from ..core.common import write_locked

log = logging.getLogger("blast.pipeline")

VERSION = 1
TERMINAL_STATES = ("done", "dropped", "skipped", "dead")
STATES = ("pending", "waiting") + TERMINAL_STATES
CIRCUIT_UNITS = 3  # distinct units failing in a row on one engine before its circuit opens


@dataclass
class Unit:
    id: str
    ref: int
    turn_id: Optional[str] = None
    state: Optional[str] = None          # None: not finished
    reason: Optional[str] = None
    memory_ids: List[str] = field(default_factory=list)
    sealed_at: Optional[float] = None    # first seal: the unit may only supersede memories older than this
    attempts: int = 0                    # counted failures
    fails: int = 0                       # failures since the last reset, counted or not (backoff)
    next_at: float = 0.0
    error: Optional[str] = None          # of the last failure since the last reset
    unjudged: Optional[Tuple[str, int]] = None  # (engine, record number) of an engine error not yet counted
    last_try: int = 0                    # record number of the latest attempt; 0: never tried
    unheard: bool = False                # the last failure got no answer and was counted
    digest: Optional[str] = None
    stages: Set[str] = field(default_factory=set)
    keep: bool = True                    # False: a stage ended the unit, no later one runs
    stream: str = ""
    window: Optional[Tuple[int, int]] = None  # [from, to] of the stream, unless trigger_key
    trigger_key: Optional[str] = None
    number: int = 0                      # record number of the unit's first record
    project: Optional[str] = None        # "": the turn names none; None: registered before it was recorded
    ended_at: Optional[float] = None     # when it reached its terminal state

    def reset(self) -> None:
        self.state, self.reason, self.memory_ids = None, None, []
        self.attempts, self.fails, self.next_at, self.unjudged = 0, 0, 0.0, None
        self.error, self.unheard, self.ended_at = None, False, None
        self.stages, self.keep = set(), True


class Ledger:
    def __init__(self, root: Optional[Path] = None, *, clock: Callable[[], float] = time.time,
                 backoff: Tuple[float, float] = (30.0, 1800.0),
                 stages: Optional[Callable[[], Sequence[str]]] = None):
        self.root = Path(root) if root is not None else None
        self.clock = clock
        self.backoff = backoff
        self.stages = stages  # the skill's stage names, in order; None: those the records name
        self._files: Dict[str, str] = {}  # in-memory inputs and results
        self._clear()

    def _clear(self) -> None:
        self.units: Dict[str, Unit] = {}
        self.base: Optional[int] = None
        self.last_ref = 0
        self.started: Optional[float] = None  # the first START record
        self.stage_engine: Dict[str, str] = {}
        # (input, project) -> (when it opened, where the source channel ended then); only the open ones
        self.opened: Dict[Tuple[str, str], Tuple[float, int]] = {}
        self._streak: Dict[str, List[Tuple[str, float, int]]] = {}  # engine -> (unit, ts, record) errors since it answered
        self._timed_out: Dict[str, float] = {}                 # engine -> time of its latest unanswered timeout
        self._answered: Dict[str, Dict[str, int]] = {}         # engine -> unit -> record number of a success
        self._n = 0
        self._pos = 0

    # -- records ------------------------------------------------------------------------------

    @property
    def path(self) -> Optional[Path]:
        return self.root / "units.jsonl" if self.root is not None else None

    def refresh(self) -> None:
        """Fold the records other processes appended. A line still being written is left."""
        if self.path is None:
            return
        try:
            f = open(self.path, "rb")
        except FileNotFoundError:
            self._clear()
            return
        with f:
            if os.fstat(f.fileno()).st_size < self._pos:
                self._clear()
            f.seek(self._pos)
            for raw in f:
                if not raw.endswith(b"\n"):
                    break
                self._pos += len(raw)
                try:
                    self._apply(json.loads(raw))
                except (ValueError, KeyError, TypeError):
                    log.warning("pipeline ledger: skipping unreadable record in %s", self.path)

    def append(self, op: str, **fields: Any) -> None:
        rec = {"v": VERSION, "op": op, "ts": self.clock(), **fields}
        if self.path is None:
            self._apply(rec)
            return
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                write_locked(f, rec)
                os.fsync(f.fileno())
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        self.refresh()

    def _apply(self, rec: Dict[str, Any]) -> None:
        op = rec["op"]
        self._n += 1
        if op == "INIT":
            self.base = rec["base"]
            return
        if op == "START":
            self.started = rec["ts"] if self.started is None else self.started
            return
        if op == "INPUT":
            key = (rec["input"], rec["project"])
            if rec["on"]:
                self.opened[key] = (rec["ts"], rec["ref"])
            else:
                self.opened.pop(key, None)
            return
        uid = rec["unit"]
        u = self.units.get(uid)
        if u is None:
            window, key = rec.get("window"), rec.get("trigger_key")
            u = self.units[uid] = Unit(uid, rec["ref"], rec.get("turn_id"), stream=rec.get("stream") or "",
                                       trigger_key=key, number=self._n,
                                       window=None if key is not None else tuple(window or (rec["ref"], rec["ref"])))
            if key is None:
                self.last_ref = max(self.last_ref, u.ref)
        if rec.get("project") is not None:
            u.project = rec["project"]
        stage, engine = rec.get("stage"), rec.get("engine")
        if stage and engine:
            self.stage_engine[stage] = engine
        if op == "SEAL":
            u.reset()
            u.sealed_at = u.sealed_at if u.sealed_at is not None else rec["ts"]
        elif op == "RESET":
            u.reset()
        elif op == "TRY":
            if u.unjudged:  # an engine error counts only if the engine served another unit in between
                failed_on, at = u.unjudged
                if any(other != uid and n > at for other, n in self._answered.get(failed_on, {}).items()):
                    u.attempts += 1
                u.unjudged = None
            u.last_try = self._n
            u.digest = rec.get("digest")
        elif op == "OK":
            u.stages.add(stage)
            if "keep" in rec:
                u.keep = bool(rec["keep"])
            if rec.get("healthy"):
                self._answered.setdefault(engine, {})[uid] = self._n
                self._streak.pop(engine, None)
        elif op == "FAIL":
            u.fails += 1
            u.unheard = not rec.get("answered", True)
            if rec.get("timed_out"):
                self._timed_out[engine] = rec["ts"]
            u.next_at = rec.get("next_at", 0.0)
            u.error = rec.get("error")
            kind = rec.get("kind")
            if kind == "engine":
                u.unjudged = (engine, self._n)
                self._streak.setdefault(engine, []).append((uid, rec["ts"], self._n))
            elif kind == "output":
                u.attempts += 1
                if rec.get("answered", True):
                    self._streak.pop(engine, None)  # it answered
        elif op == "STATE":
            u.state, u.reason = rec["state"], rec.get("reason")
            u.ended_at = rec["ts"]
            u.memory_ids = list(rec.get("memory_ids") or [])

    def delay(self, n: int) -> float:
        """Backoff after the n-th failure in a row (n >= 1)."""
        first, cap = self.backoff
        return min(first * 2 ** min(n - 1, 30), cap)

    # -- stages and streams -------------------------------------------------------------------

    def stage_names(self) -> Sequence[str]:
        return self.stages() if self.stages is not None else list(self.stage_engine)

    def next_stage(self, unit: Unit) -> Optional[str]:
        """The stage that runs next; None when only the write is left."""
        if not unit.keep:
            return None
        return next((s for s in self.stage_names() if s not in unit.stages), None)

    def stream_units(self, stream: str) -> List[Unit]:
        """A stream's units in the order they are due."""
        return sorted((u for u in self.units.values() if u.stream == stream), key=lambda u: (u.ref, u.number))

    def missing(self, unit: Unit) -> List[Tuple[int, int]]:
        """The windows given up on (dead) right before ``unit``, oldest first."""
        out: List[Tuple[int, int]] = []
        for u in self.stream_units(unit.stream):
            if u.id == unit.id:
                break
            if u.window is not None:
                out = [*out, u.window] if u.state == "dead" else []
        return out

    # -- circuit ------------------------------------------------------------------------------

    def probe_at(self, engine: Optional[str]) -> Optional[float]:
        """None while the engine's circuit is closed, else when it may be probed next."""
        streak = self._streak.get(engine or "")
        if not streak or len({u for u, _, _ in streak}) < CIRCUIT_UNITS:
            return None
        last = max(streak[-1][1], self._timed_out.get(engine, 0.0))  # a probe that hung spaces the next too
        return last + self.delay(len(streak) - CIRCUIT_UNITS + 1)

    def opened_at(self, engine: str) -> Optional[int]:
        """The number of the record that opened the engine's circuit; None while it is closed."""
        units: Set[str] = set()
        for uid, _, n in self._streak.get(engine, []):
            units.add(uid)
            if len(units) >= CIRCUIT_UNITS:
                return n
        return None

    def open_engines(self) -> List[str]:
        return [e for e in self._streak if self.probe_at(e) is not None]

    # -- files --------------------------------------------------------------------------------

    def _file(self, unit: str, kind: str) -> Path:
        return self.root / "units" / f"{unit}.{kind}.json"

    def save(self, unit: str, kind: str, data: Dict[str, Any]) -> None:
        text = json.dumps({"v": VERSION, **data}, ensure_ascii=False, default=str)
        if self.root is None:
            self._files[f"{unit}.{kind}"] = text
            return
        path = self._file(unit, kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def load(self, unit: str, kind: str) -> Optional[Dict[str, Any]]:
        if self.root is None:
            text = self._files.get(f"{unit}.{kind}")
            return json.loads(text) if text is not None else None
        try:
            return json.loads(self._file(unit, kind).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def discard_result(self, unit: str) -> None:
        self._discard(unit, "result")

    def discard(self, unit: str) -> None:
        """Remove everything saved of a unit's turn: its input and its result."""
        self._discard(unit, "input")
        self._discard(unit, "result")

    def _discard(self, unit: str, kind: str) -> None:
        if self.root is None:
            self._files.pop(f"{unit}.{kind}", None)
        else:
            self._file(unit, kind).unlink(missing_ok=True)

    def requeue(self, unit: str) -> None:
        """Run a unit again from the gate with its attempts reset (the caller holds the lock)."""
        u = self.units[unit]
        self.discard_result(unit)
        self.append("RESET", unit=unit, ref=u.ref)

    @contextlib.contextmanager
    def lock(self, stop: Optional[threading.Event] = None) -> Iterator[bool]:
        """The consumer's exclusive lock; yields False if ``stop`` was set while waiting for it."""
        if self.root is None:
            yield True
            return
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / "lock", "a") as f:
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if stop is not None and stop.wait(0.05):
                        yield False
                        return
                    if stop is None:
                        time.sleep(0.05)
            try:
                self.refresh()
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # -- what it says -------------------------------------------------------------------------

    def watermark(self, current: Optional[int], stream: str = "") -> Optional[int]:
        """How far a stream's cursor may move: over finished window units without a gap. Never back."""
        floor = -1 if current is None else current
        units = [u for u in self.units.values() if u.stream == stream and u.trigger_key is None and u.ref > floor]
        blocked = min((u.ref for u in units if u.state is None), default=None)
        return max((u.ref for u in units if blocked is None or u.ref < blocked), default=current)

    def summary(self) -> Dict[str, Any]:
        self.refresh()
        states = dict.fromkeys(STATES, 0)
        skipped: Counter = Counter()
        for u in self.units.values():
            states[u.state or ("waiting" if u.fails else "pending")] += 1
            if u.state == "skipped":
                skipped[u.reason] += 1
        circuit = {s: self.probe_at(self.stage_engine.get(s)) is not None for s in self.stage_names()}
        return {"states": states, "skipped": dict(skipped), "circuit": circuit,
                "dead": sorted((u.id for u in self.units.values() if u.state == "dead"),
                               key=lambda i: self.units[i].ref)}


__all__ = ["CIRCUIT_UNITS", "Ledger", "STATES", "TERMINAL_STATES", "Unit"]
