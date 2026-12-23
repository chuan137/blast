"""The task-level idle step: one function, ``reconcile_idle(task)``, decides how a task starts, continues and ends.

The scheduler calls it only when the task is idle (``blast.core.items.idle``): nothing running, ready or
waiting for a person. It returns ``Wake`` (wake the task's next director turn), ``Close`` to resolve the
task, ``Wait`` (nothing until a person acts), or, for a flow, a batch of items to add. The scheduler's
``apply`` writes the result; a function that raises or returns a result ``apply`` rejects is logged as a
handler error, and the task is skipped until a newer record lands on it. Design:
docs/design/interactive-planner.md §3.3.

It is pure: it reads its arguments and returns a value. A task with a ``flow`` runs that registered flow
(``blast.harness.flowspec``, no director). Any other task has a sequence of top-level director turns, which only a directed task's idle step wakes (``is_directed_task``); a
person's message wakes it on any task (``message_planner``). No task is closed here behind a person's
back. The rows, first match wins (``why_idle`` says which):

    why                 flow                         person-directed     directed
    over budget         Close BUDGET_LIMITED         Wait               Wake final (Close BUDGET_LIMITED at the wake cap)
    director blocked    -                            Wait               Wait
    stuck               Wait                         Wait               Wake stuck
    every route done    next flow step, or Close     Wait               Wait
    drained             next flow step, or Close     Wait               Wake drained
    no items            first flow items             Wait               Wake start

A task that is not idle has one more step, ``reconcile_stops``: when a branch stops (a blocked step, a
failed review, a dead end or a reactive ``next: null``; ``wake_reasons``) while other items still run,
a directed task wakes its director at once (``why.kind == "route_stop"``) instead of waiting for the whole
task to drain (docs/design/branch-routing-and-waterfall.md §3.3B).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from ..core.common import TITLE_MAX_CHARS, summary_title
from ..core.transfer import thread_root
from ..core.items import (BLOCKED_STATE, DEFAULT_LIMITS, DONE, DROPPED, HUMAN_ROLE, OPEN, STAGED, Item, Why,
                          consecutive_auto_wakes, dead_ends, routes_done, folded, idle, board, is_directed_task, observed_cursor,
                          halts, is_halted, items_of, flow_gates, flow_members, over_budget, route_targets, stored_state, unrouted, waited_on,
                          why_idle, unobserved_guides, is_container, is_director_item, DIRECTOR_ROLES, is_sub_item, report_origin)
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
    """Nothing to do until a person acts (messages the director, adds, retries or drops an item, or
    closes the task). The scheduler writes nothing and leaves the task alone until a newer record
    lands on it."""
    reason: str


@dataclass(frozen=True)
class Wake:
    """Create a new director ITEM for ``role`` with ``why``
    (``kind``, ``blocked``, ``basis_id``, ``dead_ends``, ``challenged``) and ``final`` (over budget:
    its report must close the task). ``summary`` is the turn's prompt."""
    role: str
    why: Dict[str, Any] = field(default_factory=dict)
    final: bool = False
    summary: str = ""


Result = Union[Sequence[Item], Close, Wait, Wake]


_TITLES = {
    "start": "Plan the task",
    "drained": "Re-plan the task",
    "stuck": "Unblock the task",
    "over_budget": "Wrap up the task",
}


