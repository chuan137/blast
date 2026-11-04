"""Pure policy decisions derived from an auto task's board records.

``decide`` returns typed run and block intents. It does not inspect process state,
reserve capacity, write board records, or launch agents.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..core.plans import DEFAULT_STEP_ROLES, is_auto_task, plan_status
from ..core.runs import (
    attempts_for_step,
    attempts_since_progress,
    pair_runs,
)
from .limits import DEFAULT_MAX_ATTEMPTS
from .runner import RUN_RESULT_MAX_CHARS

REVIEWER = "reviewer"
EXPLORER = "explorer"
IMPLEMENTER = "implementer"
PLANNER = "planner"
SUPPORTED_ROLES = frozenset({PLANNER, *DEFAULT_STEP_ROLES})
DEFAULT_AGENT_ROLES = frozenset({PLANNER, EXPLORER, REVIEWER})

REVIEWER_AUTHOR = "claude-reviewer"

Task = Dict[str, Any]   # one task's state from BlastEngine.get_blackboard_state()
Work = Dict[str, Any]    # {"kind": ..., "entry": record or None, ...}


@dataclass(frozen=True)
class StepRef:
    step_id: str
    plan_entry: str
    stage_id: str
    stage_index: int
    role: str
    model: Optional[str]
    data: Mapping[str, Any]

    def to_work(self) -> Work:
        return {"kind": "step", "step": dict(self.data), "entry": None,
                "plan_entry": self.plan_entry, "stage": self.stage_id,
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
    basis_entry_id: Optional[str]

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
    basis_entry_id: Optional[str]

    def to_work(self) -> Work:
        return {**self.step.to_work(), "kind": "block", "reason": self.reason}


@dataclass(frozen=True)
class Decision:
    blocks: Tuple[BlockIntent, ...] = ()
    runs: Tuple[RunIntent, ...] = ()


@dataclass(frozen=True)
class PolicyConfig:
    roles: frozenset[str] = SUPPORTED_ROLES
    retry_limits: Mapping[str, int] = field(default_factory=dict)
    max_attempts: int = DEFAULT_MAX_ATTEMPTS


def _failed_step_reason(entries: List[Dict[str, Any]], step_id: str, plan_entry: str) -> str:
    for run in reversed(pair_runs(entries, step_id=step_id, plan_entry=plan_entry)):
        if run["finish_idx"] is None:
            continue
        finished = run["finished"] or {}
        result = (finished.get("data") or {}).get("result")
        if isinstance(result, str) and result.strip():
            return f"Retries exhausted; last run output:\n{result[:RUN_RESULT_MAX_CHARS]}"
        return f"Retries exhausted; {finished.get('summary') or 'last run had no recorded output'}"
    return "Retries exhausted; no AGENT_FINISHED output was recorded."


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


def decide(t: Task, config: PolicyConfig = PolicyConfig(), *,
           task_id: Optional[str] = None) -> Decision:
    """Derive policy intents from board state alone; no IO or runtime inspection."""
    if not is_auto_task(t) or t["status"] != "EXPLORING":
        return Decision()

    task_id = task_id or t.get("id") or t.get("task") or ""
    entries = t.get("entries") or []
    ps = plan_status(t)
    if ps["plan"] is not None:
        basis_entry_id = ps["plan"]["entry_id"]
    elif ps["latest"] is not None:
        basis_entry_id = ps["latest"].get("entry_id")
    else:
        declarations = [entry for entry in entries if entry.get("action") == "DECLARE_TASK"]
        basis_entry_id = declarations[-1].get("entry_id") if declarations else None
    blocks: List[BlockIntent] = []
    steps: List[RunIntent] = []
    plan = ps["plan"]
    if plan is not None and ps["stage_index"] is not None:
        stage = plan["stages"][ps["stage_index"]]
        stage_steps = {step["id"]: step for step in stage["steps"]}
        for step_id in ps["waiting"] + ps["unstarted"]:
            step = stage_steps[step_id]
            ref = StepRef(step_id=step_id, plan_entry=plan["entry_id"],
                          stage_id=stage["id"], stage_index=ps["stage_index"],
                          role=step["role"], model=step.get("model"), data=step)
            limit = config.retry_limits.get(step["role"], config.max_attempts)
            if attempts_for_step(entries, step["role"], step_id, plan["entry_id"]) >= limit:
                blocks.append(BlockIntent(task_id, ref,
                                          _failed_step_reason(entries, step_id, plan["entry_id"]),
                                          basis_entry_id))
            elif step["role"] not in config.roles:
                blocks.append(BlockIntent(task_id, ref, f"no agent for {step['role']}",
                                          basis_entry_id))
            else:
                steps.append(RunIntent(task_id, step["role"], ref.model, ref, None, basis_entry_id))
    if blocks:
        return Decision(blocks=tuple(blocks))

    priority_to_planner = (
        ps["decision"] == "ask"
        or (ps["over_budget"] and (ps["waiting"] or ps["unstarted"]))
        or ps["decision"] in ("done", "give_up", "escalate")
        or plan is None
    )
    if not priority_to_planner and steps:
        return Decision(runs=tuple(steps))

    reason = planner_due(t)
    if (reason is None or PLANNER not in config.roles
            or attempts_since_progress(entries, PLANNER) >= config.retry_limits.get(
                PLANNER, config.max_attempts)):
        return Decision()
    return Decision(runs=(RunIntent(task_id, PLANNER, None, None, reason, basis_entry_id),))
