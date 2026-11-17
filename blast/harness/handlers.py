"""Task handlers: per-task-kind code that decides how a task starts, continues and ends.

The scheduler calls a task's handler only when the task is idle (``blast.core.items.idle``):
``on_idle(task, why)`` returns a batch of items to add, or ``Close`` to resolve the task. The
scheduler's ``apply`` checks the batch rules and writes the result; a handler that raises or
returns a result ``apply`` rejects gets one HARNESS_STEP error, and the task is skipped until a
newer record lands on it. Design: docs/design/work-items.md (Task handler).

Handlers are pure: they read their arguments and return a value. ``TASK_HANDLERS`` maps a task's
``kind`` to its handler; ``planned`` (``Planned``), ``fixed`` (``Fixed``, which runs a registered
flow: ``blast.harness.flowspec``) and ``manual`` (``Manual``: a person adds the items, no
director runs) are built in.
"""
from __future__ import annotations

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


@dataclass(frozen=True)
class Wait:
    """Nothing to do until a person acts (adds, retries or drops an item). The scheduler writes
    nothing and leaves the task alone until a newer record lands on it."""
    reason: str


Result = Union[Sequence[Item], Close, Wait]


class TaskHandler(Protocol):
    def on_idle(self, task: Mapping[str, Any], why: Why) -> Result: ...


_TITLES = {
    "start": "Plan the task",
    "drained": "Re-plan: every item is done or dropped",
    "stuck": "Handle blocked items",
    "over_budget": "Close the task: it is over budget",
}

# the word in a director key: why the director was added
_KEY_WORDS = {"start": "init", "drained": "replan", "stuck": "unblock", "over_budget": "wrapup"}


def director_key(role: str, kind: str, n: int) -> str:
    """``<role>@<word>``, the key of the ``n``-th director item of ``role`` on a task, the word
    saying why it was added: ``planner@init``, then ``planner@replan-2``, ``planner@unblock-3``,
    ``planner@wrapup-4``. ``n`` keeps keys unique; the first one has no number."""
    word = _KEY_WORDS.get(kind, kind)
    return f"{role}@{word}" if n <= 1 else f"{role}@{word}-{n}"


def challenges(entries: Sequence[Mapping[str, Any]]) -> List[Dict[str, str]]:
    """The CHALLENGE verdicts still standing, each as ``{"item", "summary"}`` (the summary's first
    line). A challenge is answered by a later ITEM (fix work was added), by a RETRY of the item that
    made it, or by that item's next REPORT (a re-review that ENDORSEs replaces it)."""
    standing: Dict[str, Mapping[str, Any]] = {}
    for e in entries:
        action, key = e.get("action"), str(e.get("item"))
        if action == "ITEM":
            standing.clear()
        elif action == "RETRY":
            standing.pop(key, None)
        elif action == "REPORT":
            if str(e.get("verdict") or "").upper() == "CHALLENGE":
                standing[key] = e
            else:
                standing.pop(key, None)
    out: List[Dict[str, str]] = []
    for key, e in standing.items():
        text = str(e.get("summary") or "").strip()
        out.append({"item": key, "summary": text.splitlines()[0][:200] if text else ""})
    return out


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
        mine = [it for it in items_of(task.get("entries") or ()).values() if it.role == self.role]
        # A firing replayed for the same idle period (same basis) gets the item already added,
        # a duplicate ``add`` skips.
        for it in mine:
            if isinstance(it.payload, dict) and (it.payload.get("why") or {}).get("basis_id") == why.basis_id:
                return [it]
        held = len(mine)
        if held >= self.max_directors:
            return Close(status, f"The task has reached its limit of {self.max_directors} {self.role} items "
                                 f"({why.kind}).")
        payload = {"why": {
            "kind": why.kind,
            "blocked": [{"key": b.key, "reason": b.reason, "role": b.role} for b in why.blocked],
            "basis_id": why.basis_id,
        }}
        challenged = challenges(task.get("entries") or ())
        if challenged:
            payload["why"]["challenged"] = challenged
        title = _TITLES[why.kind]
        if why.kind == "stuck" and why.blocked:
            title += ": " + ", ".join(b.key for b in why.blocked)
        return [Item(key=director_key(self.role, why.kind, held + 1), title=title,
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


MANUAL_KIND = "manual"


def _headline(entries: Sequence[Mapping[str, Any]], key: str) -> str:
    rep = next((e for e in reversed(entries) if e.get("action") == "REPORT" and e.get("item") == key), None)
    text = str((rep or {}).get("summary") or "").strip()
    return text.splitlines()[0][:120] if text else ""


@dataclass(frozen=True)
class Manual:
    """The ``manual`` task handler: a person (or an interactive session) adds the items; no
    director runs. With no items yet it waits for them; once every item is done or dropped it
    closes RESOLVED, unless a reviewer's CHALLENGE stands unanswered (no item added since), when it
    waits for a person; a blocked item waits for a person to ``retry`` or ``drop`` it; over budget
    it closes BUDGET_LIMITED."""

    def on_idle(self, task: Mapping[str, Any], why: Why) -> Result:
        if why.kind == "over_budget":
            return Close(BUDGET_LIMITED, "The task is over budget.")
        if why.kind == "start":
            return Wait("no items yet: add them with blast bb add")
        if why.kind == "stuck":
            return Wait(f"blocked, waiting for a person to retry or drop: {_blocked_line(why)}")
        entries = task.get("entries") or ()
        challenged = challenges(entries)
        if challenged:
            return Wait("a review CHALLENGEd the work, waiting for a person to add fix items or resolve: "
                        + "; ".join(f"{c['item']}: {c['summary']}" for c in challenged))
        items = items_of(entries)
        lines = []
        for key in items:
            head = _headline(entries, key)
            lines.append(f"- {key}: {head}" if head else f"- {key}: dropped")
        return Close(RESOLVED, "Every item is done or dropped.\n\n" + "\n".join(lines))


TASK_HANDLERS: Dict[str, TaskHandler] = {"planned": Planned(), FLOW_KIND: Fixed(), MANUAL_KIND: Manual()}


def task_handler(task: Mapping[str, Any],
                 handlers: Optional[Mapping[str, TaskHandler]] = None) -> TaskHandler:
    """The handler for ``task``'s kind (default ``planned``) from ``handlers`` (default
    ``TASK_HANDLERS``). KeyError when the kind has none."""
    registry = TASK_HANDLERS if handlers is None else handlers
    kind = task.get("kind") or DEFAULT_KIND
    return registry[kind]


__all__ = ["Close", "DEFAULT_KIND", "Fixed", "MANUAL_KIND", "Manual", "Planned", "Result", "TASK_HANDLERS",
           "TaskHandler", "Wait", "director_key", "task_handler"]
