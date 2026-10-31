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

Planned tasks (docs/design/planner.md) follow their own rules, and need every task
on the board (``tasks=``) to apply them:

- an *auto* parent is open only for the planner or the manager, when its plan needs a
  decision (coordinator_due): the manager for the bookkeeping (a stage reported, a step failed,
  the plan is done or over budget), the planner for plans, escalations and replies;
- a plan step is one run of its role (``plan.role``): due until it has written its
  REPORT, failed once its runs used up the retries without one;
- a step gets no new runs once its parent has spent its cost cap.
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from ..core.plans import CLOSED, is_auto, is_parent, is_step, plan_status, step_report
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
MANAGER = "manager"

# Runs of one role per piece of work (since the task's last domain entry) before it waits for the
# board to move. Capacity errors (billing, 5-hour/rate limit) do not count: see runs.attempts_since_progress.
DEFAULT_MAX_ATTEMPTS = 2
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


def step_failed(t: Task, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS, now: Optional[float] = None,
                alive: Alive = pid_alive) -> bool:
    """A plan step whose runs used up their retries without a REPORT. A step without
    the auto tag waits for a person instead, so it never fails."""
    if not is_step(t) or t["status"] != "EXPLORING" or not is_auto(t) or step_report(t):
        return False
    if active_runs(t["entries"], now, alive):
        return False
    return attempts_since_progress(t["entries"], worker_role(t)) >= max_attempts


def coordinator_due(t: Task, tasks: Tasks, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS, manager_enabled: bool = True,
                    now: Optional[float] = None, alive: Alive = pid_alive) -> Optional[Tuple[str, Work]]:
    """(role, work) for whoever should decide on auto parent ``t`` now, ignoring active
    runs on the parent and its retry limit (open_work applies those), or None while its
    steps work or it waits for a person.

    The manager does the bookkeeping:

      check        every step of the stage reported, the plan has a next stage, cost cap not reached
      stage_done   every step of the last stage reported: done, or escalate when the target is not met
      failed       a step used up its retries without a report: close it, escalate
      finish       the latest decision is done or give_up but the task is still open: resolve it
      over_budget  the cost cap is spent while steps are still open: close them, give_up (or done)

    If the manager is not running or its own runs failed, the planner takes these over.
    The planner does the analysis:

      plan         no plan yet
      escalated    the manager handed the stage over (its PLAN is ``entry``)
      reply        a person answered the planner's question
    """
    if not is_parent(t) or t["status"] != "EXPLORING":
        return None
    ps = plan_status(t, tasks)
    base = {"entry": ps["latest"], "status": ps}
    dec = ps["decision"]
    # A step's REPORT lands before its run ends (final reply, Stop hook, AGENT_FINISHED with the
    # cost): decide only once the stage's runs are over, so the cost cap sees every run.
    if any(tasks[c]["status"] not in CLOSED and active_runs(tasks[c]["entries"], now, alive)
           for c in ps["stage_children"]):
        return None

    def transact(kind: str) -> Tuple[str, Work]:
        """Bookkeeping decisions are the manager's; the planner takes them when it is not running
        or its own runs failed."""
        if manager_enabled and attempts_since_progress(t["entries"], MANAGER) < max_attempts:
            return MANAGER, {**base, "kind": kind}
        return PLANNER, {**base, "kind": kind}

    if dec is None:
        return PLANNER, {**base, "kind": "plan"}
    if dec in ("done", "give_up"):
        return transact("finish")
    if dec == "ask":
        return (PLANNER, {**base, "kind": "reply"}) if ps["replied"] else None
    if dec == "escalate":
        return PLANNER, {**base, "kind": "escalated"}
    if ps["over_budget"] and ps["open_children"]:
        return transact("over_budget")
    if ps["plan"] is None or ps["stage_index"] is None:
        return PLANNER, {**base, "kind": "plan"}
    failed = [c for c in ps["waiting"] if step_failed(tasks[c], max_attempts=max_attempts, now=now, alive=alive)]
    if len(failed) < len(ps["waiting"]):
        return None  # steps still running or due
    if failed:
        if (manager_enabled
                and attempts_since_progress(t["entries"], MANAGER) < max_attempts):
            return MANAGER, {**base, "kind": "failed", "failed": failed}
        return PLANNER, {**base, "kind": "failed", "failed": failed}
    if not ps["reported"]:
        return PLANNER, {**base, "kind": "plan"}  # the stage's steps were all closed by hand
    if (ps["has_next_stage"] and not ps["over_budget"] and manager_enabled
            and attempts_since_progress(t["entries"], MANAGER) < max_attempts):
        return MANAGER, {**base, "kind": "check"}
    return transact("stage_done")


