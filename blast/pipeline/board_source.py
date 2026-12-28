"""Task boards as pipeline input: one stream per ``tasks/<task>/board.jsonl``, named ``<project>/<task>``.

A position is a record number (1 is the board's first record). New records only make a stream dirty;
``poll`` seals the window from the last sealed one to the board's end once it is due:

    due = min(last new record + debounce, first unread record + cooldown)
    and not before the end of the stream's last unit + cooldown

An unfinished last unit has not ended, so the stream waits for it and the records pile up into one
window. Records the ``trigger.urgent`` builtin calls urgent are due at once. ``sweep`` adds a unit
``stalled:<last record id>`` for a running task that fell silent; it moves no position.

Nothing is kept besides the ledger: when the pipeline first started is its START record, and a board
is read from its first record newer than that (``from_start``: from the beginning). ``flush`` seals what
is there without waiting to be due. Boards, Buddy's
files and Buddy's state are only read.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..agents import buddy
from ..agents.buddy_pipeline import STALL_SECS, TODOS_RE, BuddySignalScanner, _Task, _task_ids
from ..core.items import board, items_of
from ..extract.textstream import env_secrets
from ..setup.projects import Project, list_projects
from ..setup.settings import RUN_RUNNING, read_settings
from .builtins import HookEnv, get_builtin
from .sinks import redact_value

log = logging.getLogger("blast.pipeline")

DEBOUNCE_SECS = 5.0
COOLDOWN_SECS = 180.0
SWEEP_SECS = 600.0

MAX_STRING = 4000          # characters of one string of the input
MAX_RECORD = 8000          # characters of one record as JSON
MAX_RECORDS = 60000        # characters of all records as JSON
STALLED_RECORDS = 20       # the records a stalled unit shows
_HEAD = ("id", "action", "kind", "item", "key", "role", "author", "timestamp")  # kept of an oversized record


def _at(record: Mapping[str, Any]) -> float:
    return float(record.get("timestamp") or 0)


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _clip(value: Any, cut: List[bool]) -> Any:
    if isinstance(value, str) and len(value) > MAX_STRING:
        cut.append(True)
        return f"{value[:MAX_STRING]}... [{len(value) - MAX_STRING} characters cut]"
    if isinstance(value, Mapping):
        return {k: _clip(v, cut) for k, v in value.items()}
    return [_clip(v, cut) for v in value] if isinstance(value, list) else value


def _bounded(records: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """(the newest records that fit, what was cut in words)."""
    kept: List[Dict[str, Any]] = []
    shortened: List[str] = []
    total = 0
    for record in reversed(records):
        cut: List[bool] = []
        small = _clip(record, cut)
        if _size(small) > MAX_RECORD:
            small = _clip({k: record[k] for k in _HEAD if k in record}, cut)
            cut.append(True)
        total += _size(small)
        if total > MAX_RECORDS and kept:
            break
        kept.append(small)
        if cut:
            shortened.append(str(record.get("id")))
    kept.reverse()
    notes = []
    gone = records[:len(records) - len(kept)]
    if gone:
        notes.append(f"{len(gone)} older records left out: {gone[0].get('id')} to {gone[-1].get('id')}")
    if shortened:
        notes.append("records shortened: " + ", ".join(reversed(shortened)))
    return kept, notes


class BoardSource:
    """The boards of every registered project, sealed into ``pipeline`` (a StagedPipeline)."""

    def __init__(self, pipeline: Any, *, from_start: bool = False, stall_secs: float = STALL_SECS,
                 flush: bool = False, project: Optional[str] = None, task: Optional[str] = None):
        self.pipeline = pipeline
        self.flush, self.only_project, self.only_task = flush, project, task
        self.home, self.ledger, self.clock = pipeline.home, pipeline.ledger, pipeline.clock
        self.from_start, self.stall_secs = from_start, stall_secs
        self._clean: Dict[str, Tuple[Any, int]] = {}  # stream -> (board stat, sealed end) with nothing unread
        self._swept: Optional[float] = None

    @property
    def trigger(self) -> Mapping[str, Any]:
        return self.pipeline.skill.trigger

    def _start(self) -> None:
        with self.ledger.lock():
            if self.ledger.started is None:
                self.ledger.append("START")

    def _tasks(self) -> List[Tuple[Project, str, str]]:
        return [(p, t, f"{p.id}/{t}") for p in list_projects(self.home) if self.only_project in (None, p.id)
                for t in _task_ids(p) if self.only_task in (None, t)]

    def tick(self) -> List[str]:
        """``poll``, and ``sweep`` when its interval has passed. The ids of the units sealed."""
        sealed = self.poll()
        if self._swept is None or self.clock() - self._swept >= self.trigger.get("sweep", SWEEP_SECS):
            sealed += self.sweep()
        return sealed

    # -- windows -------------------------------------------------------------------------------

    def poll(self) -> List[str]:
        """Seal the window of every stream that is due. The ids of the units sealed."""
        self._start()
        units: Dict[str, List[Any]] = {}
        for unit in list(self.ledger.units.values()):
            units.setdefault(unit.stream, []).append(unit)
        sealed = []
        for project, task, stream in self._tasks():
            try:
                uid = self._poll(project, task, stream, units.get(stream, []))
            except Exception as e:  # noqa: BLE001 - one bad board must not stop the others; no text in the log
                log.warning("pipeline: cannot read the board of %s (%s)", stream, type(e).__name__)
                continue
            if uid is not None:
                sealed.append(uid)
        return sealed

    def _poll(self, project: Project, task: str, stream: str, units: List[Any]) -> Optional[str]:
        end = max((u.window[1] for u in units if u.window is not None), default=0)
        st = project.board_file(task).stat()
        stat = (st.st_mtime_ns, st.st_size)
        if self._clean.get(stream) == (stat, end):
            return None
        read = _Task(project, task)
        records, pos = read.records, end
        if not end and not self.from_start:
            pos = next((i for i, r in enumerate(records) if _at(r) > self.ledger.started), len(records))
        new = records[pos:]
        if not new:
            self._clean[stream] = (stat, end)
            return None
        now = self.clock()
        urgent = self._urgent(project, task, stream, records[:pos], new, read)
        if not urgent:
            if any(u.state is None for u in units):
                return None
            cooldown = self.trigger.get("cooldown", COOLDOWN_SECS)
            due = min(max(map(_at, new)) + self.trigger.get("debounce", DEBOUNCE_SECS), _at(new[0]) + cooldown)
            ended = max((u.ended_at for u in units if u.ended_at is not None), default=None)
            if not self.flush and now < (due if ended is None else max(due, ended + cooldown)):
                return None
        source = self._input(project, task, read, new, "urgent" if urgent else "records")
        return self.pipeline.submit(stream, source, window=(pos + 1, len(records)), disjoint=True)

    def _urgent(self, project: Project, task: str, stream: str, old: List[Dict[str, Any]],
                new: List[Dict[str, Any]], read: _Task) -> bool:
        name = self.trigger.get("urgent")
        if not name:
            return False

        def waiting(t: Mapping[str, Any]) -> List[str]:
            b = board(t)
            return [k for k in items_of(t["entries"]) if not TODOS_RE.match(k) and b.on_person(k)]

        try:
            before = set(waiting(buddy._task_of(project, task, old)))
            source = {"records": new, "waiting": [k for k in waiting(read.t) if k not in before]}
            env = HookEnv(self.home, self.pipeline.name, stream, "", self.clock)
            answer = get_builtin(name[len("builtin:"):])({"source": source, "stages": {}, "with": {}}, env)
            return bool(answer.get("urgent"))
        except Exception as e:  # noqa: BLE001 - the window is still sealed when due
            log.warning("pipeline: %s failed for %s (%s)", name, stream, type(e).__name__)
            return False

    # -- silence -------------------------------------------------------------------------------

    def sweep(self) -> List[str]:
        """A ``stalled`` unit for each running task that fell silent and waits for nobody, once per last
        record. The ids of the units sealed."""
        self._start()
        self._swept = self.clock()
        sealed = []
        for project, task, stream in self._tasks():
            try:
                if read_settings(project.dir, task).get("run") != RUN_RUNNING:
                    continue
                read = _Task(project, task)
                if not read.records or self.clock() - max(map(_at, read.records)) <= self.stall_secs \
                        or BuddySignalScanner._waits(read):
                    continue
                key = f"stalled:{read.records[-1].get('id')}"
                source = self._input(project, task, read, read.records[-STALLED_RECORDS:], "stalled")
                uid = self.pipeline.submit(stream, source, trigger_key=key)
            except Exception as e:  # noqa: BLE001 - as in poll
                log.warning("pipeline: cannot sweep %s (%s)", stream, type(e).__name__)
                continue
            if uid is not None:
                sealed.append(uid)
        return sealed

    # -- the input -----------------------------------------------------------------------------

    def _input(self, project: Project, task: str, read: _Task, records: List[Dict[str, Any]],
               trigger: str) -> Dict[str, Any]:
        try:
            cwd: Optional[str] = buddy.buddy_cwd(project, task, True)
        except buddy.BuddyError:  # a project without a root
            cwd = None
        with env_secrets(self.home):  # before clipping: half a credential would not be recognised
            head = redact_value({k: read.t.get(k) for k in ("title", "goal", "constraints")})
            records = redact_value(records)
        cut: List[bool] = []
        head = _clip(head, cut)
        kept, notes = _bounded(records)
        if cut:
            notes.append("title, goal or constraints shortened")
        return {"project": project.id, "task": task, "title": head["title"], "goal": head["goal"] or "",
                "constraints": head["constraints"] or [], "records": kept, "cut": notes, "trigger": trigger,
                "cwd": cwd}


__all__ = ["BoardSource", "COOLDOWN_SECS", "DEBOUNCE_SECS", "SWEEP_SECS"]