def challenges(task: Mapping[str, Any],
               halt_rules: Optional[Mapping[str, Sequence[str]]] = None, *,
               director_roles: Sequence[str] = DIRECTOR_ROLES) -> List[Dict[str, str]]:
    """The halting reports still standing (failed reviews, ...), each as ``{"item", "summary"}`` (the
    summary's title): a REPORT whose form hits ``halt_rules`` (``items.halts``). One is answered by a
    later ITEM under the same ``parent`` (fix work was added), by a RETRY of the item that made it, or
    by that item's next REPORT (a re-review that passes replaces it). Side-branch items and their
    reports are not looked at (``is_sub_item``); a follow-up turn's REPORT raises no new one."""
    items = folded(task)
    reviewers = {g["reviewer"] for g in flow_gates(task.get("entries") or ())}  # their gate handles a verdict
    standing: Dict[str, Mapping[str, Any]] = {}
    for e in task.get("entries") or ():
        action, key = e.get("action"), str(e.get("item"))
        if action == "ITEM" and not e.get("revises"):
            if not is_director_item(e, director_roles) and not is_sub_item(items, e.get("key"), director_roles):
                for k in [k for k in standing if (items.get(k) or {}).get("parent") == e.get("parent")]:
                    del standing[k]
        elif action == "RETRY":
            standing.pop(key, None)
        elif action == "REPORT" and key not in reviewers and not is_sub_item(items, key):
            if not halts(e.get("form") or {}, halt_rules):
                standing.pop(key, None)
            elif not e.get("followup"):
                standing[key] = e
    return [{"item": key, "summary": summary_title(e.get("summary"))} for key, e in standing.items()]


def _blocked_line(why: Why) -> str:
    return "; ".join(f"{b.key}: {b.reason or 'no reason given'}" for b in why.blocked) or "no item is blocked"


def director_role(task: Mapping[str, Any], default: Optional[str] = None, *,
                  director_roles: Sequence[str]) -> str:
    """The role of the task's director: its ``director`` setting, else another director role the task
    already holds an item of when it holds none of ``default`` (a task begun under another
    director role stays with it), else ``default`` (the first of ``director_roles`` when not given)."""
    dirs = tuple(director_roles)
    if task.get("director") in dirs:
        return task["director"]
    default = default or (dirs[0] if dirs else "")
    roles = {it.role for it in items_of(task.get("entries") or ()).values() if not it.parent}
    if default in roles:
        return default
    return next((r for r in dirs if r != default and r in roles), default)


