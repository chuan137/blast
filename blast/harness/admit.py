"""Admission: may this intent run now?

``decision.next_steps`` says what could run. Admission gates say whether it may, one small check
each: ``gate(intent, task_state) -> Verdict``. The first gate that does not allow decides.

``allow``  run it.
``defer``  not now (throttle, budget); the work stays and is tried again on a later scan.
``deny``   never as it stands; a plan step is blocked with the reason, a planner run is dropped.

Gates read only their arguments. Reserving capacity (``Slots``) is not a gate: it takes a lease,
so the scheduler does it after admission.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from ..agents import PLANNER
from ..agents.limits import DEFAULT_MAX_ATTEMPTS
from ..agents.runner import RUN_RESULT_MAX_CHARS
from ..core.runs import pair_runs
from .runs import attempts_for_step, attempts_since_progress
from .scheduling import Throttle

ALLOW, DEFER, DENY = "allow", "defer", "deny"

Task = Dict[str, Any]


@dataclass(frozen=True)
class Verdict:
    kind: str
    reason: Optional[str] = None

    @property
    def allowed(self) -> bool:
        return self.kind == ALLOW


ALLOWED = Verdict(ALLOW)


def defer(reason: str) -> Verdict:
    return Verdict(DEFER, reason)


def deny(reason: str) -> Verdict:
    return Verdict(DENY, reason)


Gate = Callable[[Any, Task], Verdict]  # (RunIntent, task state) -> Verdict


def failed_step_reason(entries: Sequence[Mapping[str, Any]], step_id: str, plan: str) -> str:
    """Why a step ran out of retries: the last run's output, if it recorded any."""
    for run in reversed(pair_runs(entries, step_id=step_id, plan=plan)):
        if run["finish_idx"] is None:
            continue
        finished = run["finished"] or {}
        result = (finished.get("data") or {}).get("result")
        if isinstance(result, str) and result.strip():
            return f"Retries exhausted; last run output:\n{result[:RUN_RESULT_MAX_CHARS]}"
        return f"Retries exhausted; last run ended {finished.get('outcome') or 'without an outcome'} with no recorded output"
    return "Retries exhausted; no AGENT_FINISHED output was recorded."


def retry_gate(limits: Optional[Mapping[str, int]] = None, default: int = DEFAULT_MAX_ATTEMPTS) -> Gate:
    """Deny work whose role has used its attempts: per step for a plan step, since the task last
    progressed for the planner. ``limits`` maps role to attempts; others get ``default``."""
    limits = limits or {}

    def gate(intent: Any, t: Task) -> Verdict:
        entries = t.get("entries") or []
        limit = limits.get(intent.role, default)
        step = intent.step
        if step is not None:
            if attempts_for_step(entries, intent.role, step.step_id, step.plan) >= limit:
                return deny(failed_step_reason(entries, step.step_id, step.plan))
        elif attempts_since_progress(entries, intent.role) >= limit:
            return deny(f"{intent.role} retries exhausted")
        return ALLOWED

    return gate


def roles_gate(roles: Any) -> Gate:
    """Deny work for a role with no agent."""
    def gate(intent: Any, t: Task) -> Verdict:
        return ALLOWED if intent.role in roles else deny(f"no agent for {intent.role}")
    return gate


def throttle_gate(throttle: Throttle) -> Gate:
    """Defer everything while the billing backoff is open."""
    def gate(intent: Any, t: Task) -> Verdict:
        return ALLOWED if throttle.is_open() else defer("billing backoff")
    return gate


def budget_gate(cap_usd: Callable[[], Optional[float]], spent_usd: Callable[[], float]) -> Gate:
    """Defer everything once spending has reached the cap (``cap_usd()`` None: no cap).
    Raising the cap resumes the deferred work."""
    def gate(intent: Any, t: Task) -> Verdict:
        cap = cap_usd()
        if cap is not None and spent_usd() >= cap:
            return defer(f"budget ${cap:.2f} spent")
        return ALLOWED

    return gate


def run_gates(gates: Sequence[Gate], intent: Any, t: Task) -> Verdict:
    """The first verdict that is not allow, else allow."""
    for gate in gates:
        verdict = gate(intent, t)
        if not verdict.allowed:
            return verdict
    return ALLOWED
