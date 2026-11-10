"""Agent process runs recorded on the blackboard: ``AGENT_STARTED`` and ``AGENT_FINISHED``.

A run tracks one short-lived agent process working with a task's board context; it
does not represent a board turn or claim the task. An external scheduler decides
which agent to assign. The board records the process lifecycle, and its write lock
serializes entries so concurrent writers receive a single append order. When the
process exits or is killed, the runner appends ``AGENT_FINISHED``. Readers derive
run state from these records; there is no separate lockfile, lease or heartbeat.

A run is *active* while it has no ``AGENT_FINISHED``, is younger than its recorded
timeout (plus a grace period for the runner's own kill and cleanup), and its pid
is alive. The pid is only checked on the host that recorded it; on another host
the timeout alone bounds the run. This is run-status information for schedulers,
not an assignment or exclusion rule.

This module only reads records; it never imports ``BlastEngine``.
"""
from __future__ import annotations

import os
import socket
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .common import AGENT_FINISHED, AGENT_STARTED, MSG, TASK_CREATED, TASK_UPDATED

TURN_ACTIONS = ("PROPOSE", "SPIKE_RESULT", "CRITIQUE")

OUTCOMES = ("ok", "error", "timeout", "abandoned")
DEFAULT_TIMEOUT = 900.0
# Readers expire an unfinished run this long after its timeout: the runner kills the
# process at the timeout and needs a moment to reap it and write AGENT_FINISHED.
EXPIRY_GRACE = 60.0

HOST = socket.gethostname()

Alive = Callable[[Any], bool]
Run = Dict[str, Any]  # {"started", "finished", "start_idx", "finish_idx"}


