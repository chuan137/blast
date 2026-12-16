"""``type: role`` form fields: who resolves them and what their resolution changes
(docs/design/form-role-fields.md §3.3). Pure functions over a task's folded items and records; the
engine (``blackboard``) appends what they return.

A pending value is ``{"role": R}``, a resolved one ``{"role", "item", "report", "tree", <core
fields>}``. The delegate of field ``F`` is the item ``<scope>/<F>``: ``scope`` is the role-less
container of the reporting item, else the item itself. A per-verdict policy owns
an independent review and allowance on the reporting item even in a container."""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import gittree
from .common import AGENT_STARTED
from .forms import ROLE, Field
from .items import (BLOCKED_STATE, DONE, DROPPED, OPEN, RUNNING, flow_bindings, is_comment_run, is_planned_item, stored_state)
from .runs import item_gits, pair_runs

Items = Mapping[str, Mapping[str, Any]]


def is_pending(value: Any) -> bool:
    return isinstance(value, Mapping) and bool(value.get("role")) and not value.get("report")


def pending_fields(values: Optional[Mapping[str, Any]]) -> List[str]:
    return [k for k, v in (values or {}).items() if is_pending(v)]


def field_role(f: Field) -> Optional[str]:
    """The role that resolves role field ``f`` for this item: the creator's prefill, else the field's
    own; None when the creator switched it off."""
    if isinstance(f.value, Mapping):
        return f.value.get("role")
    return f.value if f.options else f.role


