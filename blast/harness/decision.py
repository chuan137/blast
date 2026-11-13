"""Pure decisions derived from an auto task's board records: what runs next, and what is blocked.

``next_steps`` says what could run: a run intent for every waiting plan step, or for the planner.
``decide`` is ``next_steps`` followed by the deterministic admission gates of its config (roles,
retry limits, see ``blast.harness.admit``): a denied step becomes a block intent. Neither
inspects process state, reserves capacity, writes board records, or launches agents.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..agents import EXPLORER, PLANNER, REVIEWER
from ..agents.limits import DEFAULT_MAX_ATTEMPTS
from ..agents.runs import Alive, active_runs, pid_alive
from ..core.plans import DEFAULT_STEP_ROLES, is_auto_task, plan_status
from .admit import DENY, Gate, retry_gate, roles_gate, run_gates

SUPPORTED_ROLES = frozenset({PLANNER, *DEFAULT_STEP_ROLES})
DEFAULT_AGENT_ROLES = frozenset({PLANNER, EXPLORER, REVIEWER})

Task = Dict[str, Any]   # one task's state from BlastEngine.get_blackboard_state()
Work = Dict[str, Any]    # {"kind": ..., "entry": record or None, ...}


@dataclass(frozen=True)
class StepRef:
    step_id: str
    plan: str
    stage_id: str
    stage_index: int
    role: str
    model: Optional[str]
    data: Mapping[str, Any]

    def to_work(self) -> Work:
        return {"kind": "step", "step": dict(self.data), "entry": None,
                "plan": self.plan, "stage": self.stage_id,
                "stage_index": self.stage_index}


@dataclass(frozen=True)
class PlannerReason:
    kind: str
    entry: Optional[Mapping[str, Any]]
    failed: Tuple[str, ...] = ()

    def to_work(self) -> Work:
        work: Work = {"kind": self.kind, "entry": self.entry}
        if self.failed:
            work["failed"] = list(self.failed)
        return work


@dataclass(frozen=True)
class RunIntent:
    task: str
    role: str
    model: Optional[str]
    step: Optional[StepRef]
    planner: Optional[PlannerReason]
    basis_id: Optional[str]

    def to_work(self) -> Work:
        if self.step is not None:
            return self.step.to_work()
        if self.planner is not None:
            return self.planner.to_work()
        raise ValueError("run intent must describe a step or planner decision")


@dataclass(frozen=True)
class BlockIntent:
    task: str
    step: StepRef
    reason: str
    basis_id: Optional[str]

    def to_work(self) -> Work:
        return {**self.step.to_work(), "kind": "block", "reason": self.reason}


@dataclass(frozen=True)
class Decision:
    blocks: Tuple[BlockIntent, ...] = ()
    runs: Tuple[RunIntent, ...] = ()


@dataclass(frozen=True)
class DecisionConfig:
    roles: frozenset[str] = SUPPORTED_ROLES
    retry_limits: Mapping[str, int] = field(default_factory=dict)
    max_attempts: int = DEFAULT_MAX_ATTEMPTS


def planner_due(t: Task) -> Optional[PlannerReason]:
    """Return the planner's next business decision, without scheduler/runtime checks.

    Hooks and CLI hints need to know what the planner owes even while its own run is
    active. PID liveness, retry limits, and role subscriptions therefore do not belong
    in this query.
    """
    if not is_auto_task(t) or t["status"] != "EXPLORING":
        return None

    ps = plan_status(t)
    if ps["decision"] == "ask":
        kind = "reply" if ps["replied"] else None
    elif ps["over_budget"] and (ps["waiting"] or ps["unstarted"]):
        kind = "over_budget"
    elif ps["decision"] in ("done", "give_up"):
        kind = "finish"
    elif ps["decision"] == "escalate":
        kind = "escalated"
    elif ps["plan"] is None:
        kind = "plan"
    elif ps["stage_done"]:
        kind = "failed" if ps["blocked"] and not ps["reported"] else "stage_done"
    else:
        kind = None

    if kind is None:
        return None
    return PlannerReason(kind=kind, entry=ps["latest"],
                         failed=tuple(ps["blocked"]) if kind == "failed" else ())


def next_steps(t: Task, *, task_id: Optional[str] = None) -> Decision:
    """What could run next, from board state alone: a run intent for every waiting or unstarted
    step of the current stage, or the planner's when it is due (or has priority). No admission
    checks: roles and retry limits are gates (``blast.harness.admit``)."""
    if not is_auto_task(t) or t["status"] != "EXPLORING":
        return Decision()

    task_id = task_id or t.get("id") or t.get("task") or ""
    ps = plan_status(t)
    if ps["plan"] is not None:
        basis_id = ps["plan"]["id"]
    elif ps["latest"] is not None:
        basis_id = ps["latest"].get("id")
    else:
        basis_id = t.get("created_id")
    steps: List[RunIntent] = []
    plan = ps["plan"]
    if plan is not None and ps["stage_index"] is not None:
        stage = plan["stages"][ps["stage_index"]]
        stage_steps = {step["id"]: step for step in stage["steps"]}
        for step_id in ps["waiting"] + ps["unstarted"]:
            step = stage_steps[step_id]
            ref = StepRef(step_id=step_id, plan=plan["id"],
                          stage_id=stage["id"], stage_index=ps["stage_index"],
                          role=step["role"], model=step.get("model"), data=step)
            steps.append(RunIntent(task_id, step["role"], ref.model, ref, None, basis_id))

    priority_to_planner = (
        ps["decision"] == "ask"
        or (ps["over_budget"] and (ps["waiting"] or ps["unstarted"]))
        or ps["decision"] in ("done", "give_up", "escalate")
        or plan is None
    )
    if not priority_to_planner and steps:
        return Decision(runs=tuple(steps))

    reason = planner_due(t)
    if reason is None:
        return Decision()
    return Decision(runs=(RunIntent(task_id, PLANNER, None, None, reason, basis_id),))


def admit_decision(selected: Decision, t: Task, gates: Sequence[Gate]) -> Decision:
    """Apply ``gates`` to a selection. A denied plan step becomes a block intent and, as before,
    blocks come alone (they change what the planner and the other steps see); a denied
    planner run, or any deferred one, is dropped."""
    blocks: List[BlockIntent] = []
    runs: List[RunIntent] = []
    for intent in selected.runs:
        verdict = run_gates(gates, intent, t)
        if verdict.allowed:
            runs.append(intent)
        elif verdict.kind == DENY and intent.step is not None:
            blocks.append(BlockIntent(intent.task, intent.step, verdict.reason or "denied", intent.basis_id))
    return Decision(blocks=tuple(blocks)) if blocks else Decision(runs=tuple(runs))


def config_gates(config: DecisionConfig) -> Tuple[Gate, ...]:
    """The deterministic gates a ``DecisionConfig`` stands for: retry limits, then roles."""
    return (retry_gate(config.retry_limits, config.max_attempts), roles_gate(config.roles))


def decide(t: Task, config: DecisionConfig = DecisionConfig(), *,
           task_id: Optional[str] = None) -> Decision:
    """Derive intents from board state alone; no IO or runtime inspection."""
    return admit_decision(next_steps(t, task_id=task_id), t, config_gates(config))


def intent_is_active(task_state: Dict[str, Any], intent: "RunIntent | BlockIntent", *,
                     now: Optional[float] = None, alive: Alive = pid_alive) -> bool:
    """Whether the intent's step (or, for a planner intent, any run on the task) has an active run."""
    entries = task_state.get("entries") or []
    if intent.step is not None:
        step = intent.step
        return bool(active_runs(entries, now, alive, step_id=step.step_id, plan=step.plan))
    return bool(active_runs(entries, now, alive))