def planner_due(t: Task, tasks: Tasks, **kw: Any) -> Optional[Work]:
    """What the planner should do on ``t`` now (coordinator_due, the planner's share)."""
    due = coordinator_due(t, tasks, **kw)
    return due[1] if due and due[0] == PLANNER else None


# -- what a role does next -------------------------------------------------------------

def _task_work(t: Task, role: str, *, reviewer_enabled: bool = True, now: Optional[float] = None,
               alive: Alive = pid_alive) -> Optional[Work]:
    """The work ``role`` would do on a task that is not a parent, ignoring active runs and
    retry limits: its one run on a plan step, else its part of the turn loop."""
    if t["status"] != "EXPLORING":
        return None
    if is_step(t):
        if role != worker_role(t) or step_report(t):
            return None
        return {"kind": "step", "entry": None}
    orphan = orphaned_turn(t, now, alive)
    if orphan is not None:
        return {"kind": "finish", "entry": orphan[1]} if orphan[0] == role else None
    if role == REVIEWER:
        if not reviewer_enabled:
            return None
        rec = reviewer_due(t)
        return {"kind": "review", "entry": rec} if rec else None
    if role == worker_role(t):
        return {"kind": "turn", "entry": None} if worker_due(t, reviewer_enabled) else None
    return None


def next_work(t: Task, role: str, *, reviewer_enabled: bool = True, now: Optional[float] = None,
              alive: Alive = pid_alive, tasks: Optional[Tasks] = None,
              max_attempts: int = DEFAULT_MAX_ATTEMPTS, manager_enabled: bool = True) -> Optional[Work]:
    """What ``role`` would do on this task now, ignoring active runs and retry limits.

    An auto parent is only ever the planner's or the manager's, and only with ``tasks``
    given. A plan step whose parent has spent its cost cap gets no new work."""
    if t["status"] != "EXPLORING":
        return None
    if is_parent(t):
        if role not in (PLANNER, MANAGER) or tasks is None:
            return None
        due = coordinator_due(t, tasks, max_attempts=max_attempts, manager_enabled=manager_enabled,
                              now=now, alive=alive)
        return due[1] if due and due[0] == role else None
    if role in (PLANNER, MANAGER):
        return None
    parent = _parent_of(t, tasks)
    if parent is not None and plan_status(parent, tasks)["over_budget"]:
        return None
    return _task_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive)


def open_work(t: Task, role: str, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS, reviewer_enabled: bool = True,
              now: Optional[float] = None, alive: Alive = pid_alive,
              tasks: Optional[Tasks] = None, auto_only: bool = False,
              manager_enabled: bool = True) -> Optional[Work]:
    """The work ``role`` should start now, or None when the task is not open for it.
    ``auto_only``: only tasks tagged ``auto`` (what the dispatcher asks)."""
    if auto_only and not is_auto(t):
        return None
    if active_runs(t["entries"], now, alive):
        return None
    work = next_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive, tasks=tasks,
                     max_attempts=max_attempts, manager_enabled=manager_enabled)
    if work is None or attempts_since_progress(t["entries"], role) >= max_attempts:
        return None
    return work


def is_open_for_role(t: Task, role: str, **kw: Any) -> bool:
    return open_work(t, role, **kw) is not None