def before_pending(schema: Sequence[Field], values: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The ``phase: before`` role fields of an item that is about to open its first run and still wait
    for their delegate, as the form values to store: ``{name: {"role", "phase": "before"}}``, or
    ``{name: None}`` for one a creator switched off. Empty when every such field is settled already."""
    have = values or {}
    out: Dict[str, Any] = {}
    for f in schema:
        if f.type != ROLE or f.phase != "before":
            continue
        role = field_role(f)
        cur = have.get(f.name)
        if not role:
            if cur is not None or f.name not in have:
                out[f.name] = None
        elif not (isinstance(cur, Mapping) and cur.get("report")):
            out[f.name] = {"role": role, "phase": "before"}
    return out


def container_of(items: Items, key: str) -> Optional[str]:
    """The role-less container planned item ``key`` is a step of, or None."""
    parent = (items.get(key) or {}).get("parent")
    if parent and parent in items and not items[parent].get("role") and is_planned_item(items, items[key]):
        return parent
    return None


def delegate_scope(items: Items, key: str, name: str, pending: Optional[Mapping[str, Any]] = None) -> str:
    value = pending if pending is not None else (items[key].get("form_values") or {}).get(name)
    if isinstance(value, Mapping) and value.get("individual"):
        return key
    return container_of(items, key) or key


def delegate_key(items: Items, key: str, name: str, pending: Optional[Mapping[str, Any]] = None) -> str:
    return f"{delegate_scope(items, key, name, pending)}/{name}"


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
        role = field_role(f)
        have = old.get(f.name)
        # A previously failed review still requires verification even if the writer
        # has reverted its changes or only supplied additional test evidence.
        need = f.when != "has_diff" or changed or is_pending(have)
        before = f.phase == "before"
        pending = {"role": role}
        if before:
            pending["phase"] = "before"
        elif isinstance(f.on_halt, Mapping) and container_of(items, key):
            pending["individual"] = True
        if not role or stored_state(items.get(delegate_key(items, key, f.name, pending)) or {}) == DROPPED:
            out[f.name] = None
        elif (isinstance(have, Mapping) and have.get("report")
              and (before or not need or cur_tree is None or have.get("tree") == cur_tree)):
            out[f.name] = dict(have)  # a before field was settled on the tree the item started from
        else:
            out[f.name] = pending if need else None
    return out


def _waiting(items: Items, scope: str, name: str) -> List[str]:
    """The items whose field ``name`` waits for the delegate under ``scope``."""
    return [k for k, it in items.items()
            if it.get("delegating") and stored_state(it) in (OPEN, RUNNING)
            and name in pending_fields(it.get("form_values"))
            and delegate_scope(items, k, name) == scope]


def _is_before(it: Mapping[str, Any], name: str) -> bool:
    v = (it.get("form_values") or {}).get(name)
    return isinstance(v, Mapping) and v.get("phase") == "before"


def _positions(entries: Sequence[Mapping[str, Any]]) -> Dict[Any, int]:
    return {r.get("id"): i for i, r in enumerate(entries)}


def due(items: Items, entries: Sequence[Mapping[str, Any]]) -> List[Tuple[str, str, str]]:
    """``(delegate key, item it serves, field)`` of every delegate to create or reopen now: some item
    waits on it, every planned step of its container has reported, and it is not already open."""
    groups: Dict[Tuple[str, str], None] = {}
    for k, it in items.items():
        if it.get("delegating"):
            for name in pending_fields(it.get("form_values")):
                groups[(delegate_scope(items, k, name), name)] = None
    at = _positions(entries)
    out: List[Tuple[str, str, str]] = []
    for scope, name in groups:
        waiting = _waiting(items, scope, name)
        if not waiting:
            continue
        if not all(_is_before(items[k], name) for k in waiting) and not (items.get(scope) or {}).get("role") and any(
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


FROZEN_HINT = ("If you think the tests are wrong, keep your change to them and `blast bb yield` to the planner "
               "(`--items '[{\"key\": \"<KEY>/guide\", \"role\": \"planner\", ...}]'`): the planner reads the diff "
               "and may approve it (`--unfreeze`).")


def approvals(entries: Sequence[Mapping[str, Any]]) -> Dict[Tuple[str, str], str]:
    """``{(freeze item, path): tree}``: the test changes a director approved (``refreeze`` on its REPORT). An
    approval is void once a later run of the freeze item has finished: that run's tree is the baseline."""
    found: Dict[Tuple[str, str], Tuple[int, str]] = {}
    for i, r in enumerate(entries):
        for a in r.get("refreeze") or () if r.get("action") == "REPORT" else ():
            for path in a["paths"]:
                found[a["item"], path] = (i, a["tree"])
    if not found:
        return {}
    finished: Dict[str, int] = {}
    for run in pair_runs(entries):
        if run["finish_idx"] is not None and not is_comment_run(run["started"]):
            key = run["started"].get("item")
            finished[key] = max(finished.get(key, -1), run["finish_idx"])
    return {k: tree for k, (i, tree) in found.items() if finished.get(k[0], -1) < i}


def approved_paths(items: Items, entries: Sequence[Mapping[str, Any]], key: str,
                   traits: Mapping[str, Any]) -> Dict[str, str]:
    """``{path: approved tree}`` among the files frozen for item ``key``."""
    frozen = {(fk, path) for fk, _, paths in frozen_for(items, entries, key, traits) for path in paths}
    return {path: tree for (fk, path), tree in approvals(entries).items() if (fk, path) in frozen}


def frozen_for(items: Items, entries: Sequence[Mapping[str, Any]], key: str,
               traits: Mapping[str, Any]) -> List[Tuple[str, str, List[str]]]:
    """``(freeze item, baseline tree, frozen paths)`` for every ``freeze_diff`` item (role trait) that
    is done and froze what its diff changed (``git.files[].path`` of its latest finished run) for item ``key``:
    downstream Flow writers or, for field delegates, the served item and writers of its container.
    A freeze item itself is never frozen by another one. A path with an approved change (``approvals``)
    has the approval's tree as its baseline, so one freeze item may have several entries."""
    me = items.get(key) or {}
    t = traits.get(me.get("role") or "")
    if t is None or not getattr(t, "writes", False) or getattr(t, "freeze_diff", False):
        return []
    upstream = flow_bindings(entries).get(key, {}).get("frozen_by", ())
    gits = item_gits(entries)
    approved = approvals(entries)
    out: List[Tuple[str, str, List[str]]] = []
    for fk, it in items.items():
        ft = traits.get(it.get("role") or "")
        if fk == key or ft is None or not getattr(ft, "freeze_diff", False) or stored_state(it) != DONE:
            continue
        g = gits.get(fk) or {}
        paths = [f.get("path") if isinstance(f, Mapping) else f for f in g.get("files") or ()]
        paths = [path for path in paths if isinstance(path, str) and path]
        tree = g.get("tree")
        if not paths or not tree:
            continue
        served = it.get("by") or (it.get("delegated_for") or {}).get("item")
        scope = it.get("parent")
        same_scope = bool(scope) and not (items.get(scope) or {}).get("role") and me.get("parent") == scope
        if fk in upstream or (not it.get("flow_id") and (key == served or same_scope)):
            by_tree: Dict[str, List[str]] = {}
            for path in paths:
                by_tree.setdefault(approved.get((fk, path), tree), []).append(path)
            out.extend((fk, base, group) for base, group in by_tree.items())
    return out


def frozen_changes(items: Items, entries: Sequence[Mapping[str, Any]], key: str, traits: Mapping[str, Any],
                   cur_tree: Optional[str], cwd: Optional[str]) -> List[Tuple[str, List[str]]]:
    """``(freeze item, paths)`` the working tree ``cur_tree`` changed since each freeze item's final tree."""
    if not cur_tree or not cwd:
        return []
    out = []
    for fk, tree, paths in frozen_for(items, entries, key, traits):
        changed = gittree.changed_paths(cwd, tree, cur_tree, paths)
        if changed:
            out.append((fk, changed))
    return out


def frozen_message(key: str, changes: Sequence[Tuple[str, Sequence[str]]]) -> str:
    lines = "; ".join(f"{fk}: {', '.join(paths[:8])}{' ...' if len(paths) > 8 else ''}" for fk, paths in changes)
    return (f"item {key!r} changed files the tester froze ({lines}). Restore them (`git checkout -- <file>` for a "
            f"modified one, remove a file you created over theirs): the tests are not yours to edit. {FROZEN_HINT}")
