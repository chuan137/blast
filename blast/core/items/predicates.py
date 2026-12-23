"""predicates — task/item query functions."""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Sequence, Tuple

from .model import (
    ITEM, AGENT_STARTED, AGENT_FINISHED, HUMAN_REPLY, WAKE, REPORT, BLOCKED, DROP, RETRY, YIELD,
    DONE, DROPPED, STAGED, OPEN, RUNNING, BLOCKED_STATE,
    DIRECTOR_ROLES, HUMAN_ROLE,
    Item, ItemFields, Entries,
    ItemRejected,
)

def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)

def _as_keys(v: Any) -> List[str]:
    return [] if not v else ([v] if isinstance(v, str) else [x for x in v if isinstance(x, str)])

def _num(v: Any, default: Optional[float] = None) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default

def _flatten_next(spec: Any, *, strict: bool = False) -> List[str]:
    if spec is None or spec == "":
        return []
    if isinstance(spec, str):
        return [spec]
    if isinstance(spec, Mapping):
        return [t for v in spec.values() for t in _flatten_next(v, strict=strict)]
    if isinstance(spec, (list, tuple)):
        return [t for v in spec for t in _flatten_next(v, strict=strict)]
    if strict:
        raise ItemRejected(f"next must be a key, a list of keys, done or a mapping of choice -> next, got {spec!r}")
    return [str(spec)] if spec else []

def next_targets(nxt: Any) -> List[str]:
    return _flatten_next(nxt, strict=True)

def route_targets(spec: Any) -> List[str]:
    return list(dict.fromkeys(k for raw in _flatten_next(spec) if (k := raw.strip()) and k != DONE))

def is_runnable_task(t: Mapping[str, Any]) -> bool:
    return t.get("run") == "running"

def is_directed_task(t: Mapping[str, Any]) -> bool:
    return is_runnable_task(t) and not t.get("flow") and t.get("director") != "none"

def directors_of(task: Mapping[str, Any], *extra: str) -> Tuple[str, ...]:
    return tuple(dict.fromkeys((*(task.get("director_roles") or DIRECTOR_ROLES), *extra)))

def is_director_item(item: Any, director_roles: Iterable[str]) -> bool:
    """A top-level director turn created by the harness. Flow-synthesized group containers
    have a director role too but carry a ``flow_id`` — they are excluded here."""
    return (_get(item, "role") in director_roles
            and not _get(item, "parent")
            and not _get(item, "flow_id"))

def is_container(item: Any, items: Mapping[str, Any],
                 director_roles: Iterable[str] = DIRECTOR_ROLES) -> bool:
    """A dispatching director-role item (a turn that dispatched children, or a flow-synthesized
    group card) that has at least one child (``parent == item.key``).  The new container identity
    predicate: director role + has children; the old ``flow_id``-on-self requirement is dropped
    because ``planner@n`` dispatching turns have ``flow_id=None`` (not in STATE_FIELDS).
    Legacy flow_id-bearing inner review-group cards (multi-direction) still qualify: they have a
    director role and children, so they pass naturally."""
    key = _get(item, "key")
    return bool(
        key
        and _get(item, "role") in tuple(director_roles)
        and any(_get(c, "parent") == key for c in items.values())
    )

def director_keys(entries: Entries, role: str) -> Set[str]:
    """Top-level turns across all generations of the board format."""
    return {r["key"] for r in entries if r.get("action") == ITEM and is_director_item(r, (role,))}

def director_trigger(rec: Mapping[str, Any], role: str) -> bool:
    """An original turn declaration or a wake of the legacy singleton."""
    return ((rec.get("action") == WAKE and rec.get("item") == role)
            or (rec.get("action") == ITEM and not rec.get("revises") and bool(rec.get("why"))
                and is_director_item(rec, (role,))))

