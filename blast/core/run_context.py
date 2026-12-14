"""Best-effort CLI ref access telemetry. One private journal per active run, outside refs/.

Start and finish hold the task board's exclusive lock. Readers take its shared lock
and append one line with a single write. They never create or reopen a finished run.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import suppress
from pathlib import Path

from .runs import RUN_ID_ENV

_MAX_BYTES = 1024 * 1024


def _journal(board: Path, run_id: str) -> Path:
    return board.with_name(f".context-{run_id}.jsonl")


def start(board: Path, run_id: str) -> None:
    with suppress(OSError):
        _journal(board, run_id).touch(mode=0o600, exist_ok=False)


def fingerprint(content: str) -> str:
    """Names a file's text, so that a read is matched to what a prompt listed."""
    return hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()[:16]


def record(engine, path: str | None = None, content: str = "") -> None:
    """A missing path denotes one directory listing. Manual CLI calls have no run."""
    run_id = os.environ.get(RUN_ID_ENV)
    task = os.environ.get("BLAST_TASK")
    if not task or not run_id or not re.fullmatch(re.escape(task) + r"#[1-9][0-9]*", run_id):
        return
    if os.environ.get("BLAST_PROJECT", engine.project_id) != engine.project_id:
        return
    record_run(engine, task, run_id, path, content)


def record_run(engine, task: str, run_id: str, path: str | None = None, content: str = "") -> None:
    """Explicit run binding for a gateway serving concurrent runs."""
    line = json.dumps([path, len(content), fingerprint(content) if path else None]).encode() + b"\n"
    try:
        board = engine.board_file(task)
        with board.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(_journal(board, run_id), flags)
            try:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size < _MAX_BYTES:
                    os.write(fd, line)
            finally:
                os.close(fd)
    except (OSError, ValueError):
        pass  # Telemetry must not turn a successful read into a failure.


def summary(board: Path, run_id: str) -> dict | None:
    """Count successful requests. chars is the last observed file length, not token usage. shas names
    every content the reads of a path returned; where there are several, ``versions`` has each one's reads
    and chars."""
    try:
        fd = os.open(_journal(board, run_id), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            raw = stream.read(_MAX_BYTES)
    except OSError:
        return None
    listed = 0
    reads = {}
    incomplete = len(raw) >= _MAX_BYTES
    for line in raw.splitlines():
        try:
            path, chars, sha = json.loads(line)
            if type(chars) is not int or chars < 0:
                raise ValueError
            if path is None:
                listed += 1
            elif isinstance(path, str):
                path.encode("utf-8")  # reject unpaired surrogates before writing the board
                row = reads.setdefault(path, {"path": path, "reads": 0})
                row["reads"] += 1
                row["chars"] = chars
                if isinstance(sha, str):
                    if sha not in row.setdefault("shas", []):
                        row["shas"].append(sha)
                    version = row.setdefault("versions", {}).setdefault(sha, {"reads": 0})
                    version["reads"] += 1
                    version["chars"] = chars
            else:
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            incomplete = True
    for row in reads.values():
        if len(row.get("shas") or ()) < 2:
            row.pop("versions", None)  # the row's own totals say it all
    result = {"refs_listed": listed, "refs_read": list(reads.values())}
    if incomplete:
        result["incomplete"] = True
    return result


def discard(board: Path, run_id: str) -> None:
    with suppress(OSError):
        _journal(board, run_id).unlink()
