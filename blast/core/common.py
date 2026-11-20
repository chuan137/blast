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
from typing import IO, Any, Dict, Iterable, Iterator, List, Optional, Set

log = logging.getLogger(__name__)


def write_locked(f: IO[str], entry: Dict[str, Any]) -> None:
    """Append one JSONL record while repairing any missing trailing newline left
    by a prior process crash mid-line (M4), so the new record is never concatenated
    onto a torn line."""
    write_locked_many(f, [entry])


def write_locked_many(f: IO[str], entries: List[Dict[str, Any]]) -> None:
    """Append several JSONL records as one write and one flush, so a crash cannot
    leave only some of them on disk (short of a torn final line, which replay skips)."""
    fd = f.fileno()
    size = os.fstat(fd).st_size
    f.seek(0, os.SEEK_END)
    prefix = "\n" if size > 0 and os.pread(fd, 1, size - 1) != b"\n" else ""
    f.write(prefix + "".join(json.dumps(e) + "\n" for e in entries))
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


def new_memory_id(existing: Optional[Dict[str, Any]] = None) -> str:
    """Generate a 48-bit random memory ID (collision p ~ 1.8e-7 at 10k events)."""
    while True:
        eid = f"e_{uuid.uuid4().hex[:12]}"
        if existing is None or eid not in existing:
            return eid


# Board records and ids.
#
# blackboard.jsonl holds two kinds of record (docs/design/board-messages-events.md):
#
# - messages (kind "msg"): what agents and people say or decide. Message k of task tN is tN.k
#   (t3.1, t3.2, ... with no gaps).
# - events (kind "event"): runtime bookkeeping and task metadata. Event k of task tN is tN#k.
#
# Both series are per task and independent. Every task has a per-project number N: a task
# created without an id is named tN outright; a task created under a hand-written id carries
# "number" in its TASK_CREATED event. Ids use the number (tN.k), never the hand-written id.
TASK_PREFIX = "t"
MSG = "msg"
EVENT = "event"
KINDS = (MSG, EVENT)
ID_SEP = {MSG: ".", EVENT: "#"}
ENTRY_SEP = ID_SEP[MSG]
EVENT_SEP = ID_SEP[EVENT]

TASK_CREATED = "TASK_CREATED"
TASK_UPDATED = "TASK_UPDATED"
AGENT_STARTED = "AGENT_STARTED"
AGENT_FINISHED = "AGENT_FINISHED"
HARNESS_STEP = "HARNESS_STEP"
TASK_SETTINGS = "TASK_SETTINGS"  # a person changed a task's settings file (core/settings.py); informational
ITEM_UPDATED = "ITEM_UPDATED"  # where a work item is now: a patch of its stored state (core/items.py, fold)
TURN_ACTIONS = ("PROPOSE", "SPIKE_RESULT", "CRITIQUE")
EVENT_ACTIONS = frozenset({TASK_CREATED, TASK_UPDATED, AGENT_STARTED, AGENT_FINISHED,
                           HARNESS_STEP, TASK_SETTINGS, ITEM_UPDATED})
