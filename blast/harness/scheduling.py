"""Harness scheduling support: capacity, billing backoff, fairness, and home ownership."""
from __future__ import annotations

import errno
import fcntl
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, TypeVar
from zoneinfo import ZoneInfo

RunKey = Tuple[str, str, Optional[str]]
BILLING_BACKOFF_INITIAL = 300.0
BILLING_BACKOFF_MAX = 900.0
RESET_BUFFER = 60.0  # added to a hinted reset time
RESET_SKEW_GRACE = 600.0  # a reset this far in the past means "now", not "tomorrow"
RESET_MAX_DELAY = 31 * 86400.0  # longer hints are treated as misreadings

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_RESETS = re.compile(
    rf"\bresets\s+(?:at\s+)?(?:(?P<month>{'|'.join(_MONTHS)})[a-z]*\.?\s+(?P<day>\d{{1,2}}),?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap]m)?\s*\((?P<zone>[^)]+)\)",
    re.IGNORECASE)
_UNIT = r"(?:seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)(?![a-z])"
_RETRY = re.compile(
    r"\b(?:retry[- ]after:?|try again in|retry in)\s*"
    rf"(?:(?P<parts>(?:\d+\s*{_UNIT}\s*)+)|(?P<bare>\d+)(?!\s*[a-z]|[\d.:]))",
    re.IGNORECASE)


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


def _dated(clock: datetime, month: int, day: int, now: datetime) -> datetime:
    """The next ``month``/``day`` at ``clock``'s time, or one that has only just passed.

    The message states no year. Raises ValueError when no nearby year has that date.
    """
    for year in (clock.year - 1, clock.year, clock.year + 1):
        try:
            target = clock.replace(year=year, month=month, day=day)
        except ValueError:  # Feb 29 outside a leap year
            continue
        if now.timestamp() - target.timestamp() <= RESET_SKEW_GRACE:
            return target
    raise ValueError("no such date")


def _clock_reset(match: "re.Match[str]", now: datetime) -> Optional[Tuple[float, datetime]]:
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    half = (match["half"] or "").lower()
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
    elif match["minute"] is None:
        return None
    try:
        local = now.astimezone(ZoneInfo(match["zone"].strip()))
        target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if match["month"]:
            month = _MONTHS.index(match["month"].lower()) + 1
            target = _dated(target, month, int(match["day"]), now)
    except (KeyError, ValueError, OSError):  # unknown zone, or no such time or date
        return None
    # Subtract timestamps: same-zone datetime arithmetic ignores DST changes.
    delay = target.timestamp() - now.timestamp()
    if match["month"]:
        return delay, target  # negative when just passed: only the rest of the buffer is left
    for days in (-1, 0):  # yesterday's covers a reset just before midnight
        named = target + timedelta(days=days)
        if 0 <= now.timestamp() - named.timestamp() <= RESET_SKEW_GRACE:
            return 0.0, named
    if delay < 0:
        target += timedelta(days=1)
    return target.timestamp() - now.timestamp(), target


def parse_reset(text: Optional[str], now: datetime) -> Optional[Tuple[float, datetime]]:
    """The reset an error message names, seen from ``now`` (tz-aware): (seconds to wait, its time).

    The time may be just past (within ``RESET_SKEW_GRACE``). The wait is then 0 for an undated
    time, and negative for a dated one.
    """
    text = text or ""
    found = None
    clock = _RESETS.search(text)
    if clock:
        found = _clock_reset(clock, now)
    if found is None:
        retry = _RETRY.search(text)
        if retry:
            parts = re.findall(r"(\d+)\s*([a-z])", retry["parts"] or f"{retry['bare']}s", re.IGNORECASE)
            delay = sum(float(n) * {"s": 1, "m": 60, "h": 3600}[unit.lower()] for n, unit in parts)
            if delay <= RESET_MAX_DELAY:  # checked first: huge values overflow timedelta
                found = delay, now + timedelta(seconds=delay)
    return found if found is not None and found[0] <= RESET_MAX_DELAY else None


def reset_delay(text: Optional[str], now: datetime) -> Optional[float]:
    """The seconds to wait of ``parse_reset``, or None."""
    found = parse_reset(text, now)
    return None if found is None else found[0]


class Throttle:
    """Global pause after billing/capacity errors: the hinted reset, else exponential."""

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
                now: Optional[float] = None, reset_after: Optional[float] = None) -> Optional[float]:
        """On a billing error, pause and return the seconds left in the pause."""
        with self._lock:
            if billing_error:
                now = time.monotonic() if now is None else now
                if reset_after is None:
                    delay = self.next_delay
                    self.next_delay = min(delay * 2, self.maximum)
                else:
                    delay = max(0.0, reset_after + RESET_BUFFER)
                if self.until > now + delay:
                    return self.until - now
                self.until = now + delay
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
    "RESET_BUFFER",
    "SchedulerAlreadyRunning",
    "SchedulerLock",
    "Slots",
    "Throttle",
    "fair_order",
    "parse_reset",
    "reset_delay",
]
