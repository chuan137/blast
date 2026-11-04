"""Plan schema, validation limits and state derived from board events.

Stages advance through PLAN/next decisions; STEP_START, REPORT and BLOCKED track
steps on the same auto task. ``plan_state`` provides the model and ``plan_status``
the CLI/dashboard view. Scheduling eligibility belongs to agents.policy.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Tuple, TypedDict, cast

from .errors import PlanRejected

PLAN = "PLAN"
REPORT = "REPORT"
STEP_START = "STEP_START"
BLOCKED = "BLOCKED"
AUTO_TAG = "auto"
HUMAN_REPLY = "HUMAN_REPLY"

DECISIONS = ("plan", "next", "escalate", "done", "give_up", "ask")
MOVES_ON = ("plan", "next", "done", "give_up")  # decisions that accept the stage's reports
CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")
DEFAULT_PLANNER_AUTHOR = "claude-planner"
DEFAULT_MANAGER_AUTHOR = "claude-manager"
DEFAULT_HARNESS_AUTHOR = "blast"
# Who may write which decision.
DECISIONS_BY_AUTHOR = {
    DEFAULT_PLANNER_AUTHOR: ("plan", "next", "done", "give_up", "ask"),
    DEFAULT_MANAGER_AUTHOR: ("next", "escalate", "done", "give_up"),
    DEFAULT_HARNESS_AUTHOR: ("ask",),
    "human": ("plan", "next", "done", "give_up", "ask"),
}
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
    unknown = set(raw) - {"id", "role", "model", "title", "target", "success", "writes", "inputs"}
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
    inputs = raw.get("inputs") or []
    if not isinstance(inputs, list) or not all(isinstance(i, str) and i.strip() for i in inputs):
        raise PlanRejected(f"{where}: 'inputs' must be a list of non-empty strings")
    success = raw.get("success") or ""
    if not isinstance(success, str):
        raise PlanRejected(f"{where}: 'success' must be a string")
    return {
        "id": sid, "role": role, "model": model,
        "title": _req_str(raw, "title", where), "target": _req_str(raw, "target", where),
        "success": success.strip(), "writes": writes,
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


# -- data ---------------------------------------------------------------------------

class Step(TypedDict):
    """One step of a stage, as normalize_stages() writes it into a PLAN entry."""
    id: str  # unique within its plan
    role: str
    model: Optional[str]
    title: str
    target: str
    success: str
    writes: bool
    inputs: List[str]


class Stage(TypedDict):
    """Steps that run side by side; the next stage starts when they have all ended."""
    id: str
    steps: List[Step]


class Plan(TypedDict):
    """A PLAN entry with decision ``plan``. Its entry_id is the plan's id."""
    entry_id: str
    decision: str
    stages: List[Stage]


@dataclass
class StepState:
    step: Step
    status: Literal["unstarted", "running", "reported", "blocked"]
    start: Optional[Dict[str, Any]] = None  # its latest STEP_START entry
    end: Optional[Dict[str, Any]] = None    # its REPORT or BLOCKED entry


@dataclass
class PlanState:
    """The plan a task is running, derived from the task's entries by plan_state()."""
    plan: Plan
    stage_index: int
    steps: Dict[str, StepState]  # every step of the plan, by id

    @property
    def stage(self) -> List[StepState]:
        """The steps of the current stage, in plan order."""
        stages = self.plan["stages"]
        if not 0 <= self.stage_index < len(stages):
            return []
        return [self.steps[s["id"]] for s in stages[self.stage_index]["steps"]]

    def stage_ids(self, status: str) -> List[str]:
        return [s.step["id"] for s in self.stage if s.status == status]

    @property
    def stage_done(self) -> bool:
        """Every step of the current stage has a REPORT or a BLOCKED entry."""
        return all(s.status in ("reported", "blocked") for s in self.stage)

    @property
    def has_next_stage(self) -> bool:
        return self.stage_index + 1 < len(self.plan["stages"])


# -- step state on the parent task ---------------------------------------------------

def _step_entry(entries: List[Dict[str, Any]], step_id: str, action: str) -> Optional[Dict[str, Any]]:
    return next((e for e in reversed(entries) if e.get("action") == action and e.get("step") == step_id), None)


def step_report_entry(entries: List[Dict[str, Any]], step_id: str) -> Optional[Dict[str, Any]]:
    """The latest REPORT for a step; callers supply plan-scoped entries if needed."""
    return _step_entry(entries, step_id, REPORT)


def step_blocked_entry(entries: List[Dict[str, Any]], step_id: str) -> Optional[Dict[str, Any]]:
    """The latest BLOCKED for a step; callers supply plan-scoped entries if needed."""
    return _step_entry(entries, step_id, BLOCKED)


