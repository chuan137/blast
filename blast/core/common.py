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


def new_memory_id(existing: Optional[Dict[str, Any]] = None) -> str:
    """Generate a 48-bit random memory ID (collision p ~ 1.8e-7 at 10k events)."""
    while True:
        eid = f"e_{uuid.uuid4().hex[:12]}"
        if existing is None or eid not in existing:
            return eid


# Readable ids (t_20094df9).
#
# Every topic has a per-project number N and is shown as tN. A topic declared without an id
# is named tN outright. A topic declared under a hand-written id carries "number" in its
# DECLARE_TOPIC record. A topic declared under an old t_<8hex> id (or by an older blast)
# gets its number from an append-only NUMBER_TOPICS record {"numbers": {topic: N}}, which
# the first write that finds it unnumbered appends under the board's LOCK_EX (see
# BlackboardMixin._load_for_write). Unnumbered topics are numbered in the order of their
# first DECLARE_TOPIC line in the file: the file is appended under the lock, so line order
# is the true declaration order, while timestamps can repeat or come from skewed clocks.
# A recorded number is never changed: the first claim of a number wins.
#
# An entry of topic tN is tN.<seq>: t12.0 is the declaration, t12.3 the fourth entry. The
# sequence number is the entry's position in its topic, so tN.k also names the k-th entry
# of an old topic whose entries are stored as b_<8hex>. Old ids stay valid as plain strings
# and no record is ever rewritten. "t" reads as topic now and as task after the rename.
TOPIC_PREFIX = "t"
ENTRY_SEP = "."
_NUMBERED_TOPIC_RE = re.compile(rf"^{TOPIC_PREFIX}(\d+)$")
_NUMBER_QUERY_RE = re.compile(rf"^(?:#|{TOPIC_PREFIX})?(\d+)$")
# Hand-written --topic ids: no "." (entry separator), ":" (project prefix), "/" (paths) or spaces,
# and not all digits (12 and #12 are shorthand for t12).
TOPIC_ID_RE = re.compile(r"^(?!\d+$)[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
NUMBER_TOPICS = "NUMBER_TOPICS"


class UnknownTopicError(KeyError):
    """No topic matches; a KeyError whose message prints without KeyError's quotes."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


def new_entry_id(existing: Optional[Dict[str, Any]] = None) -> str:
    """Generate a 32-bit random entry ID (b_<8hex>). Only for records outside a topic;
    blackboard entries use next_entry_id."""
    while True:
        eid = f"b_{uuid.uuid4().hex[:8]}"
        if existing is None or eid not in existing:
            return eid


def topic_number(topic: str) -> Optional[int]:
    """12 for t12; None for old t_<8hex> and hand-written ids."""
    m = _NUMBERED_TOPIC_RE.match(topic or "")
    return int(m.group(1)) if m else None


def topic_label(topic: str, number: Optional[int]) -> str:
    """How a topic is shown: tN once it has a number, else its stored id."""
    return f"{TOPIC_PREFIX}{number}" if number else topic


def new_topic_id(used: Iterable[int] = ()) -> str:
    """The next topic number past every number in use (ids, declarations and aliases).
    Call under the board lock, after numbering pending topics."""
    return f"{TOPIC_PREFIX}{max(used, default=0) + 1}"


def fold_topic_numbers(records: Iterable[Dict[str, Any]]) -> Tuple[Dict[str, int], List[str]]:
    """Replay the recorded topic numbers. Returns ({topic: number}, [declared topics that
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
        if act == "DECLARE_TOPIC":
            tid = r.get("topic")
            if not isinstance(tid, str) or not tid or tid in seen:
                continue
            seen.add(tid)
            order.append(tid)
            n = topic_number(tid)
            claim(tid, n if n is not None else r.get("number"))
        elif act == NUMBER_TOPICS:
            for tid, n in (r.get("numbers") or {}).items():
                claim(tid, n)
    return numbers, [t for t in order if t not in numbers]


def assign_numbers(numbers: Dict[str, int], pending: List[str]) -> Dict[str, int]:
    """Numbers for ``pending`` topics, after every number in use, in their order."""
    start = max(numbers.values(), default=0)
    return {tid: start + i for i, tid in enumerate(pending, 1)}


def number_topics_record(assigned: Dict[str, int]) -> Dict[str, Any]:
    """The board-level alias record. It has no topic and no entry_id, so it is not an
    entry of any topic, and older blast versions skip it on replay."""
    return {
        "action": NUMBER_TOPICS,
        "numbers": assigned,
        "author": "blast",
        "summary": "Number topics: " + ", ".join(f"{tid} = {topic_label(tid, n)}" for tid, n in assigned.items()),
        "timestamp": time.time(),
    }


def match_topic(query: str, topics: Dict[str, Dict[str, Any]]) -> str:
    """Resolve what a person typed to a topic id. ``topics`` maps id -> {"title", "number"}.

    1. an exact stored id (t12, an old t_<8hex>, a hand-written id);
    2. a number: t12, 12 or #12 (the topic numbered 12, alias or not);
    3. else words of the title, case-insensitive: one match wins, several raise
       LookupError listing every match as `tN 'title'`.
    UnknownTopicError (a KeyError) when nothing matches."""
    q = (query or "").strip()
    if q in topics:
        return q
    m = _NUMBER_QUERY_RE.match(q)
    if m:
        n = int(m.group(1))
        for tid, t in topics.items():
            if t.get("number") == n:
                return tid
        raise UnknownTopicError(f"unknown topic {query!r}: no topic is numbered {n}")
    words = q.lower().split()
    hits = [tid for tid, t in topics.items()
            if words and all(w in str(t.get("title") or "").lower() for w in words)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        listing = "; ".join(f"{topic_label(tid, topics[tid].get('number'))} {str(topics[tid].get('title') or '')!r}"
                            for tid in hits)
        raise LookupError(f"{len(hits)} topics match {query!r}: {listing}")
    raise UnknownTopicError(f"unknown topic {query!r}")


def entry_seq(topic: str, entry_id: str) -> Optional[int]:
    """The sequence number of ``entry_id`` within ``topic`` (3 for t12.3), else None."""
    head, sep, tail = (entry_id or "").rpartition(ENTRY_SEP)
    return int(tail) if sep and head == topic and tail.isdigit() else None


def next_entry_id(topic: str, entries: List[Dict[str, Any]], number: Optional[int] = None) -> str:
    """The id for the next entry of ``topic`` given its replayed ``entries``: tN.<seq> once
    the topic has number N, else <topic>.<seq>. The sequence number is the entry's position
    in the topic (old b_ entries count) and never reuses a number already taken."""
    prefixes = {topic, topic_label(topic, number)}
    taken = [s for e in entries for p in prefixes
             if (s := entry_seq(p, e.get("entry_id", ""))) is not None]
    return f"{topic_label(topic, number)}{ENTRY_SEP}{max([len(entries)] + [s + 1 for s in taken])}"


def validate_topic_id(topic: Any) -> str:
    if not isinstance(topic, str) or not TOPIC_ID_RE.match(topic):
        raise ValueError(
            f"invalid topic id {topic!r}: use 1-64 chars of A-Z a-z 0-9 _ - (no '.', ':' or '/'), "
            f"not all digits; omit it to get the next number ({TOPIC_PREFIX}1, {TOPIC_PREFIX}2, ...)")
    return topic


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
_new_topic_id = new_topic_id
