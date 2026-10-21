"""Common I/O, locking and ID generation utilities shared across subsystems."""
import fcntl
import hashlib
import json
import logging
import os
import uuid
from pathlib import Path
from typing import IO, Any, Dict, Iterator, Optional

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


def new_entry_id(existing: Optional[Dict[str, Any]] = None) -> str:
    """Generate a 32-bit random blackboard entry ID (b_<8hex>)."""
    while True:
        eid = f"b_{uuid.uuid4().hex[:8]}"
        if existing is None or eid not in existing:
            return eid


def new_topic_id() -> str:
    """Generate a 32-bit random topic ID (t_<8hex>)."""
    return f"t_{uuid.uuid4().hex[:8]}"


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