def _review_scope(items: Mapping[str, Any], keys: Sequence[str], *, any_state: bool = False,
                  task: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Project one director turn into the affected threads, preserving board order. Only planner
    reviews count unless ``any_state`` (a routed stop: every stopped thread)."""
    keys = [k for k in keys if k in items and (any_state or items[k].get("review_state") == "planner")]
    if task is not None:  # the thread root, as transfer.project and its changes filter resolve it
        roots = list(dict.fromkeys(thread_root(task, k, items) for k in keys))
    else:
        roots = list(dict.fromkeys(items[k].get("parent") or k for k in keys))
    if not roots:
        return {}
    return {"scope": roots[0]} if len(roots) == 1 else {"scopes": roots}


def reconcile_idle(task: Mapping[str, Any], why: Optional[Why] = None, *, role: str,
            director_roles: Sequence[str],
            max_directors: int = DEFAULT_LIMITS.directors,
            flows: Optional[Mapping[str, Flow]] = None,
            halt_rules: Optional[Mapping[str, Sequence[str]]] = None) -> Result:
    """What an idle ``task`` needs next (module doc: the table). ``why`` defaults to ``why_idle(task)``.

    A plain task waits for a person unless directed. A directed task starts a new
    director item (``role``: the task's ``director``, else the fleet's default director passed in) with its ``why``, ``final``
    when over budget. ``max_directors`` caps the wakes in a row without a person's message
    (``consecutive_auto_wakes``): at the cap the task waits (over budget: closes BUDGET_LIMITED). It may
    not exceed ``ItemLimits.directors``. The latest blocked turn waits for intervention. A running or
    ready turn takes precedence over an autonomous wake.

    A task with a ``flow`` looks it up in ``flows`` (default: ``flowspec.FLOWS``, read at each call); an
    unknown name or a predicate that raises is a handler error (it raises)."""
    if not 1 <= max_directors <= DEFAULT_LIMITS.directors:
        raise ValueError(f"max_directors must be between 1 and {DEFAULT_LIMITS.directors} "
                         f"(ItemLimits.directors), got {max_directors}")
    if task.get("run") == "closed":
        return Wait("The task is closed.")
    why = why or why_idle(task)
    name = task.get("flow")
    if name:
        return _flow_idle(task, why, name, FLOWS if flows is None else flows, director_roles)
    entries = task.get("entries") or ()
    role = director_role(task, role, director_roles=director_roles)
    directed = is_directed_task(task)
    view = board(task, director_roles=director_roles, halt_rules=halt_rules)
    latest = next(reversed(view.directors), None)
    failed = next((b for b in why.blocked if b.role == role and (latest is None or latest == b.key)), None)
    if failed is not None:  # waits for a person whatever the budget (docs/design/blocked-item-report.md)
        reason = (failed.reason or "no reason given").splitlines()[0].rstrip(".")
        return Wait(f"Director blocked; reply, retry, or drop. {failed.key} ({role}): {reason}.")
    kind = why.kind
    ends = dead_ends(task, director_roles=director_roles)
    challenged = challenges(task, halt_rules, director_roles=director_roles)
    if kind == "drained" and (ends or challenged):
        kind = "stuck"  # the route stopped without a successor, or a review failed: a decision is needed
    if not directed:
        return Wait(_interactive_reason(task, why, kind, ends, challenged, director_roles, role))
    if kind == "drained" and routes_done(task, director_roles=director_roles):
        return Wait("All routes finished; review changes and close or add next step.")
    if not view.can_wake(role):
        return Wait(f"Director {role} is open or running, waiting for it to finish its turn.")
    blocked = [b for b in why.blocked if (view.items.get(b.key) or {}).get("review_state") != "human"]
    guides = unobserved_guides(task, role, director_roles=director_roles)
    stops = []
    if not blocked and kind != "over_budget" and (why.blocked or kind == "stuck"):
        stops = wake_reasons(task, role, director_roles=director_roles, halt_rules=halt_rules)
        if not why.blocked:  # an empty stuck board: only a plain stopped step routes; dead ends and failed reviews keep their wake
            stops = stops if not ends and not challenged and all(x["kind"] == "stopped" for x in stops) else []
        elif not stops and not guides:
            return Wait("Final review failed. A person must decide whether to retry with a note.")
    if kind in ("drained", "stuck") and not has_unobserved_input(task, role, director_roles=director_roles):
        # same board the planner already answered (e.g. it dropped the items itself): not a new turn
        return Wait(f"No new worker report since the {role}'s last turn; message it or add the next step.")
    if consecutive_auto_wakes(entries, role) >= max_directors:
        if kind == "over_budget":
            return Close(BUDGET_LIMITED, f"The task is over budget and its {role} was woken "
                                         f"{max_directors} times without finishing it.")
        return Wait(f"The {role} was woken {max_directors} times in a row; message it or close the task.")
    if stops:
        return _route_wake(task, role, stops, guides, director_roles, halt_rules)
    reason: Dict[str, Any] = {
        "kind": kind,
        "blocked": [{"key": b.key, "reason": b.reason, "role": b.role} for b in blocked],
        **_review_scope(view.items, [b.key for b in blocked]),
        "basis_id": why.basis_id,
    }
    if ends:
        reason["dead_ends"] = ends
    if challenged:
        reason["challenged"] = challenged
    title = _TITLES[kind]
    if kind == "stuck" and blocked:
        title += ": " + ", ".join(b.key for b in blocked)
    elif kind == "stuck" and ends:
        title += ": " + ", ".join(ends)
    if len(title) > TITLE_MAX_CHARS:
        title = title[:TITLE_MAX_CHARS - 1].rsplit(",", 1)[0] + "…"
    if guides and kind != "over_budget":
        title = _guide_why(reason, guides)
    return Wake(role=role, why=reason, final=kind == "over_budget", summary=title)


_observed_cursor = observed_cursor  # shared with agents.prompting (core.items)


def has_unobserved_input(task: Mapping[str, Any], role: str, *,
                         director_roles: Sequence[str]) -> bool:
    """Whether a worker REPORT / BLOCKED landed after ``role``'s observation cursor (the start of its last
    ``ok`` non-comment run). True when the director never ran. Human input is delivered by the
    HUMAN_REPLY / yield_return paths, not here; but a top-level human item's REPORT (an approval answered
    ``no``) reaches the director through no other path, so it counts."""
    entries = list(task.get("entries") or ())
    cursor = _observed_cursor(entries, role)
    if cursor < 0:
        return True
    items = folded(task)
    if unobserved_guides(task, role, director_roles=director_roles):
        return True
    for r in entries[cursor + 1:]:
        if r.get("action") == "FLOW_LOOP" and r.get("review_state") == "planner" and r.get("stage") == "stopped":
            return True  # a review gate stopped for the planner
        if any(s.get("result") and not is_sub_item(items, s.get("item")) for s in r.get("settle") or ()):
            return True  # a delegate's report completed a step that waited on it
        if r.get("action") not in ("REPORT", "BLOCKED") or r.get("followup") or is_sub_item(items, r.get("item")):
            continue
        it = items.get(r.get("item")) or {}
        role_ = it.get("role")
        if not role_ or role_ in director_roles:
            continue
        if role_ != HUMAN_ROLE:
            return True
        parent = items.get(it.get("parent")) if it.get("parent") else None
        if not (parent and parent.get("role") in director_roles):
            return True  # a top-level human item (e.g. approve-<key>) is not returned via yield_return
    return False


def _guide_why(why: Dict[str, Any], guides: Sequence[Mapping[str, Any]]) -> str:
    """Put ``guides`` into the wake reason ``why`` (kind ``guidance``); returns the wake's title."""
    if why.get("kind") in (None, "drained", "stuck") and not (why.get("blocked") or why.get("dead_ends") or why.get("challenged")):
        why["kind"] = "guidance"  # nothing else needs routing: the request is the whole reason
    why["guides"] = [dict(g) for g in guides]
    title = "Guide the worker: " + ", ".join(g["parent"] for g in guides)
    return title if len(title) <= TITLE_MAX_CHARS else title[:TITLE_MAX_CHARS - 1].rsplit(",", 1)[0] + "…"


