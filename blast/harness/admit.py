"""Admission: may this intent run now?

``decision.next_steps`` says what could run. Admission gates say whether it may, one small check
each: ``gate(intent, task_state) -> Verdict``. The first gate that does not allow decides.

``allow``  run it.
``defer``  not now (throttle, budget); the work stays and is tried again on a later scan.
``skip``   not an admission question: the item is not ready, nothing is written.
``deny``   never as it stands; a plan step is blocked with the reason, a planner run is dropped.

Gates read only their arguments. Reserving capacity (``Slots``) is not a gate: it takes a lease,
so the scheduler does it after admission.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence

from ..agents import PLANNER
from ..agents.limits import DEFAULT_MAX_ATTEMPTS
from ..agents.runner import RUN_RESULT_MAX_CHARS
from ..core.items import HUMAN_ROLE, Item, RoleTraits, items_of, ready
from ..core.runs import pair_runs
from .runs import attempts_for_item, attempts_for_step, attempts_since_progress
from .scheduling import Throttle

ALLOW, DEFER, DENY, SKIP = "allow", "defer", "deny", "skip"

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


def skip(reason: str) -> Verdict:
    return Verdict(SKIP, reason)


Gate = Callable[[Any, Task], Verdict]  # (RunIntent, task state) -> Verdict
ItemGate = Callable[[Item, Task, FrozenSet[str]], Verdict]  # (item, task, running item keys) -> Verdict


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


# -- gates on work items ---------------------------------------------------------------------
# docs/design/work-items.md (Gate verdicts). ``running`` is the set of running item keys.

def role_traits(specs: Mapping[str, Any]) -> Dict[str, RoleTraits]:
    """The role -> RoleTraits mapping core's ``validate_add`` / ``report_item`` take, from a
    mapping of RoleSpecs (``writes``, ``directs``, ``model``). ``human`` is always included:
    not a director, not a writer."""
    out = {name: RoleTraits(directs=getattr(spec, "directs", None), writes=bool(getattr(spec, "writes", False)))
           for name, spec in specs.items()}
    out.setdefault(HUMAN_ROLE, RoleTraits())
    return out


def failed_item_reason(entries: Sequence[Mapping[str, Any]], key: str) -> str:
    """Why an item ran out of retries: the last run's output, if it recorded any."""
    for run in reversed(pair_runs(entries, item=key)):
        if run["finish_idx"] is None:
            continue
        finished = run["finished"] or {}
        result = (finished.get("data") or {}).get("result")
        if isinstance(result, str) and result.strip():
            return f"Retries exhausted; last run output:\n{result[:RUN_RESULT_MAX_CHARS]}"
        return f"Retries exhausted; last run ended {finished.get('outcome') or 'without an outcome'} with no recorded output"
    return "Retries exhausted; no AGENT_FINISHED output was recorded."


def deps_gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
    """Skip an item that is not ready (waiting, blocked, done, held, over budget ...)."""
    if any(it.key == item.key for it in ready(t, running)):
        return ALLOWED
    return skip("not ready")


def writer_gate(roles: Mapping[str, Any]) -> ItemGate:
    """Defer a writing item while another writing item is running. ``roles`` maps role to
    RoleTraits or RoleSpec (anything with ``writes``)."""
    def writes(role: Optional[str]) -> bool:
        return bool(getattr(roles.get(role), "writes", False))

    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        if not writes(item.role):
            return ALLOWED
        items = items_of(t.get("entries") or [])
        for key in running:
            other = items.get(key)
            if key != item.key and other is not None and writes(other.role):
                return defer(f"writer {key} is running")
        return ALLOWED

    return gate


def item_retry_gate(limits: Optional[Mapping[str, int]] = None) -> ItemGate:
    """Deny an item whose attempts since its last RETRY reached the smaller of its own
    ``max_attempts`` and its role's limit in ``limits`` (role -> attempts; none: no role limit)."""
    limits = limits or {}

    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        entries = t.get("entries") or []
        limit = min(item.max_attempts, limits.get(item.role, item.max_attempts))
        if attempts_for_item(entries, item.key) >= limit:
            return deny(failed_item_reason(entries, item.key))
        return ALLOWED

    return gate


def item_roles_gate(roles: Any) -> ItemGate:
    """Deny an item whose role has no agent."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        return ALLOWED if item.role in roles else deny(f"no agent for {item.role}")
    return gate


def item_throttle_gate(throttle: Throttle) -> ItemGate:
    """Defer everything while the billing backoff is open."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        return ALLOWED if throttle.is_open() else defer("billing backoff")
    return gate


def item_budget_gate(cap_usd: Callable[[], Optional[float]], spent_usd: Callable[[], float]) -> ItemGate:
    """Defer everything once spending has reached the cap (``cap_usd()`` None: no cap)."""
    inner = budget_gate(cap_usd, spent_usd)

    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        return inner(item, t)

    return gate


def run_item_gates(gates: Sequence[ItemGate], item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
    """The first verdict that is not allow, else allow."""
    for gate in gates:
        verdict = gate(item, t, running)
        if not verdict.allowed:
            return verdict
    return ALLOWED


def item_gates(roles: Mapping[str, Any], agents: Any = None,
               limits: Optional[Mapping[str, int]] = None) -> Sequence[ItemGate]:
    """The deterministic item gates in order: deps, roles, retry, writer. ``roles`` maps role
    to RoleSpec/RoleTraits (for ``writes``); ``agents`` is the roles that have an agent
    (default: the keys of ``roles``); ``limits`` maps role to its attempt limit. The scheduler
    appends throttle and budget."""
    return (deps_gate, item_roles_gate(roles if agents is None else agents),
            item_retry_gate(limits), writer_gate(roles))