MESSAGE_ACTIONS = frozenset({
    "PROPOSE", "SPIKE_RESULT", "CRITIQUE", "DECIDER_CHECK", "CHECKPOINT", "COMPACT_SUMMARY",
    "REPORT", "BLOCKED", "ASK", "HUMAN_REPLY", "RESOLVE_TASK",
    "ITEM", "DROP", "RETRY", "HOLD", "RELEASE", "APPROVE", "RESOLVE",
})
ACTIONS_BY_KIND = {MSG: MESSAGE_ACTIONS, EVENT: EVENT_ACTIONS}
# Required fields per kind, beyond what new_record always sets (id, task, kind, action, timestamp).
REQUIRED_FIELDS = {MSG: ("author", "summary"), EVENT: ()}
# Per-action required fields of events, checked on write.
EVENT_FIELDS = {
    TASK_CREATED: ("title", "author", "budget_max_turns"),
    TASK_UPDATED: ("changes",),
    AGENT_STARTED: ("role",),
    AGENT_FINISHED: ("started", "outcome"),
    HARNESS_STEP: ("name", "outcome"),
    TASK_SETTINGS: ("changes",),
    ITEM_UPDATED: ("item", "changes", "author"),  # optional ``cause``: the record that caused the change
}
# Optional fields of TASK_CREATED with their defaults (docs/design/work-items.md): the task kind
# selects the task handler, ``approve`` says which director items wait for a person. The record
# field is ``task_kind`` because ``kind`` is the record's own kind (msg / event); the task state
# shows it as ``kind``.
# ``flow`` names the registered flow a ``fixed`` task runs (FLOW_KIND); absent on other kinds.
TASK_CREATED_OPTIONAL = {TASK_CREATED: {"task_kind": "planned", "approve": "none", "flow": None, "worktree": False}}
TASK_APPROVE_MODES = ("none", "writes", "all")
# A task kind is a handler name: a word, like ``planned`` or ``fixed``. Which kinds have a handler
# is the harness's business (an unknown kind is a task handler error on the first scan); the board
# only knows that FLOW_KIND tasks name a flow and no other kind does.
TASK_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
FLOW_KIND = "fixed"
# Task metadata a TASK_UPDATED event may change ({field: new value}).
# ``max_attempts`` (runs per item before giving up; replaces every item's own limit) and ``models``
# ({role: model} a role runs on unless its item names one) are the task's run settings.
TASK_FIELDS = ("title", "target", "constraints", "tags", "budget_max_turns", "max_cost_usd", "status",
               "max_attempts", "models", "merge", "links")
# ``links``: [{"type": one of LINK_TYPES, "task": id}] from this task to another. Only ``blocks`` holds a
# task back (the target does not start until this task is RESOLVED); part-of and relates are display only.
LINK_TYPES = ("blocks", "part-of", "relates")
# ``merge``: where the task's branch went, {"commit", "from" (the base before the merge), "base", "branch"}; recorded once (blast.harness.gitstate)