def _holds(items: Mapping[str, Mapping[str, Any]], key: str) -> bool:
    """Whether halted item ``key`` holds an ``after`` dependant: one not dropped that its chosen
    ``next`` does not name (``items._Board._deps_done`` keeps it waiting)."""
    chosen = route_targets(items[key].get("next_chosen"))
    return any(key in (c.get("after") or ()) and k not in chosen and stored_state(c) not in (DONE, "dropped")
               for k, c in items.items())


def wake_reasons(task: Mapping[str, Any], role: Optional[str] = None, *,
                   director_roles: Sequence[str],
                   halt_rules: Optional[Mapping[str, Sequence[str]]] = None) -> List[Dict[str, Any]]:
    """The route stops the director has not seen (docs/design/branch-routing-and-waterfall.md §3.3B):
    each worker item whose ``parent`` is None or an open role-less thread root and whose latest
    terminal REPORT / BLOCKED landed after the director's latest run started, when it is blocked, a
    failed review or dead end, done with no chosen ``next`` and no sibling waiting for it, or halted
    (``is_halted``: a form value in ``halt_on``) while ``after`` dependants its chosen
    ``next`` does not name wait on it: they stay held, and only this branch stops; unrelated
    branches keep running. Each as ``{"key", "id", "kind"}`` (``kind``: ``blocked`` | ``challenged`` |
    ``dead_end`` | ``stopped`` | ``halted``), in board order of their records."""
    entries = list(task.get("entries") or ())
    role = role or director_role(task, director_roles=director_roles)
    since = observed_cursor(entries, role)
    items = folded(task)
    waits = waited_on(items) | flow_members(entries)
    # a gate of several steps stops on its role-less card; a human stop wakes nobody
    cards = {k for k, it in items.items() if not it.get("role") and it.get("review_state") == "planner"}
    failed = {c["item"] for c in challenges(task, halt_rules, director_roles=director_roles)}
    ends = set(dead_ends(task, director_roles=director_roles))
    at = {r.get("id"): i for i, r in enumerate(entries)}
    # a step a delegate completed stopped when the delegate reported, not when it did
    settled = {s["result"]: i for i, r in enumerate(entries) for s in r.get("settle") or () if s.get("result")}
    out: List[Dict[str, Any]] = []
    for k, it in items.items():
        if (it.get("review_state") == "human"
                or (not it.get("role") and k not in cards)
                or it.get("role") in director_roles or it.get("role") == HUMAN_ROLE
                or is_sub_item(items, k)):
            continue
        parent = items.get(it.get("parent")) if it.get("parent") else None
        if it.get("parent") and (
            parent is None
            or (stored_state(parent) not in (OPEN, DONE) if is_director_item(parent, director_roles)
                else stored_state(parent) != OPEN)
            or (parent.get("role") and not is_container(parent, items, director_roles))
        ):
            continue  # a yield's child (its parent resumes) or a step of a closed thread
        st = stored_state(it)
        rid = it.get("block") if st == BLOCKED_STATE else report_origin(entries, it.get("result")) if st == DONE else None
        if rid is None or max(at.get(rid, -1), settled.get(rid, -1)) <= since:
            continue
        if st == BLOCKED_STATE:
            kind = "blocked"
        elif k in failed and not it.get("next_chosen"):
            kind = "challenged"
        elif k in ends:
            kind = "dead_end"
        elif unrouted(it, waits):
            kind = "stopped"
        elif is_halted(it, halt_rules) and _holds(items, k):
            kind = "halted"
        else:
            continue
        stop = {"key": k, "id": rid, "kind": kind}
        rec = entries[at[rid]] if rid in at else {}
        if rec.get("route_error"):  # the creator's next was stale; the report was kept (blackboard._check_envelope)
            stop["route_error"] = rec["route_error"]
        out.append(stop)
    # kind="ready": a director-turn container whose children are all settled (done/dropped,
    # none running/blocked/staged/unrouted) and whose OWN next gate has not yet been executed.
    # This is the branch-level wake that replaces waiting for global idle (乙 model, t195 §step1).
    for k, it in items.items():
        if not is_director_item(it, director_roles) or not is_container(it, items, director_roles):
            continue
        # next gate must exist and not yet be chosen
        if not it.get("next") or it.get("next_chosen"):
            continue
        # all non-staged children must be settled (done/dropped) and none unrouted
        children = [c for c in items.values() if c.get("parent") == k and stored_state(c) != STAGED]
        if not children:
            continue
        if not all(stored_state(c) in (DONE, DROPPED) for c in children):
            continue
        if any(unrouted(c, waits) for c in children):
            continue
        # find the latest done-child record to use as the dedup id
        latest_pos, latest_rid = -1, None
        for c in children:
            if stored_state(c) == DONE:
                rid = report_origin(entries, c.get("result"))
                if rid:
                    pos = max(at.get(rid, -1), settled.get(rid, -1))
                    if pos > latest_pos:
                        latest_pos, latest_rid = pos, rid
        if latest_rid is None:
            # fall back to the container's own record (dropped-only children, or no REPORT found)
            latest_rid = report_origin(entries, it.get("result")) or next(
                (r.get("id") for r in reversed(entries) if r.get("action") == "ITEM" and r.get("key") == k), None)
            if latest_rid is None:
                continue
            latest_pos = at.get(latest_rid, -1)
        # dedup: skip if the director already observed this ready state
        if latest_pos <= since:
            continue
        out.append({"key": k, "id": latest_rid, "kind": "ready"})
    return sorted(out, key=lambda s: at.get(s["id"], -1))


