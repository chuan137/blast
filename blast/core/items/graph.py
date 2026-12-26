"""graph — routing, dependency graph, and declarative flow queries."""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Sequence, Tuple

from ..runs import pair_runs
from .model import (
    ITEM, FLOW, FLOW_LOOP, DONE, DROPPED, STAGED, BLOCKED_STATE,
    DIRECTOR_ROLES, Entries, ItemFields,
)
from .predicates import (
    _as_keys, route_targets, is_director_item, is_sub_item,
    report_origin, items_of,
)
from .state import stored_state, folded
from .threads import observed_cursor

GATE_RELEASED, GATE_ENDED = ("passed", "skipped"), ("passed", "skipped", "cancelled")


def halts(values: Mapping[str, Any], halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    if halt_rules is None:
        from ..fleet import builtin_coding_fleet
        halt_rules = builtin_coding_fleet().halt_rules()
    return any(
        values.get(name) is not None and str(values[name]).lower() in {str(b).lower() for b in bad}
        for name, bad in halt_rules.items()
    )

def is_halted(it: Mapping[str, Any], halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    st = stored_state(it)
    if st != DONE:
        return st == BLOCKED_STATE
    return halts(it.get("form_values") or {}, halt_rules) or (bool(route_targets(it.get("next"))) and not it.get("next_chosen"))

def _activators(items: Mapping[str, Mapping[str, Any]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for k, it in items.items():
        for t in route_targets(it.get("next")):
            if t != k:
                out.setdefault(t, []).append(k)
    return out

def _fixpoint(items: Mapping[str, Mapping[str, Any]], seed: Set[str],
              pred: Callable[[str, Mapping[str, Any], Set[str]], bool]) -> Set[str]:
    gone = set(seed)
    while True:
        added = {k for k, it in items.items() if k not in gone and pred(k, it, gone)}
        if not added:
            return gone
        gone |= added

def dependants(task: Mapping[str, Any], keys: Iterable[str]) -> Set[str]:
    """Items depending on ``keys`` (via ``after`` or exclusive ``next`` activation), excluding ``keys``."""
    items = folded(task)
    acts, start = _activators(items), set(keys)
    return _fixpoint(items, start, lambda k, it, gone: (
        (stored_state(it) == STAGED and bool(acts.get(k)) and all(a in gone for a in acts[k]))
        or any(a in gone for a in it.get("after") or ())
    )) - start

def unreachable_staged(items: Mapping[str, Mapping[str, Any]], controlled: Iterable[str] = ()) -> List[str]:
    """Staged items that no route can activate any longer, in board order. ``controlled``: flow heads
    whose activation is a binding (``flow_bindings``); the flow judges their reachability."""
    acts = _activators(items)
    gone = _fixpoint(items, set(), lambda k, it, g: stored_state(it) == STAGED and (
        any(stored_state(items.get(a) or {}) == DROPPED or a in g for a in it.get("after") or ())
        or (bool(it.get("flow_id")) and bool(it.get("parent"))
            and (it["parent"] in g or (items.get(it["parent"]) or {}).get("state") == DROPPED))
        or (k not in controlled and bool(acts.get(k)) and all(
            a in g or stored_state(items[a]) == DROPPED
            or (stored_state(items[a]) == DONE and k not in route_targets(items[a].get("next_chosen")))
            for a in acts[k]
        ))
    ))
    return [k for k in items if k in gone]


def flow_gates(entries: Entries) -> List[Dict[str, Any]]:
    """Every review gate of the task's flows: its definition, ``card`` (the root item that projects it),
    its latest ``FLOW_LOOP`` state (``stage``, ``rounds``, ``review_state``, ``fix``) and that
    record's ``loop`` id."""
    gates: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in entries:
        if r.get("action") == FLOW:
            for key, g in (r.get("review_gates") or {}).items():
                gates[(r["flow_id"], key)] = {
                    **g, "flow_id": r["flow_id"], "gate_key": key, "card": g["reviewer"].rsplit("/", 1)[0],
                    "stage": "waiting", "rounds": 0, "review_state": None, "fix": [], "loop": None,
                    "baseline": {}, "increment": {}}
        elif r.get("action") == FLOW_LOOP:
            gate = gates.get((r.get("flow_id"), r.get("gate_key")))
            if gate is not None:
                gate.update({k: r.get(k) for k in ("stage", "rounds", "review_state", "fix")}, loop=r.get("id"))
                gate.update({k: r[k] for k in ("baseline", "increment") if r.get(k) is not None})
    return list(gates.values())


def review_cards(entries: Entries) -> Dict[str, Dict[str, Any]]:
    """One summary per gate root, shared by dashboard and CLI."""
    return {g["card"]: {k: g[k] for k in ("flow_id", "gate_key", "reviewer", "scope", "stage", "rounds", "max_rounds", "review_state")}
            for g in flow_gates(entries)}


def flow_bindings(entries: Entries) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for r in entries:
        if r.get("action") == FLOW:
            out.update(r.get("bindings") or {})
    return out


def flow_controlled(entries: Entries) -> Set[str]:
    return {k for k, b in flow_bindings(entries).items() if b.get("gates") or b.get("join")}


def flow_members(entries: Entries) -> Set[str]:
    """Reviewed items and reviewers: their gate drives them, so they are no route stop of their own."""
    return {k for g in flow_gates(entries) for k in (*g["targets"], g["reviewer"])}


def _changed_runs(entries: Entries) -> List[Tuple[str, str, Mapping[str, Any]]]:
    """``(item, finished id, data.git)`` of every finished run that changed its item's files, oldest first."""
    runs = sorted((r for r in pair_runs(list(entries)) if r["finished"]), key=lambda r: r["finish_idx"])
    return [(r["started"].get("item"), r["finished"]["id"], git) for r in runs
            if (git := (r["finished"].get("data") or {}).get("git") or {}).get("turn_files") != 0
            and (git.get("diff_ref") or git.get("turn_diff_ref") or git.get("turn_files"))]


def diff_versions(entries: Entries) -> Dict[str, str]:
    """``{item: id of its latest finished run that changed its diff}``: what a review baseline records."""
    return {item: run for item, run, _ in _changed_runs(entries)}


def dead_ends(task: Mapping[str, Any], *, director_roles: Iterable[str]) -> List[str]:
    """Done route items whose prefilled ``next`` chose nothing and remain unanswered."""
    entries = list(task.get("entries") or ())
    at, directors, items = {r.get("id"): i for i, r in enumerate(entries)}, tuple(director_roles), folded(task)
    turns = {k for k, it in items.items() if is_director_item(it, directors)}

    def answered(it: Mapping[str, Any]) -> bool:
        i = at.get(report_origin(entries, it.get("result")))
        return i is not None and any(
            (r.get("action") == "HUMAN_REPLY" and not r.get("agent"))
            or (r.get("action") in ("REPORT", "BLOCKED") and r.get("item") in turns)
            for r in entries[i + 1:]
        )

    return [
        k for k, it in items.items()
        if not is_sub_item(items, k, directors) and stored_state(it) == DONE
        and it.get("next") not in (None, "", [], {}) and not it.get("next_chosen") and not answered(it)
    ]

def routes_done(task: Mapping[str, Any], *, director_roles: Iterable[str]) -> bool:
    """Explicit done parks a route. A compiled flow's implicit done returns to its director first."""
    every = folded(task)
    d_roles = tuple(director_roles)
    items = {k: it for k, it in every.items()
             if not is_director_item(it, d_roles) and not is_sub_item(every, k, d_roles)}

    def is_top_level(it: Mapping[str, Any]) -> bool:
        p = it.get("parent")
        if not p:
            return True
        parent = every.get(p) if p else None
        return parent is not None and is_director_item(parent, d_roles)
    ends = [it for it in items.values() if is_top_level(it) and stored_state(it) == DONE
            and DONE in _as_keys(it.get("next_chosen"))]
    if not ends:
        return False
    if is_directed_task_check(task) and any(it.get("flow_id") for it in ends):
        entries = task["entries"]
        positions = {r["id"]: i for i, r in enumerate(entries) if r.get("id")}
        for it in ends:
            if it.get("flow_id"):
                role = task.get("director") or (every.get(it.get("by")) or {}).get("role")
                if role in d_roles and positions.get(it.get("result"), -1) > observed_cursor(entries, role):
                    return False
    return not dead_ends(task, director_roles=d_roles) and all(
        stored_state(it) in (DONE, DROPPED, STAGED) for it in items.values()
    )

def is_directed_task_check(t: Mapping[str, Any]) -> bool:
    """Local alias to avoid importing from predicates (would create circular import via board.py)."""
    from .predicates import is_directed_task
    return is_directed_task(t)

def drained_waiting(task: Mapping[str, Any], running: Iterable[str] = (), *, director_roles: Iterable[str]) -> bool:
    from .predicates import is_runnable_task
    from .status import idle
    if not is_runnable_task(task) or not idle(task, running, director_roles=director_roles):
        return False
    has_workers = any(not is_director_item(it, director_roles) for it in items_of(task.get("entries") or ()).values())
    return has_workers and why_idle_check(task).kind == "drained" and (
        not is_directed_task_check(task) or routes_done(task, director_roles=director_roles)
    )

def why_idle_check(task: Mapping[str, Any]) -> Any:
    from .status import why_idle
    return why_idle(task)

def waited_on(items: Mapping[str, Mapping[str, Any]]) -> Set[str]:
    return {a for it in items.values() if stored_state(it) != DROPPED for a in it.get("after") or ()}

def unrouted(it: Mapping[str, Any], waits: Set[str]) -> bool:
    return stored_state(it) == DONE and not it.get("next_chosen") and it.get("key") not in waits

def thread_stops(task: Mapping[str, Any], key: str, items: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[str]:
    items = folded(task) if items is None else items
    entries = task.get("entries") or ()
    at = {r.get("id"): i for i, r in enumerate(entries)}
    last_add = max((i for i, r in enumerate(entries) if r.get("action") == ITEM
                    and r.get("parent") == key and not is_sub_item(items, r.get("key"))), default=-1)
    waits = waited_on(items) | flow_members(entries)
    return [
        k for k, c in items.items()
        if c.get("parent") == key and not is_sub_item(items, k)
        and unrouted(c, waits) and at.get(report_origin(entries, c.get("result")), -1) > last_add
    ]

def blocked_delegates(items: Mapping[str, Mapping[str, Any]], key: str) -> List[str]:
    mine = [(k, c) for k, c in items.items()
            if (c.get("delegated_for") or {}).get("item") == key and stored_state(c) not in (DONE, DROPPED)]
    return [k for k, _ in mine] if mine and all(stored_state(c) == BLOCKED_STATE for _, c in mine) else []
