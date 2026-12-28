"""Staging: where a turn's candidate memories wait for the audit, one directory per project.

    $BLAST_HOME/projects/<id>/staging/    ($BLAST_HOME/staging/_unscoped/ without a project)
        candidates.jsonl   CANDIDATE lines, then DECISION, ATTEMPT and EDIT lines; folded on read, the
                           last decision and the last edit of a field win
        lock               flock held for every read and write

Lines are only appended; ``prune`` alone rewrites the file, to drop old decided candidates. A line
that cannot be read is skipped with a warning and kept as it is.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from ..setup.projects import validate_id

log = logging.getLogger("blast.staging")

PENDING = "pending"
FINAL = ("promoted", "merged", "dropped")  # decided for good: prune may remove them
STATUSES = (PENDING, *FINAL, "held")
EXPIRED_REASON = "expired"
DAY = 86400
MAX_ATTEMPTS = 3  # reviews that decided nothing, before a candidate is held
EDITABLE_FIELDS = ("summary", "category", "tags")


class StagingStore:
    def __init__(self, home: Union[str, Path], project: Optional[str]):
        self.project = validate_id(project) if project else None
        home = Path(home)
        self.dir = home / "projects" / self.project / "staging" if self.project else home / "staging" / "_unscoped"
        self.path = self.dir / "candidates.jsonl"
        self.unreadable = 0  # lines the last read could not use

    @classmethod
    def all(cls, home: Union[str, Path]) -> List["StagingStore"]:
        """Every store that holds candidates."""
        home = Path(home)
        ids = sorted(p.parent.parent.name for p in home.glob("projects/*/staging/candidates.jsonl"))
        stores = [cls(home, pid) for pid in ids] + [cls(home, None)]
        return [s for s in stores if s.path.exists()]

    # -- files ---------------------------------------------------------------------------------

    @staticmethod
    def _open(path: Path, flags: int) -> int:
        fd = os.open(path, flags | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        return fd

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        fd = self._open(self.dir / "lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # releases the lock

    def _lines(self) -> List[Tuple[bytes, Optional[Dict[str, Any]]]]:
        """(raw line, its record or None if it cannot be used); the caller holds the lock."""
        if not self.path.exists():
            return []
        out = []
        for raw in self.path.read_bytes().split(b"\n"):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
                if rec["type"] not in ("CANDIDATE", "DECISION", "ATTEMPT", "EDIT") or not isinstance(rec["id"], str):
                    rec = None
            except (ValueError, KeyError, TypeError):
                rec = None
            out.append((raw, rec))
        self.unreadable = sum(1 for _, rec in out if rec is None)
        if self.unreadable:
            log.warning("staging: %s: %d unreadable line(s), skipped and kept", self.path, self.unreadable)
        return out

    def _append(self, records: Sequence[Dict[str, Any]]) -> None:
        """One write of whole lines, after a newline if the last line was torn; the caller holds the lock."""
        data = "".join(json.dumps(r) + "\n" for r in records).encode("utf-8")
        fd = self._open(self.path, os.O_RDWR | os.O_APPEND)
        with os.fdopen(fd, "ab+") as f:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data
            f.write(data)
            f.flush()
            os.fsync(f.fileno())  # success means it survives a power cut

    @staticmethod
    def _fold(lines: Sequence[Tuple[bytes, Optional[Dict[str, Any]]]]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for _, rec in lines:
            if rec is None:
                continue
            if rec["type"] == "CANDIDATE":
                if rec["id"] not in out:
                    fields = {k: v for k, v in rec.items() if k not in ("type", "v")}
                    out[rec["id"]] = {**fields, "status": PENDING, "decided": None, "reason": None,
                                      "attempts": 0}
            elif rec["id"] in out and rec["type"] == "ATTEMPT":
                out[rec["id"]]["attempts"] += 1
            elif rec["id"] in out and rec["type"] == "EDIT":
                out[rec["id"]].update({k: rec[k] for k in EDITABLE_FIELDS if k in rec})
            elif rec["id"] in out:
                out[rec["id"]].update(status=rec.get("status"), decided=rec.get("at"), reason=rec.get("reason"))
        return out

    def _folded(self) -> Dict[str, Dict[str, Any]]:
        if not self.path.exists():  # a read creates nothing
            return {}
        with self._lock():
            return self._fold(self._lines())

    # -- candidates ----------------------------------------------------------------------------

    def add(self, candidate: Dict[str, Any]) -> str:
        """"added", or "duplicate" for an id already here: the first text stays."""
        return "added" if self.add_many([candidate]) else "duplicate"

    def add_many(self, candidates: Sequence[Dict[str, Any]]) -> List[str]:
        """Add those not here yet, in one write; their ids."""
        if not candidates:
            return []
        with self._lock():
            have = set(self._fold(self._lines()))
            new = []
            for c in candidates:
                if c["id"] not in have:
                    have.add(c["id"])
                    new.append(c)
            if new:
                self._append([{"v": 1, "type": "CANDIDATE", **c} for c in new])
        return [c["id"] for c in new]

    def get(self, id: str) -> Optional[Dict[str, Any]]:
        return self._folded().get(id)

    def records(self, status: Optional[str] = None, task: Optional[str] = None) -> List[Dict[str, Any]]:
        return [r for r in self._folded().values()
                if (status is None or r["status"] == status)
                and (task is None or (r.get("source") or {}).get("task") == task)]

    def decide(self, id: str, status: str, reason: Optional[str] = None, at: Optional[float] = None) -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        with self._lock():
            if id not in self._fold(self._lines()):
                raise KeyError(id)
            self._append([{"type": "DECISION", "id": id, "status": status, "reason": reason,
                           "at": time.time() if at is None else at}])

    def edit(self, id: str, changes: Dict[str, Any]) -> None:
        """Replace some of ``EDITABLE_FIELDS``; status and attempts stay. The caller checks the values."""
        unknown = set(changes) - set(EDITABLE_FIELDS)
        if unknown or not changes:
            raise ValueError(f"an edit changes {', '.join(EDITABLE_FIELDS)}, not {sorted(unknown)}")
        with self._lock():
            if id not in self._fold(self._lines()):
                raise KeyError(id)
            self._append([{"type": "EDIT", "id": id, "at": time.time(), **changes}])

    def record_attempt(self, id: str) -> None:
        """A review that decided nothing about ``id``; the third one holds a pending candidate."""
        with self._lock():
            rec = self._fold(self._lines()).get(id)
            if rec is None:
                raise KeyError(id)
            lines = [{"type": "ATTEMPT", "id": id, "at": time.time()}]
            if rec["status"] == PENDING and rec["attempts"] + 1 >= MAX_ATTEMPTS:
                lines.append({"type": "DECISION", "id": id, "status": "held", "reason": "review failed",
                              "at": time.time()})
            self._append(lines)

    # -- cleanup -------------------------------------------------------------------------------

    def prune(self, now: Optional[float] = None, apply: bool = False,
              older_than_days: float = 30) -> Dict[str, List[str]]:
        """Remove the candidates decided more than ``older_than_days`` ago (``apply``), or name them."""
        if not self.path.exists():
            return {"expired": []}
        cutoff = (time.time() if now is None else now) - older_than_days * DAY
        with self._lock():
            lines = self._lines()
            expired = [i for i, r in self._fold(lines).items()
                       if r["status"] in FINAL and r["decided"] is not None and r["decided"] < cutoff]
            if apply and expired:
                gone = set(expired)
                kept = [raw + b"\n" for raw, rec in lines if rec is None or rec["id"] not in gone]
                tmp = self.dir / "candidates.jsonl.tmp"
                with os.fdopen(self._open(tmp, os.O_WRONLY | os.O_TRUNC), "wb") as f:
                    f.write(b"".join(kept))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
        return {"expired": expired}

    def expire_pending(self, now: Optional[float] = None, apply: bool = False,
                       older_than_days: float = 90) -> List[str]:
        """Candidates still pending ``older_than_days`` after they were staged: ``apply`` records them
        as dropped ("expired"), which ``prune`` removes later like any other decision."""
        if not self.path.exists():
            return []
        now = time.time() if now is None else now
        with self._lock():
            old = [i for i, r in self._fold(self._lines()).items()
                   if r["status"] == PENDING and (r.get("created") or now) < now - older_than_days * DAY]
            if apply and old:
                self._append([{"type": "DECISION", "id": i, "status": "dropped", "reason": EXPIRED_REASON,
                               "at": now} for i in old])
        return old