def pid_alive(pid: Any) -> bool:
    """True when a process with this pid exists on this machine."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, owned by someone else
        return True
    except OSError:
        return False
    return True


def is_progress(rec: Dict[str, Any]) -> bool:
    """A record that changes what a task needs next: any message, or a task metadata event
    (TASK_CREATED / TASK_UPDATED). Run bookkeeping and STEP_START are not progress."""
    return rec.get("kind") == MSG or rec.get("action") in (TASK_CREATED, TASK_UPDATED)


def pair_runs(entries: Sequence[Dict[str, Any]], *, step_id: Optional[str] = None,
              plan: Optional[str] = None) -> List[Run]:
    """One dict per AGENT_STARTED, in board order, with its AGENT_FINISHED (or None).

    ``start_idx`` / ``finish_idx`` are positions in ``entries``, so callers can tell
    which other records a run wrote (those between the two). ``step_id`` and ``plan``
    keep only the runs of that step / of that plan (by the AGENT_STARTED's ``step`` and
    ``plan`` fields).
    """
    runs: List[Run] = []
    by_id: Dict[str, Run] = {}
    for i, rec in enumerate(entries):
        action = rec.get("action")
        if action == AGENT_STARTED:
            run: Run = {"started": rec, "finished": None, "start_idx": i, "finish_idx": None}
            runs.append(run)
            if isinstance(rec.get("id"), str):
                by_id[rec["id"]] = run
        elif action == AGENT_FINISHED:
            started = rec.get("started")
            matched_run = by_id.get(started) if isinstance(started, str) else None
            if matched_run is not None and matched_run["finished"] is None:
                matched_run["finished"], matched_run["finish_idx"] = rec, i
    if step_id is not None:
        runs = [run for run in runs if run["started"].get("step") == step_id]
    if plan is not None:
        runs = [run for run in runs if run["started"].get("plan") == plan]
    return runs


def _timeout(started: Dict[str, Any]) -> float:
    t = started.get("timeout")
    if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0:
        return float(t)
    return DEFAULT_TIMEOUT


def run_is_active(run: Run, now: Optional[float] = None, alive: Alive = pid_alive) -> bool:
    if run["finished"] is not None:
        return False
    s = run["started"]
    now = time.time() if now is None else now
    try:
        age = now - float(s.get("timestamp") or 0)
    except (TypeError, ValueError):
        return False
    if age >= _timeout(s) + EXPIRY_GRACE:
        return False
    if s.get("host", HOST) != HOST:
        return True  # can't see another machine's processes; the timeout bounds it
    return alive(s.get("pid"))


def active_runs(entries: Sequence[Dict[str, Any]], now: Optional[float] = None,
                alive: Alive = pid_alive, *, step_id: Optional[str] = None,
                plan: Optional[str] = None) -> List[Run]:
    return [r for r in pair_runs(entries, step_id=step_id, plan=plan)
            if run_is_active(r, now, alive)]


def attempts_since_progress(entries: Sequence[Dict[str, Any]], role: str) -> int:
    """Runs of ``role`` started since the task's last progress record (see is_progress): failed
    or still running tries at the same piece of work. A successful run writes a message, which
    resets the count.

    Billing error runs (``data.billing_error``) are excluded: they are retriable once the account
    is topped up and should not burn the attempt budget."""
    last = -1
    for i, rec in enumerate(entries):
        if is_progress(rec):
            last = i
    window = entries[last + 1:]
    starts = [rec for rec in window
              if rec.get("action") == AGENT_STARTED and rec.get("role") == role]
    return _count_non_billing_starts(window, starts, role)


def attempts_for_step(entries: Sequence[Dict[str, Any]], role: str, step_id: str,
                      plan: Optional[str] = None) -> int:
    """Runs for one plan step (of plan ``plan``, if given), excluding billing failures
    from its retry budget."""
    starts = [rec for rec in entries
              if rec.get("action") == AGENT_STARTED and rec.get("role") == role
              and rec.get("step") == step_id
              and (plan is None or rec.get("plan") == plan)]
    return _count_non_billing_starts(entries, starts, role)


def _count_non_billing_starts(entries: Sequence[Dict[str, Any]],
                              starts: Sequence[Dict[str, Any]], role: str) -> int:
    finished_data = {
        rec.get("started"): rec.get("data") or {}
        for rec in entries if rec.get("action") == AGENT_FINISHED and rec.get("started")
    }
    billing_ids = {
        rec.get("id") for rec in starts
        if finished_data.get(rec.get("id") or "", {}).get("billing_error")
    }
    return sum(1 for rec in starts if rec.get("action") == AGENT_STARTED
               and rec.get("role") == role and rec.get("id") not in billing_ids)


def last_session(entries: Sequence[Dict[str, Any]], role: str, cwd: Optional[str], *,
                 max_age: Optional[float] = None, model: Optional[str] = None,
                 now: Optional[float] = None) -> Optional[Tuple[str, int]]:
    """(session_id, runs in that session) to resume for ``role`` in ``cwd``, or None.

    Only a session whose latest run finished ``ok`` is resumed. After an error, timeout
    or crash the next run starts fresh and re-reads the board: resuming a session that
    may never have been created (or is wedged) would fail the same way again.

    ``max_age``: resume only if that run finished at most this many seconds ago, so the
    resumed session still hits the prompt cache. ``model``: resume only a session that ran
    on this model (the cache is per model).
    """
    runs = pair_runs(entries)
    for run in reversed(runs):
        s, f = run["started"], run["finished"]
        if s.get("role") != role or s.get("cwd") != cwd:
            continue
        if f is None or f.get("outcome") != "ok":
            return None
        if max_age is not None:
            finished_at = f.get("timestamp")
            if not isinstance(finished_at, (int, float)) or (time.time() if now is None else now) - finished_at > max_age:
                return None
        if model is not None and s.get("model") != model:
            return None
        sid = f.get("session_id") or s.get("session_id")
        if not sid:
            return None
        rounds = sum(1 for r in runs
                     if sid in (r["started"].get("session_id"), (r["finished"] or {}).get("session_id")))
        return sid, rounds
    return None


def run_summary(run: Run, now: Optional[float] = None, alive: Alive = pid_alive) -> Dict[str, Any]:
    """A flat view of one run for listings and the dashboard."""
    s, f = run["started"], run["finished"] or {}
    return {
        "started": s.get("id"),
        "role": s.get("role"),
        "author": s.get("author"),
        "pid": s.get("pid"),
        "session_id": f.get("session_id") or s.get("session_id"),
        "resumed": s.get("resumed"),
        "cwd": s.get("cwd"),
        "work": s.get("work"),
        "started_at": s.get("timestamp"),
        "finished_at": f.get("timestamp"),
        "outcome": f.get("outcome"),
        "cost_usd": f.get("cost_usd"),
        "model": s.get("model"),
        "usage": (f.get("data") or {}).get("usage"),
        "models": (f.get("data") or {}).get("models"),
        "active": run_is_active(run, now, alive),
    }