_NUMBERED_TASK_RE = re.compile(rf"^{TASK_PREFIX}(\d+)$")
_NUMBER_QUERY_RE = re.compile(rf"^(?:#|{TASK_PREFIX})?(\d+)$")
# Hand-written --task ids: no "." (message separator), "#" (event separator), ":" (project
# prefix), "/" (paths) or spaces, and not all digits (12 and #12 are shorthand for t12).
TASK_ID_RE = re.compile(r"^(?!\d+$)[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def is_message(rec: Dict[str, Any]) -> bool:
    return rec.get("kind") == MSG


def is_event(rec: Dict[str, Any]) -> bool:
    return rec.get("kind") == EVENT


def kind_of(action: str) -> str:
    """The kind an action is written as: MSG or EVENT. ValueError for an unknown action."""
    for kind, actions in ACTIONS_BY_KIND.items():
        if action in actions:
            return kind
    raise ValueError(f"unknown board action {action!r}")


class UnknownTaskError(KeyError):
    """No task matches; a KeyError whose message prints without KeyError's quotes."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


def task_number(task: str) -> Optional[int]:
    """12 for t12; None for hand-written ids."""
    m = _NUMBERED_TASK_RE.match(task or "")
    return int(m.group(1)) if m else None


def task_label(task: str, number: Optional[int]) -> str:
    """How a task is shown: tN once it has a number, else its stored id."""
    return f"{TASK_PREFIX}{number}" if number else task


def new_task_id(used: Iterable[int] = ()) -> str:
    """The next task number past every number in use. Call under the board lock."""
    return f"{TASK_PREFIX}{max(used, default=0) + 1}"


def fold_task_numbers(records: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """{task: number} from the TASK_CREATED events: tN is numbered N, a hand-written id
    carries its number. The first creation of a task (and the first claim of a number) wins."""
    numbers: Dict[str, int] = {}
    used: Set[int] = set()
    for r in records:
        if r.get("action") != TASK_CREATED:
            continue
        tid = r.get("task")
        if not isinstance(tid, str) or not tid or tid in numbers:
            continue
        n = task_number(tid)
        n = n if n is not None else r.get("number")
        if isinstance(n, int) and not isinstance(n, bool) and n > 0 and n not in used:
            numbers[tid] = n
            used.add(n)
    return numbers


def match_task(query: str, tasks: Dict[str, Dict[str, Any]]) -> str:
    """Resolve what a person typed to a task id. ``tasks`` maps id -> {"title", "number"}.

    1. an exact stored id (t12 or a hand-written id);
    2. a number: t12, 12 or #12 (the task numbered 12);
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


def record_seq(label: str, rid: Any, kind: str) -> Optional[int]:
    """The sequence number of record id ``rid`` of kind ``kind`` in the task shown as
    ``label`` (3 for t12.3 as a message, 3 for t12#3 as an event), else None."""
    if not isinstance(rid, str):
        return None
    head, sep, tail = rid.rpartition(ID_SEP[kind])
    return int(tail) if sep and head == label and tail.isdigit() else None


def next_record_id(label: str, records: Iterable[Dict[str, Any]], kind: str) -> str:
    """The id of the next ``kind`` record of the task shown as ``label`` (tN), given the
    task's records so far: tN.<k> for a message, tN#<k> for an event, k counting from 1."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    taken = [s for r in records if r.get("kind") == kind
             and (s := record_seq(label, r.get("id"), kind)) is not None]
    return f"{label}{ID_SEP[kind]}{max(taken, default=0) + 1}"


# Each fact is written once (docs/design/board-messages-events.md). Readers get every record
# whole: they read the board through iter_board_records, which puts back what a line leaves out.
#
# - A message whose action has its own text field (an ASK's question, a BLOCKED's reason, a
#   reply's text, ...) does not repeat it as ``summary``; its ``summary`` is that field.
# - AGENT_FINISHED does not repeat what its AGENT_STARTED says: ``role``, and ``author`` /
#   ``session_id`` unless they changed during the run.
TEXT_FIELD = {"ASK": "question", "BLOCKED": "reason", "HUMAN_REPLY": "text", "DROP": "reason",
              "RESOLVE": "text", "APPROVE": "text"}
FINISH_FROM_START = ("role", "author", "session_id")


def record_text(rec: Dict[str, Any]) -> str:
    """A message's text: its ``summary``, else its action's own text field."""
    field = TEXT_FIELD.get(rec.get("action"))  # type: ignore[arg-type]
    return str(rec.get("summary") or (rec.get(field) if field else "") or "")


def compact_record(rec: Dict[str, Any], started: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The record as written to the board: without the fields a reader can put back
    (see TEXT_FIELD; for AGENT_FINISHED, ``started`` is its AGENT_STARTED). ``rec`` is unchanged."""
    out = dict(rec)
    field = TEXT_FIELD.get(out.get("action"))  # type: ignore[arg-type]
    if field and out.get("summary") and out.get("summary") == out.get(field):
        del out["summary"]
    if out.get("action") == AGENT_FINISHED and started is not None:
        for k in FINISH_FROM_START:
            if k in out and (out[k] is None or out[k] == started.get(k)):
                del out[k]
    return out


def expand_record(rec: Dict[str, Any], starts: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """The record whole: ``rec`` with what compact_record left out put back (``starts``: the
    AGENT_STARTED records read so far, by id). Returns ``rec`` itself when nothing is missing."""
    action = rec.get("action")
    field = TEXT_FIELD.get(action)  # type: ignore[arg-type]
    if rec.get("kind") == MSG and field and not rec.get("summary") and rec.get(field):
        rec = {**rec, "summary": rec[field]}
    if action == AGENT_FINISHED and starts:
        s = starts.get(rec.get("started"))  # type: ignore[arg-type]
        missing = [k for k in FINISH_FROM_START if rec.get(k) is None and s and s.get(k) is not None]
        if missing:
            rec = {**rec, **{k: s[k] for k in missing}}  # type: ignore[index]
    return rec


def iter_board_records(f: IO[str], path: Path) -> Iterator[Dict[str, Any]]:
    """iter_records for a board file: every record whole (expand_record)."""
    starts: Dict[str, Dict[str, Any]] = {}
    for rec in iter_records(f, path):
        if not isinstance(rec, dict):
            yield rec
            continue
        if rec.get("action") == AGENT_STARTED and isinstance(rec.get("id"), str):
            starts[rec["id"]] = rec
        yield expand_record(rec, starts)


def new_record(kind: str, action: str, rid: str, task: str, **fields: Any) -> Dict[str, Any]:
    """A board record, validated: ``action`` must be an action of ``kind`` (a message cannot
    be written as an event or the other way round), and the kind's and action's required
    fields must be present. ``timestamp`` defaults to now."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    if action not in ACTIONS_BY_KIND[kind]:
        other = next((k for k in KINDS if action in ACTIONS_BY_KIND[k]), None)
        raise ValueError(f"{action} is {'an unknown action' if other is None else f'a {other}'}, "
                         f"not a {kind}")
    sep = ID_SEP[kind]
    if not isinstance(rid, str) or sep not in rid or ID_SEP[MSG if kind == EVENT else EVENT] in rid:
        raise ValueError(f"{kind} id {rid!r} must have the form tN{sep}k")
    rec: Dict[str, Any] = {"id": rid, "task": task, "kind": kind, "action": action}
    clash = sorted(set(fields) & set(rec))
    if clash:
        raise ValueError(f"fields {', '.join(clash)} are set by the board, not the caller")
    rec.update(fields)
    rec.setdefault("timestamp", time.time())
    required = REQUIRED_FIELDS[kind] + (EVENT_FIELDS.get(action, ()) if kind == EVENT else ())
    missing = [k for k in required if rec.get(k) in (None, "")
               and not (k == "summary" and kind == MSG and record_text(rec))]
    if missing:
        raise ValueError(f"{action} needs {', '.join(missing)}")
    if action == TASK_UPDATED:
        changes = rec["changes"]
        if not isinstance(changes, dict) or not changes:
            raise ValueError("TASK_UPDATED needs a non-empty changes object")
        unknown = sorted(set(changes) - set(TASK_FIELDS))
        if unknown:
            raise ValueError(f"TASK_UPDATED cannot change {', '.join(unknown)} (fields: {', '.join(TASK_FIELDS)})")
        mx = changes.get("max_attempts")
        if mx is not None and (isinstance(mx, bool) or not isinstance(mx, int) or mx < 1):
            raise ValueError("max_attempts must be a positive integer (or null to use each item's own)")
        models = changes.get("models")
        if models is not None and (not isinstance(models, dict) or not all(
                isinstance(k, str) and k and isinstance(v, str) and v for k, v in models.items())):
            raise ValueError("models must be an object of role -> model name")
        lk = changes.get("links")
        if lk is not None:
            if not (isinstance(lk, list) and all(isinstance(x, dict) and x.get("type") in LINK_TYPES
                                                 and isinstance(x.get("task"), str) and x["task"] for x in lk)):
                raise ValueError(f"links must be a list of {{type, task}} with type one of {', '.join(LINK_TYPES)}")
        mg = changes.get("merge")
        if mg is not None and not (isinstance(mg, dict) and isinstance(mg.get("commit"), str) and mg["commit"]):
            raise ValueError("merge must be an object with a commit")
    if action == ITEM_UPDATED and not (isinstance(rec["changes"], dict) and rec["changes"]):
        raise ValueError("ITEM_UPDATED needs a non-empty changes object")
    return rec


def apply_task_changes(meta: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
    """Fold a TASK_UPDATED ``changes`` object into task metadata ``meta`` (in place)."""
    for k, v in changes.items():
        if k in TASK_FIELDS:
            meta[k] = list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v
    return meta


def validate_task_id(task: Any) -> str:
    if not isinstance(task, str) or not TASK_ID_RE.match(task):
        raise ValueError(
            f"invalid task id {task!r}: use 1-64 chars of A-Z a-z 0-9 _ - (no '.', '#', ':' or '/'), "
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
_new_task_id = new_task_id
