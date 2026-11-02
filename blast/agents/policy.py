"""Which role should take the next turn on a task, derived from the board alone.

A task is *open* for role R when (design: docs/design/blackboard-events.md §3):

1. it is EXPLORING and no agent run of any role is active on it (turns within a
   task are sequential);
2. R is eligible for the next piece of work:
   - at an open turn boundary (no action awaiting its decider check, not halted,
     budget left), the reviewer is due when the latest finished turn was someone
     else's PROPOSE or SPIKE_RESULT; the worker is due otherwise. The worker is
     ``explorer`` for a task a person declared without --auto;
   - mid-turn, only if a run wrote the turn's action (or a STOP) and then ended
     without closing the turn: the role of that run comes back to finish it. A
     turn written by an interactive session is never touched;
3. R has fewer than ``max_attempts`` runs since the task's last domain entry.

Automation only touches tasks tagged ``auto``: the dispatcher calls open_work with
``auto_only=True``; a round started by hand on a named task does not.

Planned tasks (docs/design/planner.md §0) follow their own rules:

- an *auto* task is open only for the planner or the manager, when its plan needs a
  decision (coordinator_due): the manager for the bookkeeping (a stage reported),
  the planner for plans, escalations, failures, and replies;
- the dispatcher starts one step run at a time on the parent task: the next
  unstarted step of the current stage, as a plain "step" work item whose role,
  model and target come from the PLAN entry. The run writes STEP_START, does the
  work, and ends with REPORT on the parent task;
- a step whose run exits without a REPORT is retried; after max_attempts it is
  recorded as BLOCKED and the planner is called.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..core.plans import (
    BLOCKED, CLOSED, REPORT, STEP_START,
    is_auto, is_parent, plan_state, plan_status,
)
from ..core.runs import (
    TURN_ACTIONS,
    Alive,
    active_runs,
    attempts_since_progress,
    pair_runs,
    pid_alive,
    run_is_active,
)
from .limits import DEFAULT_MAX_ATTEMPTS

REVIEWER = "reviewer"
EXPLORER = "explorer"
IMPLEMENTER = "implementer"
PLANNER = "planner"
MANAGER = "manager"

# Runs of one role per piece of work (since the task's last domain entry) before it waits for the
# board to move. Capacity errors (billing, 5-hour/rate limit) do not count: see runs.attempts_since_progress.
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


# -- planned tasks (steps-on-parent model) ---------------------------------------------

def _step_attempts(entries: List[Dict[str, Any]], step_id: str,
                   plan_entry: Optional[str] = None) -> int:
    """Number of runs for this plan step, falling back to STEP_START on legacy boards."""
    starts = [e for e in entries if e.get("action") == "AGENT_STARTED" and e.get("step") == step_id
              and (plan_entry is None or e.get("plan_entry") in (None, plan_entry))]
    if starts:
        return len(starts)
    return sum(1 for e in entries if e.get("action") == STEP_START and e.get("step") == step_id
               and (plan_entry is None or e.get("plan_entry") in (None, plan_entry)))


def step_failed(t: Task, step_id: str, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                now: Optional[float] = None, alive: Alive = pid_alive) -> bool:
    """True when a step has been started but has no REPORT and no active run, and has
    used up its retry budget."""
    entries = t.get("entries") or []
    ps = plan_state(entries)
    plan_entry = ps.plan["entry_id"] if ps is not None else None
    if any(e.get("action") == REPORT and e.get("step") == step_id
           and (plan_entry is None or e.get("plan_entry") in (None, plan_entry)) for e in entries):
        return False
    if any(e.get("action") == BLOCKED and e.get("step") == step_id
           and (plan_entry is None or e.get("plan_entry") in (None, plan_entry)) for e in entries):
        return False
    if active_runs(entries, now, alive, step_id=step_id, plan_entry=plan_entry):
        return False
    return _step_attempts(entries, step_id, plan_entry) >= max_attempts


def coordinator_due(t: Task, tasks: Tasks, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                    manager_enabled: bool = True,
                    available_roles: Optional[Any] = None,
                    now: Optional[float] = None, alive: Alive = pid_alive) -> Optional[Tuple[str, Work]]:
    """(role, work) for whoever should decide on auto parent ``t`` now, ignoring active
    runs on the parent and its retry limit (open_work applies those), or None while its
    steps work or it waits for a person.

    The manager does the bookkeeping:

      check        every step of the stage reported, the plan has a next stage, cost cap not reached
      stage_done   every step of the last stage reported: done, or escalate when the target is not met

    If the manager is not running or its own runs failed, the planner takes these over.
    The planner does the analysis:

      plan         no plan yet
      escalated    the manager handed the stage over (its PLAN is ``entry``)
      reply        a person answered the planner's question
      failed       step(s) exhausted retries: block them, replan

    ``available_roles``: the set of roles that have a running agent. Unstarted steps
    whose role is not in this set are treated as unstartable — if *all* unstarted steps
    in the current stage are unstartable, the planner is called to ask a person.
    """
    if not is_parent(t) or t["status"] != "EXPLORING":
        return None
    ps = plan_status(t)
    base = {"entry": ps["latest"], "status": ps}
    dec = ps["decision"]

    # A step run is active on the parent: wait for it to finish.
    if active_runs(t["entries"], now, alive):
        return None

    def transact(kind: str) -> Tuple[str, Work]:
        """Bookkeeping decisions are the manager's; the planner takes them when it is not running
        or its own runs failed. When the planner takes over a 'check' (next-stage) situation,
        it treats it as 'stage_done' — same analysis, it decides next/done/give_up."""
        if manager_enabled and attempts_since_progress(t["entries"], MANAGER) < max_attempts:
            return MANAGER, {**base, "kind": kind}
        planner_kind = "stage_done" if kind == "check" else kind
        return PLANNER, {**base, "kind": planner_kind}

    if dec is None:
        return PLANNER, {**base, "kind": "plan"}
    if dec in ("done", "give_up"):
        return transact("finish")
    if dec == "ask":
        return (PLANNER, {**base, "kind": "reply"}) if ps["replied"] else None
    if dec == "escalate":
        return PLANNER, {**base, "kind": "escalated"}
    if ps["over_budget"] and (ps["waiting"] or ps["unstarted"]):
        return transact("over_budget")
    if ps["plan"] is None or ps["stage_index"] is None:
        return PLANNER, {**base, "kind": "plan"}

    # Unstarted steps are still pending (dispatcher will start them): wait.
    # Steps whose role has no available agent are handled by the dispatcher directly.
    if ps["unstarted"]:
        return None

    # Check if any waiting (started) step has failed (no REPORT, retries exhausted)
    failed = [sid for sid in ps["waiting"]
               if step_failed(t, sid, max_attempts=max_attempts, now=now, alive=alive)]

    # Steps still running or due (started but not done, and not failed)
    if len(failed) < len(ps["waiting"]):
        return None  # some steps still running or due for retry

    if failed:
        if (manager_enabled and attempts_since_progress(t["entries"], MANAGER) < max_attempts):
            return MANAGER, {**base, "kind": "failed", "failed": failed}
        return PLANNER, {**base, "kind": "failed", "failed": failed}

    # All reported or blocked — decide
    if not ps["reported"] and not ps["blocked"]:
        return PLANNER, {**base, "kind": "plan"}  # nothing done at all: replan
    if not ps["reported"] and ps["blocked"]:
        # All steps blocked: manager handles it (escalates to planner if needed)
        if manager_enabled and attempts_since_progress(t["entries"], MANAGER) < max_attempts:
            return MANAGER, {**base, "kind": "failed", "failed": ps["blocked"]}
        return PLANNER, {**base, "kind": "failed", "failed": ps["blocked"]}

    if ps["has_next_stage"] and not ps["over_budget"]:
        return transact("check")
    return transact("stage_done")


def planner_due(t: Task, tasks: Tasks, **kw: Any) -> Optional[Work]:
    """What the planner should do on ``t`` now (coordinator_due, the planner's share)."""
    due = coordinator_due(t, tasks, **kw)
    return due[1] if due and due[0] == PLANNER else None


# -- step work -------------------------------------------------------------------------

def step_work_due(t: Task, role: str, *, available_roles: Optional[Any] = None,
                  now: Optional[float] = None, alive: Alive = pid_alive,
                  reserved_steps: Optional[Any] = None) -> Optional[Work]:
    """The next step that ``role`` should run on auto parent ``t``, or None.

    Returns a work dict with kind="step" and the step spec (from the plan) when:
    - no run is active for this particular step, AND
    - there is either: (a) an unstarted step whose role matches, OR
      (b) a started-but-unreported step whose role matches (for retry).

    ``available_roles``: steps whose role has no running
    agent are invisible to the dispatcher.
    """
    if not is_parent(t) or t["status"] != "EXPLORING":
        return None
    entries = t.get("entries") or []
    reserved = set(reserved_steps or ())
    # First: check if there's a started-but-unreported step for this role (retry case)
    ps = plan_state(entries)
    if ps is not None:
        for sid in ps.stage_ids("running"):  # started but unreported
            step_state = ps.steps[sid]
            if (sid not in reserved and step_state.step.get("role") == role
                    and not active_runs(entries, now, alive, step_id=sid,
                                        plan_entry=ps.plan["entry_id"])):
                return {"kind": "step", "step": step_state.step, "entry": None,
                        "plan_entry": ps.plan["entry_id"]}
    # Second: next unstarted step visible to this role
    if ps is None:
        return None
    roles = set(available_roles) if available_roles is not None else None
    for step_state in ps.stage:
        sid = step_state.step["id"]
        if (step_state.status == "unstarted" and sid not in reserved
                and step_state.step.get("role") == role
                and (roles is None or role in roles)
                and not active_runs(entries, now, alive, step_id=sid,
                                    plan_entry=ps.plan["entry_id"])):
            return {"kind": "step", "step": step_state.step, "entry": None,
                    "plan_entry": ps.plan["entry_id"]}
    return None


# -- what a role does next -------------------------------------------------------------

def _task_work(t: Task, role: str, *, reviewer_enabled: bool = True, now: Optional[float] = None,
               alive: Alive = pid_alive) -> Optional[Work]:
    """The work ``role`` would do on a task that is not a parent (no auto tag), ignoring
    active runs and retry limits: its part of the turn loop."""
    if t["status"] != "EXPLORING":
        return None
    orphan = orphaned_turn(t, now, alive)
    if orphan is not None:
        return {"kind": "finish", "entry": orphan[1]} if orphan[0] == role else None
    if role == REVIEWER:
        if not reviewer_enabled:
            return None
        rec = reviewer_due(t)
        return {"kind": "review", "entry": rec} if rec else None
    # Explorer is the worker for non-auto tasks; implementer/planner/manager don't take turns here.
    if role == EXPLORER:
        return {"kind": "turn", "entry": None} if worker_due(t, reviewer_enabled) else None
    return None


def next_work(t: Task, role: str, *, reviewer_enabled: bool = True, now: Optional[float] = None,
              alive: Alive = pid_alive, tasks: Optional[Tasks] = None,
              available_roles: Optional[Any] = None,
              max_attempts: int = DEFAULT_MAX_ATTEMPTS, manager_enabled: bool = True,
              reserved_steps: Optional[Any] = None) -> Optional[Work]:
    """What ``role`` would do on this task now, ignoring active runs and retry limits.

    An auto task is for the planner/manager (coordinator work) or a step worker (step work).
    A non-auto task follows the turn loop."""
    if t["status"] != "EXPLORING":
        return None
    if is_parent(t):
        if tasks is None:
            return None
        if role in (PLANNER, MANAGER):
            due = coordinator_due(t, tasks, max_attempts=max_attempts, manager_enabled=manager_enabled,
                                  available_roles=available_roles, now=now, alive=alive)
            return due[1] if due and due[0] == role else None
        # Worker role: check for a step to run
        return step_work_due(t, role, available_roles=available_roles, now=now, alive=alive,
                             reserved_steps=reserved_steps)
    if role in (PLANNER, MANAGER):
        return None
    return _task_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive)


