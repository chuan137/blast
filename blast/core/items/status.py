"""board — _Board, task status readers."""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from ..common import summary_text
from .model import (
    ITEM, REPORT, BLOCKED, HUMAN_REPLY, RETRY, DROP, WAKE,
    DONE, DROPPED, STAGED, OPEN, RUNNING, BLOCKED_STATE,
    DIRECTOR_ROLES, HUMAN_ROLE,
    Item, ItemFields, ItemState, Why, Blocked, WhyKind, Entries,
)
from .predicates import (
    _as_keys, _rfind, route_targets,
    is_director_item, is_container, is_guide_item, is_sub_item,
    held, over_budget,
    items_of,
)
from .state import stored_state, folded
from .graph import (
    flow_bindings, flow_gates, GATE_ENDED, GATE_RELEASED,
    blocked_delegates, is_halted, thread_stops,
)
from .threads import open_reply


class _Board:
    """Single-pass projection over a task's folded item state."""

    def __init__(self, task: Mapping[str, Any], running: Iterable[str], *,
                 director_roles: Iterable[str] = DIRECTOR_ROLES,
                 halt_rules: Optional[Mapping[str, Iterable[str]]] = None):
        self.task, self.items, self.running = task, folded(task), set(running)
        self.held, self.over_budget = held(task), over_budget(task)
        self.director_roles, self.halt_rules = tuple(director_roles), halt_rules
        self.bindings = flow_bindings(task.get("entries") or ())
        self.done = {k for k, it in self.items.items() if stored_state(it) == DONE}
        gates = flow_gates(task.get("entries") or ())
        self.gated = {g["card"] for g in gates if g["stage"] not in GATE_ENDED}
        self.released = {g["card"] for g in gates if g["stage"] in GATE_RELEASED}

        self.directors = {k: it for k, it in self.items.items() if is_director_item(it, self.director_roles)}
        self.director_running = any(it.get("run") or k in self.running for k, it in self.directors.items())
        self.director_queue = self._director_queue()

    def _director_queue(self) -> List[str]:
        """Order by the event that made a turn eligible, including delayed yield returns."""
        order = {k: -1 for k, it in self.directors.items() if stored_state(it) == OPEN and self._ready(it)}
        if not order:
            return []
        for i, rec in enumerate(self.task.get("entries") or ()):
            act = rec.get("action")
            key = rec.get("key") if act == ITEM else rec.get("item")
            if key in order and (
                (act == ITEM and not rec.get("revises")) or act == WAKE
                or (act == RETRY and not rec.get("comment"))
                or (act == HUMAN_REPLY and not rec.get("open") and not rec.get("agent"))
            ):
                order[key] = i
            if act in (REPORT, BLOCKED, DROP) or (
                act == HUMAN_REPLY and not rec.get("open") and not rec.get("agent")
            ):
                for child in rec.get("keys") or [key]:
                    parent = (self.items.get(child) or {}).get("parent")
                    if parent in order and self.directors[parent].get("yielding"):
                        order[parent] = i
        return sorted(order, key=lambda k: (not self.directors[k].get("final"), order[k]))

    def can_wake(self, role: str) -> bool:
        if self.director_running or role in self.running:
            return False
        if any(self.directors[k].get("final") or not self.over_budget for k in self.director_queue):
            return False
        latest = next(reversed(self.directors.values()), {})
        return stored_state(latest) != BLOCKED_STATE

    def state(self, key: str) -> ItemState:
        it = self.items[key]
        st = stored_state(it, running=key in self.running or bool(it.get("run")))
        if st in (DONE, DROPPED, BLOCKED_STATE, STAGED):
            return st
        if key in self.running or it.get("run"):
            return "running"
        if self.held:
            return "waiting"
        if key in self.directors:
            return "ready" if not self.director_running and self.director_queue[:1] == [key] else "waiting"
        return "ready" if st == OPEN and self._ready(it) else "waiting"

    def _ready(self, it: ItemFields) -> bool:
        served = (it.get("delegated_for") or {}).get("item")
        if (served and (self.items.get(served) or {}).get("run")) or (
            it.get("delegating") and not blocked_delegates(self.items, it.get("key"))
        ) or is_guide_item(self.items, it, self.director_roles):
            return False
        return (self._deps_done(it) and it.get("role") != HUMAN_ROLE
                and (self._children_settled(it) or self._person_spoke(it)))

    def _person_spoke(self, it: ItemFields) -> bool:
        return (it.get("role") in self.director_roles and bool(it.get("reply"))
                and open_reply(self.task, it.get("key"), pending_only=True) is not None)

    def _deps_done(self, it: ItemFields) -> bool:
        key = it.get("key")
        for source in self.bindings.get(key, {}).get("frozen_by", ()):
            if self.items[source].get("run") or stored_state(self.items[source]) not in (DONE, DROPPED, STAGED):
                return False
        return all(a not in self.gated and (self._passed(a, it) or (
            a in self.done and (not is_halted(self.items[a], self.halt_rules)
                                or key in route_targets(self.items[a].get("next_chosen"))
                                or self._route_dropped(a))
        )) for a in it.get("after") or ())

    def _route_dropped(self, a: str) -> bool:
        it, targets = self.items[a], route_targets(self.items[a].get("next"))
        return not it.get("next_chosen") and bool(targets) and all(
            stored_state(self.items.get(t) or {}) == DROPPED for t in targets if t != DONE
        )

    def _passed(self, a: str, it: ItemFields) -> bool:
        dep, parent = self.items.get(a) or {}, it.get("parent")
        parent_item = self.items.get(parent) or {} if parent else {}
        parent_is_container = (is_container(parent_item, self.items, self.director_roles)
                               or not parent_item.get("role"))
        return bool(dep.get("delegating") and parent and dep.get("parent") == parent
                    and not any(isinstance(v, Mapping) and v.get("individual")
                                for v in (dep.get("form_values") or {}).values())
                    and parent_is_container)

    def _children_settled(self, it: ItemFields) -> bool:
        if is_container(it, self.items, self.director_roles) or not it.get("role"):
            settled = (DONE, DROPPED)
        else:
            settled = (DONE, DROPPED, BLOCKED_STATE)
        return all(stored_state(c) in settled for c in self.items.values()
                   if c.get("parent") == it.get("key") and stored_state(c) != STAGED)

    def on_person(self, key: str) -> bool:
        it = self.items[key]
        return (self.state(key) == "waiting" and self._deps_done(it) and self._children_settled(it)
                and stored_state(it, running=False) == OPEN and it.get("role") == HUMAN_ROLE)

    def ready(self) -> List[Item]:
        return [Item.from_record(it) for k, it in self.items.items()
                if self.state(k) == "ready" and it.get("role") and (it.get("final") or not self.over_budget)]

    def ready_containers(self) -> List[Item]:
        return [
            Item.from_record(it) for k, it in self.items.items()
            if self.state(k) == "ready"
            and (is_container(it, self.items, self.director_roles) or not it.get("role"))
            and k not in self.directors
            and k not in self.gated
            and (k in self.released or any(stored_state(c) == DONE and DONE in _as_keys(c.get("next_chosen"))
                                           for c in self.items.values() if c.get("parent") == k))
            and not thread_stops(self.task, k, self.items)
        ]

    def idle(self) -> bool:
        if self.held:
            return False
        keys = list(self.items)
        return (not any(self.state(k) == "running" or k in self.running for k in keys)
                and not self.ready() and not self.ready_containers()
                and not any(self.on_person(k) for k in keys))

    def why_idle(self) -> Why:
        entries = self.task.get("entries") or ()
        by_id = {r.get("id"): r for r in entries}
        blocked = tuple(
            Blocked(k, summary_text((by_id.get(it.get("block")) or {}).get("summary")), it.get("role"))
            for k, it in self.items.items() if self.state(k) == "blocked" and not is_sub_item(self.items, k)
        )
        last = next((r.get("id") for r in reversed(entries) if r.get("action") != "ITEM_UPDATED"), None)
        kind: WhyKind = (
            "over_budget" if self.over_budget else "stuck" if blocked else "start" if not self.items
            else "drained" if all(self.state(k) in ("done", "dropped", "staged")
                                  for k in self.items if not is_sub_item(self.items, k))
            else "stuck"
        )
        return Why(kind, blocked, last)


