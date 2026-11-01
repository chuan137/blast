"""Planner plans on the blackboard: validating a PLAN and folding a parent's progress.

Agents only work on tasks tagged ``auto`` (AUTO_TAG); removing the tag pauses them, adding
it back resumes. A task a person tags ``auto`` (``declare --auto``) is a *parent*. The
planner is the only role that moves it forward; every other role does work and writes
it down. Design: docs/design/planner.md.

- A PLAN record carries one decision. The planner writes ``plan`` (stages of steps),
  ``done``, ``give_up`` or ``ask``; at the end of a stage the manager (a small model) writes
  ``next`` (start the plan's next stage) or ``escalate`` (hand the stage to the planner),
  and the planner may write ``next`` too.
- Stages run one after another; the steps of a stage run in parallel, each as a child
  task (its DECLARE_TASK carries a ``plan`` link back to the parent).
- A step is one run of its role (``explorer``, ``implementer``, ``reviewer``). The run
  writes what it finds and ends with a REPORT that carries a handoff doc. A step takes
  no decider checks and does not close itself.
- A decision that moves on (``plan``, ``next``, ``done``, ``give_up``) accepts every
  reported step of the stage: they are closed RESOLVED in the same write. A step the
  planner rejects, or one that failed without a report, it closes ABANDONED first.

This module holds the pure parts: the schema, the limits, and plan_status(), which
everything that decides what happens next (the engine, the policy, the CLI, the
dashboard) reads. It never touches files.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .errors import PlanRejected

PLAN = "PLAN"
REPORT = "REPORT"
AUTO_TAG = "auto"
HUMAN_REPLY = "HUMAN_REPLY"
PLAN_ACTIONS = (PLAN, REPORT, HUMAN_REPLY)

DECISIONS = ("plan", "next", "escalate", "done", "give_up", "ask")
MOVES_ON = ("plan", "next", "done", "give_up")  # decisions that accept the stage's reports
CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")
DEFAULT_PLANNER_AUTHOR = "claude-planner"
DEFAULT_MANAGER_AUTHOR = "claude-manager"
# Who may write which decision, and close a plan step.
DECISIONS_BY_AUTHOR = {
    DEFAULT_PLANNER_AUTHOR: ("plan", "next", "done", "give_up", "ask"),
    DEFAULT_MANAGER_AUTHOR: ("next", "escalate", "done", "give_up"),
    "human": ("plan", "next", "done", "give_up", "ask"),
}
STEP_CLOSERS = (DEFAULT_PLANNER_AUTHOR, DEFAULT_MANAGER_AUTHOR, "human")
DEFAULT_MAX_COST_USD = 5.0

_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class StepRole:
    """A role a plan step may name: which models it may run on, and whether it writes."""
    models: Tuple[str, ...]
    writes: bool  # implementer writes the working tree; explorer and reviewer must not


DEFAULT_STEP_ROLES: Dict[str, StepRole] = {
    "explorer": StepRole(models=("haiku", "sonnet", "opus"), writes=False),
    "implementer": StepRole(models=("sonnet", "opus"), writes=True),
    "reviewer": StepRole(models=("haiku", "sonnet", "opus"), writes=False),
}


@dataclass(frozen=True)
class PlanLimits:
    max_stages: int = 4
    max_steps_per_stage: int = 4
    max_writes_per_stage: int = 1  # no worktree isolation yet: two writers would clobber one tree
    max_plans: int = 8             # `plan` decisions per task; next/escalate/ask don't count
    roles: Dict[str, StepRole] = field(default_factory=lambda: dict(DEFAULT_STEP_ROLES))


DEFAULT_LIMITS = PlanLimits()

# Set by the server for its planner runs: the step roles it actually runs (comma-separated),
# so the CLI refuses a step no worker would ever pick up, exactly as the prompt says.
PLAN_ROLES_ENV = "BLAST_PLAN_ROLES"


def limits_for_roles(names: Optional[Iterable[str]], base: PlanLimits = DEFAULT_LIMITS) -> PlanLimits:
    """``base`` with only the step roles in ``names`` (unknown names are ignored).
    None keeps every role."""
    if names is None:
        return base
    wanted = [n.strip() for n in names if n and n.strip()]
    return replace(base, roles={k: v for k, v in base.roles.items() if k in wanted})


def limits_from_env(env: Optional[Mapping[str, str]] = None, base: PlanLimits = DEFAULT_LIMITS) -> PlanLimits:
    env = os.environ if env is None else env
    raw = env.get(PLAN_ROLES_ENV)
    return base if raw is None else limits_for_roles(raw.split(","), base)


# -- schema -------------------------------------------------------------------------

def _req_str(obj: Dict[str, Any], key: str, where: str) -> str:
    v = obj.get(key)
    if not isinstance(v, str) or not v.strip():
        raise PlanRejected(f"{where}: {key!r} must be a non-empty string")
    return v.strip()


def _norm_step(raw: Any, where: str, limits: PlanLimits) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise PlanRejected(f"{where}: a step must be an object")
    sid = _req_str(raw, "id", where)
    if not _ID.match(sid):
        raise PlanRejected(f"{where}: step id {sid!r} must be lowercase letters, digits, '-' or '_'")
    where = f"step {sid}"
    unknown = set(raw) - {"id", "role", "model", "title", "target", "success", "writes", "auto", "inputs"}
    if unknown:
        raise PlanRejected(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
    role = _req_str(raw, "role", where)
    spec = limits.roles.get(role)
    if spec is None:
        raise PlanRejected(f"{where}: role {role!r} is not available "
                           f"(roles: {', '.join(sorted(limits.roles)) or 'none'})")
    model = raw.get("model")
    if model is not None and model not in spec.models:
        raise PlanRejected(f"{where}: role {role} cannot run on model {model!r} (allowed: {', '.join(spec.models)})")
    writes = raw.get("writes", spec.writes)
    if not isinstance(writes, bool):
        raise PlanRejected(f"{where}: 'writes' must be true or false")
    if writes and not spec.writes:
        raise PlanRejected(f"{where}: role {role} does not write files; use a writing role such as implementer")
    auto = raw.get("auto", True)
    if not isinstance(auto, bool):
        raise PlanRejected(f"{where}: 'auto' must be true or false")
    inputs = raw.get("inputs") or []
    if not isinstance(inputs, list) or not all(isinstance(i, str) and i.strip() for i in inputs):
        raise PlanRejected(f"{where}: 'inputs' must be a list of non-empty strings")
    success = raw.get("success") or ""
    if not isinstance(success, str):
        raise PlanRejected(f"{where}: 'success' must be a string")
    return {
        "id": sid, "role": role, "model": model,
        "title": _req_str(raw, "title", where), "target": _req_str(raw, "target", where),
        "success": success.strip(), "writes": writes, "auto": auto,
        "inputs": [i.strip() for i in inputs],
    }


def normalize_stages(raw: Any, limits: PlanLimits = DEFAULT_LIMITS) -> List[Dict[str, Any]]:
    """Validate a plan's ``stages`` and fill in defaults. Raises PlanRejected naming the
    first problem, so the planner can fix it and write again.

    An input that names a step must name a step of an *earlier* stage of the same plan;
    any other input is checked against the board by the engine."""
    if not isinstance(raw, list) or not raw:
        raise PlanRejected("a plan needs at least one stage")
    if len(raw) > limits.max_stages:
        raise PlanRejected(f"a plan has at most {limits.max_stages} stages, got {len(raw)}")
    stages: List[Dict[str, Any]] = []
    stage_ids, step_ids_ = set(), set()
    for i, rs in enumerate(raw):
        where = f"stage {i + 1}"
        if not isinstance(rs, dict):
            raise PlanRejected(f"{where}: a stage must be an object")
        if not rs.get("id"):  # ids are bookkeeping: number them when the planner leaves them out
            rs = {**rs, "id": f"s{i + 1}"}
        stid = _req_str(rs, "id", where)
        if not _ID.match(stid):
            raise PlanRejected(f"{where}: stage id {stid!r} must be lowercase letters, digits, '-' or '_'")
        if stid in stage_ids or stid in step_ids_:
            raise PlanRejected(f"{where}: id {stid!r} is used twice")
        unknown = set(rs) - {"id", "steps"}
        if unknown:
            raise PlanRejected(f"stage {stid}: unknown field(s) {', '.join(sorted(unknown))}")
        steps_raw = rs.get("steps")
        if not isinstance(steps_raw, list) or not steps_raw:
            raise PlanRejected(f"stage {stid}: needs at least one step")
        if len(steps_raw) > limits.max_steps_per_stage:
            raise PlanRejected(f"stage {stid}: at most {limits.max_steps_per_stage} steps, got {len(steps_raw)}")
        earlier = set(step_ids_)
        steps = []
        for j, s in enumerate(steps_raw):
            if isinstance(s, dict) and not s.get("id"):
                n = len(step_ids_) + 1
                while f"step{n}" in step_ids_ or f"step{n}" in stage_ids:
                    n += 1
                s = {**s, "id": f"step{n}"}
            step = _norm_step(s, f"stage {stid} step {j + 1}", limits)
            if step["id"] in step_ids_ or step["id"] in stage_ids or step["id"] == stid:
                raise PlanRejected(f"step {step['id']}: id is used twice")
            step_ids_.add(step["id"])
            steps.append(step)
        for step in steps:
            for inp in step["inputs"]:
                if inp in step_ids_ and inp not in earlier:
                    raise PlanRejected(f"step {step['id']}: input {inp!r} is not in an earlier stage")
        writers = sum(1 for s in steps if s["writes"])
        if writers > limits.max_writes_per_stage:
            raise PlanRejected(
                f"stage {stid}: at most {limits.max_writes_per_stage} writing step(s) per stage "
                f"(they share one working tree), got {writers}")
        stage_ids.add(stid)
        stages.append({"id": stid, "steps": steps})
    return stages


def step_ids(plan: Dict[str, Any]) -> Dict[str, int]:
    """{step id: stage index} for a PLAN record."""
    return {s["id"]: i for i, st in enumerate(plan.get("stages") or []) for s in st["steps"]}


# -- progress -----------------------------------------------------------------------

def is_auto(t: Dict[str, Any]) -> bool:
    """Agents may work on this task: it carries the ``auto`` tag."""
    return bool(t.get("auto"))


def is_parent(t: Dict[str, Any]) -> bool:
    """An auto task a person declared (not a plan step): the planner's."""
    return is_auto(t) and not t.get("plan_link")


