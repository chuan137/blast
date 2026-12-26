"""Admission rules for new items: ``validate_add`` checks and form-binds a batch before it reaches the board.

Pure functions over task entries. It reads ``items``; ``items`` never imports it.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from ..common import validate_input_prompt, validate_refs
from .model import DEFAULT_LIMITS, DONE, DROP, DROPPED, HUMAN_ROLE, Item, ItemLimits, ItemRejected, OPEN, RoleTraits, STAGED
from .forms import _spec, bind_form
from .state import folded, stored_state
from .predicates import is_container, is_director_item, next_targets
from .threads import items_of

def depth_of(parents: Mapping[str, Optional[str]], key: str) -> int:
    n, seen = 1, {key}
    while parents.get(key):
        key = parents[key]
        if key in seen:
            raise ItemRejected(f"parent cycle at {key!r}")
        seen.add(key)
        n += 1
    return n

def validate_add(task: Mapping[str, Any], items: Iterable[Item], *, roles: Mapping[str, RoleTraits],
                 from_handler: bool = False, limits: ItemLimits = DEFAULT_LIMITS,
                 creator: Optional[Item] = None, yielding: bool = False,
                 templates: Optional[Mapping[str, Any]] = None,
                 form_defaults: Optional[Mapping[str, Any]] = None) -> List[Item]:
    """Validate and form-bind a batch of new items, returning those not already on the board."""
    entries = task.get("entries") or ()
    board_items = items_of(entries)
    dropped = {k for r in entries if r.get("action") == DROP for k in r.get("keys") or () if isinstance(k, str)}
    states = {k: stored_state(v) for k, v in folded(task).items()}
    ct = roles.get(creator.role) if creator is not None and creator.role else None
    new: Dict[str, Item] = {}
    items = list(items)  # allow multiple traversals
    # A flow-synthesized group container has a director role but is allowed in a batch that
    # also contains its children (parent == container.key).  Identified by flow_id presence.
    flow_container_keys: Set[str] = {
        it.key for it in items
        if it.flow_id and (roles.get(it.role) or RoleTraits()).directs
        and any(c.parent == it.key for c in items)
    }
    for it in items:
        guide = bool(yielding and it.role and (roles.get(it.role) or RoleTraits()).directs
                     and ct is not None and not ct.directs and creator and creator.role != HUMAN_ROLE)
        _check_item(it, roles, from_handler, guide=guide, flow_container=it.key in flow_container_keys)
        old = board_items.get(it.key)
        if old is not None and (old == it or old == bind_form(it, templates)
                                or old == bind_form(it, templates, _spec(old).prefilled())):
            continue
        it = bind_form(it, templates, form_defaults)
        have = board_items.get(it.key) or new.get(it.key)
        if have is not None:
            if have != it:
                raise ItemRejected(f"item {it.key!r} is already on the board with different content")
            continue
        new[it.key] = it

    ids, every = {r.get("id") for r in entries}, {**board_items, **new}
    # (Y) The creator turn itself is the root parent for dispatched children; include it so that
    # parent-exists checks resolve even when the task board is empty (compile-only tests).
    if creator is not None and creator.key not in every:
        every[creator.key] = creator
    # When creator is the root parent (a container dispatching children), all items in the
    # batch may say next=done: the container lifecycle allows it.  Detect by checking whether
    # any item has parent==creator.key (i.e. creator IS the container).
    creator_is_root = creator is not None and any(
        getattr(it, "parent", it.get("parent") if isinstance(it, dict) else None) == creator.key
        for it in list(new.values())
    )
    may_done = yielding or creator is None or DONE in next_targets(creator.next) or creator_is_root

    def check_sibling(it: Item, ref: str, verb: str, unknown_msg: str, kind: str) -> None:
        if ref in dropped:
            raise ItemRejected(f"item {it.key!r} {verb} {ref!r}, which was dropped")
        if ref not in every:
            raise ItemRejected(f"item {it.key!r} {unknown_msg}")
        if every[ref].parent != it.parent:
            raise ItemRejected(
                f"item {it.key!r} {verb} {ref!r}, which is not a sibling "
                f"(parent {every[ref].parent!r}, not {it.parent!r}): {kind} stays in one container"
            )

    for it in new.values():
        if it.under and it.under not in ids:
            raise ItemRejected(f"item {it.key!r} is under {it.under!r}, which is no message of the task")
        if it.parent is not None and it.parent not in every:
            raise ItemRejected(f"item {it.key!r} has parent {it.parent!r}, which is no item of the task")
        root = (it.parent is not None
                and (is_container(every[it.parent], every) or every[it.parent].role is None))
        if it.parent is not None and states.get(it.parent) in (DONE, DROPPED) and not (root and states.get(it.parent) == DONE):
            raise ItemRejected(f"item {it.key!r}: its parent {it.parent!r} is {states[it.parent]}")
        for a in it.after:
            check_sibling(it, a, "waits for", f"waits for unknown item {a!r}", "after")
        for t in next_targets(it.next):
            if t == DONE:
                if not (may_done or root):
                    raise ItemRejected(f"item {it.key!r}: only a next its creator prefilled with done may say done")
                continue
            if t == it.key:
                raise ItemRejected(f"item {it.key!r} has itself as next")
            check_sibling(it, t, "has next", f"has unknown next {t!r}", "next")
            if t in board_items and states.get(t) not in (STAGED, OPEN):
                raise ItemRejected(f"item {it.key!r} has next {t!r}, which is already {states.get(t)}: next only points forward")

    _check_acyclic(new, every)
    parents = {k: v.parent for k, v in every.items()}
    if max((depth_of(parents, k) for k in new), default=0) > limits.depth:
        raise ItemRejected(f"items nest at most {limits.depth} deep")
    d_roles = [r for r, tr in roles.items() if tr.directs]
    if sum(not is_director_item(it, d_roles) for it in every.values()) > limits.items:
        raise ItemRejected(f"a task holds at most {limits.items} items")
    return list(new.values())

def _check_item(it: Item, roles: Mapping[str, RoleTraits], from_handler: bool,
                guide: bool = False, flow_container: bool = False) -> None:
    if not isinstance(it.key, str) or not it.key:
        raise ItemRejected("item key must be a non-empty string")
    if ":" in it.key:
        raise ItemRejected(f"item key {it.key!r} may not contain ':'")
    if "@" in it.key and not from_handler:
        raise ItemRejected(f"item key {it.key!r} may not contain '@' (reserved for director items)")
    if it.role is None and it.model is not None:
        raise ItemRejected(f"item {it.key!r} has no role, so it has no model")
    traits = RoleTraits() if it.role is None else (roles.get(it.role) if isinstance(it.role, str) else None)
    if traits is None:
        raise ItemRejected(f"item {it.key!r} has unknown role {it.role!r}")
    if it.model is not None:
        from ...policy import codex_srt_refusal
        refusal = codex_srt_refusal(it.model)
        if refusal:
            raise ItemRejected(f"item {it.key!r}: {refusal}")
        raise ItemRejected("configure role models in project settings")
    if traits.directs and not from_handler and not guide and not flow_container:
        raise ItemRejected(f"item {it.key!r}: only the task handler may add {it.role!r} (a director role)")
    if isinstance(it.max_attempts, bool) or not isinstance(it.max_attempts, int) or it.max_attempts < 1:
        raise ItemRejected(f"item {it.key!r}: max_attempts must be a positive integer")
    if it.key in it.after:
        raise ItemRejected(f"item {it.key!r} waits for itself")
    try:
        validate_input_prompt(it.input_prompt)
        validate_refs(it.refs)
    except ValueError as e:
        raise ItemRejected(f"item {it.key!r}: {e}")

def _check_acyclic(new: Mapping[str, Item], every: Mapping[str, Item]) -> None:
    edges: Dict[str, List[str]] = {}
    for it in every.values():
        for a in it.after:
            edges.setdefault(a, []).append(it.key)
        for t in next_targets(it.next):
            if t != DONE:
                edges.setdefault(it.key, []).append(t)
    state: Dict[str, int] = {}

    def visit(key: str, path: List[str]) -> None:
        state[key] = 1
        for a in edges.get(key, ()):
            if a in every:
                if state.get(a) == 1:
                    cycle = path[path.index(a):] + [a] if a in path else [key, a]
                    raise ItemRejected("dependency cycle: " + " -> ".join(cycle))
                if a not in state:
                    visit(a, path + [a])
        state[key] = 2

    for k in new:
        if k not in state:
            visit(k, [k])
