"""Work items on the board: item records, state machine, routing, validation, and run context.

Design: docs/design/work-items.md and docs/design/item-state.md. Pure functions over a task's
``entries`` (and running keys); role capabilities are supplied by callers as ``roles`` (``RoleTraits``).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Literal, Mapping, Optional, Sequence, Set, Tuple

from .common import (
    AGENT_FINISHED, AGENT_STARTED, ITEM_UPDATED, summary_points, summary_text, summary_title,
    item_headline, legacy_item_prompt, validate_input_prompt, validate_refs,
)
from .forms import (
    ARTIFACT_REF_RE, ROLE, Field, FormRejected, FormSpec, apply_form_defaults, check_reserved,
    default_template_for, get_template, locked_inputs,
)
from .runs import COMMENT, TURN_ENV, in_comment_turn, item_gits, pair_runs, turn_of

ITEM, DROP, RETRY, REPORT, BLOCKED = "ITEM", "DROP", "RETRY", "REPORT", "BLOCKED"
DELEGATE, YIELD, HUMAN_REPLY, WAKE = "DELEGATE", "YIELD", "HUMAN_REPLY", "WAKE"
FLOW, FLOW_LOOP = "FLOW", "FLOW_LOOP"
STAGED, OPEN, RUNNING, BLOCKED_STATE, DONE, DROPPED = "staged", "open", "running", "blocked", "done", "dropped"
STORED_STATES = (STAGED, OPEN, RUNNING, DONE, BLOCKED_STATE, DROPPED)
STATE_FIELDS = (
    "state", "attempts", "turns", "cost_usd", "session", "run", "reply", "queued", "result", "declined",
    "block", "resolved", "comment", "comment_seen", "comment_run", "comment_failed", "staged", "yields",
    "form_values", "next_chosen", "wake", "final", "yielding", "delegating", "delegated_for", "handoff", "rounds",
    "review_state",
)
ITEM_ACTIONS = frozenset({
    ITEM, REPORT, YIELD, BLOCKED, HUMAN_REPLY, RETRY, DROP, AGENT_STARTED, AGENT_FINISHED, WAKE, DELEGATE,
    FLOW_LOOP,
})
_YIELDING_CAUSES = frozenset({YIELD, AGENT_STARTED, REPORT, BLOCKED, WAKE, DROP})

DIRECTOR_ROLES, HUMAN_ROLE, DEFAULT_MAX_ATTEMPTS = ("planner", "chair"), "human", 3
AUTO_TAG, CLOSED = "auto", ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")
DEFAULT_HARNESS_AUTHOR, DEFAULT_MAX_COST_USD = "blast", 5.0
CODEX_MODEL, COPILOT_MODEL, PLAN_ROLES_ENV = "codex", "copilot", "BLAST_PLAN_ROLES"
EARLIER_REPLIES = 5

ItemState = Literal["done", "dropped", "blocked", "running", "ready", "waiting", "staged"]
WhyKind = Literal["over_budget", "stuck", "drained", "start"]
Entries = Sequence[Dict[str, Any]]
ItemFields = Dict[str, Any]


# -- data types and role definitions --------------------------------------------------------

class ItemRejected(ValueError):
    """An ``add`` or transition that breaks work-item rules."""


@dataclass(frozen=True)
class _ItemFields:
    """Canonical declaration shared by the constructor and dataclasses.replace."""
    key: str
    input_prompt: str
    role: Optional[str]
    model: Optional[str] = None
    after: Tuple[str, ...] = ()
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    final: bool = False
    group: Optional[str] = None
    by: Optional[str] = None
    under: Optional[str] = None
    parent: Optional[str] = None
    next: Any = None
    template: Optional[str] = None
    template_diff: Optional[Dict[str, Any]] = None
    input_form: Optional[Dict[str, Any]] = None
    output_form: Optional[Dict[str, Any]] = None
    staged: bool = False
    flow_id: Optional[str] = None
    isolation: Optional[str] = None  # None: not said; none | srt: asked for by the item, whatever its model is
    refs: Tuple[Dict[str, str], ...] = field(default=(), compare=False)
    why: Optional[Dict[str, Any]] = field(default=None, compare=False)


class Item(_ItemFields):
    """One canonical work item. Legacy constructor and log inputs are folded only at this boundary."""
    def __init__(self, key: str, title: Optional[str] = None, role: Optional[str] = None, *,
                 input_prompt: Optional[str] = None, goal: str = "", constraints: Sequence[str] = (),
                 form: Optional[Dict[str, Any]] = None, input_form: Optional[Dict[str, Any]] = None,
                 output_form: Optional[Dict[str, Any]] = None, **fields: Any):
        if title is not None or goal or constraints:
            if not isinstance(title or "", str) or not isinstance(goal, str):
                raise ItemRejected(f"item {key!r}: title and goal must be text")
            legacy = legacy_item_prompt(title or "", goal, constraints)
            if input_prompt is not None and input_prompt != legacy:
                raise ItemRejected(f"item {key!r}: input_prompt conflicts with title, goal or constraints")
            input_prompt = legacy
        if form is not None:
            split = FormSpec.parse(fields.get("template"), fields.get("template_diff"), form, role=role).split()
            if (input_form is not None or output_form is not None) and (
                FormSpec.combine(input_form, output_form) != FormSpec.combine(*split)
            ):
                raise ItemRejected(f"item {key!r}: form conflicts with input_form or output_form")
            input_form, output_form = split
        super().__init__(key=key, role=role, input_prompt=input_prompt or "",
                         input_form=input_form, output_form=output_form, **fields)

    @property
    def title(self) -> str:
        return item_headline(self.input_prompt, self.key)

    @property
    def form(self) -> Optional[Dict[str, Any]]:
        return FormSpec.combine(self.input_form, self.output_form)

    def with_form(self, form: Dict[str, Any]) -> "Item":
        return replace(self, input_form=None, output_form=None, form=form)

    @classmethod
    def from_record(cls, rec: Mapping[str, Any]) -> "Item":
        mx = rec.get("max_attempts")
        return cls(
            key=rec.get("key"), title=rec.get("title"), role=rec.get("role"), model=rec.get("model"),
            input_prompt=rec.get("input_prompt"), input_form=rec.get("input_form"), output_form=rec.get("output_form"),
            after=tuple(rec.get("after") or ()), max_attempts=DEFAULT_MAX_ATTEMPTS if mx is None else mx,
            final=bool(rec.get("final")), group=rec.get("group"), by=rec.get("by") or None,
            under=rec.get("under") or None, parent=rec.get("parent") or None, next=rec.get("next"),
            isolation=rec.get("isolation"), template=rec.get("template") or None, template_diff=rec.get("template_diff") or None,
            form=rec.get("form") or None, staged=bool(rec.get("staged")), flow_id=rec.get("flow_id") or None, goal=rec.get("goal") or "",
            constraints=tuple(rec.get("constraints") or ()), refs=tuple(dict(r) for r in rec.get("refs") or ()),
            why=dict(rec["why"]) if rec.get("why") else None,
        )

    def to_fields(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "key": self.key, "input_prompt": self.input_prompt, "role": self.role, "model": self.model,
            "after": list(self.after), "max_attempts": self.max_attempts, "final": self.final, "group": self.group,
        }
        if self.refs:
            out["refs"] = [dict(r) for r in self.refs]
        if self.why:
            out["why"] = dict(self.why)
        for name in ("by", "under", "parent", "next", "template", "template_diff", "input_form", "output_form"):
            val = getattr(self, name)
            if val not in (None, "", {}):
                out[name] = val
        if self.staged:
            out["staged"] = True
        if self.flow_id:
            out["flow_id"] = self.flow_id
        if self.isolation is not None:
            out["isolation"] = self.isolation
        return out

    to_state = to_fields


@dataclass(frozen=True)
class ItemLimits:
    items: int = 50
    directors: int = 10
    depth: int = 4
    yields: int = 5
    yield_children: int = 8


DEFAULT_LIMITS = ItemLimits()


@dataclass(frozen=True)
class RoleTraits:
    directs: Optional[str] = None
    writes: bool = False
    models: Optional[FrozenSet[str]] = None
    yields_to: Optional[Tuple[str, ...]] = None
    freeze_diff: bool = False


@dataclass(frozen=True)
class Blocked:
    key: str
    reason: str
    role: str


@dataclass(frozen=True)
class Why:
    kind: WhyKind
    blocked: Tuple[Blocked, ...] = ()
    basis_id: Optional[str] = None


def model_allowed(model: str, allowed: Iterable[str]) -> bool:
    """Whether ``model`` is allowed, admitting ``codex:<m>`` / ``copilot:<m>`` when its base is."""
    if model in allowed:
        return True
    return isinstance(model, str) and any(
        b in allowed and model.startswith(b + ":") and len(model) > len(b) + 1 for b in (CODEX_MODEL, COPILOT_MODEL)
    )


# -- shared primitives and task/item predicates ---------------------------------------------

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


# -- board reading, replies, and comment threads --------------------------------------------

def items_of(entries: Entries) -> Dict[str, Item]:
    """Items on the board by key in board order (first ITEM wins unless ``revises``)."""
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

def _rfind(entries: Entries, pred: Callable[[Mapping[str, Any]], bool]) -> int:
    return next((i for i in range(len(entries) - 1, -1, -1) if pred(entries[i])), -1)

def is_infra_failure(finished: Mapping[str, Any]) -> bool:
    return bool((finished.get("data") or {}).get("billing_error") or finished.get("outcome") == "abandoned")

def _last_start(entries: Entries, key: str, skip: Iterable[str] = ()) -> int:
    skip_set = set(skip)
    return _rfind(entries, lambda r: (
        r.get("action") == AGENT_STARTED and r.get("item") == key
        and not is_comment_run(r) and r.get("id") not in skip_set
    ))

def _settled(entries: Entries, key: str, i: int) -> bool:
    end, start = i, _last_start(entries[:i], key)
    if start >= 0:
        sid = entries[start].get("id")
        end = max(end, next((j for j in range(start + 1, len(entries))
                             if entries[j].get("action") == AGENT_FINISHED and entries[j].get("started") == sid), len(entries)))
    return any(r.get("item") == key and r.get("action") in (REPORT, BLOCKED) for r in entries[end + 1:])

def _reply_bundle(rec: Mapping[str, Any], earlier: Optional[List[Dict[str, Any]]] = None, **extra: Any) -> Dict[str, Any]:
    brief = {"reply": rec.get("id"), "author": rec.get("author"), "text": summary_text(rec.get("summary"))}
    if rec.get("side"):
        brief["side"] = rec["side"]
    if earlier is None:
        return brief
    return {**brief, "fresh": bool(rec.get("fresh")), "refs": list(rec.get("refs") or ()), "earlier": earlier, **extra}

def _earlier_replies(entries: Entries, key: str, i: int, *,
                     open_only: bool = False, dead: Iterable[str] = ()) -> List[int]:
    dead_set, found = set(dead), []
    for j in range(i - 1, -1, -1):
        r = entries[j]
        if r.get("item") != key:
            continue
        act = r.get("action")
        stop = (act in (AGENT_STARTED, REPORT)) if open_only else (
            act == AGENT_STARTED and not is_comment_run(r) and r.get("id") not in dead_set
        )
        if stop or (act == RETRY and not r.get("comment")):
            break
        if act == HUMAN_REPLY and not r.get("reject") and (
            (r.get("open") and not r.get("agent")) if open_only else (not r.get("open") and not _settled(entries, key, j))
        ):
            found.append(j)
    return found[::-1]

def start_sources(task: Mapping[str, Any], key: str, *, reply: Optional[str] = None, resume: bool = False) -> List[str]:
    """Ids of the people's records that trigger a run of ``key``, in board order."""
    entries = task.get("entries") or ()
    at = {r.get("id"): i for i, r in enumerate(entries)}
    found: Set[int] = set()
    if not resume and not reply:
        found.update(i for i, r in enumerate(entries) if r.get("action") == ITEM and r.get("key") == key
                     and not r.get("revises") and (r.get("why") or {}).get("kind") == "message")
    if reply in at:
        dead = {r.get("started") for r in entries if r.get("action") == AGENT_FINISHED and is_infra_failure(r)}
        found.update(_earlier_replies(entries, key, at[reply], dead=dead), [at[reply]])
    y = at.get((folded(task).get(key) or {}).get("yielding")) if resume else None
    if y is not None:
        items = items_of(entries)
        kids = set(entries[y].get("children") or ())
        humans = {k for k in kids if k in items and items[k].role == HUMAN_ROLE}
        settled: Dict[str, int] = {}
        for i in range(y + 1, len(entries)):
            r = entries[i]
            act, child = r.get("action"), r.get("item")
            if child in humans and (act == REPORT or (act == HUMAN_REPLY and not r.get("open") and not r.get("agent"))):
                settled[child] = i
            elif act == DROP and r.get("author") == HUMAN_ROLE:
                settled.update({k: i for k in r.get("keys") or () if k in kids})
        found.update(settled.values())
    return [entries[i]["id"] for i in sorted(found)]

