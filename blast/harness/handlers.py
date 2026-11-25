"""The task-level idle step: one function, ``on_idle(task)``, decides how a task starts, continues and ends.

The scheduler calls it only when the task is idle (``blast.core.items.idle``): nothing running, ready or
waiting for a person. It returns a batch of items to add, ``Close`` to resolve the task, or ``Wait``
(nothing until a person acts). The scheduler's ``apply`` checks the batch rules and writes the result; a
function that raises or returns a result ``apply`` rejects is logged as a handler error, and the task is
skipped until a newer record lands on it. Design: docs/design/work-item-forms.md §6.3.

It is pure: it reads its arguments and returns a value. A task with a ``flow`` runs that registered flow
(``blast.harness.flowspec``, no director); any other task has the planner (``role``) direct it. The rows,
first match wins (``why_idle`` says which):

    over budget         task: a ``final`` planner item (Close BUDGET_LIMITED at the limit)   flow: Close BUDGET_LIMITED
    blocked director    task: Wait for a person to retry or drop it                          flow: (no director)
    blocked item, or a  task: a planner item (unblock / replan)                              flow: Wait
    done item whose
    next came out empty
    max_directors held  task: Close ABANDONED (BUDGET_LIMITED over budget)
    every route done    task: Close RESOLVED                                                 flow: its next step, or Close
    no items            task: ``planner@init``                                               flow: its first items
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from ..agents import PLANNER
from ..core.common import TITLE_MAX_CHARS, summary_text, summary_title
from ..core.items import DEFAULT_LIMITS, DONE, STAGED, Item, Why, folded, items_of, stored_state, why_idle
from .flowspec import FLOWS, Flow, next_items

RESOLVED, ABANDONED, BUDGET_LIMITED = "RESOLVED", "ABANDONED", "BUDGET_LIMITED"


@dataclass(frozen=True)
class Close:
    """Resolve the task: ``outcome`` is RESOLVED, ABANDONED or BUDGET_LIMITED."""
    outcome: str
    summary: str
    learnings: Optional[List[Dict[str, Any]]] = None


@dataclass(frozen=True)
class Wait:
    """Nothing to do until a person acts (adds, retries or drops an item). The scheduler writes
    nothing and leaves the task alone until a newer record lands on it."""
    reason: str


Result = Union[Sequence[Item], Close, Wait]


_TITLES = {
    "start": "Plan the task",
    "drained": "Re-plan the task",
    "stuck": "Unblock the task",
    "over_budget": "Wrap up the task",
}

# why the director was added, as the item's goal: the title says what to do, the goal the trigger
_GOALS = {
    "drained": "Every item is done or dropped: add the next items, or close the task.",
    "stuck": "Items are blocked, or the route stopped without a successor: unblock them.",
    "over_budget": "The task is over budget: close it.",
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
    """The failed reviews still standing, each as ``{"item", "summary"}`` (the summary's
    title): a REPORT whose form has ``verdict == "fail"``. A failed review is answered by a later ITEM (fix work was added),
    by a RETRY of the item that made it, or by that item's next REPORT (a re-review that passes
    replaces it)."""
    standing: Dict[str, Mapping[str, Any]] = {}
    for e in entries:
        action, key = e.get("action"), str(e.get("item"))
        if action == "ITEM":
            standing.clear()
        elif action == "RETRY":
            standing.pop(key, None)
        elif action == "REPORT":
            form_verdict = str((e.get("form") or {}).get("verdict") or "").lower()
            if form_verdict == "fail":
                standing[key] = e
            else:
                standing.pop(key, None)
    out: List[Dict[str, str]] = []
    for key, e in standing.items():
        out.append({"item": key, "summary": summary_title(e.get("summary"))})
    return out


def _blocked_line(why: Why) -> str:
    return "; ".join(f"{b.key}: {b.reason or 'no reason given'}" for b in why.blocked) or "no item is blocked"


def _next_of(it: Mapping[str, Any]) -> Any:
    return it.get("next_chosen")


def dead_ends(task: Mapping[str, Any]) -> List[str]:
    """Keys of the done items whose route stops without a successor: the creator prefilled a ``next``
    and the report's came out empty (a ``fail`` of ``{pass: merge, fail: null}``, or left empty on
    purpose). A done item that never had a ``next`` (an older item, a flow's) is not one."""
    return [k for k, it in folded(task).items()
            if stored_state(it) == DONE and it.get("next") not in (None, "", [], {}) and not _next_of(it)]


def routes_done(task: Mapping[str, Any]) -> bool:
    """Every activated top-level route has reached ``next = done``: some top-level item is done with
    ``done`` among its chosen next, nothing is a dead end, and no top-level item is left but done,
    dropped or staged (``why_idle`` says ``drained``)."""
    items = folded(task)
    top = [it for it in items.values() if not it.get("parent")]
    ends = [it for it in top if stored_state(it) == DONE and "done" in _as_list(_next_of(it))]
    return bool(ends) and not dead_ends(task) and all(
        stored_state(it) in (DONE, "dropped", STAGED) for it in items.values())


def _as_list(v: Any) -> List[str]:
    if not v:
        return []
    return [v] if isinstance(v, str) else [x for x in v if isinstance(x, str)]


def on_idle(task: Mapping[str, Any], why: Optional[Why] = None, *, role: str = PLANNER,
            max_directors: int = DEFAULT_LIMITS.directors,
            flows: Optional[Mapping[str, Flow]] = None) -> Result:
    """What an idle ``task`` needs next (module doc: the table). ``why`` defaults to ``why_idle(task)``.

    A plain task adds one director item (``role``, default ``planner``) with its top-level ``why``,
    ``final`` when over budget. A blocked ``role`` item makes it Wait for a person to retry or drop it
    (Close BUDGET_LIMITED instead when over budget: a retry would spend past the cap). It closes
    (BUDGET_LIMITED over budget, else ABANDONED) when it already holds ``max_directors`` items of
    ``role``, so a director that keeps being dropped and replaced ends the task. ``max_directors`` may not exceed ``ItemLimits.directors``,
    which ``add`` enforces. A firing replayed for the same idle period (same ``basis_id``) gets the item
    already added back, a duplicate ``add`` skips.

    A task with a ``flow`` looks it up in ``flows`` (default: ``flowspec.FLOWS``, read at each call); an
    unknown name or a predicate that raises is a handler error (it raises)."""
    if not 1 <= max_directors <= DEFAULT_LIMITS.directors:
        raise ValueError(f"max_directors must be between 1 and {DEFAULT_LIMITS.directors} "
                         f"(ItemLimits.directors), got {max_directors}")
    why = why or why_idle(task)
    name = task.get("flow")
    if name:
        return _flow_idle(task, why, name, FLOWS if flows is None else flows)
    status = BUDGET_LIMITED if why.kind == "over_budget" else ABANDONED
    entries = task.get("entries") or ()
    roles = {it.role for it in items_of(entries).values()}
    if task.get("director") in ("planner", "chair"):
        role = task["director"]
    elif "chair" in roles and "planner" not in roles:
        role = "chair"
    failed = next((b for b in why.blocked if b.role == role), None)
    if failed is not None:
        reason = failed.reason or "no reason given"
        if why.kind == "over_budget":
            return Close(BUDGET_LIMITED, f"Director item {failed.key} ({role}) is blocked: {reason}")
        return Wait(f"Director item {failed.key} ({role}) is blocked, waiting for a person to retry or "
                    f"drop it: {reason.splitlines()[0].rstrip('.')}.")
    mine = [it for it in items_of(entries).values() if it.role == role]
    if why.kind != "start" and not mine and not task.get("director"):
        return _human_idle(task, why)
    if why.kind == "drained" and not dead_ends(task) and not challenges(entries) and routes_done(task):
        return Close(RESOLVED, _conclusion(task))
    for it in mine:
        if (it.why or {}).get("basis_id") == why.basis_id:
            return [it]
    held = len(mine)
    if held >= max_directors:
        return Close(status, f"The task has reached its limit of {max_directors} {role} items ({why.kind}).")
    kind = why.kind
    if kind == "drained" and dead_ends(task):
        kind = "stuck"  # the route stopped without a successor: the director picks it up
    reason: Dict[str, Any] = {
        "kind": kind,
        "blocked": [{"key": b.key, "reason": b.reason, "role": b.role} for b in why.blocked],
        "basis_id": why.basis_id,
    }
    if kind != why.kind or dead_ends(task):
        reason["dead_ends"] = dead_ends(task)
    challenged = challenges(task.get("entries") or ())
    if challenged:
        reason["challenged"] = challenged
    title = _TITLES[kind]
    if kind == "stuck" and why.blocked:
        title += ": " + ", ".join(b.key for b in why.blocked)
    elif kind == "stuck" and reason.get("dead_ends"):
        title += ": " + ", ".join(reason["dead_ends"])
    if len(title) > TITLE_MAX_CHARS:
        title = title[:TITLE_MAX_CHARS - 1].rsplit(",", 1)[0] + "…"
    return [Item(key=director_key(role, kind, held + 1), title=title,
                 role=role, final=kind == "over_budget", why=reason, goal=_GOALS.get(kind, ""))]


def _conclusion(task: Mapping[str, Any]) -> str:
    """The latest finished non-logic item's REPORT summary, else the generic line."""
    items = folded(task)
    best = ""
    for e in task.get("entries") or ():
        it = items.get(e.get("item") or "")
        if e.get("action") != "REPORT" or it is None or it.get("role") == "logic" or stored_state(it) != DONE:
            continue
        best = summary_text(e.get("summary")) or best
    return best or "Every route reached done."


def _headlines(task: Mapping[str, Any]) -> str:
    lines = []
    for key, it in folded(task).items():
        head = str(it.get("title") or "").strip()
        lines.append(f"- {key} ({stored_state(it)})" + (f": {head}" if head else ""))
    return "\n".join(lines)


def _human_idle(task: Mapping[str, Any], why: Why) -> Result:
    """A task whose items a person added (no director item): never spawns a planner."""
    if why.kind == "over_budget":
        return Close(BUDGET_LIMITED, "The task is over budget.")
    if why.kind == "stuck":
        return Wait(f"blocked, waiting for a person to retry or drop: {_blocked_line(why)}.")
    ends = dead_ends(task)
    if ends:
        return Wait(f"no next step after {', '.join(ends)}, waiting for a person.")
    challenged = challenges(task.get("entries") or ())
    if challenged:
        line = "; ".join(f"{c['item']}: {c['summary']}" for c in challenged)
        return Wait(f"a review CHALLENGEd the work, waiting for a person to add fix items or resolve: {line}")
    if routes_done(task):
        return Close(RESOLVED, _conclusion(task))
    return Close(RESOLVED, "Every item is done or dropped.\n\n" + _headlines(task))


def _flow_idle(task: Mapping[str, Any], why: Why, name: str, registry: Mapping[str, Flow]) -> Result:
    if name not in registry:
        raise KeyError(f"no flow is registered as {name!r}")
    if why.kind == "over_budget":
        return Close(BUDGET_LIMITED, f"Flow {name}: the task is over budget.")
    if why.kind == "stuck":
        return Wait(f"Flow {name}: an item is blocked, waiting for a person to retry or drop it "
                    f"({_blocked_line(why)}).")
    ends = dead_ends(task)
    if ends:
        return Wait(f"Flow {name}: no next step after {', '.join(ends)}, waiting for a person.")
    items = next_items(registry[name], task)
    if items:
        return items
    return Close(RESOLVED, f"Flow {name} is done.")


__all__ = ["Close", "Result", "Wait", "dead_ends", "director_key", "on_idle", "routes_done"]