def board(task: Mapping[str, Any], running: Iterable[str] = (), *, director_roles: Iterable[str] = DIRECTOR_ROLES,
          halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> _Board:
    return _Board(task, running, director_roles=director_roles, halt_rules=halt_rules)

def item_state(task: Mapping[str, Any], key: str, running: Iterable[str] = ()) -> ItemState:
    return _Board(task, running).state(key)

def ready(task: Mapping[str, Any], running: Iterable[str] = (), *, director_roles: Iterable[str] = DIRECTOR_ROLES,
          halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> List[Item]:
    return _Board(task, running, director_roles=director_roles, halt_rules=halt_rules).ready()

def idle(task: Mapping[str, Any], running: Iterable[str] = (), *, director_roles: Iterable[str] = DIRECTOR_ROLES,
         halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    return _Board(task, running, director_roles=director_roles, halt_rules=halt_rules).idle()

def why_idle(task: Mapping[str, Any]) -> Why:
    return _Board(task, ()).why_idle()

def item_result(task: Mapping[str, Any], key: str) -> Dict[str, Any]:
    it = folded(task).get(key) or {}
    rec = next((r for r in task.get("entries") or () if r.get("id") == it.get("result")), None) or {}
    out: Dict[str, Any] = {
        "summary": rec.get("summary"), "refs": list(rec.get("refs") or ()), "form": dict(it.get("form_values") or {}),
    }
    if rec.get("declined") or it.get("declined"):
        out["declined"] = True
    return out

def branch_returns(task: Mapping[str, Any], key: str) -> Dict[str, Any]:
    return {
        k: item_result(task, k) for k, it in folded(task).items()
        if it.get("parent") == key and stored_state(it) == DONE and DONE in _as_keys(it.get("next_chosen"))
    }

def handoff_return(task: Mapping[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """Delegation handoff payload for ``key``'s next run, or None."""
    items = folded(task)
    it = items.get(key) or {}
    if it.get("run"):
        return None
    by_id = {r.get("id"): r for r in task.get("entries") or ()}
    rec = by_id.get(it["handoff"]) if it.get("handoff") else None
    if rec is not None:
        return {rec.get("item"): {
            "summary": rec.get("summary"), "refs": list(rec.get("refs") or ()), "form": dict(rec.get("form") or {}),
        }}
    stuck = blocked_delegates(items, key) if it.get("delegating") else []
    if not stuck:
        return None
    return {k: {"blocked": True, "reason": summary_text((by_id.get(items[k].get("block")) or {}).get("summary"))}
            for k in stuck}

def yield_return(task: Mapping[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """Return payload for ``key`` resuming from a YIELD, or None if not resuming."""
    from .model import YIELD, HUMAN_ROLE, DROPPED, BLOCKED_STATE
    b = _Board(task, ())
    it = b.items.get(key) or {}
    if not it.get("yielding") or it.get("run") or (b._person_spoke(it) and not b._children_settled(it)):
        return None
    out = branch_returns(task, key)
    entries = task.get("entries") or ()
    at = _rfind(entries, lambda r: r.get("action") == YIELD and r.get("item") == key)
    if at >= 0:
        kids = set(entries[at].get("children") or ())
        by_id = {r.get("id"): r for r in entries}
        for r in entries[at + 1:]:
            if r.get("action") == DROP and r.get("author") == HUMAN_ROLE:
                for k in r.get("keys") or ():
                    if k in kids:
                        out[k] = {"dropped": True, "summary": r.get("summary") or {}}
        for k in kids:
            if k in b.items and stored_state(b.items[k]) == BLOCKED_STATE:
                out[k] = {"blocked": True, "reason": summary_text((by_id.get(b.items[k].get("block")) or {}).get("summary"))}
    return out