def open_reply(task: Mapping[str, Any], key: str, *, pending_only: bool = False) -> Optional[Dict[str, Any]]:
    """Reply ``key``'s next run reads (plus earlier unsettled replies); None if missing (or non-pending)."""
    rid = (folded(task).get(key) or {}).get("reply")
    entries = task.get("entries") or ()
    i = _rfind(entries, lambda r: r.get("id") == rid) if rid else -1
    if i < 0:
        return None
    dead = {r.get("started") for r in entries if r.get("action") == AGENT_FINISHED and is_infra_failure(r)}
    pending = i > _last_start(entries, key, dead)
    if pending_only and not pending:
        return None
    earlier = [_reply_bundle(entries[j]) for j in _earlier_replies(entries, key, i, dead=dead)[-EARLIER_REPLIES:]]
    return _reply_bundle(entries[i], earlier, pending=pending, ran=_last_start(entries[:i], key) >= 0)

def comment_responder(entries: Entries, key: str, default: Optional[str] = None) -> Optional[str]:
    items = items_of(entries)
    it = items.get(key)
    if it is None:
        return None
    if it.role != HUMAN_ROLE:
        return it.role
    return items[it.by].role if it.by and it.by in items else default

def is_comment_run(started: Mapping[str, Any]) -> bool:
    return turn_of(started.get("work")) == COMMENT

def observed_cursor(entries: Sequence[Mapping[str, Any]], role: str) -> int:
    from .runs import pair_runs
    keys = director_keys(entries, role) or {role}
    for run in reversed(pair_runs(list(entries))):
        if run["started"].get("item") not in keys:
            continue
        if not is_comment_run(run["started"]) and (run["finished"] or {}).get("outcome") == "ok":
            return run["start_idx"]
    return -1

def unobserved_guides(task: Mapping[str, Any], role: str, *,
                      director_roles: Sequence[str]) -> List[Dict[str, Any]]:
    """The guide requests (``is_guide_item``: a worker yielded to ``role``) created after ``role``'s
    observation cursor that are still open: what a worker waits on the director for. A director that
    never ran sees them all. ``{"key", "parent", "title"}`` each, in board order. A request made before
    the director's last ok run started was in its prompt: it is not woken again for it."""
    entries = list(task.get("entries") or ())
    cursor = observed_cursor(entries, role)
    items = folded(task)
    out: List[Dict[str, Any]] = []
    for r in entries[cursor + 1:]:
        if r.get("action") != "ITEM":
            continue
        it = items.get(r.get("key")) or {}
        if it.get("role") == role and is_guide_item(items, it, director_roles) and stored_state(it) == OPEN:
            out.append({"key": it["key"], "parent": it.get("parent"), "title": Item.from_record(it).title})
    return out


def comment_due(task: Mapping[str, Any], key: str, running: Iterable[str] = (),
                default_role: Optional[str] = None) -> bool:
    """Whether ``key`` is a waiting root with an unanswered person comment (or comment RETRY)."""
    it = folded(task).get(key)
    if it is None or waits_how(it) is None or it.get("comment_run") or key in set(running):
        return False
    if comment_responder(task.get("entries") or (), key, default_role) is None:
        return False
    return bool(it.get("comment")) and it.get("comment") != it.get("comment_seen")

def open_comment(entries: Entries, key: str) -> Optional[Dict[str, Any]]:
    idx = _rfind(entries, lambda r: (
        r.get("action") == HUMAN_REPLY and r.get("item") == key
        and not r.get("reject") and r.get("open") and not r.get("agent")
    ))
    if idx < 0:
        return None
    earlier = [_reply_bundle(entries[j]) for j in _earlier_replies(entries, key, idx, open_only=True)[-EARLIER_REPLIES:]]
    return _reply_bundle(entries[idx], earlier)

