"""Agent run liveness, session resumption, and orphan recovery.

A run is active while unfinished, younger than its timeout plus cleanup grace,
and alive on the recording host. On another host only the timeout is checked.
External claims instead stay active until their latest lease deadline.
These are runtime observations, not assignment or exclusion rules.
"""
from __future__ import annotations

import os
import socket
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..core import BlastEngine, telemetry
from ..core.items import director_keys, is_comment_run
from ..setup.projects import list_projects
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
    if s.get("external"):
        return now < s["expires_at"]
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


def external_writer(home: Path, cwd: str) -> Optional[str]:
    """Check under the cwd lock, before taking the task lock. Drafts can also own claims."""
    for project in list_projects(home):
        board = BlastEngine(str(home), project=project.id)
        for task, state in board.get_blackboard_state()["tasks"].items():
            for run in pair_runs(state["entries"]):
                started = run["started"]
                if (started.get("external") and started.get("writes") and started.get("cwd") == cwd
                        and run["finished"] is None):
                    return f"external writer {project.id}/{task}/{started['item']} holds the working tree"
    return None


def _director_history(entries: Sequence[Dict[str, Any]], role: str, item: str) -> Tuple[Set[str], int]:
    """Earlier turns eligible for inheritance, bounded by the last fresh instruction.

    Filter by declaration as well as start: an old human card can resume its own
    session after the boundary without reintroducing that session to new turns.
    """
    keys = director_keys(entries, role)
    if item not in keys:
        return set(), 0
    eligible: Set[str] = set()
    since = 0
    for i, rec in enumerate(entries):
        if rec.get("action") == "ITEM" and rec.get("key") in keys and not rec.get("revises"):
            if (rec.get("why") or {}).get("fresh"):
                eligible.clear()
                since = i
            if rec["key"] == item:
                break
            eligible.add(rec["key"])
        elif (rec.get("action") == "HUMAN_REPLY" and rec.get("item") in keys
              and rec.get("fresh") and not rec.get("open")):
            eligible = {rec["item"]}
            since = i
    return eligible, since


