"""Common I/O, locking and ID generation utilities shared across subsystems."""
import fcntl
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import IO, Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

log = logging.getLogger(__name__)


def write_locked(f: IO[str], entry: Dict[str, Any]) -> None:
    """Append one JSONL record while repairing any missing trailing newline left
    by a prior process crash mid-line (M4), so the new record is never concatenated
    onto a torn line."""
    fd = f.fileno()
    size = os.fstat(fd).st_size
    f.seek(0, os.SEEK_END)
    if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
        f.write("\n")
    f.write(json.dumps(entry) + "\n")
    f.flush()


def append_record(path: Path, entry: Dict[str, Any]) -> None:
    """Atomically append a record to a JSONL file under LOCK_EX."""
    with open(path, "a+", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            write_locked(f, entry)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def iter_records(f: IO[str], path: Path) -> Iterator[Dict[str, Any]]:
    """Parse JSONL from an open file, skipping (and logging) malformed lines,
    e.g. a line truncated by a crash mid-write."""
    for lineno, line in enumerate(f, 1):
        if not line.strip():
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            log.warning("skipping malformed line %d in %s", lineno, path)


# Board records written before topics were renamed to tasks (2026-10-31) say "topic" and
# DECLARE_TOPIC. Board files are never rewritten, so readers translate them instead:
# every read of a blackboard goes through iter_board_records.
LEGACY_BOARD_ACTIONS = {
    "DECLARE_TOPIC": "DECLARE_TASK",
    "RESOLVE_TOPIC": "RESOLVE_TASK",
    "TAG_TOPIC": "TAG_TASK",
    "NUMBER_TOPICS": "NUMBER_TASKS",
}


def upgrade_board_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    """A board record in current names. Records already in current names come back as is."""
    if "topic" in rec and "task" not in rec:
        rec["task"] = rec.pop("topic")
    action = rec.get("action")
    if action in LEGACY_BOARD_ACTIONS:
        rec["action"] = LEGACY_BOARD_ACTIONS[action]
    return rec


def iter_board_records(f: IO[str], path: Path) -> Iterator[Dict[str, Any]]:
    """iter_records for a blackboard file, with pre-rename records translated."""
    for rec in iter_records(f, path):
        if isinstance(rec, dict):
            yield upgrade_board_record(rec)
        else:
            yield rec


def new_memory_id(existing: Optional[Dict[str, Any]] = None) -> str:
    """Generate a 48-bit random memory ID (collision p ~ 1.8e-7 at 10k events)."""
    while True:
        eid = f"e_{uuid.uuid4().hex[:12]}"
        if existing is None or eid not in existing:
            return eid


# Readable ids (t_20094df9).
#
# Every task has a per-project number N and is shown as tN. A task declared without an id
# is named tN outright. A task declared under a hand-written id carries "number" in its
# DECLARE_TASK record. A task declared under an old t_<8hex> id (or by an older blast)
# gets its number from an append-only NUMBER_TASKS record {"numbers": {task: N}}, which
# the first write that finds it unnumbered appends under the board's LOCK_EX (see
# BlackboardMixin._load_for_write). Unnumbered tasks are numbered in the order of their
# first DECLARE_TASK line in the file: the file is appended under the lock, so line order
# is the true declaration order, while timestamps can repeat or come from skewed clocks.
# A recorded number is never changed: the first claim of a number wins.
#
# An entry of task tN is tN.<seq>: t12.0 is the declaration, t12.3 the fourth entry. The
# sequence number is the entry's position in its task, so tN.k also names the k-th entry
# of an old task whose entries are stored as b_<8hex>. Old ids stay valid as plain strings
# and no record is ever rewritten. "t" stands for task.
TASK_PREFIX = "t"
ENTRY_SEP = "."
_NUMBERED_TASK_RE = re.compile(rf"^{TASK_PREFIX}(\d+)$")
_NUMBER_QUERY_RE = re.compile(rf"^(?:#|{TASK_PREFIX})?(\d+)$")
# Hand-written --task ids: no "." (entry separator), ":" (project prefix), "/" (paths) or spaces,
# and not all digits (12 and #12 are shorthand for t12).
TASK_ID_RE = re.compile(r"^(?!\d+$)[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
NUMBER_TASKS = "NUMBER_TASKS"


class UnknownTaskError(KeyError):
    """No task matches; a KeyError whose message prints without KeyError's quotes."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


def new_entry_id(existing: Optional[Dict[str, Any]] = None) -> str:
    """Generate a 32-bit random entry ID (b_<8hex>). Only for records outside a task;
    blackboard entries use next_entry_id."""
    while True:
        eid = f"b_{uuid.uuid4().hex[:8]}"
        if existing is None or eid not in existing:
            return eid


def task_number(task: str) -> Optional[int]:
    """12 for t12; None for old t_<8hex> and hand-written ids."""
    m = _NUMBERED_TASK_RE.match(task or "")
    return int(m.group(1)) if m else None


def task_label(task: str, number: Optional[int]) -> str:
    """How a task is shown: tN once it has a number, else its stored id."""
    return f"{TASK_PREFIX}{number}" if number else task


def new_task_id(used: Iterable[int] = ()) -> str:
    """The next task number past every number in use (ids, declarations and aliases).
    Call under the board lock, after numbering pending tasks."""
    return f"{TASK_PREFIX}{max(used, default=0) + 1}"


def fold_task_numbers(records: Iterable[Dict[str, Any]]) -> Tuple[Dict[str, int], List[str]]:
    """Replay the recorded task numbers. Returns ({task: number}, [declared tasks that
    have no number yet, in declaration order])."""
    numbers: Dict[str, int] = {}
    used: Set[int] = set()
    order: List[str] = []
    seen: Set[str] = set()

    def claim(tid: Any, n: Any) -> None:
        if (isinstance(tid, str) and tid not in numbers and isinstance(n, int)
                and not isinstance(n, bool) and n > 0 and n not in used):
            numbers[tid] = n
            used.add(n)

    for r in records:
        act = r.get("action")
        if act == "DECLARE_TASK":
            tid = r.get("task")
            if not isinstance(tid, str) or not tid or tid in seen:
                continue
            seen.add(tid)
            order.append(tid)
            n = task_number(tid)
            claim(tid, n if n is not None else r.get("number"))
        elif act == NUMBER_TASKS:
            for tid, n in (r.get("numbers") or {}).items():
                claim(tid, n)
    return numbers, [t for t in order if t not in numbers]


def assign_numbers(numbers: Dict[str, int], pending: List[str]) -> Dict[str, int]:
    """Numbers for ``pending`` tasks, after every number in use, in their order."""
    start = max(numbers.values(), default=0)
    return {tid: start + i for i, tid in enumerate(pending, 1)}


def number_tasks_record(assigned: Dict[str, int]) -> Dict[str, Any]:
    """The board-level alias record. It has no task and no entry_id, so it is not an
    entry of any task, and older blast versions skip it on replay."""
    return {
        "action": NUMBER_TASKS,
        "numbers": assigned,
        "author": "blast",
        "summary": "Number tasks: " + ", ".join(f"{tid} = {task_label(tid, n)}" for tid, n in assigned.items()),
        "timestamp": time.time(),
    }


def match_task(query: str, tasks: Dict[str, Dict[str, Any]]) -> str:
    """Resolve what a person typed to a task id. ``tasks`` maps id -> {"title", "number"}.

    1. an exact stored id (t12, an old t_<8hex>, a hand-written id);
    2. a number: t12, 12 or #12 (the task numbered 12, alias or not);
    3. else words of the title, case-insensitive: one match wins, several raise
       LookupError listing every match as `tN 'title'`.
    UnknownTaskError (a KeyError) when nothing matches."""
    q = (query or "").strip()
    if q in tasks:
        return q
    m = _NUMBER_QUERY_RE.match(q)
    if m:
        n = int(m.group(1))
        for tid, t in tasks.items():
            if t.get("number") == n:
                return tid
        raise UnknownTaskError(f"unknown task {query!r}: no task is numbered {n}")
    words = q.lower().split()
    hits = [tid for tid, t in tasks.items()
            if words and all(w in str(t.get("title") or "").lower() for w in words)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        listing = "; ".join(f"{task_label(tid, tasks[tid].get('number'))} {str(tasks[tid].get('title') or '')!r}"
                            for tid in hits)
        raise LookupError(f"{len(hits)} tasks match {query!r}: {listing}")
    raise UnknownTaskError(f"unknown task {query!r}")


def entry_seq(task: str, entry_id: str) -> Optional[int]:
    """The sequence number of ``entry_id`` within ``task`` (3 for t12.3), else None."""
    head, sep, tail = (entry_id or "").rpartition(ENTRY_SEP)
    return int(tail) if sep and head == task and tail.isdigit() else None


def next_entry_id(task: str, entries: List[Dict[str, Any]], number: Optional[int] = None) -> str:
    """The id for the next entry of ``task`` given its replayed ``entries``: tN.<seq> once
    the task has number N, else <task>.<seq>. The sequence number is the entry's position
    in the task (old b_ entries count) and never reuses a number already taken."""
    prefixes = {task, task_label(task, number)}
    taken = [s for e in entries for p in prefixes
             if (s := entry_seq(p, e.get("entry_id", ""))) is not None]
    return f"{task_label(task, number)}{ENTRY_SEP}{max([len(entries)] + [s + 1 for s in taken])}"


def validate_task_id(task: Any) -> str:
    if not isinstance(task, str) or not TASK_ID_RE.match(task):
        raise ValueError(
            f"invalid task id {task!r}: use 1-64 chars of A-Z a-z 0-9 _ - (no '.', ':' or '/'), "
            f"not all digits; omit it to get the next number ({TASK_PREFIX}1, {TASK_PREFIX}2, ...)")
    return task


def deterministic_learning_id(
    source_id: str, index: int, resolve_seq: Optional[int] = None
) -> str:
    """Deterministic 48-bit ID derived from (source_id, index, [resolve_seq]) for idempotent
    two-file crash recovery (N6)."""
    key = f"{source_id}:r{resolve_seq}:{index}" if resolve_seq is not None else f"{source_id}:{index}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"e_{digest}"


# Aliases for compatibility
new_event_id = new_memory_id
_write_locked = write_locked
_append = append_record
_iter_records = iter_records
_new_memory_id = new_memory_id
_new_event_id = new_memory_id
_new_entry_id = new_entry_id
_new_task_id = new_task_id
