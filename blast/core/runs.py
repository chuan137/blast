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

AGENT_STARTED = "AGENT_STARTED"
AGENT_FINISHED = "AGENT_FINISHED"
RUN_ACTIONS = (AGENT_STARTED, AGENT_FINISHED)

TURN_ACTIONS = ("PROPOSE", "SPIKE_RESULT", "CRITIQUE")
# Entries that change what a task needs next. Retries are counted since the last one.
DOMAIN_ACTIONS = ("DECLARE_TASK", *TURN_ACTIONS, "DECIDER_CHECK", "EXTEND_BUDGET", "RESOLVE_TASK",
                  "PLAN", "REPORT", "HUMAN_REPLY")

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


def is_run_record(rec: Dict[str, Any]) -> bool:
    return rec.get("action") in RUN_ACTIONS


def pair_runs(entries: Sequence[Dict[str, Any]], *, step_id: Optional[str] = None,
              plan_entry: Optional[str] = None) -> List[Run]:
    """One dict per AGENT_STARTED, in board order, with its AGENT_FINISHED (or None).

    ``start_idx`` / ``finish_idx`` are positions in ``entries``, so callers can tell
    which other entries a run wrote (those between the two). When filtering by a step,
    untagged legacy runs are included conservatively because their step cannot be known.
    """
    runs: List[Run] = []
    by_id: Dict[str, Run] = {}
    for i, rec in enumerate(entries):
        action = rec.get("action")
        if action == AGENT_STARTED:
            run: Run = {"started": rec, "finished": None, "start_idx": i, "finish_idx": None}
            runs.append(run)
            if rec.get("entry_id"):
                by_id[rec["entry_id"]] = run
        elif action == AGENT_FINISHED:
            run = by_id.get(rec.get("started_id"))
            if run is not None and run["finished"] is None:
                run["finished"], run["finish_idx"] = rec, i
    if step_id is not None or plan_entry is not None:
        def matches(run: Run) -> bool:
            started = run["started"]
            if started.get("step") is None:
                return True
            return ((step_id is None or started.get("step") == step_id)
                    and (plan_entry is None or started.get("plan_entry") in (None, plan_entry)))

        runs = [run for run in runs if matches(run)]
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
                plan_entry: Optional[str] = None) -> List[Run]:
    return [r for r in pair_runs(entries, step_id=step_id, plan_entry=plan_entry)
            if run_is_active(r, now, alive)]


def attempts_since_progress(entries: Sequence[Dict[str, Any]], role: str) -> int:
    """Runs of ``role`` started since the task's last domain entry: failed or still running tries
    at the same piece of work. A successful run writes a domain entry, which resets the count.

    Billing error runs (``data.billing_error``) are excluded: they are retriable once the account
    is topped up and should not burn the attempt budget."""
    last = -1
    for i, rec in enumerate(entries):
        if rec.get("action") in DOMAIN_ACTIONS:
            last = i
    window = entries[last + 1:]
    starts = [rec for rec in window
              if rec.get("action") == AGENT_STARTED and rec.get("role") == role]
    return _count_non_billing_starts(window, starts, role)


def attempts_for_step(entries: Sequence[Dict[str, Any]], role: str, step_id: str,
                      plan_entry: Optional[str] = None) -> int:
    """Runs for one plan step, excluding billing failures from its retry budget.

    Legacy boards that recorded STEP_START without a tagged AGENT_STARTED remain
    countable until their next successful run writes the current run shape.
    """
    starts = [rec for rec in entries
              if rec.get("action") == AGENT_STARTED and rec.get("role") == role
              and rec.get("step") == step_id
              and (plan_entry is None or rec.get("plan_entry") in (None, plan_entry))]
    if starts:
        return _count_non_billing_starts(entries, starts, role)
    return sum(1 for rec in entries if rec.get("action") == "STEP_START"
               and rec.get("step") == step_id
               and (plan_entry is None or rec.get("plan_entry") in (None, plan_entry)))


def _count_non_billing_starts(entries: Sequence[Dict[str, Any]],
                              starts: Sequence[Dict[str, Any]], role: str) -> int:
    finished_data = {
        rec.get("started_id"): rec.get("data") or {}
        for rec in entries if rec.get("action") == AGENT_FINISHED and rec.get("started_id")
    }
    billing_ids = {
        rec.get("entry_id") for rec in starts
        if finished_data.get(rec.get("entry_id") or "", {}).get("billing_error")
    }
    if not billing_ids:
        return sum(1 for rec in starts
                   if rec.get("action") == AGENT_STARTED and rec.get("role") == role)
    return sum(1 for rec in starts if rec.get("action") == AGENT_STARTED
               and rec.get("role") == role and rec.get("entry_id") not in billing_ids)


def last_session(entries: Sequence[Dict[str, Any]], role: str, cwd: Optional[str]) -> Optional[Tuple[str, int]]:
    """(session_id, runs in that session) to resume for ``role`` in ``cwd``, or None.

    Only a session whose latest run finished ``ok`` is resumed. After an error, timeout
    or crash the next run starts fresh and re-reads the board: resuming a session that
    may never have been created (or is wedged) would fail the same way again.
    """
    runs = pair_runs(entries)
    for run in reversed(runs):
        s, f = run["started"], run["finished"]
        if s.get("role") != role or s.get("cwd") != cwd:
            continue
        if f is None or f.get("outcome") != "ok":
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
        "started_id": s.get("entry_id"),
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