def open_work(t: Task, role: str, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS, reviewer_enabled: bool = True,
              now: Optional[float] = None, alive: Alive = pid_alive,
              tasks: Optional[Tasks] = None, auto_only: bool = False,
              available_roles: Optional[Any] = None,
              manager_enabled: bool = True, reserved_steps: Optional[Any] = None) -> Optional[Work]:
    """The work ``role`` should start now, or None when the task is not open for it.
    ``auto_only``: only tasks tagged ``auto`` (what the dispatcher asks)."""
    if auto_only and not is_auto(t):
        return None
    if active_runs(t["entries"], now, alive) and not is_parent(t):
        return None
    work = next_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive, tasks=tasks,
                     available_roles=available_roles, max_attempts=max_attempts,
                     manager_enabled=manager_enabled, reserved_steps=reserved_steps)
    if work is None:
        return None
    # For step work on parent tasks, retry limit is tracked per step, not per parent task.
    if work.get("kind") == "step":
        step_id = (work.get("step") or {}).get("id") or ""
        plan_entry = work.get("plan_entry")
        if step_id and _step_attempts(t["entries"], step_id, plan_entry) >= max_attempts:
            return None
        return work
    if attempts_since_progress(t["entries"], role) >= max_attempts:
        return None
    return work


def is_open_for_role(t: Task, role: str, **kw: Any) -> bool:
    return open_work(t, role, **kw) is not None
