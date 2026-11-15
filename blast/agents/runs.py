"""Agent run liveness, session resumption, and orphan recovery.

A run is active while unfinished, younger than its timeout plus cleanup grace,
and alive on the recording host. On another host only the timeout is checked.
These are runtime observations, not assignment or exclusion rules.
"""
from __future__ import annotations

import os
import socket
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..core import BlastEngine
from ..core.runs import Run, pair_runs

DEFAULT_TIMEOUT = 900.0
# The runner needs time to kill/reap the process and append AGENT_FINISHED.
EXPIRY_GRACE = 60.0
HOST = socket.gethostname()
Alive = Callable[[Any], bool]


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
                alive: Alive = pid_alive, *, item: Optional[str] = None) -> List[Run]:
    return [r for r in pair_runs(entries, item=item)
            if run_is_active(r, now, alive)]


def running_keys(entries: Sequence[Dict[str, Any]], now: Optional[float] = None,
                 alive: Alive = pid_alive) -> Set[str]:
    """The work item keys with an active run (AGENT_STARTED carrying ``item``)."""
    return {r["started"]["item"] for r in active_runs(entries, now, alive)
            if isinstance(r["started"].get("item"), str)}


def last_session(entries: Sequence[Dict[str, Any]], role: str, cwd: Optional[str], *,
                 max_age: Optional[float] = None, model: Optional[str] = None,
                 item: Optional[str] = None, failed: bool = False,
                 now: Optional[float] = None) -> Optional[Tuple[str, int]]:
    """(session_id, runs in that session) to resume for ``role`` in ``cwd``, or None.

    Only a session whose latest run finished ``ok`` is resumed. After an error, timeout
    or crash the next run starts fresh and re-reads the board: resuming a session that
    may never have been created (or is wedged) would fail the same way again.

    ``max_age``: resume only if that run finished at most this many seconds ago, so the
    resumed session still hits the prompt cache. ``model``: resume only a session that ran
    on this model (the cache is per model). ``item``: only runs of this work item count (the
    session of a reply turn). ``failed``: resume the latest run's session whatever its outcome
    (a reply turn: the item's thread is that session; docs/design/item-threads.md).
    """
    runs = pair_runs(entries)
    for run in reversed(runs):
        s, f = run["started"], run["finished"]
        if s.get("role") != role or s.get("cwd") != cwd or (item is not None and s.get("item") != item):
            continue
        if not failed and (f is None or f.get("outcome") != "ok"):
            return None
        f = f or {}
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


def reconcile_runs(board: BlastEngine, task: str, *, now: Optional[float] = None,
                   alive: Alive = pid_alive) -> int:
    """Finish unmatched runs whose process exited or whose timeout expired."""
    task_state = board.get_blackboard_state(task)
    stale_runs = [
        run["started"]
        for run in pair_runs(task_state["entries"])
        if run["finished"] is None and not run_is_active(run, now, alive)
    ]
    for started in stale_runs:
        board.finish_run(
            task, started["id"], "abandoned",
            data={"subtype": "orphaned_run",
                  "result": "Reconciled after the process exited or its timeout expired."},
        )
    return len(stale_runs)


def run_summary(run: Run, now: Optional[float] = None, alive: Alive = pid_alive) -> Dict[str, Any]:
    """A flat view of one run for listings and the dashboard."""
    s, f = run["started"], run["finished"] or {}
    return {
        "started": s.get("id"),
        "role": s.get("role"),
        "item": s.get("item"),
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
        "git": (f.get("data") or {}).get("git"),
        "active": run_is_active(run, now, alive),
    }