def reconcile_stops(task: Mapping[str, Any], running: Sequence[str] = (), *, role: str,
                  director_roles: Sequence[str],
                  max_directors: int = DEFAULT_LIMITS.directors,
                  halt_rules: Optional[Mapping[str, Sequence[str]]] = None) -> Optional[Wake]:
    """Wake the director for a branch that stopped while other work still runs (spec §3.3B), or None.
    Only for a task that is not idle (``reconcile_idle`` has the idle task), directed, not over budget, whose
    director is not running or open and was not woken ``max_directors`` times in a row. ``why.basis_id``
    is the latest unseen stop's record id, so a stop the director already saw never wakes it again."""
    if task.get("flow") or not is_directed_task(task) or idle(task, running, director_roles=director_roles, halt_rules=halt_rules) or over_budget(task):
        return None
    role = director_role(task, role, director_roles=director_roles)
    if not board(task, running, director_roles=director_roles, halt_rules=halt_rules).can_wake(role):
        return None
    if consecutive_auto_wakes(task.get("entries") or (), role) >= max_directors:
        return None
    stops = wake_reasons(task, role, director_roles=director_roles, halt_rules=halt_rules)
    guides = unobserved_guides(task, role, director_roles=director_roles)
    if not stops and not guides:
        return None
    if not stops:  # only a worker waiting for guidance while other items run
        entries = task.get("entries") or ()
        basis = next((r.get("id") for r in reversed(entries) if r.get("action") == "ITEM" and r.get("key") == guides[-1]["key"]), None)
        why_g: Dict[str, Any] = {"basis_id": basis, "blocked": []}
        return Wake(role=role, why=why_g, summary=_guide_why(why_g, guides))
    return _route_wake(task, role, stops, guides, director_roles, halt_rules)