def comment_work(task: Mapping[str, Any], key: str, templates: Optional[Mapping[str, Any]] = None,
                 shared_fields: Sequence[Field] = (), form_defaults: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Payload handed to a comment-turn run on root ``key``."""
    entries = task.get("entries") or ()
    items = items_of(entries)
    it = items[key]
    under = next((r for r in entries if it.under and r.get("id") == it.under), {})
    by = it.by if it.role == HUMAN_ROLE and it.by in items else None
    rep_i = _rfind(entries, lambda r: r.get("action") == REPORT and r.get("item") == key)
    report = entries[rep_i] if rep_i >= 0 else {}
    return {
        "report": report.get("id"), "report_refs": list(report.get("refs") or ()),
        "kind": COMMENT, "item": key, "root": waits_how(folded(task).get(key) or {}),
        "title": it.title, "question": it.input_prompt, "by": by,
        "under": it.under, "under_refs": list(under.get("refs") or ()),
        "reply": open_comment(entries, key),
        "form_inputs": _comment_inputs((it, items.get(by) if by else None), templates, shared_fields, form_defaults),
    }

def _comment_inputs(sources: Sequence[Optional[Item]], templates: Optional[Mapping[str, Any]],
                    shared_fields: Sequence[Field], defaults: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for item in sources:
        if item is not None:
            for f in locked_inputs(_safe_schema(item, templates, defaults if item.role != HUMAN_ROLE else None)):
                out.setdefault(f["name"], f)
    try:
        for f in locked_inputs(apply_form_defaults([f for f in shared_fields if f.fill == "input"], defaults)):
            out.setdefault(f["name"], f)
    except ValueError:
        pass
    return list(out.values())


# -- item state machine (fold, stored_state, transitions, Replay) ---------------------------

def _merge(item: ItemFields, changes: Mapping[str, Any]) -> None:
    for k, v in changes.items():
        if v is None:
            item.pop(k, None)
        else:
            item[k] = v

def _legacy_yielding(item: ItemFields, key: str, changes: Mapping[str, Any],
                     cause: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    if cause is None or (cause.get("action") != YIELD and not item.get("yielding")):
        return changes
    if cause.get("item") != key and key not in (cause.get("keys") or ()):
        return changes
    want = next_state(item, cause, guard=False)
    return {**changes, "yielding": want["yielding"]} if "yielding" in want else changes

def _fold_into(items: Dict[str, ItemFields], rec: Mapping[str, Any],
               causes: Optional[Dict[Any, Mapping[str, Any]]] = None) -> None:
    """Fold one board record into ``items``, tracking ``causes`` for legacy ``yielding``."""
    act = rec.get("action")
    if act == ITEM and isinstance(rec.get("key"), str):
        if rec["key"] not in items:
            items[rec["key"]] = Item.from_record(rec).to_fields()
        elif rec.get("revises"):
            revision = Item.from_record(rec)
            items[rec["key"]].update(input_form=revision.input_form, output_form=revision.output_form)
    elif act == ITEM_UPDATED and rec.get("item") in items and isinstance(rec.get("changes"), dict):
        changes = rec["changes"]
        if causes is not None and "yielding" not in changes:
            changes = _legacy_yielding(items[rec["item"]], rec["item"], changes, causes.get(rec.get("cause")))
        _merge(items[rec["item"]], changes)
    elif causes is not None and act in _YIELDING_CAUSES:
        causes[rec.get("id")] = rec

def fold(entries: Entries) -> Dict[str, ItemFields]:
    out: Dict[str, ItemFields] = {}
    causes: Dict[Any, Mapping[str, Any]] = {}
    for rec in entries:
        _fold_into(out, rec, causes)
    return out

def folded(task: Mapping[str, Any]) -> Dict[str, ItemFields]:
    return fold(list(task.get("entries") or ()) + list(task.get("patches") or ()))

def stored_state(item: Mapping[str, Any], *, running: bool = True) -> str:
    done = (item.get("result") or item.get("resolved")) if item.get("role") == HUMAN_ROLE else item.get("result")
    # a review gate stopped on a finished step keeps its result and projects it blocked (declarative-flows.md §3.2)
    if done and not (item.get("block") and item.get("review_state")):
        return DONE
    if item.get("state") == DROPPED:
        return DROPPED
    if item.get("staged"):
        return STAGED
    if item.get("block"):
        return BLOCKED_STATE
    return RUNNING if running and item.get("run") else OPEN

def waits_how(item: Mapping[str, Any]) -> Optional[str]:
    if stored_state(item, running=False) in (DONE, DROPPED, BLOCKED_STATE):
        return None
    return "question" if item.get("role") == HUMAN_ROLE else None

def _same(a: Any, b: Any) -> bool:
    if (a is None or a is False) and (b is None or b is False):
        return True
    return (a is b) if (isinstance(a, bool) or isinstance(b, bool)) else (a == b)

def _diff_state(cur: Mapping[str, Any], new: ItemFields) -> Dict[str, Any]:
    new["state"] = stored_state(new)
    return {k: new.get(k) for k in STATE_FIELDS if not _same(new.get(k), cur.get(k))}

def _refuse(item: Mapping[str, Any], event: Mapping[str, Any], state: str, *,
            director_roles: Iterable[str] = DIRECTOR_ROLES) -> None:
    key, act = item.get("key"), event.get("action")
    human, reject, d_roles = item.get("role") == HUMAN_ROLE, event.get("reject"), tuple(director_roles)
    rules = (
        (act in (REPORT, YIELD, BLOCKED) and state == STAGED, " is staged: no next has activated it yet"),
        (act == YIELD and state not in (OPEN, RUNNING), f" is {state}: only an open or running item may yield"),
        (act == REPORT and state in (DONE, DROPPED), f" is already {state}"),
        (act == BLOCKED and state in (DONE, DROPPED, BLOCKED_STATE), f" is already {state}"),
        (act == HUMAN_REPLY and (state == DROPPED or (state == DONE and (human or reject)) or (state == BLOCKED_STATE and reject)),
         f" is {state}: there is nothing to reply to"),
        (act == HUMAN_REPLY and reject and not human, f" is not a {HUMAN_ROLE!r} item: drop it instead of rejecting it"),
        (act == RETRY and event.get("comment") and state in (DONE, DROPPED, BLOCKED_STATE),
         f" is {state}: there is no comment turn to retry"),
        (act == RETRY and event.get("comment") and waits_how(item) is None,
         " does not wait for a person: it has no comment turns"),
        (act == RETRY and event.get("comment") and item.get("comment_run"), ": a comment turn is running"),
        (act == RETRY and not event.get("comment") and state != BLOCKED_STATE,
         f" is {state}, not blocked: only a blocked item can be retried"),
        (state == BLOCKED_STATE and item.get("review_state") and
         (act == REPORT or (act == HUMAN_REPLY and not event.get("open") and not event.get("agent"))),
         " is awaiting a review decision: retry with --note to resume"),
        (act == DROP and state in (DONE, DROPPED), f" is {state} and cannot be dropped"),
        (act == AGENT_STARTED and state in (DONE, DROPPED, BLOCKED_STATE), f" is {state}"),
        (act == WAKE and item.get("role") not in d_roles, " is no director item: only a director is woken"),
        (act == WAKE and state not in (OPEN, DONE), f" is {state}: only an open or done director is woken"),
    )
    for bad, msg in rules:
        if bad:
            raise ItemRejected(f"item {key!r}{msg}")


def next_state(item: Optional[Mapping[str, Any]], event: Mapping[str, Any],
               started: Optional[Mapping[str, Any]] = None, *, guard: bool = True,
               director_roles: Iterable[str] = DIRECTOR_ROLES) -> Dict[str, Any]:
    """Transition table: return changed ``STATE_FIELDS`` on ``item`` caused by ``event``."""
    act, rid = event.get("action"), event.get("id")
    if act == ITEM:
        return {"state": stored_state(Item.from_record(event).to_fields()), "attempts": 0, "turns": 0, "cost_usd": 0.0}
    cur: ItemFields = dict(item or {})
    if guard:
        _refuse(cur, event, cur.get("state") or stored_state(cur), director_roles=director_roles)
    new: ItemFields = dict(cur)
    human = cur.get("role") == HUMAN_ROLE

    def is_cont(st: Mapping[str, Any]) -> bool:
        w = st.get("work") or {}
        return bool(w.get("reply")) or w.get("yielded") is not None or w.get("handoff") is not None

    if act == YIELD:
        new.update(yields=int(cur.get("yields") or 0) + 1, yielding=rid)
    elif act == REPORT and event.get("delegating"):
        if cur.get("queued"):
            return {}
        new.update(delegating=rid, form_values=event.get("form"), result=None, handoff=None,
                   reply=None, yielding=None, comment=None, comment_seen=None)
        if event.get("passes"):
            new["next_chosen"] = event.get("next")
    elif act == REPORT:
        if not cur.get("queued"):
            new.update(delegating=None, handoff=None, reply=None, yielding=None)
            if not human:
                new.update(comment=None, comment_seen=None)
        if event.get("verdict"):
            new["delegated_for"] = None
            if event["verdict"] == "pass":
                new["rounds"] = None
        if human or not cur.get("queued"):
            new.update(result=rid, declined=True if event.get("declined") else None)
            if event.get("halted"):
                new.update(result=None, block=rid)
            if "form" in event or "next" in event:
                new.update(form_values=event.get("form"), next_chosen=event.get("next"))
            if event.get("returns") is not None:
                new["form_values"] = event["returns"]
    elif act == BLOCKED and not cur.get("queued"):
        new.update(block=rid, reply=None, yielding=None, delegating=None, handoff=None)
        if event.get("review_state") or cur.get("review_state") == "finish":
            new["review_state"] = event.get("review_state") or "human"
    elif act == HUMAN_REPLY and not event.get("reject"):
        if event.get("agent"):
            return {}
        if event.get("open"):
            new["comment"] = rid
            if human:
                new["block"] = None
        else:
            new.update(reply=rid, queued=bool(cur.get("run")), block=None)
            if human and not cur.get("resolved"):
                new["resolved"] = {"by": event.get("author"), "via": rid, "how": "answered"}
            if not human:
                new["result"] = None
            if event.get("fresh"):
                new["session"] = None
            if cur.get("role") in director_roles and not cur.get("run"):
                new.update(yields=None, wake=None, final=None)
    elif act == WAKE:
        new.update(result=None, reply=None, yields=None, yielding=None,
                   attempts=0, wake=dict(event.get("why") or {}), final=bool(event.get("final")))
    elif act == DELEGATE:
        if event.get("delegated_for"):
            new.update(result=None, block=None, reply=None, delegated_for=dict(event["delegated_for"]),
                       rounds=event.get("rounds"), handoff=event.get("handoff"))
        elif event.get("before"):
            new.update(delegating=rid, form_values=event.get("form"))
    elif act == RETRY:
        if event.get("comment"):
            new.update(comment_failed=None, comment_seen=None)
        else:
            new.update(block=None, attempts=0)
            if cur.get("review_state"):
                new["review_state"] = None if event.get("reset_review") else "finish"
            if human:
                new["comment_seen"] = None
    elif act == FLOW_LOOP:
        new.update((event.get("changes") or {}).get(cur.get("key")) or {})
    elif act == DROP:
        new.update(state=DROPPED, yielding=None)
    elif act == AGENT_STARTED:
        new["turns"] = int(cur.get("turns") or 0) + 1
        if is_comment_run(event):
            new.update(comment_run=rid, comment_seen=cur.get("comment"))
        else:
            new.update(run=rid, session=event.get("session_id"), yielding=None, delegating=None, handoff=None)
            if not is_cont(event):
                new["attempts"] = int(cur.get("attempts") or 0) + 1
    elif act == AGENT_FINISHED:
        started = started or {}
        new["cost_usd"] = (_num(cur.get("cost_usd"), 0.0) or 0.0) + (_num(event.get("cost_usd"), 0.0) or 0.0)
        if is_comment_run(started):
            if cur.get("comment_run") == started.get("id"):
                new["comment_run"] = None
            new["comment_failed"] = None if event.get("outcome") == "ok" else rid
        else:
            if cur.get("run") == started.get("id"):
                if cur.get("queued") and cur.get("role") in director_roles:
                    new.update(yields=None, wake=None, final=None)
                new.update(run=None, queued=False)
            if event.get("session_id"):
                new["session"] = event["session_id"]
            infra = is_infra_failure(event)
            if infra and not is_cont(started):
                new["attempts"] = max(0, int(cur.get("attempts") or 0) - 1)
            # A lost session: the rebuilt run needs what this start consumed. Only a start that did resume,
            # and the next one does not, so it is given back once.
            if infra or (started.get("resumed") and (event.get("data") or {}).get("subtype") == "resume_failed"):
                for f, v in (started.get("resumes") or {}).items():
                    if f in ("yielding", "delegating", "handoff") and not cur.get(f):
                        new[f] = v
    return _diff_state(cur, new)


def _settle(cur: Mapping[str, Any], s: Mapping[str, Any]) -> Dict[str, Any]:
    new: ItemFields = dict(cur)
    if s.get("handoff"):
        new.update(delegating=None, handoff=s["handoff"])
    else:
        if "form" in s:
            new["form_values"] = s["form"]
        if s.get("result"):
            new.update(result=s["result"], next_chosen=s.get("next"),
                       delegating=None, handoff=None, comment=None, comment_seen=None, review_state=None)
        elif s.get("release"):
            new["delegating"] = None
    return _diff_state(cur, new)

def item_changes(items: Mapping[str, Mapping[str, Any]], rec: Mapping[str, Any],
                 started: Optional[Mapping[str, Any]] = None, *, guard: bool = True,
                 director_roles: Iterable[str] = DIRECTOR_ROLES) -> Dict[str, Dict[str, Any]]:
    """``{key: changes}`` for every item ``rec`` modifies, given folded ``items``."""
    act = rec.get("action")
    if act not in ITEM_ACTIONS:
        return {}
    if act == ITEM:
        key = rec.get("key")
        if not (isinstance(key, str) and not (items.get(key) or {}).get("state")):
            return {}
        out: Dict[str, Dict[str, Any]] = {key: next_state(None, rec, director_roles=director_roles)}
        root = items.get(rec.get("parent")) if isinstance(rec.get("parent"), str) else None
        # Reopen a DONE role-less container when a new (non-staged) child is added.
        # Director-turn containers (is_director_item: role in directors, no parent, no flow_id)
        # do NOT reopen: they stay DONE (have their own REPORT/Deliverable), and children can be
        # added under them via the root/is_container exemption in validate_add.
        if root is not None and not root.get("role") and stored_state(root) == DONE and not rec.get("staged"):
            out[root["key"]] = {"result": None, "state": OPEN}
        return out
    out = {}
    keys = rec.get("keys") if act == DROP else list(rec.get("changes") or ()) if act == FLOW_LOOP else [(started or {}).get("item") if act == AGENT_FINISHED else rec.get("item")]
    for key in keys if isinstance(keys, (list, tuple)) else ():
        item = items.get(key) if isinstance(key, str) else None
        if item is not None and item.get("state") and key not in out:
            changes = next_state(item, rec, started, guard=guard, director_roles=director_roles)
            if changes:
                out[key] = changes
    settles = [s for s in rec.get("settle") or () if isinstance(s, Mapping)]
    if act in (REPORT, DELEGATE):
        for k in [*(rec.get("activates") or ()), *(k for s in settles for k in s.get("activates") or ())]:
            it = items.get(k)
            if it is not None and it.get("staged") and it.get("state") != DROPPED:
                out.setdefault(k, {"staged": None, "state": stored_state({**it, "staged": None})})
    for s in settles:
        item = items.get(s.get("item"))
        if item is not None and item.get("delegating"):
            changes = _settle(item, s)
            if changes:
                out.setdefault(s["item"], changes)
    return out

def unpatched(entries: Entries, *, director_roles: Iterable[str] = DIRECTOR_ROLES) -> List[Tuple[Any, str, Dict[str, Any]]]:
    """Records whose ITEM_UPDATED patch is missing: ``[(record, item_key, changes)]``."""
    items, causes, starts, want = {}, {}, {}, {}
    for rec in entries:
        act = rec.get("action")
        if act == ITEM_UPDATED:
            want.pop((rec.get("cause"), rec.get("item")), None)
        elif act == AGENT_STARTED:
            starts[rec.get("id")] = rec
        if act not in (ITEM, ITEM_UPDATED):
            for key, changes in item_changes(items, rec, starts.get(rec.get("started")), guard=False,
                                             director_roles=director_roles).items():
                want[(rec.get("id"), key)] = (rec, key, changes)
        _fold_into(items, rec, causes)
    return list(want.values())


class Replay:
    """Recompute stored item states and patches from records alone using the transition table."""

    def __init__(self, *, director_roles: Iterable[str] = DIRECTOR_ROLES) -> None:
        self.items: Dict[str, ItemFields] = {}
        self.starts: Dict[Any, Mapping[str, Any]] = {}
        self.patches: List[Dict[str, Any]] = []
        self.director_roles = tuple(director_roles)

    def feed(self, entries: Entries) -> "Replay":
        for rec in entries:
            self.add(rec)
        return self

    def add(self, rec: Mapping[str, Any]) -> None:
        act = rec.get("action")
        if act == ITEM_UPDATED:
            if not rec.get("cause") and rec.get("item") in self.items:
                _merge(self.items[rec["item"]], rec.get("changes") or {})
            return
        if act == AGENT_STARTED:
            self.starts[rec.get("id")] = rec
        started = self.starts.get(rec.get("started")) if act == AGENT_FINISHED else None
        for key, changes in item_changes(self.items, rec, started, guard=False,
                                         director_roles=self.director_roles).items():
            self.patches.append({"cause": rec.get("id"), "item": key, "changes": changes})
            if key not in self.items:
                self.items[key] = Item.from_record(rec).to_fields()
            _merge(self.items[key], changes)


# -- routing and graph queries --------------------------------------------------------------

def halts(values: Mapping[str, Any], halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    if halt_rules is None:
        from .fleet import builtin_coding_fleet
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

# -- declarative flows: review gates and bindings (docs/design/declarative-flows.md §3.2) -------

GATE_RELEASED, GATE_ENDED = ("passed", "skipped"), ("passed", "skipped", "cancelled")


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


def gate_of(gates: Iterable[Mapping[str, Any]], key: str) -> Optional[Mapping[str, Any]]:
    """The gate whose card, target or reviewer ``key`` is."""
    return next((g for g in gates if key == g["card"] or key == g["reviewer"] or key in g["targets"]), None)


def retry_set(task: Mapping[str, Any], gate: Mapping[str, Any], named: Sequence[str] = ()) -> List[str]:
    """The targets a retry of the stopped ``gate`` reworks: the ``named`` ones, else the gate's saved
    fix set, else its default, else every target. Dropped targets never count. ItemRejected for a
    dropped name or when nothing is left."""
    items = folded(task)
    eff = [t for t in gate["targets"] if t in items and stored_state(items[t]) != DROPPED]
    gone = [k for k in named if k not in eff]
    if gone:
        raise ItemRejected(f"retry: {', '.join(gone)} is no live target of review gate {gate['gate_key']!r}")
    picked = [k for k in eff if k in (named or gate["fix"] or ())]
    if not picked:
        edges = _flow_edges(items, flow_bindings(list(task.get("entries") or ())))
        picked = _default_fix(gate["on_fail"], eff, edges, _changed_items(list(task.get("entries") or ()))) or eff
    if not picked:
        raise ItemRejected(f"retry: review gate {gate['gate_key']!r} has no live target")
    return picked


def _changed_runs(entries: Entries) -> List[Tuple[str, str, Mapping[str, Any]]]:
    """``(item, finished id, data.git)`` of every finished run that changed its item's files, oldest first.
    ``turn_diff_ref`` alone counts: a turn that withdrew every change leaves no cumulative diff."""
    runs = sorted((r for r in pair_runs(list(entries)) if r["finished"]), key=lambda r: r["finish_idx"])
    return [(r["started"].get("item"), r["finished"]["id"], git) for r in runs
            if (git := (r["finished"].get("data") or {}).get("git") or {}).get("turn_files") != 0
            and (git.get("diff_ref") or git.get("turn_diff_ref") or git.get("turn_files"))]


def diff_versions(entries: Entries) -> Dict[str, str]:
    """``{item: id of its latest finished run that changed its diff}``: what a review baseline records."""
    return {item: run for item, run, _ in _changed_runs(entries)}


def turns_after(entries: Entries, key: str, run: Optional[str]) -> List[Mapping[str, Any]]:
    """The git records of item ``key``'s changing runs after finished run ``run``, in turn order."""
    mine = [(rid, git) for item, rid, git in _changed_runs(entries) if item == key]
    if run is None:  # no changing turn at the last verdict
        return [git for _, git in mine]
    at = next((i for i, (rid, _) in enumerate(mine) if rid == run), None)
    return [] if at is None else [git for _, git in mine[at + 1:]]


def _changed_items(entries: Entries) -> Set[str]:
    """Items with work to fix: a cumulative diff, or a changing turn that may since be withdrawn."""
    return {k for k, g in step_gits(entries).items() if g["files"]} | set(diff_versions(entries))


def diff_patches(text: str) -> List[str]:
    """A git diff split into its per-file patches; [] when it holds none."""
    return [p for p in re.split(r"(?m)^(?=diff --git )", text) if p.startswith("diff --git ")]


def patch_path(patch: str) -> str:
    """The (new) path of one file patch."""
    return patch.split("\n", 1)[0].rsplit(" b/", 1)[-1]


def withdrawn_paths(cumulative: str, turns: str) -> List[str]:
    """Only absence from a complete cumulative diff proves withdrawal. Equal line counts
    also occur for reorders, and non-contiguous patches may include intervening edits."""
    seen = {patch_path(p) for p in diff_patches(cumulative)}
    return [k for k in dict.fromkeys(patch_path(p) for p in diff_patches(turns)) if k not in seen]


def gate_drop(task: Mapping[str, Any], keys: Sequence[str]) -> List[str]:
    """``keys`` of an explicit drop, against the live gates: naming one member or the reviewer of a
    gate is refused; naming its card cancels the whole gate (refused while a member runs)."""
    items, named = folded(task), list(keys)
    for g in flow_gates(list(task.get("entries") or ())):
        if g["stage"] in GATE_ENDED:
            continue
        card = g["card"]
        members = [k for k in (*g["targets"], *(f"approve-{t}" for t in g["targets"]), g["reviewer"]) if k in items]
        if card in keys:
            if any(items[k].get("run") for k in (card, *members) if k in items):
                raise ItemRejected(f"cannot cancel review gate {g['gate_key']!r} while a member runs")
            named += [k for k in members if stored_state(items[k]) not in (DONE, DROPPED)]
        elif set(members) & set(keys):
            raise ItemRejected(f"{', '.join(sorted(set(members) & set(keys)))}: review gate {g['gate_key']!r} "
                               f"cannot be dropped in part; drop {card!r} to cancel the whole gate")
    return list(dict.fromkeys(named))


def _flow_edges(items: Mapping[str, Mapping[str, Any]], bindings: Mapping[str, Mapping[str, Any]]) -> Dict[str, Set[str]]:
    edges: Dict[str, Set[str]] = {}

    def refs(ref: Mapping[str, Any]) -> List[str]:
        return [ref["item"]] if "item" in ref else [k for g in ref.get("all") or () for r in g for k in refs(r)]

    for k, it in items.items():
        for t in route_targets(it.get("next")):
            edges.setdefault(k, set()).add(t)
        for a in it.get("after") or ():
            edges.setdefault(a, set()).add(k)
    for head, b in bindings.items():
        for a in [x for group in b.get("join") or () for r in group for x in refs(r)]:
            edges.setdefault(a, set()).add(head)
        for heads in (b.get("route_entries") or {}).values():
            edges.setdefault(head, set()).update(heads)
    return edges


def _descendants(edges: Mapping[str, Set[str]], key: str) -> Set[str]:
    seen: Set[str] = set()
    todo = [key]
    while todo:
        new = edges.get(todo.pop(), set()) - seen
        seen |= new
        todo += new
    return seen


FlowAction = Tuple[str, Any]


def flow_next(task: Mapping[str, Any], readable: Callable[[str], bool] = lambda ref: True) -> List[FlowAction]:
    """The next step of the task's flows, or [] at the fixed point: ``("loop", fields)`` is one
    FLOW_LOOP record (a gate transition and / or item state ``changes``), ``("drop", (keys, reason))``
    one DROP. The caller writes them and asks again."""
    entries = list(task.get("entries") or ())
    items, bindings, gates = folded(task), flow_bindings(entries), flow_gates(entries)
    state = {k: stored_state(v) for k, v in items.items()}

    gone = unreachable_staged(items, flow_controlled(entries))
    if gone:
        return [("drop", (gone, "never activated: no route reaches it"))]
    for gate in gates:
        if gate["stage"] not in GATE_ENDED:
            acts = _gate_next(task, gate, items, state, bindings, readable)
            if acts:
                return acts
    return _bind_next(items, state, bindings, gates)


def _bind_next(items: Mapping[str, ItemFields], state: Mapping[str, str],
               bindings: Mapping[str, Mapping[str, Any]], gates: Sequence[Mapping[str, Any]]) -> List[FlowAction]:
    by_key = {g["gate_key"]: g for g in gates}
    pending = {k for g in gates if g["stage"] == "fixing" for k in g["fix"] or ()}
    acts = _activators(items)

    def alive(ref: Mapping[str, Any]) -> bool:
        if "item" in ref:
            return state.get(ref["item"]) != DROPPED
        if "gate" in ref:
            return by_key[ref["gate"]]["stage"] != "cancelled" and state.get(by_key[ref["gate"]]["card"]) != DROPPED
        return "all" in ref and all(any(alive(r) for r in g) for g in ref["all"])

    def met(ref: Mapping[str, Any]) -> bool:
        if "item" in ref:
            return state.get(ref["item"]) == DONE
        if "gate" in ref:
            return by_key[ref["gate"]]["stage"] in GATE_RELEASED
        return "all" in ref and all(any(met(r) for r in g) for g in ref["all"])

    opened: Set[str] = set()
    closed: Set[str] = set()
    for key, b in bindings.items():
        routes = (items.get(key) or {}).get("next")
        if b.get("route_entries") and state.get(key) == DONE and isinstance(routes, Mapping):
            chosen = route_targets(items[key].get("next_chosen"))
            for choice, heads in b["route_entries"].items():
                (opened if routes.get(choice) in chosen else closed).update(heads)
        if state.get(key) != STAGED or key in pending:
            continue
        card = b.get("enter")
        if card and state.get(card) not in (None, STAGED, DROPPED):
            opened.add(key)
        refs = [{"gate": g} for g in b.get("gates") or ()]
        join = b.get("join") or ()
        if not refs and not join:
            continue
        if (not refs or any(met(r) for r in refs)) and all(any(met(r) for r in g) for g in join):
            opened.add(key)
        elif any(not any(alive(r) for r in g) for g in join) or (refs and not any(alive(r) for r in refs) and all(
                state.get(a) in (DONE, DROPPED) for a in acts.get(key, ()))):
            closed.add(key)
    drop = sorted(k for k in closed if state.get(k) == STAGED)
    if drop:
        return [("drop", (drop, "never activated: no route reaches it"))]
    wake = {k: {"staged": None} for k in opened if state.get(k) == STAGED}
    if not wake:
        return []
    # not a gate's transition: ``@`` keeps the gate_key apart from every real one
    return [("loop", {"flow_id": items[next(iter(wake))].get("flow_id"), "gate_key": "@bindings",
                      "changes": wake})]


def _gate_next(task: Mapping[str, Any], gate: Mapping[str, Any], items: Mapping[str, ItemFields],
               state: Mapping[str, str], bindings: Mapping[str, Mapping[str, Any]],
               readable: Callable[[str], bool]) -> List[FlowAction]:
    from .transfer import project
    entries = list(task.get("entries") or ())
    card, rkey, stage, rs = gate["card"], gate["reviewer"], gate["stage"], gate["review_state"]
    rev = items.get(rkey)
    if rev is None or card not in items:
        return []
    single = card in gate["targets"]
    eff = [t for t in gate["targets"] if t in items and state[t] != DROPPED]
    fix, rounds = [k for k in gate["fix"] or () if k in eff], gate["rounds"]

    def loop(stage: str, changes: Mapping[str, Any], *, source: Optional[str] = None, **over: Any) -> FlowAction:
        return ("loop", {"flow_id": gate["flow_id"], "gate_key": gate["gate_key"], "stage": stage,
                         "rounds": over.get("rounds", rounds), "review_state": over.get("review_state", rs),
                         "fix": over.get("fix", fix), "targets": eff, "source": source,
                         "ruling_id": (project(task, items).get(rkey) or {}).get("ruling_id"),
                         "changes": dict(changes)})

    def idle_reviewer() -> Dict[str, Any]:
        if state[rkey] == DROPPED:
            return {}
        return {rkey: {"staged": True, "result": None, "block": None, "reply": None, "attempts": 0}}

    def stop(who: str, source: Optional[str], selected: Sequence[str]) -> List[FlowAction]:
        changes = idle_reviewer()
        changes[card] = {"block": source, "review_state": who, "reply": None}
        return [loop("stopped", changes, source=source, review_state=who, fix=list(selected),
                     rounds=rounds)]

    def rework(selected: Sequence[str], source: Optional[str], who: Optional[str]) -> List[FlowAction]:
        edges = _flow_edges(items, bindings)
        changes = idle_reviewer()
        for k in selected:
            held_back = any(k in _descendants(edges, u) for u in selected if u != k)
            changes[k] = {"result": None, "block": None, "reply": None, "delegating": None, "attempts": 0,
                          "handoff": source, "staged": True if held_back else None}
        if card not in changes:
            changes[card] = {"block": None}
        changes[card]["review_state"] = who
        return [loop("fixing", changes, source=source, review_state=who, fix=list(selected), rounds=rounds)]

    if not eff or state[card] == DROPPED or state[rkey] == DROPPED:
        left = [k for k in (rkey, card) if state[k] not in (DONE, DROPPED)]
        return [loop("cancelled", {}), *([("drop", (left, "review gate cancelled"))] if left else [])]

    if stage == "stopped":
        if items[card].get("block"):
            return []
        at = _rfind(entries, lambda r: r.get("id") == gate["loop"])
        retry = next((r for r in reversed(entries[at + 1:]) if r.get("action") == RETRY
                      and r.get("item") == card and not r.get("comment")), None)
        if not retry:
            return []
        # Human approval starts a new review budget. Planner rulings retain their final pass.
        if retry.get("reset_review"):
            rounds = 0
        selected = retry.get("targets") or fix
        source = entries[at].get("source") if at >= 0 else None
        return rework([k for k in eff if k in selected], source, None if retry.get("reset_review") else "finish")

    if stage == "reviewing":
        source = rev.get("result")
        if source:
            form = rev.get("form_values") or {}
            verdict = str(form.get("verdict") or "").lower()
            rounds += 1  # every valid verdict counts; a BLOCKED or stale review is none
            versions = diff_versions(entries)
            baseline = {t: {"run": versions.get(t)} for t in eff}

            def judged(action: FlowAction) -> FlowAction:
                return (action[0], {**action[1], "baseline": baseline})

            if verdict == "pass":
                changes: Dict[str, Any] = {card: {"review_state": None, "block": None}}
                if single and DONE in gate["exits"]:
                    changes[card]["next_chosen"] = [DONE]
                return [judged(loop("passed", changes, source=source, review_state=None, fix=[]))]
            listed = [k for k in eff if k in (form.get("fix_targets") or ())]
            selected = listed or _default_fix(gate["on_fail"], eff, _flow_edges(items, bindings),
                                              _changed_items(entries))
            if rs == "finish":
                acts = stop("human", source, listed or fix or selected)
            elif verdict != "fail" or rounds >= gate["max_rounds"] or not selected:
                acts = stop("planner", source, selected)
            else:
                acts = rework(selected, source, rs)
            return [judged(acts[0]), *acts[1:]]
        if state[rkey] == BLOCKED_STATE:
            return stop("human" if rs == "finish" else "planner", rev.get("block"), fix)
        if any(state[t] != DONE for t in eff) and not rev.get("run"):
            return [loop("waiting", idle_reviewer())]
        return []

    # waiting / fixing
    if rs:
        broken = next((t for t in eff if state[t] == BLOCKED_STATE), None)
        if broken:
            return stop("human", items[broken].get("block"), fix)
    if stage == "fixing":
        edges = _flow_edges(items, bindings)
        due = {k: {"staged": None} for k in fix if state[k] == STAGED
               and all(state[u] == DONE for u in fix if u != k and k in _descendants(edges, u))}
        if due:
            return [loop(stage, due)]
    if any(state[t] != DONE or items[t].get("run") for t in eff) or rev.get("run"):
        return []
    gits = step_gits(entries)
    changed = [gits[t] for t in eff if (gits.get(t) or {}).get("files")]
    last = items[eff[-1]].get("result")
    if any(not g.get("diff_ref") or not readable(g["diff_ref"]) for g in changed):
        return stop("human" if rs == "finish" else "planner", last, fix)
    cards = project(task, items)
    versions = diff_versions(entries) if gate["baseline"] else {}
    new_turn = any(t in versions and versions[t] != gate["baseline"].get(t, {}).get("run") for t in eff)
    if not changed and not new_turn and not any(cards[t]["open"] for t in eff):
        changes = {card: {"review_state": None, "block": None}}
        if single and DONE in gate["exits"]:
            changes[card]["next_chosen"] = [DONE]
        return [loop("skipped", changes, review_state=None, fix=[]),
                ("drop", ([rkey], "nothing to review: no diff and no open finding"))]
    return [loop("reviewing", {rkey: {"staged": None, "result": None, "block": None, "reply": None, "attempts": 0,
                                      "handoff": last if rounds else None}})]


def _default_fix(on_fail: str, eff: Sequence[str], edges: Mapping[str, Set[str]], changed: Set[str]) -> List[str]:
    """The targets a ``fail`` that lists none reopens; [] leaves the choice to the planner."""
    if len(eff) == 1:
        return list(eff)
    if on_fail == "planner":
        return []
    sinks = [t for t in eff if not _descendants(edges, t).intersection(eff)]
    if on_fail == "last":
        return sinks[-1:]
    # route_or_last: only a serial work has a default, its last item that changed
    live = [t for t in eff if t in changed]
    ends = [t for t in live if not _descendants(edges, t).intersection(live)]
    return ends if len(sinks) == 1 and len(ends) == 1 else []


def dead_ends(task: Mapping[str, Any], *, director_roles: Iterable[str]) -> List[str]:
    """Done route items whose prefilled ``next`` chose nothing and remain unanswered."""
    entries = list(task.get("entries") or ())
    at, directors, items = {r.get("id"): i for i, r in enumerate(entries)}, tuple(director_roles), folded(task)

    turns = {k for k, it in items.items() if is_director_item(it, directors)}

    def answered(it: Mapping[str, Any]) -> bool:
        i = at.get(report_origin(entries, it.get("result")))
        return i is not None and any(
            (r.get("action") == HUMAN_REPLY and not r.get("agent"))
            or (r.get("action") in (REPORT, BLOCKED) and r.get("item") in turns)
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
    # (t195) Under the new model, flow items dispatched by a planner turn have parent=planner@n.
    # Treat them as "top-level" for routes_done: a child of a director item is at the main level.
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
    # Flow compilation adds next=done even for a single exploratory step. Give the
    # planner one chance to act on a new result, including on boards written before this fix.
    if is_directed_task(task) and any(it.get("flow_id") for it in ends):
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

def drained_waiting(task: Mapping[str, Any], running: Iterable[str] = (), *, director_roles: Iterable[str]) -> bool:
    if not is_runnable_task(task) or not idle(task, running, director_roles=director_roles):
        return False
    has_workers = any(not is_director_item(it, director_roles) for it in items_of(task.get("entries") or ()).values())
    return has_workers and why_idle(task).kind == "drained" and (
        not is_directed_task(task) or routes_done(task, director_roles=director_roles)
    )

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


# -- _Board, results, and task status readers -----------------------------------------------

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
        self.gated = {g["card"] for g in gates if g["stage"] not in GATE_ENDED}  # not passed yet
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
        # Pausing stops admission but must not hide accepted turns from the close guard.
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
        # A guide answer may reopen a test step after its successor was activated.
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
        # Allow delegation pass-through under a container (new: director-role; old: role=None).
        parent_is_container = (is_container(parent_item, self.items, self.director_roles)
                               or not parent_item.get("role"))
        return bool(dep.get("delegating") and parent and dep.get("parent") == parent
                    and not any(isinstance(v, Mapping) and v.get("individual")
                                for v in (dep.get("form_values") or {}).values())
                    and parent_is_container)

    def _children_settled(self, it: ItemFields) -> bool:
        # Containers (new: director-role with flow_id; old: role=None) keep their settled set
        # as (DONE, DROPPED): blocked children must keep the container open.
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
            # (t195) Director items (is_director_item: role in directors, no parent, no flow_id)
            # are the actual planner turns; _close_containers must NOT auto-close them.
            # They are OPEN containers handled by the director run/wake mechanism, not by the harness.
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
        last = next((r.get("id") for r in reversed(entries) if r.get("action") != ITEM_UPDATED), None)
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


# -- form binding and validate_add ----------------------------------------------------------

def _spec(item: Item) -> FormSpec:
    return FormSpec.parse(item.template, item.template_diff, item.form, role=item.role)

def item_schema(item: Item, templates: Optional[Mapping[str, Any]] = None) -> Optional[Tuple[Field, ...]]:
    try:
        return _spec(item).schema(templates)
    except ValueError as e:
        raise ItemRejected(f"item {item.key!r}: {e}")

def _safe_schema(item: Item, templates: Optional[Mapping[str, Any]] = None,
                 defaults: Optional[Mapping[str, Any]] = None) -> Sequence[Field]:
    try:
        schema = item_schema(item, templates) or ()
        return with_form_defaults(item.key, schema, defaults) if defaults is not None else schema
    except (ItemRejected, ValueError):
        return ()

def project_output(report: Optional[Mapping[str, Any]], git: Any, declined: bool) -> Dict[str, Any]:
    """Output envelope for the selected report or block, separate from its form values."""
    rec = report or {}
    return {"title": summary_title(rec.get("summary")) or None, "points": summary_points(rec.get("summary")),
            "refs": rec.get("refs") or [], "git": git, "declined": bool(declined or rec.get("declined")),
            "items": rec.get("items") or [], "close": rec.get("close")}


def project_forms(schema: Sequence[Field], values: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Project creator configuration and executor results without echoing inputs from old reports."""
    from .delegation import field_role
    inputs: Dict[str, Any] = {"fields": [], "values": {}}
    outputs: Dict[str, Any] = {"fields": [], "values": dict(values or {})}
    for f in schema:
        definition = {**f.to_dict(), "fill": f.fill}
        if f.fill == "input":
            inputs["fields"].append({**definition, "locked": True})
            if f.type == ROLE:
                inputs["values"][f.name] = outputs["values"].get(f.name, field_role(f))
            elif f.value is not None:
                inputs["values"][f.name] = f.value
            outputs["values"].pop(f.name, None)
        else:
            outputs["fields"].append(definition)
            if f.type == ROLE:
                inputs["values"][f.name] = field_role(f)
            elif f.value is not None:
                outputs["values"].setdefault(f.name, f.value)
    return {"input_form": inputs, "output_form": outputs}


def approval_values(item: Item, templates: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    return next(({f.name: "yes"} for f in _safe_schema(item, templates) if f.type == "choice" and "yes" in f.options), None)

def with_form_defaults(key: str, schema: Sequence[Field], defaults: Optional[Mapping[str, Any]]) -> Tuple[Field, ...]:
    try:
        return apply_form_defaults(schema, defaults)
    except (FormRejected, ValueError) as e:
        raise ItemRejected(f"item {key!r}: invalid form default: {e}")

def report_schema(item: Item, templates: Optional[Mapping[str, Any]] = None,
                  form_defaults: Optional[Mapping[str, Any]] = None) -> Optional[Tuple[Field, ...]]:
    schema = item_schema(item, templates)
    if schema is None and item.role is not None:
        base = default_template_for(item.role, templates)
        schema = base.fields if base is not None else None
    return with_form_defaults(item.key, schema, form_defaults) if schema is not None else None

def bind_form(item: Item, templates: Optional[Mapping[str, Any]] = None,
              form_defaults: Optional[Mapping[str, Any]] = None) -> Item:
    """Validate and bind ``item``'s form/template according to its role."""
    try:
        spec = _spec(item)
        check_reserved(spec.reserved_names())
        if spec.conflicts:
            raise ValueError("form.fields is a whole schema; it takes no template or template_diff")
        if item.role is None:
            if item.template or item.form:
                spec.schema(templates)
            return item
        if spec.is_custom:
            bound = item
        elif item.template:
            bound = replace(item, template=get_template(item.template, templates).id)
        else:
            base = default_template_for(item.role, templates)
            if base is None:
                raise ValueError(f"role {item.role!r} has no default form template; pass template or form")
            bound = replace(item, template=base.id)
        schema = _spec(bound).schema(templates)
    except ValueError as e:
        raise ItemRejected(f"item {item.key!r}: {e}")
    if not form_defaults or not schema:
        return bound
    taken = {f.name: f.value for old, f in zip(schema, with_form_defaults(bound.key, schema, form_defaults))
             if f.value != old.value}
    return bound.with_form(_spec(bound).with_values(taken)) if taken else bound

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
        from ..policy import codex_srt_refusal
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


# -- run context (item_work, formatting helpers, decision_materials) ------------------------

def thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    return [thaw(v) for v in value] if isinstance(value, (list, tuple)) else value

def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"

def _is_file(value: Any) -> bool:
    return isinstance(value, Mapping) and value.get("type") == "file" and isinstance(value.get("value"), str)

def _inline_text(value: Any) -> str:
    value = value.get("preview") if _is_file(value) else value
    return value if isinstance(value, str) else ""

def summary_lines(summary: Any) -> List[str]:
    title = summary_title(thaw(summary))
    return [title] + [f"- {p}" for p in summary_points(thaw(summary))] if title else []

def diff_line(git: Any) -> Optional[str]:
    git = thaw(git) or {}
    if not git.get("diff_ref") or not git.get("files"):
        return None
    return f"diff: {git['diff_ref']} ({_plural(len(git['files']), 'file')}, +{git.get('added') or 0}/-{git.get('deleted') or 0})"

def tests_line(form: Any) -> Optional[str]:
    form = thaw(form) or {}
    for name, value in form.items():
        m = ARTIFACT_REF_RE.search(_inline_text(value))
        if m:
            alone = [k for k in form if k.endswith("_stats")]
            stats = _inline_text(
                form.get(f"{name}_stats") if f"{name}_stats" in form else form[alone[0]] if len(alone) == 1 else None
            )
            return f"{m.group(1)}: {m.group(2)}" + (f" ({stats})" if stats.strip() else "")
    return None

def step_gits(entries: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for key, g in item_gits(list(entries)).items():
        files = [f.get("path") if isinstance(f, dict) else f for f in g.get("files") or ()]
        out[key] = {
            "files": [f for f in files if isinstance(f, str)],
            "added": int(g.get("added") or 0), "deleted": int(g.get("deleted") or 0),
            **({"diff_ref": g["diff_ref"]} if g.get("diff_ref") else {}),
        }
    return out

def task_total(gits: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    done = [g for g in gits.values() if g.get("diff_ref") and g.get("files")]
    files = list(dict.fromkeys(f for g in done for f in g["files"]))
    return {
        "files": files, "added": sum(int(g.get("added") or 0) for g in done),
        "deleted": sum(int(g.get("deleted") or 0) for g in done), "steps": len(done),
    } if files else None

def _before_items(form_values: Mapping[str, Any]) -> List[str]:
    return [v["item"] for v in (form_values or {}).values()
            if isinstance(v, Mapping) and v.get("phase") == "before" and v.get("item")]

def _served_items(task: Mapping[str, Any], served: str, reports: Mapping[str, Any], *, individual: bool = False) -> List[str]:
    from .delegation import container_of
    items = folded(task)
    scope = container_of(items, served)
    if scope and not individual:
        return [k for k, it in items.items() if it.get("parent") == scope and k in reports and is_planned_item(items, it)]
    seen: Dict[str, None] = {}

    def visit(key: str) -> None:
        if key not in seen and key in items:
            for a in items[key].get("after") or ():
                visit(a)
            seen[key] = None

    visit(served)
    return [k for k in seen if k in reports]

def _yield_info(task: Mapping[str, Any], key: str, yielded: Mapping[str, Any]) -> Dict[str, Any]:
    entries = task.get("entries") or ()
    rec_i = _rfind(entries, lambda r: r.get("action") == YIELD and r.get("item") == key)
    rec = entries[rec_i] if rec_i >= 0 else {}
    items = items_of(entries)
    delegates = {r.get("item") for r in entries if r.get("action") == DELEGATE and r.get("delegated_for")}
    children = {
        k: {"title": items[k].title, "input_prompt": items[k].input_prompt,
            "choices": {f.name: list(f.options) for f in _safe_schema(items[k]) if f.options}}
        for k in yielded if k in items
    }
    return {
        "id": rec.get("id"), "children": children,
        "omitted": any(it.parent == key and k not in yielded and k not in delegates for k, it in items.items()),
    }

def _reply(task: Mapping[str, Any], key: str, reports: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    from .blackboard import _reply_refs
    got = open_reply(task, key)
    entries = task.get("entries") or ()
    if got is None:
        rec = next((r for r in entries if r.get("action") == ITEM and r.get("key") == key
                    and (r.get("why") or {}).get("kind") == "message"), None)
        if rec is None:
            return None
        got = {"reply": rec["id"], "text": rec["input_prompt"], "author": rec["author"],
               "pending": True, "ran": False, "refs": list(rec.get("refs") or ()), "earlier": [],
               "fresh": bool(rec["why"].get("fresh")), "side": rec["why"].get("side")}
    items, gits = items_of(entries), step_gits(entries)
    refs = list(dict.fromkeys(
        [r for e in got["earlier"] + [got] for r in _reply_refs(e.get("text") or "", items)]
        + [str(x.get("value")) for x in got["refs"] if isinstance(x, Mapping)]
    ))
    expanded: List[Dict[str, Any]] = []
    for r in refs:
        if r.startswith("@") and r[1:] in items:
            rep, git = reports.get(r[1:]) or {}, gits.get(r[1:])
            expanded.append({
                "ref": r, "item": r[1:], "report": rep.get("id"), "summary": rep.get("summary"),
                "refs": [x for x in rep.get("refs") or () if x.get("value") != rep.get("id")],
                **({"git": git} if git else {}),
            })
        else:
            expanded.append({"ref": r})
    return {**got, "expanded": expanded}

def retry_note(entries: Iterable[Mapping[str, Any]], key: str) -> Optional[Dict[str, Any]]:
    for rec in reversed(list(entries)):
        if (rec.get("action") == DROP and key in (rec.get("keys") or ())) or (
            rec.get("item") == key and rec.get("action") in (REPORT, YIELD, BLOCKED)
        ):
            return None
        if rec.get("item") == key and rec.get("action") == RETRY and not rec.get("comment"):
            text = rec.get("prompt")
            return {"retry": rec.get("id"), "author": rec.get("author"), "prompt": text} \
                if isinstance(text, str) and text.strip() else None
    return None

def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = (),
              form_defaults: Optional[Mapping[str, Any]] = None,
              templates: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Build the full context dict handed to an item's first prompt."""
    from .blackboard import headline
    entries = task.get("entries") or ()
    b = _Board(task, running)
    reports = {r.get("item"): r for r in entries if r.get("action") == REPORT}
    blocks = {r.get("item"): r for r in entries if r.get("action") == BLOCKED}
    gits = step_gits(entries)
    replaced: Dict[str, Optional[str]] = {}

    def report(key: str) -> Dict[str, Any]:
        rep, res, git = reports.get(key) or {}, item_result(task, key), gits.get(key)
        form = res["form"] or dict(rep.get("form") or {})
        return {
            "item": key, "report": rep.get("id"), "summary": res["summary"] or rep.get("summary"),
            "refs": res["refs"] or list(rep.get("refs") or ()),
            **({"git": git} if git else {}), **({"form": form} if form else {}),
        }

    woken = b.items.get(item.key) or {}
    wake = woken.get("wake") or item.why
    yielded = yield_return(task, item.key)
    # A queued message may be the first run to observe a worker's guide request.
    # Include it even when the wake was proposed before the guide arrived.
    if wake and not item.parent and item.role and not item.final:
        guides = unobserved_guides(task, item.role, director_roles=directors_of(task, item.role))
        if guides:
            wake = {**wake, "guides": guides}
    last_start = observed_cursor(entries, item.role if wake and not item.parent else item.key)
    changed = list(dict.fromkeys(
        r["item"] for r in entries[last_start + 1:]
        if r.get("action") in (REPORT, BLOCKED) and r.get("item") and r["item"] != item.key
    ))
    served = (woken.get("delegated_for") or {}).get("item")
    upstream = _served_items(task, served, reports, individual=item.parent == served) if served else list(item.after)
    gate = next((g for g in flow_gates(entries) if g["reviewer"] == item.key), None)
    reviewed = [k for k in gate["targets"] if b.state(k) == DONE] if gate else []
    briefs = []
    if gate or item.role == "reviewer":
        targets = reviewed if gate else upstream
        briefs = [{"key": k, "role": b.items[k].get("role"), "input_prompt": b.items[k]["input_prompt"]}
                  for k in targets if k in b.items and b.state(k) == DONE]
    upstream += [k for k in reviewed if k in reports and k not in upstream]
    if gate and gate["baseline"]:  # a re-review: a target unchanged since the last verdict shows no diff again
        versions = diff_versions(entries)
        since = {k: None if versions.get(k) == v["run"] else gate["increment"].get(k, gits.get(k))
                 for k, v in gate["baseline"].items()}
        # recorded diff file -> the one that replaces it in the "changes since your last run" (None: left out)
        replaced = {gits[k]["diff_ref"]: (g or {}).get("diff_ref")
                    for k, g in since.items() if (gits.get(k) or {}).get("diff_ref")}
        gits = {k: v for k, v in {**gits, **since}.items() if v}
    if served:
        before_dels = list(dict.fromkeys(
            k for key in (upstream or [served])
            for k in _before_items((b.items.get(key) or {}).get("form_values") or {}) if k in reports
        ))
        upstream = list(dict.fromkeys(before_dels + upstream))
    frozen = [k for k in b.bindings.get(item.key, {}).get("frozen_by", ()) if k in b.done]
    before = [{**report(k), "files": list((gits.get(k) or {}).get("files") or ())}
              for k in frozen + _before_items(woken.get("form_values") or {})]
    items_summary = []
    for key, it in b.items.items():
        state = b.state(key)
        rec = reports.get(key) if state == "done" else blocks.get(key) if state == "blocked" else None
        git = gits.get(key) if state == "done" else None
        items_summary.append({
            "key": key, "title": item_headline(it["input_prompt"], key), "role": it.get("role"), "after": list(it.get("after") or ()),
            "state": state, "result": headline(rec.get("summary")) if rec else None, **({"git": git} if git else {}),
        })
    reply = _reply(task, item.key, reports)
    if yielded is not None and reply and (item.why or {}).get("kind") == "message":
        reply.update(pending=False, ran=True)
    # The reports a director's decision rests on, listed in its prompt.
    materials: List[Dict[str, Any]] = []
    if wake or item.why or (reply or {}).get("pending"):
        wk = thaw(wake) or {}
        keys = (
            [s_.get("key") for s_ in wk.get("stops") or ()] + [bl.get("key") for bl in wk.get("blocked") or ()]
            + list(wk.get("dead_ends") or ()) + [c.get("item") for c in wk.get("challenged") or ()] + changed
        )
        materials = [report(k) for k in dict.fromkeys(keys)
                     if isinstance(k, str) and k != item.key and (k in reports or k in blocks)]
    from .transfer import for_work
    schema = _safe_schema(item, templates, form_defaults)
    prefilled = _spec(item).prefilled() if schema else {}
    transfer = for_work(task, item.key, b.items, gits, last_start)
    for row in (transfer.get("changes") or {}).get("messages", ()) if replaced else ():
        row["refs"] = [{**r, "path": replaced.get(r["path"], r["path"])}
                       for r in row["refs"] if replaced.get(r["path"], r["path"])]
    return {
        "transfer": transfer,
        **({"reviewed_briefs": briefs} if briefs else {}),
        "kind": "item", "entry": None, "item": item.key, "title": item.title, "input_prompt": item.input_prompt,
        **project_forms(schema, woken.get("form_values")), "refs": [dict(r) for r in item.refs],
        "role": item.role, "template": item.template, "final": bool(woken.get("final")) or item.final,
        **({"why": dict(wake)} if wake else {}),
        "after": [report(k) for k in upstream], "before": before,
        **({"previous": report(item.key)} if item.key in reports else {}),
        "handoff": handoff_return(task, item.key), "delegated": served,
        "task": {
            "title": task.get("title"), "goal": task.get("goal"),
            "constraints": list(task.get("constraints") or ()),
            "refs": list(task.get("refs") or ()), "summary": task.get("summary"),
        },
        "items": items_summary, "materials": materials, "changed": changed,
        "ran_before": last_start >= 0, **({"own_git": gits[item.key]} if item.key in gits else {}),
        "retry_note": retry_note(entries, item.key), "reply": reply,
        "spend": {"cost_usd": round(run_cost(list(entries)), 4), "max_cost_usd": task.get("max_cost_usd")},
        "total": task_total(step_gits(entries)), "yielded": yielded,
        **({"yield_info": _yield_info(task, item.key, yielded)} if yielded is not None else {}),
        "reported": item.key in reports, "next": item.next,
        "field_descriptions": {f.name: f.instructions(prefilled, form_defaults) for f in schema},
    }
