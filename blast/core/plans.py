"""Planner plans on the blackboard: validating a PLAN and folding a parent's progress.

Agents only work on tasks tagged ``auto`` (AUTO_TAG); removing the tag pauses them, adding
it back resumes. A task a person tags ``auto`` (``declare --auto``) is a *parent*: only the
planner works on it. Each PLAN
record carries one decision (``plan`` | ``done`` | ``give_up`` | ``ask``). A ``plan``
lists stages, run one after another; a stage lists steps, run in parallel, and each
step becomes an ordinary child task (its DECLARE_TASK carries a ``plan`` link back to
the parent). A stage marked ``then: continue`` hands over to the next stage as soon as
all its children are RESOLVED; ``then: replan`` (and the last stage) hands back to the
planner. Design: docs/design/planner.md.

This module holds the pure parts: the schema, the limits, and plan_status(), which
everything that decides what happens next (the engine's stage advance, the policy,
the dashboard) reads. It never touches files.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .errors import PlanRejected

PLAN = "PLAN"
AUTO_TAG = "auto"
HUMAN_REPLY = "HUMAN_REPLY"
PLAN_ACTIONS = (PLAN, HUMAN_REPLY)

DECISIONS = ("plan", "done", "give_up", "ask")
THEN = ("continue", "replan")
CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")
DEFAULT_PLANNER_AUTHOR = "claude-planner"
DEFAULT_MAX_COST_USD = 5.0

_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class StepRole:
    """A role a plan step may name: which models it may run on, and whether it writes."""
    models: Tuple[str, ...]
    writes: bool  # implementer writes the working tree; explorer must not


DEFAULT_STEP_ROLES: Dict[str, StepRole] = {
    "explorer": StepRole(models=("haiku", "sonnet", "opus"), writes=False),
    "implementer": StepRole(models=("sonnet", "opus"), writes=True),
}


@dataclass(frozen=True)
class PlanLimits:
    max_stages: int = 4
    max_steps_per_stage: int = 4
    max_budget_turns: int = 6
    default_budget_turns: int = 3
    max_writes_per_stage: int = 1  # no worktree isolation yet: two writers would clobber one tree
    max_plans: int = 8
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
    budget = raw.get("budget_turns", limits.default_budget_turns)
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= limits.max_budget_turns:
        raise PlanRejected(f"{where}: 'budget_turns' must be an integer from 1 to {limits.max_budget_turns}")
    review = raw.get("review", True)
    if not isinstance(review, bool):
        raise PlanRejected(f"{where}: 'review' must be true or false")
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
        "success": success.strip(), "budget_turns": budget, "review": review, "writes": writes,
        "auto": auto, "inputs": [i.strip() for i in inputs],
    }


def normalize_stages(raw: Any, limits: PlanLimits = DEFAULT_LIMITS) -> List[Dict[str, Any]]:
    """Validate a plan's ``stages`` and fill in defaults. Raises PlanRejected naming the
    first problem, so the planner can fix it and write again.

    An input that names a step must name a step of an *earlier* stage of the same plan;
    any other input is checked against the board by the engine (resolve_input)."""
    if not isinstance(raw, list) or not raw:
        raise PlanRejected("a plan needs at least one stage")
    if len(raw) > limits.max_stages:
        raise PlanRejected(f"a plan has at most {limits.max_stages} stages, got {len(raw)}")
    stages: List[Dict[str, Any]] = []
    stage_ids, step_ids = set(), set()
    for i, rs in enumerate(raw):
        where = f"stage {i + 1}"
        if not isinstance(rs, dict):
            raise PlanRejected(f"{where}: a stage must be an object")
        stid = _req_str(rs, "id", where)
        if not _ID.match(stid):
            raise PlanRejected(f"{where}: stage id {stid!r} must be lowercase letters, digits, '-' or '_'")
        if stid in stage_ids or stid in step_ids:
            raise PlanRejected(f"{where}: id {stid!r} is used twice")
        then = rs.get("then", "replan")
        if then not in THEN:
            raise PlanRejected(f"stage {stid}: 'then' must be 'continue' or 'replan'")
        steps_raw = rs.get("steps")
        if not isinstance(steps_raw, list) or not steps_raw:
            raise PlanRejected(f"stage {stid}: needs at least one step")
        if len(steps_raw) > limits.max_steps_per_stage:
            raise PlanRejected(f"stage {stid}: at most {limits.max_steps_per_stage} steps, got {len(steps_raw)}")
        earlier = set(step_ids)
        steps = []
        for j, s in enumerate(steps_raw):
            step = _norm_step(s, f"stage {stid} step {j + 1}", limits)
            if step["id"] in step_ids or step["id"] in stage_ids or step["id"] == stid:
                raise PlanRejected(f"step {step['id']}: id is used twice")
            step_ids.add(step["id"])
            steps.append(step)
        for step in steps:
            for inp in step["inputs"]:
                if inp in step_ids and inp not in earlier:
                    raise PlanRejected(f"step {step['id']}: input {inp!r} is not in an earlier stage")
        writers = sum(1 for s in steps if s["writes"])
        if writers > limits.max_writes_per_stage:
            raise PlanRejected(
                f"stage {stid}: at most {limits.max_writes_per_stage} writing step(s) per stage "
                f"(they share one working tree), got {writers}")
        stage_ids.add(stid)
        stages.append({"id": stid, "then": then, "steps": steps})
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
      plan            the latest PLAN record, or None
      decision        its decision, or None
      stage_index     the stage of that plan now running (or last run), or None
      children        {step id: child task id} for the latest plan's materialized steps
      stage_children  [child task id] of the current stage
      open_children   [child task id] of the parent (any plan) still EXPLORING
      stage_closed    every child of the current stage is closed
      stage_resolved  ... and every one is RESOLVED
      next_stage      index of the stage to start next if the current one hands over
                      by itself (then: continue, all RESOLVED, a later stage exists,
                      under the cost cap), else None
      cost_usd        runs on the parent and all its children
      max_cost_usd    the parent's cap
      over_budget     cost_usd >= max_cost_usd
      awaiting_reply  the latest PLAN asks and no HUMAN_REPLY came after it
      replied         the latest PLAN asks and a HUMAN_REPLY came after it
      plans           number of PLAN records
    """
    pid = parent["task"]
    kids = [t for t in tasks.values() if (t.get("plan_link") or {}).get("parent") == pid]
    plans = [r for r in parent["entries"] if r.get("action") == PLAN]
    plan = plans[-1] if plans else None
    cost = run_cost(parent["entries"]) + sum(run_cost(k["entries"]) for k in kids)
    cap = parent.get("max_cost_usd")
    cap = float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) else DEFAULT_MAX_COST_USD
    out: Dict[str, Any] = {
        "plan": plan, "decision": plan.get("decision") if plan else None,
        "stage_index": None, "children": {}, "stage_children": [],
        "open_children": [k["task"] for k in kids if k["status"] not in CLOSED],
        "stage_closed": False, "stage_resolved": False, "next_stage": None,
        "cost_usd": round(cost, 6), "max_cost_usd": cap, "over_budget": cost >= cap,
        "awaiting_reply": False, "replied": False, "plans": len(plans),
    }
    if plan is None:
        return out
    if plan.get("decision") == "ask":
        idx = next(i for i, r in enumerate(parent["entries"]) if r is plan)
        replied = any(r.get("action") == HUMAN_REPLY for r in parent["entries"][idx + 1:])
        out["replied"], out["awaiting_reply"] = replied, not replied
        return out
    if plan.get("decision") != "plan":
        return out

    pe = plan.get("entry_id")
    mine = [k for k in kids if k["plan_link"].get("plan_entry") == pe]
    out["children"] = {k["plan_link"].get("step"): k["task"] for k in mine}
    started = [k["plan_link"].get("stage_index", 0) for k in mine]
    if not started:
        return out
    si = max(started)
    stage_kids = [k for k in mine if k["plan_link"].get("stage_index", 0) == si]
    out["stage_index"] = si
    out["stage_children"] = [k["task"] for k in stage_kids]
    out["stage_closed"] = all(k["status"] in CLOSED for k in stage_kids)
    out["stage_resolved"] = out["stage_closed"] and all(k["status"] == "RESOLVED" for k in stage_kids)
    stages = plan.get("stages") or []
    if (out["stage_resolved"] and si + 1 < len(stages) and stages[si].get("then") == "continue"
            and not out["over_budget"]):
        out["next_stage"] = si + 1
    return out


__all__ = [
    "AUTO_TAG", "CLOSED", "DECISIONS", "DEFAULT_LIMITS", "DEFAULT_MAX_COST_USD", "DEFAULT_PLANNER_AUTHOR",
    "DEFAULT_STEP_ROLES", "HUMAN_REPLY", "PLAN", "PLAN_ACTIONS", "PLAN_ROLES_ENV", "PlanLimits", "StepRole",
    "is_auto", "is_parent", "limits_for_roles", "limits_from_env", "normalize_stages", "plan_status", "run_cost",
    "step_ids",
]
