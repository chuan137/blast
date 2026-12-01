"""Harness scheduling support: capacity, billing backoff, fairness, and home ownership."""
from __future__ import annotations

import errno
import fcntl
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, TypeVar

RunKey = Tuple[str, str, Optional[str]]
BILLING_BACKOFF_INITIAL = 300.0
BILLING_BACKOFF_MAX = 900.0


@dataclass(frozen=True)
class Lease:
    key: RunKey
    role: str
    cwd: str


class Slots:
    """Thread-safe reservations for role, working-directory, and task concurrency."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._leases: Dict[RunKey, Lease] = {}

    def try_acquire(self, key: RunKey, role: str, cwd: str,
                    max_running: int, max_per_cwd: int, project_limit: Optional[int] = None,
                    shared_cwd: bool = False) -> Optional[Lease]:
        with self._lock:
            if any(existing[:2] == key[:2]
                   and (existing[2] is None or key[2] is None or existing == key)
                   for existing in self._leases):
                return None
            project = [lease for lease in self._leases.values() if lease.key[0] == key[0]]
            if project_limit is not None and len(project) >= project_limit:
                return None
            if sum(lease.role == role for lease in project) >= max_running:
                return None
            cwd_leases = self._leases.values() if shared_cwd else project
            if sum(lease.role == role and lease.cwd == cwd for lease in cwd_leases) >= max_per_cwd:
                return None
            lease = Lease(key, role, cwd)
            self._leases[key] = lease
            return lease

    def release(self, lease: Lease) -> None:
        with self._lock:
            if self._leases.get(lease.key) == lease:
                self._leases.pop(lease.key)

    def snapshot(self) -> Dict[RunKey, Tuple[str, str]]:
        with self._lock:
            return {key: (lease.role, lease.cwd) for key, lease in self._leases.items()}


class Throttle:
    """Exponential global pause after billing/capacity errors."""

    def __init__(self, initial: float = BILLING_BACKOFF_INITIAL,
                 maximum: float = BILLING_BACKOFF_MAX) -> None:
        if initial <= 0 or maximum < initial:
            raise ValueError("backoff must have a positive initial delay and maximum >= initial")
        self._lock = threading.Lock()
        self.initial = initial
        self.maximum = maximum
        self.next_delay = initial
        self.until = 0.0

    def is_open(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            return self.until <= now

    def observe(self, *, billing_error: bool, outcome: Optional[str],
                now: Optional[float] = None) -> Optional[float]:
        with self._lock:
            if billing_error:
                now = time.monotonic() if now is None else now
                delay = self.next_delay
                self.until = now + delay
                self.next_delay = min(delay * 2, self.maximum)
                return delay
            if outcome == "ok":
                self.next_delay = self.initial
                self.until = 0.0
        return None

    def reset(self) -> bool:
        """Drop the pause and restart the backoff at ``initial``; True when a pause was in effect."""
        with self._lock:
            was_open = self.until > time.monotonic()
            self.next_delay = self.initial
            self.until = 0.0
            return was_open

    def snapshot(self) -> Tuple[float, float]:
        with self._lock:
            return self.next_delay, self.until


T = TypeVar("T")


def fair_order(items: Iterable[T], project_of: Callable[[T], str],
               cursor: Optional[str] = None) -> List[T]:
    """Round-robin items by project, rotating the first project after ``cursor``."""
    groups: Dict[str, List[T]] = {}
    for item in items:
        groups.setdefault(project_of(item), []).append(item)
    projects = list(groups)
    if cursor in groups:
        index = projects.index(cursor) + 1
        projects = projects[index:] + projects[:index]

    ordered: List[T] = []
    while any(groups.values()):
        for project in projects:
            if groups[project]:
                ordered.append(groups[project].pop(0))
    return ordered


class SchedulerAlreadyRunning(RuntimeError):
    """A different process already owns automatic scheduling for this BLAST_HOME."""


class SchedulerLock:
    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self._lock = threading.Lock()
        self._file: Optional[Any] = None

    def acquire(self) -> None:
        with self._lock:
            if self._file is not None:
                return
            self.home.mkdir(parents=True, exist_ok=True)
            lock_file = open(self.home / ".scheduler.lock", "a+", encoding="utf-8")
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                lock_file.close()
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise SchedulerAlreadyRunning(
                        f"another scheduler already manages BLAST_HOME {self.home}"
                    ) from exc
                raise
            self._file = lock_file

    def release(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None

    @property
    def held(self) -> bool:
        with self._lock:
            return self._file is not None


__all__ = [
    "BILLING_BACKOFF_INITIAL",
    "BILLING_BACKOFF_MAX",
    "Lease",
    "SchedulerAlreadyRunning",
    "SchedulerLock",
    "Slots",
    "Throttle",
    "fair_order",
]
