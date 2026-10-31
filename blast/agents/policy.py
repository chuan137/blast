"""Which role should take the next turn on a task, derived from the board alone.

A task is *open* for role R when (design: docs/design/blackboard-events.md §3):

1. it is EXPLORING and no agent run of any role is active on it (turns within a
   task are sequential);
2. R is eligible for the next piece of work:
   - at an open turn boundary (no action awaiting its decider check, not halted,
     budget left), the reviewer is due when the latest finished turn was someone
     else's PROPOSE or SPIKE_RESULT; the worker is due otherwise. The worker is
     ``explorer`` for a task a person declared, and the step's role for a child task
     of a plan (``plan.role``), whose reviewer only comes when the step asked for one;
   - mid-turn, only if a run wrote the turn's action (or a STOP) and then ended
     without closing the turn: the role of that run comes back to finish it. A
     turn written by an interactive session is never touched;
3. R has fewer than ``max_attempts`` runs since the task's last domain entry.

Automation only touches tasks tagged ``auto``: the dispatcher calls open_work with
``auto_only=True``; a round started by hand on a named task does not.

Planned tasks (docs/design/planner.md) add two rules, and need every task on the
board (``tasks=``) to apply them:

- an *auto* parent is open only for the planner, when its plan needs a decision
  (planner_due);
- a child gets no new runs once its parent has spent its cost cap.
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from ..core.plans import CLOSED, is_auto, is_parent, plan_status
from ..runs import (
    TURN_ACTIONS,
    Alive,
    active_runs,
    attempts_since_progress,
    pair_runs,
    pid_alive,
    run_is_active,
)

REVIEWER = "reviewer"
EXPLORER = "explorer"
IMPLEMENTER = "implementer"
PLANNER = "planner"
REVIEWER_AUTHOR = "claude-reviewer"
REVIEWABLE = ("PROPOSE", "SPIKE_RESULT")

Task = Dict[str, Any]   # one task's state from BlastEngine.get_blackboard_state()
Tasks = Dict[str, Task]  # every task on the board, by id
Work = Dict[str, Any]    # {"kind": ..., "entry": record or None, ...}


def at_turn_boundary(t: Task) -> bool:
    """A new turn may start: nothing awaits a decider check, not halted, budget left."""
    return (t["status"] == "EXPLORING" and not t["awaiting_decider"] and not t["halted_by_decider"]
            and t["turns_used"] < t["budget_max_turns"])


def last_turn_action(t: Task) -> Optional[Dict[str, Any]]:
    """The action of the latest turn closed by a decider check (None before the first)."""
    dc = t.get("last_decider_check")
    if not dc:
        return None
    acts = [r for r in t["turns_map"].get(dc.get("turn"), []) if r.get("action") in TURN_ACTIONS]
    return acts[-1] if acts else None


def reviewer_due(t: Task, author: str = REVIEWER_AUTHOR) -> Optional[Dict[str, Any]]:
    """The PROPOSE or SPIKE_RESULT the reviewer should take its turn on, or None.

    Due at an open turn boundary whose latest finished turn was another author's
    PROPOSE or SPIKE_RESULT. The reviewer's own turn is a CRITIQUE, so turns alternate
    author, reviewer, author. A turn that ended with CONTINUE but used up the budget
    becomes due once a human extends the budget.
    """
    if not at_turn_boundary(t):
        return None
    rec = last_turn_action(t)
    if rec is None or rec.get("action") not in REVIEWABLE or rec.get("author") == author:
        return None
    return rec


def worker_due(t: Task, reviewer_enabled: bool = True) -> bool:
    """At an open turn boundary that is not the reviewer's (or with no reviewer subscribed)."""
    return at_turn_boundary(t) and not (reviewer_enabled and reviewer_due(t))


def worker_role(t: Task) -> str:
    """The role that takes a task's turns: the plan step's role, else explorer."""
    return (t.get("plan_link") or {}).get("role") or EXPLORER


def wants_review(t: Task) -> bool:
    """Does this task alternate its worker with the reviewer? Always for a task a
    person declared; for a plan step, only when the step asked for it."""
    link = t.get("plan_link")
    return True if not link else bool(link.get("review", True))


def pending_entry(t: Task) -> Optional[Dict[str, Any]]:
    """The record that leaves the current turn open: an action awaiting its decider
    check, or a decider STOP awaiting its resolve. None at a turn boundary."""
    if t["status"] != "EXPLORING":
        return None
    if t["awaiting_decider"]:
        return next((r for r in reversed(t["entries"]) if r.get("action") in TURN_ACTIONS), None)
    if t["halted_by_decider"]:
        dc = t.get("last_decider_check") or {}
        return dc if str(dc.get("verdict", "")).upper() == "STOP" else None
    return None


def orphaned_turn(t: Task, now: Optional[float] = None,
                  alive: Alive = pid_alive) -> Optional[Tuple[str, Dict[str, Any]]]:
    """(role, pending entry) when an agent run wrote the open turn's pending entry and
    ended without closing the turn. None when there is no open turn, when the run that
    wrote it is still active, or when no run wrote it (an interactive session's turn)."""
    pend = pending_entry(t)
    if pend is None:
        return None
    entries = t["entries"]
    idx = next((i for i, e in enumerate(entries) if e is pend), None)
    if idx is None:
        return None
    for run in reversed(pair_runs(entries)):
        if run["start_idx"] < idx and (run["finish_idx"] is None or run["finish_idx"] > idx):
            if run_is_active(run, now, alive):
                return None
            return run["started"].get("role"), pend
    return None


