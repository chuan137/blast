"""``type: role`` form fields: who resolves them and what their resolution changes
(docs/design/form-role-fields.md §3.3). Pure functions over a task's folded items and records; the
engine (``blackboard``) appends what they return.

A pending value is ``{"role": R}``, a resolved one ``{"role", "item", "report", "tree", <core
fields>}``. The delegate of field ``F`` is the item ``<scope>/<F>``: ``scope`` is the role-less
container of the reporting item, else the item itself."""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .common import AGENT_STARTED
from .forms import ROLE, Field
from .items import (BLOCKED_STATE, DONE, DROPPED, OPEN, RUNNING, is_comment_run, is_planned_item, stored_state)

Items = Mapping[str, Mapping[str, Any]]


def is_pending(value: Any) -> bool:
    return isinstance(value, Mapping) and bool(value.get("role")) and not value.get("report")


def pending_fields(values: Optional[Mapping[str, Any]]) -> List[str]:
    return [k for k, v in (values or {}).items() if is_pending(v)]


def container_of(items: Items, key: str) -> Optional[str]:
    """The role-less container planned item ``key`` is a step of, or None."""
    parent = (items.get(key) or {}).get("parent")
    if parent and parent in items and not items[parent].get("role") and is_planned_item(items, items[key]):
        return parent
    return None


def delegate_key(items: Items, key: str, name: str) -> str:
    return f"{container_of(items, key) or key}/{name}"


def role_values(schema: Sequence[Field], old: Mapping[str, Any], items: Items, key: str,
                cur_tree: Optional[str], base_tree: Optional[str]) -> Dict[str, Any]:
    """What each role field of a report of item ``key`` holds: None (switched off, nothing to check,
    or its delegate dropped by a person), the resolved value it had while the tree it was resolved on
    still is the tree, else pending."""
    out: Dict[str, Any] = {}
    changed = bool(cur_tree and base_tree and cur_tree != base_tree)
    for f in schema:
        if f.type != ROLE:
            continue
        role = f.value.get("role") if isinstance(f.value, Mapping) else f.role
        have = old.get(f.name)
        need = changed if f.when == "has_diff" else True
        if not role or stored_state(items.get(delegate_key(items, key, f.name)) or {}) == DROPPED:
            out[f.name] = None
        elif (isinstance(have, Mapping) and have.get("report")
              and (not need or cur_tree is None or have.get("tree") == cur_tree)):
            out[f.name] = dict(have)
        else:
            out[f.name] = {"role": role} if need else None
    return out


def _waiting(items: Items, scope: str, name: str) -> List[str]:
    """The items whose field ``name`` waits for the delegate under ``scope``."""
    return [k for k, it in items.items()
            if it.get("delegating") and stored_state(it) in (OPEN, RUNNING)
            and name in pending_fields(it.get("form_values"))
            and (container_of(items, k) or k) == scope]


def _positions(entries: Sequence[Mapping[str, Any]]) -> Dict[Any, int]:
    return {r.get("id"): i for i, r in enumerate(entries)}


def due(items: Items, entries: Sequence[Mapping[str, Any]]) -> List[Tuple[str, str, str]]:
    """``(delegate key, item it serves, field)`` of every delegate to create or reopen now: some item
    waits on it, every planned step of its container has reported, and it is not already open."""
    groups: Dict[Tuple[str, str], None] = {}
    for k, it in items.items():
        if it.get("delegating"):
            for name in pending_fields(it.get("form_values")):
                groups[(container_of(items, k) or k, name)] = None
    at = _positions(entries)
    out: List[Tuple[str, str, str]] = []
    for scope, name in groups:
        waiting = _waiting(items, scope, name)
        if not waiting:
            continue
        if not (items.get(scope) or {}).get("role") and any(
                c.get("parent") == scope and is_planned_item(items, c) and not c.get("delegating")
                and stored_state(c) in (OPEN, RUNNING) for c in items.values()):
            continue  # the container's barrier
        last = max(waiting, key=lambda k: at.get(items[k]["delegating"], -1))
        key = f"{scope}/{name}"
        helper = items.get(key)
        if helper is not None:
            state = stored_state(helper)
            if state not in (DONE, BLOCKED_STATE):
                continue
            if state == BLOCKED_STATE and at.get(items[last]["delegating"], -1) <= at.get(helper.get("block"), -1):
                continue  # nothing new since it blocked
        out.append((key, last, name))
    return out


def run_start(entries: Sequence[Mapping[str, Any]], key: str) -> Tuple[int, Optional[Mapping[str, Any]]]:
    """Board index and record of the latest non-comment AGENT_STARTED of ``key``; ``(-1, None)``."""
    for i in range(len(entries) - 1, -1, -1):
        r = entries[i]
        if r.get("action") == AGENT_STARTED and r.get("item") == key and not is_comment_run(r):
            return i, r
    return -1, None


def covered(items: Items, entries: Sequence[Mapping[str, Any]], helper: str, name: str) -> List[str]:
    """The waiting items whose report the delegate's current run saw (all of them without a run)."""
    scope = helper[: -len(name) - 1]
    start, _ = run_start(entries, helper)
    at = _positions(entries)
    return [k for k in _waiting(items, scope, name) if start < 0 or at.get(items[k]["delegating"], -1) < start]


def waived(items: Items, dropped: Sequence[str]) -> List[Tuple[str, List[Dict[str, Any]]]]:
    """``(delegate, settle entries)`` for the delegates a DROP named: the items that waited on one
    are settled with the field waived (None)."""
    out = []
    for key in dropped:
        want = (items.get(key) or {}).get("delegated_for")
        if not want:
            continue
        name = want.get("field")
        settle = [{"item": k, "form": {**(items[k].get("form_values") or {}), name: None}}
                  for k in _waiting(items, key[: -len(name) - 1], name) if k not in dropped]
        if settle:
            out.append((key, settle))
    return out