def is_guide_item(items: Mapping[str, Any], item: Any, director_roles: Iterable[str] = DIRECTOR_ROLES) -> bool:
    roles = tuple(director_roles)
    if _get(item, "role") not in roles:
        return False
    parent = items.get(_get(item, "parent")) if _get(item, "parent") else None
    prole = _get(parent, "role") if parent is not None else None
    return bool(prole) and prole not in roles and prole != HUMAN_ROLE

def is_planned_item(items: Mapping[str, Any], item: Any, director_roles: Iterable[str] = DIRECTOR_ROLES) -> bool:
    by = _get(item, "by")
    if not by or _get(item, "under"):
        return True
    author = items.get(by)
    return True if author is None else _get(author, "role") in director_roles

def is_sub_item(items: Mapping[str, Any], key: str, director_roles: Iterable[str] = DIRECTOR_ROLES) -> bool:
    seen, it, child = set(), items.get(key), False
    while it is not None and key not in seen:
        seen.add(key)
        role = _get(it, "role")
        if not is_planned_item(items, it, director_roles) or (child and role and role not in director_roles):
            return True
        child, key = True, _get(it, "parent")
        it = items.get(key) if key else None
    return False

def held(task: Mapping[str, Any]) -> bool:
    return task.get("run") == "paused"

def run_costs(entries: Entries) -> Dict[Any, Optional[float]]:
    return {r.get("id"): _num(r.get("cost_usd")) for r in entries if r.get("action") == AGENT_FINISHED}

def run_cost(entries: Entries) -> float:
    return sum(c for c in run_costs(entries).values() if c is not None)

def over_budget(task: Mapping[str, Any]) -> bool:
    cap = task.get("max_cost_usd")
    return cap is not None and run_cost(list(task.get("entries") or ())) >= cap

def report_origin(entries: Entries, rid: Optional[str]) -> Optional[str]:
    rec = next((r for r in entries if r.get("id") == rid), None) if rid else None
    return (rec or {}).get("followup") or rid

def consecutive_auto_wakes(entries: Entries, key: str) -> int:
    n = 0
    for r in reversed(entries):
        if (r.get("action") == HUMAN_REPLY and r.get("item") == key
                and not r.get("open") and not r.get("agent")):
            break
        if director_trigger(r, key):
            if (r.get("why") or {}).get("kind") == "message":
                break
            n += 1
    return n

def blocked_by_tasks(task_id: str, tasks: Mapping[str, Any]) -> List[str]:
    return [
        k for k, t in tasks.items()
        if k != task_id and not (t.get("run") == "closed" and t.get("outcome") == "RESOLVED")
        and any(x.get("type") == "blocks" and x.get("task") == task_id for x in t.get("links") or ())
    ]

# -- items_of, is_infra_failure, is_comment_run, _rfind live here too
# (they are predicates over entries, used by threads.py and state.py)

from ..runs import turn_of, COMMENT  # noqa: E402  (after model imports to avoid circular)

def _rfind(entries: Entries, pred: Any) -> int:
    return next((i for i in range(len(entries) - 1, -1, -1) if pred(entries[i])), -1)

def is_infra_failure(finished: Mapping[str, Any]) -> bool:
    return bool((finished.get("data") or {}).get("billing_error") or finished.get("outcome") == "abandoned")

def is_comment_run(started: Mapping[str, Any]) -> bool:
    return turn_of(started.get("work")) == COMMENT

def items_of(entries: Entries) -> Dict[str, Item]:
    """Items on the board by key in board order (first ITEM wins unless ``revises``)."""
    from dataclasses import replace
    out: Dict[str, Item] = {}
    for rec in entries:
        key = rec.get("key")
        if rec.get("action") == ITEM and isinstance(key, str):
            if key not in out:
                out[key] = Item.from_record(rec)
            elif rec.get("revises"):
                revision = Item.from_record(rec)
                out[key] = replace(out[key], input_form=revision.input_form, output_form=revision.output_form)
    return out
