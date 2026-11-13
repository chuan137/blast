"""Task handlers: per-task-kind code that decides how a task starts, continues and ends.

The scheduler calls a task's handler only when the task is idle (``blast.core.items.idle``):
``on_idle(task, why)`` returns a batch of items to add, or ``Close`` to resolve the task. The
scheduler's ``apply`` checks the batch rules and writes the result; a handler that raises or
returns a result ``apply`` rejects gets one HARNESS_STEP error, and the task is skipped until a
newer record lands on it. Design: docs/design/work-items.md (Task handler).

Handlers are pure: they read their arguments and return a value. ``TASK_HANDLERS`` maps a task's
``kind`` to its handler; ``planned`` (``Planned``) and ``fixed`` (``Fixed``, which runs a registered
flow: ``blast.harness.flowspec``) are built in.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Union

from ..agents import PLANNER
from ..core.common import FLOW_KIND
from ..core.items import DEFAULT_LIMITS, Item, Why, items_of
from .flowspec import FLOWS, Flow, next_items

DEFAULT_KIND = "planned"
RESOLVED, ABANDONED, BUDGET_LIMITED = "RESOLVED", "ABANDONED", "BUDGET_LIMITED"


@dataclass(frozen=True)
class Close:
    """Resolve the task: ``status`` is RESOLVED, ABANDONED or BUDGET_LIMITED."""
    status: str
    summary: str
    learnings: Optional[List[Dict[str, Any]]] = None


Result = Union[Sequence[Item], Close]


class TaskHandler(Protocol):
    def on_idle(self, task: Mapping[str, Any], why: Why) -> Result: ...


# Characters a board entry id may carry into a director key unchanged. Ids are tN.<k> (message)
# or tN#<k> (event), and a task id is [A-Za-z0-9_-], so nothing is mapped in practice; anything
# else (':' is forbidden in keys, '@' is the director separator) becomes '_'.
_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9._#-]")

_TITLES = {
    "start": "Plan the task",
    "drained": "Re-plan: every item is done or dropped",
    "stuck": "Handle blocked items",
    "over_budget": "Close the task: it is over budget",
}


def director_key(role: str, basis_id: Optional[str]) -> str:
    """``<role>@<basis_id>``, the key of the director item a handler adds for one idle period.
    The same idle period gives the same key, so a replayed firing is a duplicate ``add`` skips."""
    if not basis_id:
        raise ValueError("why.basis_id is empty: the task has no board entry to key the director by")
    return f"{role}@{_KEY_UNSAFE.sub('_', str(basis_id))}"


@dataclass(frozen=True)
class Planned:
    """The ``planned`` task handler: on idle, one director item (``role``, default ``planner``)
    with ``why`` in its payload, ``final`` when the task is over budget. It closes the task
    instead (BUDGET_LIMITED when over budget, else ABANDONED) when a ``role`` item is blocked,
    or when the task already holds ``max_directors`` items of ``role``: so a director that keeps
    failing, a ``final`` one included, ends the task rather than looping.

    ``max_directors`` may not exceed ``ItemLimits.directors``, which ``add`` enforces: the
    handler closes the task before ``add`` would reject the next director."""
    role: str = PLANNER
    max_directors: int = DEFAULT_LIMITS.directors

    def __post_init__(self) -> None:
        if not 1 <= self.max_directors <= DEFAULT_LIMITS.directors:
            raise ValueError(f"max_directors must be between 1 and {DEFAULT_LIMITS.directors} "
                             f"(ItemLimits.directors), got {self.max_directors}")

    def on_idle(self, task: Mapping[str, Any], why: Why) -> Result:
        status = BUDGET_LIMITED if why.kind == "over_budget" else ABANDONED
        failed = next((b for b in why.blocked if b.role == self.role), None)
        if failed is not None:
            reason = failed.reason or "no reason given"
            return Close(status, f"Director item {failed.key} ({self.role}) is blocked: {reason}")
        held = sum(1 for it in items_of(task.get("entries") or ()).values() if it.role == self.role)
        if held >= self.max_directors:
            return Close(status, f"The task has reached its limit of {self.max_directors} {self.role} items "
                                 f"({why.kind}).")
        payload = {"why": {
            "kind": why.kind,
            "blocked": [{"key": b.key, "reason": b.reason, "role": b.role} for b in why.blocked],
            "basis_id": why.basis_id,
        }}
        title = _TITLES[why.kind]
        if why.kind == "stuck" and why.blocked:
            title += ": " + ", ".join(b.key for b in why.blocked)
        return [Item(key=director_key(self.role, why.basis_id), title=title,
                     role=self.role, final=why.kind == "over_budget", payload=payload)]


def _blocked_line(why: Why) -> str:
    return "; ".join(f"{b.key}: {b.reason or 'no reason given'}" for b in why.blocked) or "no item is blocked"


@dataclass(frozen=True)
class Fixed:
    """The ``fixed`` task handler: runs the flow the task names (its ``flow`` field), looked up in
    ``flows`` (default: the registry ``flowspec.FLOWS``, read at each call). It has no director.

    On ``start`` and ``drained`` it returns the flow's next items (``flowspec.next_items``: up to
    the next branch point, which the following idle decides), or, when the flow has nothing left,
    ``Close`` RESOLVED. A ``stuck`` task (an item is blocked) closes ABANDONED and an
    ``over_budget`` one BUDGET_LIMITED, whatever the flow has left: nothing would retry the
    blocked item or spend past the budget. A task without a flow, an unknown flow name and a
    predicate that raises are handler errors (they raise)."""
    flows: Optional[Mapping[str, Flow]] = None

    def on_idle(self, task: Mapping[str, Any], why: Why) -> Result:
        name = task.get("flow")
        if not name:
            raise ValueError(f"a {FLOW_KIND} task needs a flow (declare it with --flow NAME)")
        registry = FLOWS if self.flows is None else self.flows
        if name not in registry:
            raise KeyError(f"no flow is registered as {name!r}")
        if why.kind == "over_budget":
            return Close(BUDGET_LIMITED, f"Flow {name}: the task is over budget.")
        if why.kind == "stuck":
            return Close(ABANDONED, f"Flow {name}: an item is blocked ({_blocked_line(why)}).")
        items = next_items(registry[name], task)
        if items:
            return items
        return Close(RESOLVED, f"Flow {name} is done.")


TASK_HANDLERS: Dict[str, TaskHandler] = {"planned": Planned(), FLOW_KIND: Fixed()}


def task_handler(task: Mapping[str, Any],
                 handlers: Optional[Mapping[str, TaskHandler]] = None) -> TaskHandler:
    """The handler for ``task``'s kind (default ``planned``) from ``handlers`` (default
    ``TASK_HANDLERS``). KeyError when the kind has none."""
    registry = TASK_HANDLERS if handlers is None else handlers
    kind = task.get("kind") or DEFAULT_KIND
    return registry[kind]


__all__ = ["Close", "DEFAULT_KIND", "Fixed", "Planned", "Result", "TASK_HANDLERS", "TaskHandler", "director_key",
           "task_handler"]