def is_step(t: Dict[str, Any]) -> bool:
    return bool(t.get("plan_link"))


def step_report(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The REPORT that ended a step, or None."""
    return next((r for r in reversed(t.get("entries") or []) if r.get("action") == REPORT), None)


def run_cost(entries: List[Dict[str, Any]]) -> float:
    total = 0.0
    for r in entries:
        if r.get("action") == "AGENT_FINISHED":
            c = r.get("cost_usd")
            if isinstance(c, (int, float)) and not isinstance(c, bool):
                total += float(c)
    return total


def plan_status(parent: Dict[str, Any], tasks: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Where a parent task stands, from its board state and its children's.

    Returns:
      latest          the latest PLAN record (any decision), or None
      decision        its decision, or None
      plan            the plan being run: the latest PLAN with decision ``plan``, or None
      stage_index     the stage of that plan started last, or None
      children        {step id: child task id} for that plan's started steps
      stage_children  [child task id] of that stage
      open_children   [child task id] of the parent (any plan) still EXPLORING
      reported        [child task id] of the stage with a REPORT, still open
      waiting         [child task id] of the stage still open without a report
                      (running, due, or failed: the policy tells those apart)
      stage_reported  every step of the stage has reported or is closed
      has_next_stage  the plan has a stage after the current one
      cost_usd        runs on the parent and all its children
      max_cost_usd    the parent's cap
      over_budget     cost_usd >= max_cost_usd
      awaiting_reply  the latest PLAN asks and no HUMAN_REPLY came after it
      replied         the latest PLAN asks and a HUMAN_REPLY came after it
      plans           number of ``plan`` decisions (what max_plans counts)
    """
    pid = parent["task"]
    kids = [t for t in tasks.values() if (t.get("plan_link") or {}).get("parent") == pid]
    records = [r for r in parent["entries"] if r.get("action") == PLAN]
    latest = records[-1] if records else None
    plans = [r for r in records if r.get("decision") == "plan"]
    plan = plans[-1] if plans else None
    cost = run_cost(parent["entries"]) + sum(run_cost(k["entries"]) for k in kids)
    cap = parent.get("max_cost_usd")
    cap = float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) else DEFAULT_MAX_COST_USD
    out: Dict[str, Any] = {
        "latest": latest, "decision": latest.get("decision") if latest else None, "plan": plan,
        "stage_index": None, "children": {}, "stage_children": [],
        "open_children": [k["task"] for k in kids if k["status"] not in CLOSED],
        "reported": [], "waiting": [], "stage_reported": False, "has_next_stage": False,
        "cost_usd": round(cost, 6), "max_cost_usd": cap, "over_budget": cost >= cap,
        "awaiting_reply": False, "replied": False, "plans": len(plans),
    }
    if latest is not None and latest.get("decision") == "ask":
        idx = next(i for i, r in enumerate(parent["entries"]) if r is latest)
        replied = any(r.get("action") == HUMAN_REPLY for r in parent["entries"][idx + 1:])
        out["replied"], out["awaiting_reply"] = replied, not replied
    if plan is None:
        return out
    pe = plan.get("entry_id")
    mine = [k for k in kids if k["plan_link"].get("plan_entry") == pe]
    out["children"] = {k["plan_link"].get("step"): k["task"] for k in mine}
    if not mine:
        return out
    si = max(k["plan_link"].get("stage_index", 0) for k in mine)
    stage_kids = [k for k in mine if k["plan_link"].get("stage_index", 0) == si]
    out["stage_index"] = si
    out["stage_children"] = [k["task"] for k in stage_kids]
    open_kids = [k for k in stage_kids if k["status"] not in CLOSED]
    out["reported"] = [k["task"] for k in open_kids if step_report(k)]
    out["waiting"] = [k["task"] for k in open_kids if not step_report(k)]
    out["stage_reported"] = not out["waiting"]
    out["has_next_stage"] = si + 1 < len(plan.get("stages") or [])
    return out


__all__ = [
    "AUTO_TAG", "CLOSED", "DECISIONS", "DECISIONS_BY_AUTHOR", "DEFAULT_LIMITS", "DEFAULT_MANAGER_AUTHOR",
    "DEFAULT_MAX_COST_USD", "DEFAULT_PLANNER_AUTHOR", "DEFAULT_STEP_ROLES", "HUMAN_REPLY", "MOVES_ON", "PLAN",
    "PLAN_ACTIONS", "PLAN_ROLES_ENV", "PlanLimits", "REPORT", "STEP_CLOSERS", "StepRole", "is_auto", "is_parent",
    "is_step", "limits_for_roles", "limits_from_env", "normalize_stages", "plan_status", "run_cost", "step_ids",
    "step_report",
]