def plan_state(entries: List[Dict[str, Any]]) -> Optional[PlanState]:
    """The plan being run on a task with these ``entries`` (its latest ``plan``
    decision), or None when it has none.

    The current stage is the highest stage_index of the plan's STEP_START entries or
    the stage named by its latest ``next`` decision. Only entries of this plan count: STEP_START
    and ``next`` carry ``plan_entry``; a REPORT or BLOCKED without one counts for
    whichever plan has that step id."""
    plan = next((r for r in reversed(entries)
                 if r.get("action") == PLAN and r.get("decision") == "plan"), None)
    if plan is None:
        return None
    eid = plan.get("entry_id")
    events: Dict[str, Dict[str, Dict[str, Any]]] = {STEP_START: {}, REPORT: {}, BLOCKED: {}}
    stage_id = None
    started_stage_index = 0
    for entry in entries:
        if entry.get("plan_entry") not in (None, eid):
            continue
        action, sid = entry.get("action"), entry.get("step")
        if action in (REPORT, BLOCKED) and sid:
            events[action][sid] = entry
        elif entry.get("plan_entry") == eid:
            if action == STEP_START:
                started_stage_index = max(started_stage_index, entry.get("stage_index", 0))
                if sid:
                    events[STEP_START][sid] = entry
            elif action == PLAN and entry.get("decision") == "next":
                stage_id = entry.get("stage")
    next_stage_index = next((i for i, s in enumerate(plan.get("stages") or [])
                             if s.get("id") == stage_id), 0)

    steps: Dict[str, StepState] = {}
    for stage in plan.get("stages") or []:
        for raw in stage.get("steps") or []:
            step, sid = cast(Step, raw), raw["id"]
            start = events[STEP_START].get(sid)
            report, blocked = events[REPORT].get(sid), events[BLOCKED].get(sid)
            if report:
                steps[sid] = StepState(step, "reported", start, report)
            elif blocked:
                steps[sid] = StepState(step, "blocked", start, blocked)
            elif start:
                steps[sid] = StepState(step, "running", start)
            else:
                steps[sid] = StepState(step, "unstarted")
    return PlanState(plan=cast(Plan, plan),
                     stage_index=max(started_stage_index, next_stage_index), steps=steps)


# -- progress -----------------------------------------------------------------------

def is_auto_task(t: Dict[str, Any]) -> bool:
    """Whether this task participates in planner-managed automatic execution."""
    return bool(t.get("auto"))


def run_cost(entries: List[Dict[str, Any]]) -> float:
    total = 0.0
    for r in entries:
        if r.get("action") == "AGENT_FINISHED":
            c = r.get("cost_usd")
            if isinstance(c, (int, float)) and not isinstance(c, bool):
                total += float(c)
    return total


def plan_status(parent: Dict[str, Any]) -> Dict[str, Any]:
    """Where a parent task stands, derived purely from its own entries.

    Returns:
      latest          the latest PLAN record (any decision), or None
      decision        its decision, or None
      plan            the plan being run: the latest PLAN with decision ``plan``, or None
      stage_index     current stage from STEP_START and PLAN/next, or None
      reported        [step id] of the current stage that has a REPORT
      waiting         [step id] of the current stage started but not ended
      unstarted       [step id] of the current stage not started or ended
      blocked         [step id] of the current stage with a BLOCKED entry
      stage_done      every step of the current stage has a REPORT or BLOCKED
      has_next_stage  the plan has a stage after the current one
      cost_usd        runs on the parent task
      max_cost_usd    the parent's cap
      over_budget     cost_usd >= max_cost_usd
      awaiting_reply  the latest PLAN asks and no HUMAN_REPLY came after it
      replied         the latest PLAN asks and a HUMAN_REPLY came after it
      plans           number of ``plan`` decisions (what max_plans counts)
      current_step    last running step in plan order (legacy singular view), or None
    """
    entries = parent.get("entries") or []
    records = [r for r in entries if r.get("action") == PLAN]
    latest = records[-1] if records else None
    ps = plan_state(entries)
    cost = run_cost(entries)
    cap = parent.get("max_cost_usd")
    cap = float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) else DEFAULT_MAX_COST_USD
    out: Dict[str, Any] = {
        "latest": latest, "decision": latest.get("decision") if latest else None,
        "plan": ps.plan if ps is not None else None,
        "stage_index": None,
        "reported": [], "waiting": [], "blocked": [], "unstarted": [],
        "stage_done": False, "has_next_stage": False,
        "cost_usd": round(cost, 6), "max_cost_usd": cap, "over_budget": cost >= cap,
        "awaiting_reply": False, "replied": False,
        "plans": sum(r.get("decision") == "plan" for r in records),
        "current_step": None,
    }
    if latest is not None and latest.get("decision") == "ask":
        idx = next(i for i, r in enumerate(entries) if r is latest)
        replied = any(r.get("action") == HUMAN_REPLY for r in entries[idx + 1:])
        out["replied"], out["awaiting_reply"] = replied, not replied
    if ps is None:
        return out
    running = [s for s in ps.stage if s.status == "running"]
    out.update({
        "stage_index": ps.stage_index, "has_next_stage": ps.has_next_stage, "stage_done": ps.stage_done,
        "reported": ps.stage_ids("reported"), "waiting": ps.stage_ids("running"),
        "blocked": ps.stage_ids("blocked"), "unstarted": ps.stage_ids("unstarted"),
        "current_step": running[-1].step if running else None,
    })
    return out


__all__ = [
    "AUTO_TAG", "BLOCKED", "CLOSED", "DECISIONS", "DECISIONS_BY_AUTHOR", "DEFAULT_LIMITS",
    "DEFAULT_HARNESS_AUTHOR", "DEFAULT_MANAGER_AUTHOR", "DEFAULT_MAX_COST_USD", "DEFAULT_PLANNER_AUTHOR",
    "DEFAULT_STEP_ROLES", "HUMAN_REPLY", "MOVES_ON", "PLAN", "PLAN_ROLES_ENV",
    "Plan", "PlanLimits", "PlanState", "REPORT", "STEP_START", "Stage", "Step", "StepRole", "StepState",
    "is_auto_task", "limits_for_roles", "limits_from_env",
    "normalize_stages", "plan_state", "plan_status", "run_cost",
    "step_blocked_entry", "step_report_entry",
]