def _route_wake(task, role, stops, guides, director_roles, halt_rules) -> Wake:
    items = folded(task)
    why: Dict[str, Any] = {"kind": "route_stop", "basis_id": stops[-1]["id"],
                           **_review_scope(items, [s["key"] for s in stops], any_state=True, task=task),
                           "stops": [{"key": s["key"], "kind": s["kind"]} for s in stops],
                           "blocked": [{"key": b.key, "reason": b.reason, "role": b.role} for b in why_idle(task).blocked
                                       if items[b.key].get("review_state") != "human"]}
    ends = [s["key"] for s in stops if s["kind"] == "dead_end"]
    if ends:
        why["dead_ends"] = ends
    challenged = [c for c in challenges(task, halt_rules, director_roles=director_roles) if c["item"] in {s["key"] for s in stops}]
    if challenged:
        why["challenged"] = challenged
    title = "Route the stopped step: " + ", ".join(s["key"] for s in stops)
    if guides:  # the request must reach the planner too: the cursor passes it with this run
        title = _guide_why(why, guides) + "; " + title
    if len(title) > TITLE_MAX_CHARS:
        title = title[:TITLE_MAX_CHARS - 1].rsplit(",", 1)[0] + "…"
    return Wake(role=role, why=why, summary=title)


def _interactive_reason(task: Mapping[str, Any], why: Why, kind: str, ends: List[str],
                        challenged: List[Dict[str, str]],
                        director_roles: Sequence[str], role: str) -> str:
    """What an idle task that is not directed waits for, in one line."""
    if kind == "over_budget":
        return "Task reached cost cap; raise budget or close."
    if kind == "stuck":
        if why.blocked:
            detail = _blocked_line(why)
        elif ends:
            detail = "no next step after " + ", ".join(ends)
        elif challenged:
            detail = "a review failed: " + "; ".join(f"{c['item']}: {c['summary']}" for c in challenged)
        else:
            detail = "items wait"
        return f"Blocked / needs decision ({detail}); message {role} or retry/drop."
    if kind == "drained" and routes_done(task, director_roles=director_roles):
        return "All items done; review changes and close or add next step."
    if kind == "drained":
        return f"All items done; message {role} for next step or close."
    return f"Ready; add an item or message {role} to start."


def _flow_idle(task: Mapping[str, Any], why: Why, name: str, registry: Mapping[str, Flow],
               director_roles: Sequence[str]) -> Result:
    if name not in registry:
        raise KeyError(f"no flow is registered as {name!r}")
    if why.kind == "over_budget":
        return Close(BUDGET_LIMITED, f"Flow {name}: the task is over budget.")
    if why.kind == "stuck":
        return Wait(f"Flow {name}: an item is blocked, waiting for a person to retry or drop it "
                    f"({_blocked_line(why)}).")
    ends = dead_ends(task, director_roles=director_roles)
    if ends:
        return Wait(f"Flow {name}: no next step after {', '.join(ends)}, waiting for a person.")
    items = next_items(registry[name], task)
    if items:
        return items
    return Close(RESOLVED, f"Flow {name} is done.")


__all__ = ["Close", "Result", "Wait", "Wake", "challenges", "dead_ends", "director_role", "reconcile_idle", "reconcile_stops",
           "routes_done", "wake_reasons"]