# -- planned tasks ----------------------------------------------------------------------

def _parent_of(t: Task, tasks: Optional[Tasks]) -> Optional[Task]:
    link = t.get("plan_link")
    return tasks.get(link.get("parent")) if link and tasks else None


def child_stuck(t: Task, *, max_attempts: int = 2, reviewer_enabled: bool = True,
                now: Optional[float] = None, alive: Alive = pid_alive) -> bool:
    """A plan step that cannot move by itself: still EXPLORING, no run active on it, and
    neither its worker nor (when it asked for one) the reviewer has anything to do
    within the retry limit. Typically its runs kept failing, or its turn budget ran out
    on a CONTINUE. The planner decides what happens to it."""
    if t["status"] != "EXPLORING" or not is_auto(t) or active_runs(t["entries"], now, alive):
        return False  # a step without the auto tag waits for a person, it is not stuck
    roles = [worker_role(t)] + ([REVIEWER] if reviewer_enabled and wants_review(t) else [])
    for role in roles:
        work = _task_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive)
        if work is not None and attempts_since_progress(t["entries"], role) < max_attempts:
            return False
    return True


def planner_due(t: Task, tasks: Tasks, *, max_attempts: int = 2, reviewer_enabled: bool = True,
                now: Optional[float] = None, alive: Alive = pid_alive) -> Optional[Work]:
    """What the planner should do on auto parent ``t`` now, ignoring active runs on the
    parent and retry limits (open_work applies those), or None while its children work
    or it waits for a person. ``kind`` is one of:

      plan        no plan yet
      replan      the current stage closed without handing over by itself
                  (then: replan, the last stage, a step not RESOLVED, or the cost cap)
      stuck       a step of the current stage cannot move (``stuck``: those child ids)
      reply       a person answered the planner's question
      finish      the plan says done or give_up but the parent is still open
      over_budget the cost cap is spent while steps are still open: wind them down
    """
    if not is_parent(t) or t["status"] != "EXPLORING":
        return None
    ps = plan_status(t, tasks)
    base = {"entry": ps["plan"], "status": ps}
    dec = ps["decision"]
    if dec is None:
        return {**base, "kind": "plan"}
    if dec in ("done", "give_up"):
        return {**base, "kind": "finish"}
    if dec == "ask":
        return {**base, "kind": "reply"} if ps["replied"] else None
    if ps["over_budget"] and ps["open_children"]:
        return {**base, "kind": "over_budget"}
    if ps["stage_index"] is None or ps["stage_closed"]:
        return {**base, "kind": "replan"}
    stuck = [c for c in ps["stage_children"]
             if tasks[c]["status"] not in CLOSED and child_stuck(
                 tasks[c], max_attempts=max_attempts, reviewer_enabled=reviewer_enabled, now=now, alive=alive)]
    if stuck:
        return {**base, "kind": "stuck", "stuck": stuck}
    return None


# -- what a role does next -------------------------------------------------------------

def _task_work(t: Task, role: str, *, reviewer_enabled: bool = True, now: Optional[float] = None,
               alive: Alive = pid_alive) -> Optional[Work]:
    """The turn-loop work ``role`` would do on a non-parent task, ignoring active runs and
    retry limits."""
    if t["status"] != "EXPLORING":
        return None
    orphan = orphaned_turn(t, now, alive)
    if orphan is not None:
        return {"kind": "finish", "entry": orphan[1]} if orphan[0] == role else None
    review = reviewer_enabled and wants_review(t)
    if role == REVIEWER:
        if not review:
            return None
        rec = reviewer_due(t)
        return {"kind": "review", "entry": rec} if rec else None
    if role == worker_role(t):
        return {"kind": "turn", "entry": None} if worker_due(t, review) else None
    return None


def next_work(t: Task, role: str, *, reviewer_enabled: bool = True, now: Optional[float] = None,
              alive: Alive = pid_alive, tasks: Optional[Tasks] = None,
              max_attempts: int = 2) -> Optional[Work]:
    """What ``role`` would do on this task now, ignoring active runs and retry limits.

    An auto parent is only ever the planner's, and only with ``tasks`` given. A plan
    step whose parent has spent its cost cap gets no new work."""
    if t["status"] != "EXPLORING":
        return None
    if is_parent(t):
        if role != PLANNER or tasks is None:
            return None
        return planner_due(t, tasks, max_attempts=max_attempts, reviewer_enabled=reviewer_enabled,
                           now=now, alive=alive)
    if role == PLANNER:
        return None
    parent = _parent_of(t, tasks)
    if parent is not None and plan_status(parent, tasks)["over_budget"]:
        return None
    return _task_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive)


def open_work(t: Task, role: str, *, max_attempts: int = 2, reviewer_enabled: bool = True,
              now: Optional[float] = None, alive: Alive = pid_alive,
              tasks: Optional[Tasks] = None, auto_only: bool = False) -> Optional[Work]:
    """The work ``role`` should start now, or None when the task is not open for it.
    ``auto_only``: only tasks tagged ``auto`` (what the dispatcher asks)."""
    if auto_only and not is_auto(t):
        return None
    if active_runs(t["entries"], now, alive):
        return None
    work = next_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive, tasks=tasks,
                     max_attempts=max_attempts)
    if work is None or attempts_since_progress(t["entries"], role) >= max_attempts:
        return None
    return work


def is_open_for_role(t: Task, role: str, **kw: Any) -> bool:
    return open_work(t, role, **kw) is not None
