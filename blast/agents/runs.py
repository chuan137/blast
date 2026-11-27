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
from ..core.items import is_comment_run
from ..core.runs import Run, pair_runs
from . import proxycost
from .runtimes import runtime_for

DEFAULT_TIMEOUT = 900.0
# The runner needs time to kill/reap the process and append AGENT_FINISHED.
EXPIRY_GRACE = 60.0
HOST = socket.gethostname()
Alive = Callable[[Any], bool]


def run_runtime(started: Dict[str, Any]) -> str:
    """The runtime a run ran on (``claude`` / ``codex``), from its AGENT_STARTED's ``model``: a run
    recorded before runtimes existed, or with no model, ran on Claude."""
    return runtime_for(started.get("model")).name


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
                 now: Optional[float] = None, runtime: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """(session_id, runs in that session) to resume for ``role`` in ``cwd``, or None.

    Only a session whose latest run finished ``ok`` is resumed. After an error, timeout
    or crash the next run starts fresh and re-reads the board: resuming a session that
    may never have been created (or is wedged) would fail the same way again.

    ``max_age``: resume only if that run finished at most this many seconds ago, so the
    resumed session still hits the prompt cache. ``model``: resume only a session that ran
    on this model (the cache is per model). ``item``: only runs of this work item count (the
    session of a reply turn). ``failed``: resume the latest run's session whatever its outcome
    (a reply turn: the item's thread is that session; docs/design/item-threads.md). ``runtime``:
    resume only a session of this runtime (``run_runtime``): a Claude session is never resumed on
    Codex, nor the other way round; a latest run on another runtime means a fresh session.

    Comment turns (``work.kind == "comment"``) are passed over: they answer a person in a session
    they resume (the item's own when they resumed it), and a failed or fresh one must not make the
    role's or the item's next run start fresh or resume another session (``last_comment_session``
    finds theirs).
    """
    runs = pair_runs(entries)
    for run in reversed(runs):
        s, f = run["started"], run["finished"]
        if s.get("role") != role or s.get("cwd") != cwd or (item is not None and s.get("item") != item):
            continue
        if is_comment_run(s):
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
        if runtime is not None and run_runtime(s) != runtime:
            return None
        sid = f.get("session_id") or s.get("session_id")
        if not sid:
            return None
        rounds = sum(1 for r in runs
                     if sid in (r["started"].get("session_id"), (r["finished"] or {}).get("session_id")))
        return sid, rounds
    return None


NEVER_STARTED = ("spawn_failed", "resume_failed")  # AGENT_FINISHED subtypes of a run that started no process


def last_comment_session(entries: Sequence[Dict[str, Any]], role: str, cwd: Optional[str],
                         key: str, *, runtime: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """(session_id, runs in it) of the latest comment turn on question ``key`` by ``role`` in ``cwd``
    that started a process, whatever its outcome, or None: the session of a question no item asked
    (one a person added), which its first turn started fresh. A run that never started a process
    (no pid, or finished ``spawn_failed`` / ``resume_failed``) never created a session to resume.
    ``runtime``: only that runtime's sessions (see ``last_session``)."""
    runs = pair_runs(entries, item=key)
    for run in reversed(runs):
        s, f = run["started"], run["finished"] or {}
        if s.get("role") != role or s.get("cwd") != cwd or not is_comment_run(s):
            continue
        if s.get("pid") is None or (f.get("data") or {}).get("subtype") in NEVER_STARTED:
            continue
        if runtime is not None and run_runtime(s) != runtime:
            return None
        sid = f.get("session_id") or s.get("session_id")
        if sid:
            return sid, sum(1 for r in runs if sid in (r["started"].get("session_id"),
                                                       (r["finished"] or {}).get("session_id")))
    return None


def reconcile_runs(board: BlastEngine, task: str, *, now: Optional[float] = None,
                   alive: Alive = pid_alive,
                   owned: Optional[Callable[[Dict[str, Any]], bool]] = None) -> int:
    """Finish unmatched runs whose process exited or whose timeout expired. Their cost is recovered
    from the capture proxy (estimated, see ``proxycost``): the process never printed a result.

    ``owned(started)``: True for a run a live runner of this server still holds (``LiveRuns.owns``).
    Its process may have exited, but that runner writes the real AGENT_FINISHED; it is skipped."""
    task_state = board.get_blackboard_state(task)
    runs = pair_runs(task_state["entries"])
    stale_runs = [run["started"] for run in runs if run["finished"] is None and not run_is_active(run, now, alive)
                  and not (owned is not None and owned(run["started"]))]
    for started in stale_runs:
        sid = started.get("session_id")
        t0 = started.get("timestamp")
        # a later run resuming the same session owns the calls after its start
        later = [r["started"].get("timestamp") for r in runs
                 if r["started"] is not started and r["started"].get("session_id") == sid
                 and isinstance(r["started"].get("timestamp"), (int, float))
                 and isinstance(t0, (int, float)) and r["started"]["timestamp"] > t0]
        rec = (proxycost.recover(board.root, sid, t0, min(later) if later else (time.time() if now is None else now))
               if isinstance(t0, (int, float)) else None)
        board.finish_run(
            task, started["id"], "abandoned",
            cost_usd=rec["cost_usd"] if rec else None,
            data={"subtype": "orphaned_run",
                  "result": "Reconciled after the process exited or its timeout expired.",
                  **(proxycost.recovered_fields(rec) if rec else {})},
        )
    return len(stale_runs)


def runs_summary(entries: Sequence[Dict[str, Any]], now: Optional[float] = None,
                 alive: Alive = pid_alive) -> List[Dict[str, Any]]:
    """``run_summary`` of every run of ``entries``."""
    return [run_summary(run, now, alive) for run in pair_runs(entries)]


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