def last_session(entries: Sequence[Dict[str, Any]], role: str, cwd: Optional[str], *,
                 max_age: Optional[float] = None, model: Optional[str] = None,
                 item: Optional[str] = None, failed: bool = False, director: bool = False,
                 now: Optional[float] = None, runtime: Optional[str] = None,
                 skip_lost: bool = False) -> Optional[Tuple[str, int]]:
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
    ``skip_lost``: not a session whose latest run could not resume it (an automatic continuation:
    resuming it again would fail the same way).

    With ``director``, retries get their own session. For an item's first run, search
    earlier top-level turns of that role for the latest compatible successful session.

    Comment turns (``work.kind == "comment"``) are passed over: they answer a person in a session
    they resume (the item's own when they resumed it), and a failed or fresh one must not make the
    role's or the item's next run start fresh or resume another session.
    """
    runs = pair_runs(entries)
    inherit = director and item is not None and not any(
        r["started"].get("item") == item and not is_comment_run(r["started"]) for r in runs)
    eligible, since = _director_history(entries, role, item) if inherit and item else (set(), 0)
    seen: Set[str] = set()
    for run in reversed(runs):
        s, f = run["started"], run["finished"] or {}
        if s.get("role") != role or s.get("cwd") != cwd or is_comment_run(s):
            continue
        sid = f.get("session_id") or s.get("session_id")
        if inherit:
            if run["start_idx"] < since or s.get("item") not in eligible or not sid or sid in seen:
                continue
            seen.add(sid)
        elif item is not None and s.get("item") != item:
            continue
        finished_at = f.get("timestamp")
        # Isolated Reviewer sessions expire with their temporary CODEX_HOME.
        if (s.get("sandbox_policy") or {}).get("blast_home", {}).get("mode", "trusted") != "trusted":
            if inherit:
                continue
            return None
        # An external session belongs to its caller, even after the claim ends.
        if (s.get("external") or not sid or ((inherit or not failed) and f.get("outcome") != "ok")
                or (skip_lost and (f.get("data") or {}).get("subtype") == "resume_failed")
                or (max_age is not None and (not isinstance(finished_at, (int, float))
                    or (time.time() if now is None else now) - finished_at > max_age))
                or (model is not None and s.get("model") != model)
                or (runtime is not None and run_runtime(s) != runtime)):
            if inherit:
                continue
            return None
        rounds = sum(1 for r in runs
                     if sid in (r["started"].get("session_id"), (r["finished"] or {}).get("session_id")))
        return sid, rounds
    return None


def lost_session(entries: Sequence[Dict[str, Any]], role: str, item: str) -> bool:
    """True when ``item``'s latest run of ``role`` failed because its session could not be resumed."""
    for run in reversed(pair_runs(list(entries), item=item)):
        if run["started"].get("role") == role and not is_comment_run(run["started"]):
            return ((run["finished"] or {}).get("data") or {}).get("subtype") == "resume_failed"
    return False


def reconcile_runs(board: BlastEngine, task: str, *, now: Optional[float] = None,
                   alive: Alive = pid_alive,
                   owned: Optional[Callable[[Dict[str, Any]], bool]] = None) -> int:
    """Finish unmatched runs whose process exited or whose timeout expired. Their cost is recovered
    from the recorded usage (estimated, see ``proxycost``): the process never printed a result.

    ``owned(started)``: True for a run a live runner of this server still holds (``LiveRuns.owns``).
    Its process may have exited, but that runner writes the real AGENT_FINISHED; it is skipped."""
    task_state = board.get_blackboard_state(task)
    runs = pair_runs(task_state["entries"])
    stale_runs = [run["started"] for run in runs if run["finished"] is None and not run_is_active(run, now, alive)
                  and not (owned is not None and owned(run["started"]))]
    finished = 0
    for started in stale_runs:
        if started.get("external"):
            # Renewal and expiry can race. Recheck the deadline under the task lock.
            if board.expire_claim(task, started["id"], now=now):
                finished += 1
            continue
        sid = started.get("session_id")
        t0 = started.get("timestamp")
        # a later run resuming the same session owns the calls after its start
        later = [r["started"].get("timestamp") for r in runs
                 if r["started"] is not started and r["started"].get("session_id") == sid
                 and isinstance(r["started"].get("timestamp"), (int, float))
                 and isinstance(t0, (int, float)) and r["started"]["timestamp"] > t0]
        rec = (proxycost.recover(board.root, sid, t0, min(later) if later else (time.time() if now is None else now),
                                 model=started.get("model"), project=board.project_id, run_id=started["id"])
               if isinstance(t0, (int, float)) else None)
        board.finish_run(
            task, started["id"], "abandoned",
            cost_usd=rec["cost_usd"] if rec else None,
            session_id=rec.get("session_id") if rec else None,  # the thread a next resume continues
            data={"subtype": "orphaned_run",
                  "result": "Reconciled after the process exited or its timeout expired.",
                  **(proxycost.recovered_fields(rec) if rec else {})},
        )
        finished += 1
    return finished


def runs_summary(entries: Sequence[Dict[str, Any]], now: Optional[float] = None,
                 alive: Alive = pid_alive) -> List[Dict[str, Any]]:
    """``run_summary`` of every run of ``entries``, a finished one with its ``health`` (``core.telemetry``)."""
    health = telemetry.run_health(entries)
    rows = []
    for run in pair_runs(entries):
        row = run_summary(run, now, alive)
        found = health.get(run["started"].get("id"))
        rows.append({**row, "health": found} if found else row)
    return rows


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
        **({"codex_home": s["codex_home"]} if s.get("codex_home") else {}),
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
        **({"external": True, "expires_at": s["expires_at"]} if s.get("external") else {}),
    }
