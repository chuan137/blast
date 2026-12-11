"""Work items on the board: item records and the state derived from them.

Design: docs/design/work-items.md. Everything here is a pure function of a task's
``entries`` (and, where noted, of the set of running item keys); nothing reads a process
or a file. Which roles direct or write, and which models a role allows, is not known to
core: callers pass it as ``roles`` (see ``RoleTraits``).

Record fields used (all messages on the task):
  ITEM        key, title, goal, constraints, refs, why (director items), role, model, after, max_attempts,
              final, group
  REPORT      item (the item key)
  BLOCKED     item, reason
  HUMAN_REPLY item, text, reject, fresh, open
                                      (``open``: a comment that only discusses)
  WAKE        item, why, final        (the harness wakes the task's director item, directed tasks only)
  RETRY       item
  DROP        keys, reason
  AGENT_STARTED item             (an event: a run of the item began; on a ``human`` item, a comment
                                 turn: ``work.kind == "comment"``, see ``comment_due``)
  ITEM_UPDATED item, changes, cause   (an event: the item's stored state, see ``fold``; nothing above
                                      reads it yet, docs/design/item-state.md)

A reply is an accepting HUMAN_REPLY on an item that is not ``open``; it is pending while no
AGENT_STARTED of the item comes after it (docs/design/item-threads.md, Derived state). Comment turns
(AGENT_STARTED ``work.kind == "comment"``), ``open`` replies and comment RETRYs (``comment: true``) are
the item's thread, not its state (docs/design/question-thread-plan.md). Order is board position.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Literal, Mapping, Optional, Sequence, Set, Tuple

from .common import (
    AGENT_FINISHED, AGENT_STARTED, ITEM_UPDATED, summary_points, summary_text, summary_title, validate_constraints, validate_goal,
    validate_refs, validate_title,
)
from .runs import COMMENT, TURN_ENV, in_comment_turn, turn_of
from .forms import (
    ARTIFACT_REF_RE, ROLE, Field, FormRejected, FormSpec, apply_form_defaults, check_reserved, default_template_for,
    get_template, locked_inputs,
)
from .runs import item_gits

ITEM = "ITEM"
DROP = "DROP"
RETRY = "RETRY"
REPORT = "REPORT"
BLOCKED = "BLOCKED"
DELEGATE = "DELEGATE"  # the harness opens (or reopens) the delegate of a role field (form-role-fields.md §3.3)
YIELD = "YIELD"  # a running item hands sub-items to the harness and waits for them (work-item-forms.md §3.3)
HUMAN_REPLY = "HUMAN_REPLY"
WAKE = "WAKE"  # the harness wakes a task's director item (docs/design/interactive-planner.md §3.2)
DIRECTOR_ROLES = ("planner", "chair")  # the roles of a task's one persistent director item (key = role)

HUMAN_ROLE = "human"
DEFAULT_MAX_ATTEMPTS = 3

AUTO_TAG = "auto"  # a retired tag: never a task tag (a task is started with ``blast bb declare --running``)
CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")  # the statuses that close a task
DEFAULT_PLANNER_AUTHOR = "claude-planner"
DEFAULT_HARNESS_AUTHOR = "blast"
DEFAULT_MAX_COST_USD = 5.0  # a task's spend cap unless it is declared with another

ItemState = Literal["done", "dropped", "blocked", "running", "ready", "waiting", "staged"]
WhyKind = Literal["over_budget", "stuck", "drained", "start"]
Entries = Sequence[Dict[str, Any]]


class ItemRejected(ValueError):
    """An ``add`` that breaks the rules of docs/design/work-items.md (Harness API)."""


@dataclass(frozen=True)
class Item:
    """One unit of work on a task, as stored in an ITEM message."""
    key: str
    title: str
    role: Optional[str]  # None: structure container (closed by the harness)
    model: Optional[str] = None
    after: Tuple[str, ...] = ()
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    final: bool = False
    group: Optional[str] = None  # display only
    by: Optional[str] = None  # proposing/asking item key
    under: Optional[str] = None  # parent message id for subthreads
    parent: Optional[str] = None
    next: Any = None
    template: Optional[str] = None
    template_diff: Optional[Dict[str, Any]] = None
    form: Optional[Dict[str, Any]] = None
    staged: bool = False
    goal: str = ""
    constraints: Tuple[str, ...] = ()
    refs: Tuple[Dict[str, str], ...] = field(default=(), compare=False)
    why: Optional[Dict[str, Any]] = field(default=None, compare=False)  # director wake reason

    @classmethod
    def from_record(cls, rec: Mapping[str, Any]) -> "Item":
        """Build an Item from an ITEM record or from a plain dict of its fields."""
        mx = rec.get("max_attempts")
        return cls(
            key=rec.get("key"), title=rec.get("title") or "", role=rec.get("role"),
            model=rec.get("model"), after=tuple(rec.get("after") or ()),
            max_attempts=DEFAULT_MAX_ATTEMPTS if mx is None else mx,
            final=bool(rec.get("final")),
            group=rec.get("group"), by=rec.get("by") or None,
            under=rec.get("under") or None, goal=rec.get("goal") or "",
            constraints=tuple(rec.get("constraints") or ()), refs=tuple(dict(r) for r in rec.get("refs") or ()),
            why=dict(rec["why"]) if rec.get("why") else None,
            parent=rec.get("parent") or None, next=rec.get("next"), template=rec.get("template") or None,
            template_diff=rec.get("template_diff") or None, form=rec.get("form") or None,
            staged=bool(rec.get("staged")))

    def to_fields(self) -> Dict[str, Any]:
        """The item's fields as they are written on an ITEM record."""
        out: Dict[str, Any] = {"key": self.key, "title": self.title}
        if self.goal:
            out["goal"] = self.goal
        if self.constraints:
            out["constraints"] = list(self.constraints)
        if self.refs:
            out["refs"] = [dict(r) for r in self.refs]
        if self.why:
            out["why"] = dict(self.why)
        out.update({"role": self.role, "model": self.model, "after": list(self.after),
                    "max_attempts": self.max_attempts, "final": self.final, "group": self.group})
        if self.by:
            out["by"] = self.by
        if self.under:
            out["under"] = self.under
        for name in ("parent", "next", "template", "template_diff", "form"):
            if getattr(self, name) not in (None, "", {}):
                out[name] = getattr(self, name)
        if self.staged:
            out["staged"] = True
        return out


    def to_state(self) -> Dict[str, Any]:
        """``to_fields``: the item as readers of the fold see it."""
        return self.to_fields()


@dataclass(frozen=True)
class ItemLimits:
    """Per-task caps on ``add``."""
    items: int = 50  # all items on the task
    directors: int = 10  # items with a director role
    depth: int = 4  # nesting of ``parent`` containers (a top-level item has depth 1)
    yields: int = 5  # ``max_yields``: times one item may yield
    yield_children: int = 8  # items one yield may create


DEFAULT_LIMITS = ItemLimits()


@dataclass(frozen=True)
class StepRole:
    """A worker role an item may name: which models it may run on, and whether it writes."""
    models: Tuple[str, ...]
    writes: bool  # implementer writes the working tree; explorer and reviewer must not
    freeze_diff: bool = False  # see ``RoleTraits.freeze_diff``


# "codex" (and "codex:<model>", see ``model_allowed``) runs on CodexRuntime, in its read-only sandbox
# (t68.25), so only the roles that do not write list it; the implementer stays on Claude for now.
DEFAULT_STEP_ROLES: Dict[str, StepRole] = {
    "explorer": StepRole(models=("haiku", "sonnet", "opus", "codex"), writes=False),
    "implementer": StepRole(models=("sonnet", "opus"), writes=True),
    "tester": StepRole(models=("haiku", "sonnet"), writes=True, freeze_diff=True),
    "reviewer": StepRole(models=("haiku", "sonnet", "opus", "codex", "copilot"), writes=False),
    "chair": StepRole(models=("sonnet", "opus", "codex"), writes=False),
    "discussant": StepRole(models=("haiku", "sonnet", "opus", "codex"), writes=False),
}

CODEX_MODEL = "codex"  # the same name as runtimes.CODEX_MODEL; core does not import the agents package
COPILOT_MODEL = "copilot"  # likewise runtimes.COPILOT_MODEL


def model_allowed(model: str, allowed: Iterable[str]) -> bool:
    """Whether ``model`` is one of ``allowed``, where an allowed ``codex`` / ``copilot`` also admits
    ``codex:<model>`` / ``copilot:<model>`` (a model id of that runtime; ``runtimes.is_codex``)."""
    if model in allowed:
        return True
    return isinstance(model, str) and any(
        base in allowed and model.startswith(base + ":") and len(model) > len(base) + 1
        for base in (CODEX_MODEL, COPILOT_MODEL))


@dataclass(frozen=True)
class PlanLimits:
    """The worker roles a planner may add items for."""
    roles: Dict[str, StepRole] = field(default_factory=lambda: dict(DEFAULT_STEP_ROLES))


DEFAULT_PLAN_LIMITS = PlanLimits()

# Set by the server for its planner runs: the worker roles it actually runs (comma-separated),
# so the CLI refuses an item no worker would ever pick up, exactly as the prompt says.
PLAN_ROLES_ENV = "BLAST_PLAN_ROLES"


def limits_for_roles(names: Optional[Iterable[str]], base: PlanLimits = DEFAULT_PLAN_LIMITS) -> PlanLimits:
    """``base`` with only the roles in ``names`` (unknown names are ignored). None keeps every role."""
    if names is None:
        return base
    wanted = [n.strip() for n in names if n and n.strip()]
    return replace(base, roles={k: v for k, v in base.roles.items() if k in wanted})


def limits_from_env(env: Optional[Mapping[str, str]] = None, base: PlanLimits = DEFAULT_PLAN_LIMITS) -> PlanLimits:
    env = os.environ if env is None else env
    raw = env.get(PLAN_ROLES_ENV)
    return base if raw is None else limits_for_roles(raw.split(","), base)


def is_runnable_task(t: Mapping[str, Any]) -> bool:
    """Whether the scheduler executes the task's ready items, comment turns and pending director
    turns: its ``run`` is ``running`` (docs/design/interactive-planner.md §3.1)."""
    return t.get("run") == "running"


def is_directed_task(t: Mapping[str, Any]) -> bool:
    """Whether ``on_idle`` may wake the task's director on its own (start, drained, stuck, over
    budget): the task runs, is not a flow task and its ``director`` is not ``none`` (a person's)."""
    return is_runnable_task(t) and not t.get("flow") and t.get("director") != "none"


def directors_of(task: Mapping[str, Any], *extra: str) -> Tuple[str, ...]:
    """The director roles of ``task``: those the server stamped on it from its fleet (``director_roles``),
    plus ``extra``; a record folded without them (an older board, no fleet) falls back to ``DIRECTOR_ROLES``."""
    return tuple(dict.fromkeys((*(task.get("director_roles") or DIRECTOR_ROLES), *extra)))


def is_director_item(item: Any, director_roles: Iterable[str]) -> bool:
    """Whether ``item`` (an ``Item`` or its dict) is the task's persistent director item: a director
    role whose key is the role itself (``planner``), not a per-wake planner step."""
    get = item.get if isinstance(item, Mapping) else lambda k: getattr(item, k, None)
    return get("role") in director_roles and get("key") == get("role")


def is_guide_item(items: Mapping[str, Any], item: Any,
                  director_roles: Iterable[str] = DIRECTOR_ROLES) -> bool:
    """Whether ``item`` (an ``Item`` or its dict) is a *guide request*: a yield child with a director
    role (``planner``) under a parent that has a worker role (an implementer asking the planner for
    direction). No agent runs it: it wakes the existing director, which answers with a REPORT on it.
    A planner step of the route (parent ``None`` or a role-less container) is not one, whatever its key."""
    get = (lambda i, k: i.get(k)) if isinstance(item, Mapping) else (lambda i, k: getattr(i, k, None))
    roles = tuple(director_roles)
    if get(item, "role") not in roles:
        return False
    parent = items.get(get(item, "parent")) if get(item, "parent") else None
    if parent is None:
        return False
    prole = parent.get("role") if isinstance(parent, Mapping) else getattr(parent, "role", None)
    return bool(prole) and prole not in roles and prole != HUMAN_ROLE


def is_planned_item(items: Mapping[str, Any], item: Any,
                    director_roles: Iterable[str] = DIRECTOR_ROLES) -> bool:
    """Whether ``item`` (an ``Item`` or its dict) is a step of the route: added by a person or a flow
    (no ``by``) or by a director. A worker's report sibling on an older board (``by`` a worker, with
    the ``under`` of its REPORT) was a route step too."""
    get = (lambda i, k: i.get(k)) if isinstance(item, Mapping) else (lambda i, k: getattr(i, k, None))
    by = get(item, "by")
    if not by or get(item, "under"):
        return True
    author = items.get(by)
    if author is None:
        return True
    role = author.get("role") if isinstance(author, Mapping) else author.role
    return role in director_roles


def is_sub_item(items: Mapping[str, Any], key: str,
                director_roles: Iterable[str] = DIRECTOR_ROLES) -> bool:
    """Whether item ``key`` is on a side branch (docs/design/form-role-fields.md §3.4): a worker
    delegated it (``yield`` / ``ask``), or an ancestor was delegated or is a worker's item. What
    happens there returns to the parent: it never routes the task or wakes the director."""
    seen: Set[str] = set()
    it = items.get(key)
    child = False
    while it is not None and key not in seen:
        seen.add(key)
        get = it.get if isinstance(it, Mapping) else lambda k, it=it: getattr(it, k, None)
        if not is_planned_item(items, it, director_roles):
            return True
        role = get("role")
        if child and role and role not in director_roles:
            return True
        child, key = True, get("parent")
        it = items.get(key) if key else None
    return False


def report_origin(entries: Entries, rid: Optional[str]) -> Optional[str]:
    """The REPORT that first completed the route ``rid`` ends: a follow-up turn's REPORT names it
    (``followup``), so a route already answered is not new again."""
    rec = next((r for r in entries if r.get("id") == rid), None) if rid else None
    return (rec or {}).get("followup") or rid


def _as_list(v: Any) -> List[str]:
    if not v:
        return []
    return [v] if isinstance(v, str) else [x for x in v if isinstance(x, str)]


def dead_ends(task: Mapping[str, Any], *, director_roles: Iterable[str]) -> List[str]:
    """Keys of the done items whose route stops without a successor: the creator prefilled a ``next``
    and the report's came out empty (a ``fail`` of ``{pass: merge, fail: null}``, or left empty on
    purpose). A done item that never had a ``next`` (an older item, a flow's) is not one. A dead end
    is answered (not listed) once a REPORT / BLOCKED of a ``director_roles`` item or a person's reply
    lands after it."""
    entries = list(task.get("entries") or ())
    at = {r.get("id"): i for i, r in enumerate(entries)}
    directors = tuple(director_roles)

    def answered(it: Mapping[str, Any]) -> bool:
        i = at.get(report_origin(entries, it.get("result")))
        if i is None:
            return False
        for r in entries[i + 1:]:
            act = r.get("action")
            if act == "HUMAN_REPLY" and not r.get("agent"):
                return True
            if act in ("REPORT", "BLOCKED") and r.get("item") in directors:
                return True
        return False

    items = folded(task)
    return [k for k, it in items.items()
            if not is_sub_item(items, k, directors) and stored_state(it) == DONE
            and it.get("next") not in (None, "", [], {}) and not it.get("next_chosen")
            and not answered(it)]


def routes_done(task: Mapping[str, Any], *, director_roles: Iterable[str]) -> bool:
    """Every activated top-level route has reached ``next = done``: some top-level item is done with
    ``done`` among its chosen next, nothing is a dead end, and no top-level item is left but done,
    dropped or staged (``why_idle`` says ``drained``)."""
    every = folded(task)
    items = {k: it for k, it in every.items() if not is_sub_item(every, k, director_roles)}
    top = [it for it in items.values() if not it.get("parent")]
    ends = [it for it in top if stored_state(it) == DONE and "done" in _as_list(it.get("next_chosen"))]
    return bool(ends) and not dead_ends(task, director_roles=director_roles) and all(
        stored_state(it) in (DONE, "dropped", STAGED) for it in items.values())


def drained_waiting(task: Mapping[str, Any], running: Iterable[str] = (), *,
                    director_roles: Iterable[str]) -> bool:
    """A runnable task parked waiting on a person to review/close or give the next step: it has
    worker items, every one is done/dropped/staged (``why_idle == drained``), and either a person
    directs it (no ``is_directed_task``) or all activated routes explicitly reached ``next = done``
    (so ``on_idle`` parks at Wait)."""
    if not is_runnable_task(task) or not idle(task, running):
        return False
    items = items_of(_entries(task))
    workers = [k for k, it in items.items() if not is_director_item(it, director_roles)]
    if not (workers and why_idle(task).kind == "drained"):
        return False
    return (not is_directed_task(task)) or routes_done(task, director_roles=director_roles)


def consecutive_auto_wakes(entries: Entries, key: str) -> int:
    """The WAKEs of director item ``key`` since the last person's HUMAN_REPLY on the task (any item;
    an agent's comment-turn answer does not count): how many times in a row the harness woke the
    director without a person stepping in. ``on_idle`` caps it (``ItemLimits.directors``)."""
    n = 0
    for r in reversed(entries):
        act = r.get("action")
        if act == HUMAN_REPLY and not r.get("agent"):
            break
        if act == WAKE and r.get("item") == key:
            n += 1
    return n


def blocked_by_tasks(task_id: str, tasks: Mapping[str, Any]) -> List[str]:
    """Ids of the tasks holding ``task_id`` back: those with a ``blocks`` link to it that are not closed with outcome RESOLVED.
    part-of and relates links never hold a task back. Only tasks of ``tasks`` (one project) count."""
    out = []
    for k, t in tasks.items():
        if k == task_id or (t.get("run") == "closed" and t.get("outcome") == "RESOLVED"):
            continue
        if any(x.get("type") == "blocks" and x.get("task") == task_id for x in t.get("links") or []):
            out.append(k)
    return out


def _num(c: Any) -> Optional[float]:
    return float(c) if isinstance(c, (int, float)) and not isinstance(c, bool) else None


def run_costs(entries: Entries) -> Dict[Any, Optional[float]]:
    """{AGENT_FINISHED id: its incremental cost} over ``entries`` (None: the run has no cost). The runner
    records the per-run delta as ``cost_usd`` (the session's cumulative figure is in
    ``data.session_total_cost_usd``), so it is read as it stands. A Codex run reports tokens only: the
    runner records a token-priced estimate as its ``cost_usd`` (``data.cost_estimated``), which counts toward
    ``max_cost_usd`` (``over_budget``) like any other; a run with no cost at all (None) counts as 0."""
    return {r.get("id"): _num(r.get("cost_usd")) for r in entries if r.get("action") == AGENT_FINISHED}


def run_cost(entries: Entries) -> float:
    """What the task's agent runs cost so far: the sum of the incremental cost of each AGENT_FINISHED."""
    return sum(c for c in run_costs(entries).values() if c is not None)


@dataclass(frozen=True)
class RoleTraits:
    """What ``validate_add`` needs to know about a role; supplied by the caller."""
    directs: Optional[str] = None  # the task kind the role directs; set means a director role
    writes: bool = False
    models: Optional[FrozenSet[str]] = None  # None: any model
    yields_to: Optional[Tuple[str, ...]] = None  # roles its yield children may have; None: any
    freeze_diff: bool = False  # the files its recorded diff changed are frozen for the later writers of its container


@dataclass(frozen=True)
class Blocked:
    """A blocked item and why."""
    key: str
    reason: str
    role: str


@dataclass(frozen=True)
class Why:
    """Why a task is idle (docs/design/work-items.md, Task handler)."""
    kind: WhyKind
    blocked: Tuple[Blocked, ...] = ()
    basis_id: Optional[str] = None  # the task's last board entry id


# -- reading the board --------------------------------------------------------------------

def _entries(task: Mapping[str, Any]) -> Entries:
    return task.get("entries") or ()


def items_of(entries: Entries) -> Dict[str, Item]:
    """The items on the board by key, in board order. The first ITEM of a key wins:
    ``validate_add`` never lets a later one differ. Only an ITEM marked ``revises`` (a to-do list
    that grew, ``upsert_human_todos``) replaces its form."""
    out: Dict[str, Item] = {}
    for rec in entries:
        if rec.get("action") == ITEM and isinstance(rec.get("key"), str):
            if rec["key"] not in out:
                out[rec["key"]] = Item.from_record(rec)
            elif rec.get("revises"):
                out[rec["key"]] = replace(out[rec["key"]], form=rec.get("form"))
    return out


def _last_index(entries: Entries, action: str, key: str, field_: str = "item") -> int:
    for i in range(len(entries) - 1, -1, -1):
        r = entries[i]
        if r.get("action") == action and r.get(field_) == key:
            return i
    return -1


def _dropped(entries: Entries) -> Set[str]:
    out: Set[str] = set()
    for r in entries:
        if r.get("action") == DROP:
            out.update(k for k in r.get("keys") or () if isinstance(k, str))
    return out


def _last_reply(entries: Entries, key: str) -> int:
    """The position of the item's last acting reply (an accepting HUMAN_REPLY that is not ``open``),
    or -1. An ``open`` reply only discusses: it is a comment in the item's thread (``_last_comment``)."""
    for i in range(len(entries) - 1, -1, -1):
        r = entries[i]
        if (r.get("action") == HUMAN_REPLY and r.get("item") == key and not r.get("reject")
                and not r.get("open")):
            return i
    return -1


def _last_comment(entries: Entries, key: str) -> int:
    """The position of the item's last ``open`` accepting HUMAN_REPLY (a person's comment), or -1."""
    for i in range(len(entries) - 1, -1, -1):
        r = entries[i]
        if (r.get("action") == HUMAN_REPLY and r.get("item") == key and not r.get("reject") and r.get("open")
                and not r.get("agent")):
            return i
    return -1


def _last_start(entries: Entries, key: str) -> int:
    """The position of the item's last AGENT_STARTED that is not a comment turn's, or -1: the runs
    item state reads. A comment turn changes nothing (``comment_due``)."""
    for i in range(len(entries) - 1, -1, -1):
        r = entries[i]
        if r.get("action") == AGENT_STARTED and r.get("item") == key and not is_comment_run(r):
            return i
    return -1


def is_infra_failure(finished: Mapping[str, Any]) -> bool:
    """An AGENT_FINISHED that failed for a reason outside the agent: a billing error or an abandoned run.
    Such a run burns no attempt and its retry is the same turn (a continuation keeps its return)."""
    return bool((finished.get("data") or {}).get("billing_error") or finished.get("outcome") == "abandoned")


def _dead_starts(entries: Entries) -> Set[str]:
    """The ids of the AGENT_STARTEDs whose run ended in an infrastructure failure: they observed nothing."""
    return {r.get("started") for r in entries if r.get("action") == AGENT_FINISHED and is_infra_failure(r)}


def _last_live_start(entries: Entries, key: str) -> int:
    """Like ``_last_start``, skipping runs that ended in an infrastructure failure: they observed nothing."""
    dead = _dead_starts(entries)
    for i in range(len(entries) - 1, -1, -1):
        r = entries[i]
        if r.get("action") == AGENT_STARTED and r.get("item") == key and not is_comment_run(r) \
                and r.get("id") not in dead:
            return i
    return -1


def _settled(entries: Entries, key: str, i: int) -> bool:
    """Reply ``i`` of the item is settled: a REPORT or BLOCKED of the item came after it, other
    than one the run open at the reply wrote (a queued reply outlives that run's outcome)."""
    end = i
    start = _last_start(entries[:i], key)
    if start >= 0:
        sid = entries[start].get("id")
        fin = next((j for j in range(start + 1, len(entries))
                    if entries[j].get("action") == AGENT_FINISHED and entries[j].get("started") == sid), len(entries))
        if fin > i:
            end = fin
    return any(r.get("item") == key and r.get("action") in (REPORT, BLOCKED) for r in entries[end + 1:])


EARLIER_REPLIES = 5  # earlier replies handed to a run with the reply (open_reply)


def _reply_prompt(entries: Entries, key: str, i: int) -> Dict[str, Any]:
    """Build the prompt an open reply at position ``i`` carries (``open_reply``'s fields): the
    reply itself, whether its turn is pending, and the earlier unsettled replies."""
    reply = entries[i]
    last_start = _last_live_start(entries, key)
    out: Dict[str, Any] = {"reply": reply.get("id"),
                           "text": summary_text(reply.get("summary")), "author": reply.get("author"),
                           "fresh": bool(reply.get("fresh")), "refs": list(reply.get("refs") or []),
                           "pending": i > last_start, "ran": _last_start(entries[:i], key) >= 0,
                           "earlier": []}
    out["earlier"] = [{"reply": r.get("id"), "author": r.get("author"), "text": summary_text(r.get("summary"))}
                      for r in (entries[j] for j in _earlier_replies(entries, key, i)[-EARLIER_REPLIES:])]
    return out


def _earlier_replies(entries: Entries, key: str, i: int, dead: Iterable[str] = ()) -> List[int]:
    """The positions of the unsettled replies of the item before reply ``i``, oldest first: those since
    its last run (a run in ``dead`` does not count) or RETRY."""
    found: List[int] = []
    for j in range(i - 1, -1, -1):
        r = entries[j]
        if r.get("item") != key:
            continue
        act = r.get("action")
        if (act == AGENT_STARTED and not is_comment_run(r) and r.get("id") not in dead) \
                or (act == RETRY and not r.get("comment")):
            break
        if act == HUMAN_REPLY and not r.get("reject") and not r.get("open") and not _settled(entries, key, j):
            found.append(j)
    return found[::-1]


def start_sources(task: Mapping[str, Any], key: str, *, reply: Optional[str] = None,
                  resume: bool = False) -> List[str]:
    """The ids of the people's records that trigger a run of item ``key``, in board order
    (``AGENT_STARTED.work.from``). ``reply``: the pending reply the run reads, counted with every unsettled
    reply before it. ``resume``: the run resumes from the item's ``yielding`` YIELD, counted with the record
    by which a person last settled each of that YIELD's children (a report or rejection on a ``human`` item,
    an answer, or a drop)."""
    entries = _entries(task)
    at = {r.get("id"): i for i, r in enumerate(entries)}
    found: Set[int] = set()
    if reply in at:
        found.update(_earlier_replies(entries, key, at[reply], _dead_starts(entries)), [at[reply]])
    y = at.get((folded(task).get(key) or {}).get("yielding")) if resume else None
    if y is not None:
        items = items_of(entries)
        humans = {k for k in entries[y].get("children") or () if k in items and items[k].role == HUMAN_ROLE}
        kids = set(entries[y].get("children") or ())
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


def open_reply(task: Mapping[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """The reply the item's next run must read, with the prompt it carries, or None: starts from the
    stored ``reply`` field (docs/design/item-state.md, Reading) and builds the earlier replies, the
    earlier replies by walking the records back from it. Fields: ``reply``
    (the HUMAN_REPLY id), ``text``, ``author``, ``fresh``, ``refs``,
    ``pending`` (the next run is the reply's turn), ``ran``, ``earlier`` (the last ``EARLIER_REPLIES``
    unsettled replies before it).

    A reply stays open after a run that failed, so the restart reads it too (as a RETRY note)."""
    it = folded(task).get(key)
    rid = (it or {}).get("reply")
    if not rid:
        return None
    entries = _entries(task)
    i = next((j for j in range(len(entries) - 1, -1, -1) if entries[j].get("id") == rid), -1)
    if i < 0:
        return None
    return _reply_prompt(entries, key, i)


def pending_reply(task: Mapping[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """The item's pending reply: ``open_reply`` when no run of the item has started since the
    reply (the next run is the reply's turn), None otherwise."""
    got = open_reply(task, key)
    return got if got is not None and got["pending"] else None


# -- threads on items that wait for a person, and comment turns ------------------------------
# docs/design/question-thread-plan.md. A root is an item that waits for a person: a ``human`` item
# (a question or an approval card). A person's ``open``
# reply on a root is a comment; each gets one comment turn: a run whose AGENT_STARTED carries the
# root's key and ``work: {"kind": "comment", "reply": <id>}``, in the root's role (a ``human``
# item: its asker's). The agent's comment is that run's AGENT_FINISHED ``data.result``. A comment
# turn changes no item state and is no attempt; only a person's report on the item does.

def comment_role(entries: Entries, key: str) -> Optional[str]:
    """The role of the item that asked ``human`` item ``key`` (``by``). None when ``key`` is no
    ``human`` item, or it names no asking item on the task (a question a person added)."""
    items = items_of(entries)
    it = items.get(key)
    if it is None or it.role != HUMAN_ROLE or not it.by or it.by not in items:
        return None
    return items[it.by].role


def comment_responder(entries: Entries, key: str, default: Optional[str] = None) -> Optional[str]:
    """The role that answers comments on item ``key``: its own role for a runnable item; for a
    ``human`` item its asker's (``comment_role``), else ``default`` (the caller's directing role).
    None for no such item, or a ``human`` item with no asker and no default."""
    it = items_of(entries).get(key)
    if it is None:
        return None
    if it.role != HUMAN_ROLE:
        return it.role
    return comment_role(entries, key) or default


def is_comment_run(started: Mapping[str, Any]) -> bool:
    """An AGENT_STARTED of a comment turn."""
    return turn_of(started.get("work")) == COMMENT


def observed_cursor(entries: Sequence[Mapping[str, Any]], role: str) -> int:
    """Board index of the latest non-comment run of ``role`` that finished ``ok``; -1 if none. A start whose
    run failed, timed out or was abandoned (or never reached its prompt) observed nothing, so it is not a
    cursor; a run still open is not idle's concern. Inputs after the cursor are the unseen ones."""
    from .runs import pair_runs
    for run in reversed(pair_runs(list(entries), item=role)):
        if is_comment_run(run["started"]):
            continue
        fin = run["finished"]
        if fin is not None and fin.get("outcome") == "ok":
            return run["start_idx"]
    return -1


def root_kind(task: Mapping[str, Any], key: str) -> Optional[str]:
    """How item ``key`` waits for a person, if it does: ``"question"`` (a ``human`` item that
    is not done); None otherwise. A dropped or blocked item is no root. From the stored fields (``waits_how``)."""
    it = folded(task).get(key)
    return None if it is None else waits_how(it)


def comment_due(task: Mapping[str, Any], key: str, running: Iterable[str] = (),
                default_role: Optional[str] = None) -> bool:
    """Item ``key`` has a comment turn due: it is a root (``root_kind``) with a role to answer it
    (``comment_responder``), not running, and its stored comment cursor is behind (``comment`` is
    set and differs from ``comment_seen``: a person's comment no turn has answered, or a comment
    RETRY cleared the cursor). A comment turn running (``comment_run``) is not due again. The
    cursor is stored, not found: question-thread-plan.md's rule written down.

    Neither a hold nor the task budget is checked here: the scheduler defers on them, and a page
    can show such a turn as due but held back."""
    it = folded(task).get(key)
    if it is None or waits_how(it) is None or it.get("comment_run"):
        return False
    if comment_responder(_entries(task), key, default_role) is None:
        return False
    if key in set(running):
        return False
    return bool(it.get("comment")) and it.get("comment") != it.get("comment_seen")


def comments_due(task: Mapping[str, Any], running: Iterable[str] = (),
                 default_role: Optional[str] = None) -> List[Item]:
    """The roots with a comment turn due (``comment_due``), in board order."""
    running = set(running)
    return [it for k, it in items_of(_entries(task)).items() if comment_due(task, k, running, default_role)]


def open_comment(entries: Entries, key: str) -> Optional[Dict[str, Any]]:
    """The person's last comment on the item and the ones before it a comment turn has not seen,
    for the item's next comment turn; None without one. Fields as ``open_reply``: ``reply`` (its
    HUMAN_REPLY id), ``text``, ``author``, ``fresh``, ``refs``, and ``earlier``: the comments since
    the last comment turn before it (the last ``EARLIER_REPLIES``)."""
    i = _last_comment(entries, key)
    if i < 0:
        return None
    reply = entries[i]
    out: Dict[str, Any] = {"reply": reply.get("id"),
                           "text": summary_text(reply.get("summary")), "author": reply.get("author"),
                           "fresh": bool(reply.get("fresh")), "refs": list(reply.get("refs") or []),
                           "earlier": []}
    earlier: List[Dict[str, Any]] = []
    for j in range(i - 1, -1, -1):
        r = entries[j]
        if r.get("item") != key:
            continue
        act = r.get("action")
        if act in (AGENT_STARTED, REPORT) or (act == RETRY and not r.get("comment")):
            break
        if act == HUMAN_REPLY and not r.get("reject") and r.get("open") and not r.get("agent"):
            earlier.append({"reply": r.get("id"), "author": r.get("author"),
                            "text": summary_text(r.get("summary"))})
    out["earlier"] = list(reversed(earlier[:EARLIER_REPLIES]))
    return out


def comment_work(task: Mapping[str, Any], key: str, templates: Optional[Mapping[str, Any]] = None,
                 shared_fields: Sequence[Field] = (),
                 form_defaults: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """What a comment turn on root ``key`` is given (``RunContext.work``): ``kind``, ``item`` (the
    root's key), ``root`` (``root_kind``), ``title`` (the item's), ``question`` (the item's title), ``by`` (a ``human`` item's asking item; None otherwise, or
    when it names none), ``under`` (the message the item hangs under, or None), ``under_refs`` (the
    refs attached to that message), ``report`` / ``report_refs`` (the id of the item's last REPORT and
    the refs attached to it, or None / empty) and ``reply`` (``open_comment``: the comment it answers
    and the earlier ones since the last turn). ``form_inputs``: the locked form inputs the turn works
    under, by name: the item's own, over those of the item ``by``, over the ``form_defaults`` of the
    creator ``shared_fields``."""
    entries = _entries(task)
    items = items_of(entries)
    it = items[key]
    under = next((r for r in entries if it.under and r.get("id") == it.under), {})
    reply = open_comment(entries, key)
    by = it.by if it.role == HUMAN_ROLE and it.by in items else None
    i = _last_index(entries, REPORT, key)
    report = entries[i] if i >= 0 else {}
    return {"report": report.get("id"), "report_refs": list(report.get("refs") or ()),
            "kind": COMMENT, "item": key, "root": root_kind(task, key), "title": it.title,
            "question": it.title, "by": by,
            "under": it.under, "under_refs": list(under.get("refs") or ()),
            "reply": reply,
            "form_inputs": _comment_inputs((it, items.get(by) if by else None), templates, shared_fields,
                                           form_defaults)}


def _comment_inputs(sources: Sequence[Optional["Item"]], templates: Optional[Mapping[str, Any]],
                    shared_fields: Sequence[Field], defaults: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """``comment_work``'s ``form_inputs``; ``sources`` in order of precedence."""
    out: Dict[str, Dict[str, Any]] = {}
    for item in sources:
        if item is None:
            continue
        try:
            schema = item_schema(item, templates) or ()
            if item.role != HUMAN_ROLE:  # an asking item stored without its defaults
                schema = with_form_defaults(item.key, schema, defaults)
        except ValueError:
            continue
        for f in locked_inputs(schema):
            out.setdefault(f["name"], f)
    input_fields = [f for f in shared_fields if f.fill == "input"]
    try:
        for f in locked_inputs(apply_form_defaults(input_fields, defaults)):
            out.setdefault(f["name"], f)
    except ValueError:
        pass  # a default its field does not accept: add refuses it, a comment only goes without it
    return list(out.values())


def held(task: Mapping[str, Any]) -> bool:
    """Whether the task is paused: its settings file says so (``run``)."""
    return task.get("run") == "paused"


def over_budget(task: Mapping[str, Any]) -> bool:
    """The task's run cost has reached its ``max_cost_usd`` (a task without a cap never is)."""
    cap = task.get("max_cost_usd")
    return cap is not None and run_cost(list(_entries(task))) >= cap


def route_targets(spec: Any) -> List[str]:
    """The item keys a ``next`` (prefilled or chosen) can name: a key, a list of keys or a
    {choice: next} mapping (every branch), without ``done`` (board.js ``itemNextTargets``)."""
    if not spec:
        return []
    raw = [spec] if isinstance(spec, str) else list(spec.values()) if isinstance(spec, Mapping) \
        else list(spec) if isinstance(spec, (list, tuple)) else []
    out: List[str] = []
    for v in raw:
        for t in (v if isinstance(v, (list, tuple)) else [v] if v else []):
            k = str(t or "").strip()
            if k and k != DONE and k not in out:
                out.append(k)
    return out


def halts(values: Mapping[str, Any], halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    """Whether form ``values`` hit a ``halt_on`` value of ``halt_rules`` (``{field: values}``, compared
    ignoring case); None takes the built-in ``coding`` fleet's rules."""
    if halt_rules is None:
        from .fleet import builtin_coding_fleet  # fleet imports this module
        halt_rules = builtin_coding_fleet().halt_rules()
    for name, bad in halt_rules.items():
        v = values.get(name)
        if v is not None and str(v).lower() in {str(b).lower() for b in bad}:
            return True
    return False


def is_halted(it: Mapping[str, Any], halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    """Whether an item halted its forward route (board.js ``isHaltedItem``): it is blocked, or done
    with a form value in ``halt_rules`` (``halts``: the fields' ``halt_on``), or with a prefilled
    ``next`` the report left empty. Its ``after`` dependants are not ready
    (docs/design/branch-routing-and-waterfall.md §3.3B); the branch its ``next`` chose still runs."""
    st = stored_state(it)
    if st == BLOCKED_STATE:
        return True
    if st != DONE:
        return False
    if halts(it.get("form_values") or {}, halt_rules):
        return True
    return bool(route_targets(it.get("next"))) and not it.get("next_chosen")


def _activators(items: Mapping[str, Mapping[str, Any]]) -> Dict[str, List[str]]:
    """{key: the other items whose prefilled ``next`` (any branch) names it}."""
    out: Dict[str, List[str]] = {}
    for k, it in items.items():
        for t in route_targets(it.get("next")):
            if t != k:
                out.setdefault(t, []).append(k)
    return out


def dependants(task: Mapping[str, Any], keys: Iterable[str]) -> Set[str]:
    """Every item that depends on ``keys``, directly or not, excluding ``keys`` themselves: through
    ``after``, and through ``next`` to a staged item only these keys (and their dependants) could
    activate, so dropping an upstream drops the exclusive branch it would have opened."""
    items = folded(task)
    acts = _activators(items)
    start = set(keys)
    found: Set[str] = set()
    grew = True
    while grew:
        grew = False
        gone = start | found
        for k, it in items.items():
            if k in gone:
                continue
            exclusive = (stored_state(it) == STAGED and bool(acts.get(k))
                         and all(a in gone for a in acts[k]))
            if exclusive or any(a in gone for a in it.get("after") or ()):
                found.add(k)
                gone.add(k)
                grew = True
    return found


def unreachable_staged(items: Mapping[str, Mapping[str, Any]]) -> List[str]:
    """The staged items no route can activate any more, in board order (fixpoint): one whose ``after``
    names a dropped (or unreachable) item, or which some prefilled ``next`` names and every such
    activator is settled (done or dropped, or itself unreachable) without having chosen it (a failed
    review, a ``rework`` / ``stop``, the branch not taken, a dropped upstream). A staged item no
    ``next`` names stays: a later report may still choose it."""
    acts = _activators(items)
    gone: Set[str] = set()
    grew = True
    while grew:
        grew = False
        for k, it in items.items():
            if k in gone or stored_state(it) != STAGED:
                continue
            dead_dep = any(stored_state(items.get(a) or {}) == DROPPED or a in gone for a in it.get("after") or ())
            who = acts.get(k) or []
            settled = bool(who) and all(
                a in gone or stored_state(items[a]) == DROPPED
                or (stored_state(items[a]) == DONE and k not in route_targets(items[a].get("next_chosen")))
                for a in who)
            if dead_dep or settled:
                gone.add(k)
                grew = True
    return [k for k in items if k in gone]


# -- item state on the board ----------------------------------------------------------------
# docs/design/item-state.md. Where an item is now is written on the board as ITEM_UPDATED events
# (``item``, ``changes``, ``cause``): each write path appends, after its message, the patch
# ``next_state`` gives for it. Reading is ``fold`` (``folded`` for a task). The readers above
# (``item_state``, ``board``, ``root_kind``, ``open_reply``, ...) consume the fold.

ItemFields = Dict[str, Any]  # an item as ``fold`` gives it: its ITEM fields and its stored state

STAGED = "staged"
OPEN = "open"
RUNNING = "running"
BLOCKED_STATE = "blocked"
DONE = "done"
DROPPED = "dropped"
STORED_STATES = (STAGED, OPEN, RUNNING, DONE, BLOCKED_STATE, DROPPED)
# The stored fields of an item (ItemFields has them next to the ITEM's own).
STATE_FIELDS = ("state", "attempts", "turns", "cost_usd", "session", "run", "reply", "queued",
                "result", "declined", "block", "resolved", "comment", "comment_seen", "comment_run",
                "comment_failed", "staged", "yields", "form_values", "next_chosen", "wake", "final", "yielding", "delegating",
                "delegated_for", "handoff", "rounds")
# the records that can change an item
ITEM_ACTIONS = frozenset({ITEM, REPORT, YIELD, BLOCKED, HUMAN_REPLY, RETRY, DROP, AGENT_STARTED, AGENT_FINISHED,
                          WAKE, DELEGATE})


def _merge(item: ItemFields, changes: Mapping[str, Any]) -> None:
    """Merge a patch into ``item``: the last value wins, ``None`` clears the field."""
    for k, v in changes.items():
        if v is None:
            item.pop(k, None)
        else:
            item[k] = v


def _fold_into(items: Dict[str, ItemFields], rec: Mapping[str, Any],
               causes: Optional[Dict[Any, Mapping[str, Any]]] = None) -> None:
    """Fold one record into ``items``. With ``causes`` (the records seen so far that can set or
    clear ``yielding``, by id; filled here) a patch written before ``yielding`` was stored gets it
    from its cause (``_legacy_yielding``)."""
    act = rec.get("action")
    if act == ITEM and isinstance(rec.get("key"), str) and rec["key"] not in items:
        items[rec["key"]] = Item.from_record(rec).to_state()
    elif act == ITEM and rec.get("revises") and rec.get("key") in items:
        items[rec["key"]]["form"] = rec.get("form")
    elif act == ITEM_UPDATED and rec.get("item") in items and isinstance(rec.get("changes"), dict):
        changes = rec["changes"]
        if causes is not None and "yielding" not in changes:
            changes = _legacy_yielding(items[rec["item"]], rec["item"], changes, causes.get(rec.get("cause")))
        _merge(items[rec["item"]], changes)
    elif causes is not None and act in _YIELDING_CAUSES:
        causes[rec.get("id")] = rec


# the records that set (YIELD) or clear the stored ``yielding`` (next_state)
_YIELDING_CAUSES = frozenset({YIELD, AGENT_STARTED, REPORT, BLOCKED, WAKE, DROP})


def _legacy_yielding(item: ItemFields, key: str, changes: Mapping[str, Any],
                     cause: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    """A patch without ``yielding``, as boards written before the field hold them: the ``yielding``
    the transition table gives for its cause (a YIELD sets it; a non-comment AGENT_STARTED, a
    terminal REPORT / BLOCKED, a WAKE or a DROP clears it), so such an item still folds as
    yielding. Board files are not rewritten; a patch that has the field is taken as it is."""
    if cause is None or (cause.get("action") != YIELD and not item.get("yielding")):
        return changes
    if cause.get("item") != key and key not in (cause.get("keys") or ()):
        return changes
    want = next_state(item, cause, guard=False)
    return {**changes, "yielding": want["yielding"]} if "yielding" in want else changes


def fold(entries: Entries) -> Dict[str, ItemFields]:
    """The items on the board by key, in board order, each with its stored state: the fields of
    its ITEM, then the ``changes`` of each of its ITEM_UPDATED merged in board order (the last
    value wins, ``null`` clears a field, fields unknown here are kept). A patch from before the
    stored ``yielding`` gets it from its cause (``_legacy_yielding``)."""
    out: Dict[str, ItemFields] = {}
    causes: Dict[Any, Mapping[str, Any]] = {}
    for rec in entries:
        _fold_into(out, rec, causes)
    return out


def stored_state(item: Mapping[str, Any], *, running: bool = True) -> str:
    """The ``state`` the item's other stored fields add up to; the first matching row wins, as in
    ``item_state``. Nothing but a DROP makes an item ``dropped``, so that is read from its ``state``.
    ``running=False`` leaves the open run out: how the item waits when no run counts (``root_kind``,
    ``waits_on_person``)."""
    human = item.get("role") == HUMAN_ROLE
    dropped = item.get("state") == DROPPED
    if (item.get("result") or item.get("resolved")) if human else item.get("result"):
        return DONE
    if dropped:
        return DROPPED
    if item.get("staged"):
        return STAGED
    if item.get("block"):
        return BLOCKED_STATE
    if running and item.get("run"):
        return RUNNING
    return OPEN


def waits_how(item: Mapping[str, Any]) -> Optional[str]:
    """``root_kind`` from the stored fields: ``"question"`` (an open ``human`` item: a question or an
    approval card); None for an item that waits for no person."""
    state = stored_state(item, running=False)
    if state in (DONE, DROPPED, BLOCKED_STATE):
        return None
    return "question" if item.get("role") == HUMAN_ROLE else None


def _is_reply_turn(started: Mapping[str, Any]) -> bool:
    """An AGENT_STARTED of a reply turn (``work.reply``) or of the
    resume of an item that yielded (``work.yielded``, even with nothing to return): no attempt."""
    work = started.get("work") or {}
    return bool(work.get("reply")) or work.get("yielded") is not None or work.get("handoff") is not None


def _number(v: Any) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _refuse(item: Mapping[str, Any], event: Mapping[str, Any], state: str, *,
            director_roles: Iterable[str] = DIRECTOR_ROLES) -> None:
    """ItemRejected when the transition table has no row for ``event`` on an item in ``state``:
    what the write paths' own guards refuse today."""
    key, act = item.get("key"), event.get("action")
    human = item.get("role") == HUMAN_ROLE
    if act in (REPORT, YIELD, BLOCKED) and state == STAGED:
        raise ItemRejected(f"item {key!r} is staged: no next has activated it yet")
    if act == YIELD and state not in (OPEN, RUNNING):
        raise ItemRejected(f"item {key!r} is {state}: only an open or running item may yield")
    if act == REPORT and state in (DONE, DROPPED):
        raise ItemRejected(f"item {key!r} is already {state}")
    if act == BLOCKED and state in (DONE, DROPPED, BLOCKED_STATE):
        raise ItemRejected(f"item {key!r} is already {state}")
    if act == HUMAN_REPLY:
        if state == DROPPED or (state == DONE and (human or event.get("reject"))) or (
                state == BLOCKED_STATE and event.get("reject")):
            raise ItemRejected(f"item {key!r} is {state}: there is nothing to reply to")
        if event.get("reject") and not human:
            raise ItemRejected(f"item {key!r} is not a {HUMAN_ROLE!r} item: drop it instead of rejecting it")
    if act == RETRY and event.get("comment"):
        if state in (DONE, DROPPED, BLOCKED_STATE):
            raise ItemRejected(f"item {key!r} is {state}: there is no comment turn to retry")
        if waits_how(item) is None:
            raise ItemRejected(f"item {key!r} does not wait for a person: it has no comment turns")
        if item.get("comment_run"):
            raise ItemRejected(f"item {key!r}: a comment turn is running")
    elif act == RETRY and state != BLOCKED_STATE:
        raise ItemRejected(f"item {key!r} is {state}, not blocked: only a blocked item can be retried")
    if act == DROP and state in (DONE, DROPPED):
        raise ItemRejected(f"item {key!r} is {state} and cannot be dropped")
    if act == AGENT_STARTED and state in (DONE, DROPPED, BLOCKED_STATE):
        raise ItemRejected(f"item {key!r} is {state}")
    if act == WAKE:
        if item.get("role") not in director_roles:
            raise ItemRejected(f"item {key!r} is no director item: only a director is woken")
        if state not in (OPEN, DONE):
            raise ItemRejected(f"item {key!r} is {state}: only an open or done director is woken")


def next_state(item: Optional[Mapping[str, Any]], event: Mapping[str, Any],
               started: Optional[Mapping[str, Any]] = None, *, guard: bool = True,
               director_roles: Iterable[str] = DIRECTOR_ROLES) -> Dict[str, Any]:
    """The transition table (docs/design/item-state.md, Transitions): what board record ``event``
    changes on ``item`` (its folded fields, ``fold``; None for the ITEM that adds it), as the
    ``changes`` of the ITEM_UPDATED to write: only the fields that change, ``None`` for one that
    is cleared. Empty when the record changes nothing (a rejecting reply; a REPORT or BLOCKED of
    the run a reply is queued on). ``event`` is the message or run event itself; for an
    AGENT_FINISHED, ``started`` is its AGENT_STARTED.

    ItemRejected for a move the table has no row for (``_refuse``); ``guard=False`` applies the
    record whatever the state, as replay must for a record that is already on the board."""
    act, rid = event.get("action"), event.get("id")
    if act == ITEM:
        new = Item.from_record(event).to_state()
        return {"state": stored_state(new), "attempts": 0, "turns": 0, "cost_usd": 0.0}
    cur: ItemFields = dict(item or {})
    if guard:
        _refuse(cur, event, cur.get("state") or stored_state(cur), director_roles=director_roles)
    new = dict(cur)
    human = cur.get("role") == HUMAN_ROLE
    if act == YIELD:
        new["yields"] = int(cur.get("yields") or 0) + 1
        new["yielding"] = rid  # the item waits on its children; its next run resumes with their return
    elif act == REPORT and event.get("delegating") and not cur.get("queued"):
        # a role field is pending: the item is not done, it waits for the delegate
        new["delegating"], new["form_values"] = rid, event.get("form")
        new["result"] = new["handoff"] = new["reply"] = new["yielding"] = None
        new["comment"] = new["comment_seen"] = None
        if event.get("passes"):  # a container's step: its next was activated at once
            new["next_chosen"] = event.get("next")
    elif act == REPORT:
        if event.get("delegating"):
            return {}  # queued: the next turn dispatches
        if not cur.get("queued"):
            new["delegating"] = new["handoff"] = None
        if event.get("verdict"):  # a delegate's report settled the field it served
            new["delegated_for"] = None
            if event["verdict"] != "fail":
                new["rounds"] = None
        if human or not cur.get("queued"):
            new["result"] = rid
            new["declined"] = True if event.get("declined") else None
            if "form" in event or "next" in event:
                new["form_values"] = event.get("form")
                new["next_chosen"] = event.get("next")
            if event.get("returns") is not None:  # a container closed by the harness: what its branch returned
                new["form_values"] = event["returns"]  # {child_key: result}: keys are item keys, not fields
        if not cur.get("queued"):
            new["reply"], new["yielding"] = None, None
            if not human:  # a reported ``approve`` item waits anew: comments before it are not its thread's
                new["comment"] = new["comment_seen"] = None
    elif act == BLOCKED:
        if not cur.get("queued"):
            new["block"], new["reply"], new["yielding"] = rid, None, None
            new["delegating"] = new["handoff"] = None
    elif act == HUMAN_REPLY and not event.get("reject"):
        if event.get("agent"):  # an agent's comment-turn answer: a record of the thread, no state
            return {}
        if event.get("open"):  # a comment: it changes no state (on a ``human`` item it lifts a block)
            new["comment"] = rid
            if human:
                new["block"] = None
        else:
            new["reply"], new["queued"] = rid, bool(cur.get("run"))
            if human and not cur.get("resolved"):
                new["resolved"] = {"by": event.get("author"), "via": rid, "how": "answered"}
            new["block"] = None
            if not human:
                new["result"] = None  # a follow-up reopens a done item
            if event.get("fresh"):
                new["session"] = None
            if cur.get("role") in director_roles and not cur.get("run"):
                # a person's message starts a new director turn: its delegation budget and the
                # last wake's reason go (interactive-planner.md §3.2)
                new["yields"], new["wake"], new["final"] = None, None, None
    elif act == WAKE:
        # the harness wakes the director: a done one reopens, with why it was woken
        new["result"], new["reply"], new["yields"], new["attempts"] = None, None, None, 0
        new["yielding"] = None
        new["wake"] = dict(event.get("why") or {})
        new["final"] = bool(event.get("final"))
    elif act == DELEGATE:
        if event.get("delegated_for"):  # one without it only settles others
            new["result"] = new["block"] = new["reply"] = None
            new["delegated_for"] = dict(event["delegated_for"])
            new["rounds"], new["handoff"] = event.get("rounds"), event.get("handoff")
        elif event.get("before"):  # a phase: before field parks the item until its delegate settles
            new["delegating"], new["form_values"] = rid, event.get("form")
    elif act == RETRY:
        if event.get("comment"):  # the failed comment turn is due again; nothing else moves
            new["comment_failed"] = new["comment_seen"] = None
        else:
            new["block"] = None
            new["attempts"] = 0
            if human:
                new["comment_seen"] = None  # on a ``human`` item any RETRY retries its comment turn
    elif act == DROP:
        new["state"], new["yielding"] = DROPPED, None
    elif act == AGENT_STARTED:
        new["turns"] = int(cur.get("turns") or 0) + 1
        if is_comment_run(event):
            new["comment_run"], new["comment_seen"] = rid, cur.get("comment")
        else:
            new["run"], new["session"] = rid, event.get("session_id")
            new["yielding"] = None  # this run is the resume: it consumes the yield's return
            new["delegating"] = new["handoff"] = None
            if not _is_reply_turn(event):
                new["attempts"] = int(cur.get("attempts") or 0) + 1
    elif act == AGENT_FINISHED:
        started = started or {}
        new["cost_usd"] = _number(cur.get("cost_usd")) + _number(event.get("cost_usd"))
        if is_comment_run(started):
            if cur.get("comment_run") == started.get("id"):
                new["comment_run"] = None
            new["comment_failed"] = None if event.get("outcome") == "ok" else rid
        else:
            if cur.get("run") == started.get("id"):
                if cur.get("queued") and cur.get("role") in director_roles:
                    # a message queued behind this run starts its turn now: same reset as above
                    new["yields"], new["wake"], new["final"] = None, None, None
                new["run"], new["queued"] = None, False
            if event.get("session_id"):
                new["session"] = event["session_id"]
            if is_infra_failure(event):
                if not _is_reply_turn(started):
                    new["attempts"] = max(0, int(cur.get("attempts") or 0) - 1)  # billing failure / abandoned run: no attempt
                # the continuation's fields the start cleared come back: its retry is the same continuation
                for f, v in (started.get("resumes") or {}).items():
                    if f in ("yielding", "delegating", "handoff") and not cur.get(f):
                        new[f] = v
    new["state"] = stored_state(new)
    return {k: new.get(k) for k in STATE_FIELDS if not _same(new.get(k), cur.get(k))}


def _same(a: Any, b: Any) -> bool:
    """Two stored values are the same; a cleared field, a missing one and ``False`` are one value."""
    if (a is None or a is False) and (b is None or b is False):
        return True
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    return a == b


def item_changes(items: Mapping[str, Mapping[str, Any]], rec: Mapping[str, Any],
                 started: Optional[Mapping[str, Any]] = None, *, guard: bool = True,
                 director_roles: Iterable[str] = DIRECTOR_ROLES) -> Dict[str, Dict[str, Any]]:
    """{key: changes} for every item board record ``rec`` changes, given the folded ``items``:
    ``next_state`` for the ITEM's key, each key of a DROP, a message's ``item``, a run's item
    (``started`` is an AGENT_FINISHED's AGENT_STARTED). An item without a stored ``state`` (no patch
    was ever written for it) is left alone; so is a key that names no item."""
    act = rec.get("action")
    if act not in ITEM_ACTIONS:
        return {}
    if act == ITEM:  # the ITEM that adds the item: a later one of the same key changes nothing
        key = rec.get("key")
        new = isinstance(key, str) and not (items.get(key) or {}).get("state")
        if not new:
            return {}
        out_ = {key: next_state(None, rec, director_roles=director_roles)}
        root = items.get(rec.get("parent")) if isinstance(rec.get("parent"), str) else None
        if root is not None and not root.get("role") and stored_state(root) == DONE \
                and not rec.get("staged"):  # a follow-up step reopens its done thread root
            out_[root["key"]] = {"result": None, "state": OPEN}
        return out_
    activated: Dict[str, Dict[str, Any]] = {}
    settles = [s for s in rec.get("settle") or () if isinstance(s, Mapping)]
    if act in (REPORT, DELEGATE):  # write-time activation: the staged siblings its ``next`` points at open
        for k in [*(rec.get("activates") or ()), *(k for s in settles for k in s.get("activates") or ())]:
            it = items.get(k)
            if it is not None and it.get("staged") and it.get("state") != DROPPED:
                activated[k] = {"staged": None, "state": stored_state({**it, "staged": None})}
    keys = rec.get("keys") if act == DROP else [(started or {}).get("item") if act == AGENT_FINISHED else rec.get("item")]
    out: Dict[str, Dict[str, Any]] = {}
    for key in keys if isinstance(keys, (list, tuple)) else ():
        item = items.get(key) if isinstance(key, str) else None
        if item is None or not item.get("state") or key in out:
            continue
        changes = next_state(item, rec, started, guard=guard, director_roles=director_roles)
        if changes:
            out[key] = changes
    for k, changes in activated.items():
        out.setdefault(k, changes)
    for s in settles:
        item = items.get(s.get("item"))
        if item is not None and item.get("delegating"):
            changes = _settle(item, s)
            if changes:
                out.setdefault(s["item"], changes)
    return out


def _settle(cur: Mapping[str, Any], s: Mapping[str, Any]) -> Dict[str, Any]:
    """What one ``settle`` entry changes on an item waiting on a delegate: ``handoff`` hands a halting
    verdict back to it; else its ``form`` is backfilled, and with ``result`` it is done."""
    new = dict(cur)
    if s.get("handoff"):
        new["delegating"], new["handoff"] = None, s["handoff"]
    else:
        if "form" in s:
            new["form_values"] = s["form"]
        if s.get("result"):
            new["result"], new["next_chosen"] = s["result"], s.get("next")
            new["delegating"] = new["handoff"] = new["comment"] = new["comment_seen"] = None
        elif s.get("release"):  # nothing pending is left, a person's message is: its turn runs
            new["delegating"] = None
    new["state"] = stored_state(new)
    return {k: new.get(k) for k in STATE_FIELDS if not _same(new.get(k), cur.get(k))}


def unpatched(entries: Entries, *, director_roles: Iterable[str] = DIRECTOR_ROLES) -> List[Tuple[Any, str, Dict[str, Any]]]:
    """The records whose patch is missing (a batch torn by a crash: the message is on the board,
    its ITEM_UPDATED is not): ``(record, item key, changes)`` for each record that changes an item
    with a stored state while no ITEM_UPDATED of that item names it as ``cause``. An item
    whose own patch is missing too (it has no stored state) is not looked at."""
    items: Dict[str, ItemFields] = {}
    causes: Dict[Any, Mapping[str, Any]] = {}
    starts: Dict[Any, Mapping[str, Any]] = {}
    want: Dict[Tuple[Any, Any], Tuple[Any, str, Dict[str, Any]]] = {}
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
    """The stored state of a board's items as the transition table gives it: ``add`` applies
    ``next_state`` to each record, as the write paths do when they append it. The table's guard is
    off (the records are on the board). Of the ITEM_UPDATED records only those without a ``cause`` are
    read: a person's ticks (``check_human_item``), which no message stands behind. ``items`` is what
    ``fold`` would give had every record got its patch; ``patches`` are those patches (``cause``,
    ``item``, ``changes``)."""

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
                self.items[key] = Item.from_record(rec).to_state()
            _merge(self.items[key], changes)


def replay(entries: Entries) -> Dict[str, ItemFields]:
    """The folded items of a board whose every record got the patch the transition table gives
    (``Replay``): where each item is by the table alone, whatever patches the board holds. What
    ``migrate-items`` writes for an item that has none."""
    return Replay().feed(entries).items


def folded(task: Mapping[str, Any]) -> Dict[str, ItemFields]:
    """The task's items with their stored state, for readers: ``fold`` of its records and patches."""
    return fold(list(task.get("entries") or ()) + list(task.get("patches") or ()))


# -- readers over the stored state (docs/design/item-state.md, Reading) --------------------
# The scheduler, the gates, ``bb`` and the dashboard read the fold: ``item_state`` and the board
# below take an item's ``state`` / ``reply`` / ``resolved`` straight from
# ``folded`` (``stored_state`` folds the finer state into the six names people see). What stays
# derived is only what depends on other items or the task: ready vs waiting, held, over budget,
# idle / why_idle, dependants, "waits for you".

class _Board:
    """One pass over a task's stored item state: ``state(key)``, ``on_person(key)`` and
    ``ready()`` over the folded fields (docs/design/item-state.md). The six-value ``ItemState``
    people see is ``stored_state`` plus the derived ready / waiting split."""

    def __init__(self, task: Mapping[str, Any], running: Iterable[str], *,
                 director_roles: Iterable[str] = DIRECTOR_ROLES,
                 halt_rules: Optional[Mapping[str, Iterable[str]]] = None):
        self.task = task
        self.items = folded(task)
        self.running = set(running)
        self.held = held(task)
        self.over_budget = over_budget(task)
        self.director_roles = tuple(director_roles)
        self.halt_rules = halt_rules
        self.done = {k for k, it in self.items.items() if stored_state(it) == DONE}

    def state(self, key: str) -> ItemState:
        it = self.items[key]
        st = stored_state(it, running=key in self.running or bool(it.get("run")))
        if st in (DONE, DROPPED, BLOCKED_STATE, STAGED):
            return st
        if key in self.running or it.get("run"):
            return "running"
        if st == OPEN and self._ready(it):
            return "ready"
        return "waiting"

    def _ready(self, it: ItemFields) -> bool:
        served = (it.get("delegated_for") or {}).get("item")
        if served and (self.items.get(served) or {}).get("run"):
            return False  # the delegate waits for the run it serves to end (its diff is recorded then)
        if it.get("delegating") and not blocked_delegates(self.items, it.get("key")):
            return False
        if is_guide_item(self.items, it, self.director_roles):
            return False  # a request to the planner: it is woken, not run (answered by its REPORT)
        return ((self._deps_done(it) and it.get("role") != HUMAN_ROLE and not self.held)
                and (self._children_settled(it) or self._person_spoke(it)))

    def _person_spoke(self, it: ItemFields) -> bool:
        """A director with a person's message no run has read yet answers now, not once its yielded
        children settle (an open approval card would otherwise swallow the message)."""
        return (it.get("role") in self.director_roles and bool(it.get("reply"))
                and pending_reply(self.task, it.get("key")) is not None)

    def _deps_done(self, it: ItemFields) -> bool:
        """Every ``after`` key is done and none halted its route (``is_halted``), unless the halted
        item's chosen ``next`` names this item (a failed review routed to its fix still opens the fix)."""
        key = it.get("key")
        return all(self._passed(a, it) or (
            a in self.done and (not is_halted(self.items[a], self.halt_rules)
                                or key in route_targets(self.items[a].get("next_chosen"))
                                or self._route_dropped(a)))
            for a in it.get("after") or ())

    def _route_dropped(self, a: str) -> bool:
        """Done item ``a`` chose no ``next`` only because its creator dropped every step it led to
        (its report kept a ``route_error``, blackboard._check_envelope): the creator re-planned, so the
        stop holds no ``after`` dependant back."""
        it = self.items[a]
        if it.get("next_chosen") or not route_targets(it.get("next")):
            return False
        return all(stored_state(self.items.get(t) or {}) == DROPPED
                   for t in route_targets(it.get("next")) if t != DONE)

    def _passed(self, a: str, it: ItemFields) -> bool:
        """``a`` is an earlier step of the same role-less container that reported and only waits for
        the container's delegate (form-role-fields.md §3.3): the next step goes on."""
        dep = self.items.get(a) or {}
        parent = it.get("parent")
        return bool(dep.get("delegating") and parent and dep.get("parent") == parent
                    and not (self.items.get(parent) or {}).get("role"))

    def _children_settled(self, it: ItemFields) -> bool:
        """Every activated item under ``it`` (``parent`` is its key, not ``staged``) is done or dropped
        (docs/design/work-item-forms.md §3.2): a parent that yielded waits here, and is ready again, with
        no state change, once the last of them settles. For a parent with a role a blocked child is
        settled too: it is handed back to the parent (form-role-fields.md §3.4)."""
        settled = (DONE, DROPPED, BLOCKED_STATE) if it.get("role") else (DONE, DROPPED)
        return all(stored_state(c) in settled for c in self.items.values()
                   if c.get("parent") == it.get("key") and stored_state(c) != STAGED)

    def on_person(self, key: str) -> bool:
        it = self.items[key]
        if self.state(key) != "waiting" or not self._deps_done(it) or not self._children_settled(it):
            return False
        return stored_state(it, running=False) == OPEN and it.get("role") == HUMAN_ROLE

    def ready(self) -> List[Item]:
        """The items an agent starts now: ready and with a role. A ``human`` item is never ready."""
        return [Item.from_record(it) for k, it in self.items.items()
                if self.state(k) == "ready" and it.get("role") and (it.get("final") or not self.over_budget)]

    def ready_containers(self) -> List[Item]:
        """The ready items without a role whose branch is complete: pure structure containers (thread
        roots), which no agent runs; the harness closes them (docs/design/branch-routing-and-waterfall.md
        §3.3A). A root ``C`` is ready when everything under it is done or dropped; it closes only when
        some done child chose ``done`` (``branch_returns``) and no child is an unrouted stop
        (``thread_stops``): a reactive ``next: null`` or a failed review keeps it open for the director."""
        return [Item.from_record(it) for k, it in self.items.items()
                if self.state(k) == "ready" and not it.get("role") and self._complete(k)]

    def _complete(self, key: str) -> bool:
        kids = [c for c in self.items.values() if c.get("parent") == key]
        ends = any(stored_state(c) == DONE and DONE in _as_keys(c.get("next_chosen")) for c in kids)
        return ends and not thread_stops(self.task, key, self.items)


def board(task: Mapping[str, Any], running: Iterable[str] = (), *,
          director_roles: Iterable[str] = DIRECTOR_ROLES,
          halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> _Board:
    """One pass over a task, for callers that ask about many items: ``.state(key)`` and
    ``.on_person(key)`` are ``item_state`` and ``waits_on_person`` without re-reading the
    task for every item."""
    return _Board(task, running, director_roles=director_roles, halt_rules=halt_rules)


def item_state(task: Mapping[str, Any], key: str, running: Iterable[str] = ()) -> ItemState:
    """done | dropped | blocked | running | ready | waiting, from the item's stored state.

    ``running`` is the set of running item keys (active runs and reserved slots). A held task
    has no ready items. Whether the task budget keeps a ready item back is ``ready``'s concern.
    KeyError when ``key`` is not an item of the task."""
    return _Board(task, running).state(key)


def waits_on_person(task: Mapping[str, Any], key: str) -> bool:
    """A waiting item whose ``after`` keys are all done and which waits for a person
    (``waits_how``: an open ``human`` item: a question or an approval card)."""
    return _Board(task, ()).on_person(key)


def item_result(task: Mapping[str, Any], key: str) -> Dict[str, Any]:
    """An item's result, the one shape everywhere (docs/design/work-item-forms.md §4):
    ``{"summary", "refs", "form"}`` (plus ``"declined": True`` when a person declined a ``human`` card).
    ``summary`` (``{"title", "points"}``, None without a report) and the typed ``refs`` come from the top
    level of its latest REPORT, ``form`` from its folded ``form_values`` (role fields only; ``{}`` without a report)."""
    it = folded(task).get(key) or {}
    rec = next((r for r in _entries(task) if r.get("id") == it.get("result")), None) or {}
    out: Dict[str, Any] = {"summary": rec.get("summary"), "refs": list(rec.get("refs") or []),
                           "form": dict(it.get("form_values") or {})}
    if rec.get("declined") or it.get("declined"):
        out["declined"] = True
    return out


def branch_returns(task: Mapping[str, Any], key: str) -> Dict[str, Any]:
    """What the branch under ``key`` returns (docs/design/work-item-forms.md §3.3): ``{child_key: result}``
    (``item_result``: ``{summary, refs, form}``) of its done children that ended the branch (their chosen
    ``next`` has ``done``); transitional and dropped children are left out."""
    out: Dict[str, Any] = {}
    for k, it in folded(task).items():
        if it.get("parent") != key or stored_state(it) != DONE:
            continue
        chosen = it.get("next_chosen")
        ends = [chosen] if isinstance(chosen, str) else list(chosen or ())
        if DONE in ends:
            out[k] = item_result(task, k)
    return out


def person_drops(task: Mapping[str, Any], key: str) -> Dict[str, Any]:
    """``{child_key: {"dropped": True, "summary"}}`` for the children of ``key``'s last YIELD that a person
    dropped since: the decision "not this, stop", which a director's own ``--drop`` of a stale card is not."""
    entries = _entries(task)
    at = _last_index(entries, YIELD, key)
    if at < 0:
        return {}
    kids = set(entries[at].get("children") or ())
    out: Dict[str, Any] = {}
    for r in entries[at + 1:]:
        if r.get("action") == DROP and r.get("author") == HUMAN_ROLE:
            for k in r.get("keys") or ():
                if k in kids:
                    out[k] = {"dropped": True, "summary": r.get("summary") or {}}
    return out


def blocked_children(task: Mapping[str, Any], key: str) -> Dict[str, Any]:
    """``{child_key: {"blocked": True, "reason"}}`` for the children of ``key``'s last YIELD that are
    blocked: they are settled for it (``_Board._children_settled``)."""
    entries = _entries(task)
    at = _last_index(entries, YIELD, key)
    if at < 0:
        return {}
    items = folded(task)
    by_id = {r.get("id"): r for r in entries}
    return {k: {"blocked": True, "reason": _block_reason(by_id.get(items[k].get("block")))}
            for k in entries[at].get("children") or ()
            if k in items and stored_state(items[k]) == BLOCKED_STATE}


def _as_keys(v: Any) -> List[str]:
    """A chosen ``next`` (a key, a list or nothing) as a list of keys."""
    if not v:
        return []
    return [v] if isinstance(v, str) else [x for x in v if isinstance(x, str)]


def waited_on(items: Mapping[str, Mapping[str, Any]]) -> Set[str]:
    """The keys some item that is not dropped waits for (its ``after``): a done item they name is
    consumed by its successor, so it is no stop of its route."""
    return {a for it in items.values() if stored_state(it) != DROPPED for a in it.get("after") or ()}


def unrouted(it: Mapping[str, Any], waits: Set[str]) -> bool:
    """A done item whose route stops without a successor: its chosen ``next`` is empty (a reactive
    ``next: null``, a dead end, a failed review routed to nothing) and no sibling waits for it."""
    return stored_state(it) == DONE and not it.get("next_chosen") and it.get("key") not in waits


def thread_stops(task: Mapping[str, Any], key: str,
                 items: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[str]:
    """The children of thread root ``key`` that stopped unrouted (``unrouted``) after the last item
    was added under it: a stop the director (or a person) answered by adding follow-up steps under
    the same parent is routed. While one is left the root stays open
    (docs/design/branch-routing-and-waterfall.md §3.3A)."""
    items = folded(task) if items is None else items
    entries = _entries(task)
    at = {r.get("id"): i for i, r in enumerate(entries)}
    last_add = max((i for i, r in enumerate(entries) if r.get("action") == ITEM and r.get("parent") == key
                    and not is_sub_item(items, r.get("key"))), default=-1)
    waits = waited_on(items)
    return [k for k, c in items.items() if c.get("parent") == key and not is_sub_item(items, k)
            and unrouted(c, waits) and at.get(report_origin(entries, c.get("result")), -1) > last_add]


def blocked_delegates(items: Mapping[str, Mapping[str, Any]], key: str) -> List[str]:
    """The delegates serving item ``key`` when every one of them is blocked (the item takes them
    back), else []."""
    mine = [(k, c) for k, c in items.items() if (c.get("delegated_for") or {}).get("item") == key
            and stored_state(c) not in (DONE, DROPPED)]
    return [k for k, _ in mine] if mine and all(stored_state(c) == BLOCKED_STATE for _, c in mine) else []


def handoff_return(task: Mapping[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """What item ``key``'s next run is handed by a delegation, or None when it is no such turn:
    ``{other key: {summary, refs, form}}`` of the REPORT in its stored ``handoff`` (a delegate's
    halting verdict, or the new report that reopened a delegate), or ``{delegate: {blocked,
    reason}}`` for an item whose delegates blocked. Such a start is no attempt."""
    items = folded(task)
    it = items.get(key) or {}
    if it.get("run"):
        return None
    by_id = {r.get("id"): r for r in _entries(task)}
    rec = by_id.get(it["handoff"]) if it.get("handoff") else None
    if rec is not None:
        return {rec.get("item"): {"summary": rec.get("summary"), "refs": list(rec.get("refs") or []),
                                  "form": dict(rec.get("form") or {})}}
    if it.get("delegating"):
        stuck = blocked_delegates(items, key)
        if stuck:
            return {k: {"blocked": True, "reason": _block_reason(by_id.get(items[k].get("block")))}
                    for k in stuck}
    return None


def yield_return(task: Mapping[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """The ``yield`` return handed to item ``key`` when it resumes, or None when it is not a resume:
    its stored ``yielding`` is set (a YIELD no run has resumed from yet) and no run of it is open.
    ``{}`` is a resume with nothing to return (every child was dropped, or none ended the branch); a child
    a person dropped is returned as ``{"dropped": True, "summary"}`` (``person_drops``), a blocked one as
    ``{"blocked": True, "reason"}`` (``blocked_children``).
    Such a start is no attempt (``next_state``, ``item_retry_gate``)."""
    it = folded(task).get(key) or {}
    if not it.get("yielding") or it.get("run"):
        return None
    b = _Board(task, ())
    if b._person_spoke(it) and not b._children_settled(it):
        return None  # woken by a person's message before its children settled: a reply turn, no return yet
    return {**branch_returns(task, key), **person_drops(task, key), **blocked_children(task, key)}


def ready(task: Mapping[str, Any], running: Iterable[str] = (), *,
          director_roles: Iterable[str] = DIRECTOR_ROLES,
          halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> List[Item]:
    """Items to start now, in board order. An over-budget task has only its ``final`` items."""
    return _Board(task, running, director_roles=director_roles, halt_rules=halt_rules).ready()


def ready_containers(task: Mapping[str, Any], running: Iterable[str] = (), *,
                     director_roles: Iterable[str] = DIRECTOR_ROLES,
                     halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> List[Item]:
    """Role-less container items whose branch is complete: the harness closes them mechanically."""
    return _Board(task, running, director_roles=director_roles, halt_rules=halt_rules).ready_containers()


def idle(task: Mapping[str, Any], running: Iterable[str] = (), *,
         director_roles: Iterable[str] = DIRECTOR_ROLES,
         halt_rules: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    """No running items, no ready items, no items waiting on a person, and not held. An item in
    ``running`` counts even when its run already wrote its REPORT: until the run is finished its
    cost is not on the board, and the task's idle kind (drained or over budget) could be wrong."""
    b = _Board(task, running, director_roles=director_roles, halt_rules=halt_rules)
    if b.held:
        return False
    keys = list(b.items)
    return (not any(b.state(k) == "running" or k in b.running for k in keys) and not b.ready()
            and not b.ready_containers()
            and not any(b.on_person(k) for k in keys))


def why_idle(task: Mapping[str, Any]) -> Why:
    """Why an idle task is idle; the first matching row wins. ``blocked`` is filled for every
    kind. Side-branch items (``is_sub_item``) are left out: their parent answers for them. A task that is not idle and matches no row (items still waiting, nothing blocked)
    reads as ``stuck``."""
    b = _Board(task, ())
    entries = _entries(task)
    by_id = {r.get("id"): r for r in entries}
    blocked = tuple(Blocked(k, _block_reason(by_id.get(it.get("block"))), it.get("role"))
                    for k, it in b.items.items() if b.state(k) == "blocked" and not is_sub_item(b.items, k))
    # a patch says nothing new: the basis is the record that caused it
    last = next((r.get("id") for r in reversed(entries) if r.get("action") != ITEM_UPDATED), None)
    if b.over_budget:
        kind: WhyKind = "over_budget"
    elif blocked:
        kind = "stuck"
    elif not b.items:
        kind = "start"
    elif all(b.state(k) in ("done", "dropped", "staged") for k in b.items if not is_sub_item(b.items, k)):
        kind = "drained"
    else:
        kind = "stuck"
    return Why(kind, blocked, last)


def blocked_items(task: Mapping[str, Any]) -> List[Blocked]:
    """The task's live blocked items (state ``blocked``: not dropped, not cleared by a later RETRY),
    each with its BLOCKED reason. An open task holding one reads as *blocked*: it waits for a person
    to retry or drop it (docs/design/blocked-item-report.md §2.3). Derived, never stored."""
    return list(why_idle(task).blocked)


def _block_reason(rec: Optional[Mapping[str, Any]]) -> str:
    """The reason text of the BLOCKED record that blocks an item (its ``block`` id looked up in
    the task's records), or empty when it is not at hand."""
    rec = rec or {}
    return summary_text(rec.get("summary"))


# -- validation of ``add`` ------------------------------------------------------------------

def _spec(item: Item) -> FormSpec:
    return FormSpec.parse(item.template, item.template_diff, item.form)


def item_schema(item: Item, templates: Optional[Mapping[str, Any]] = None) -> Optional[Tuple[Field, ...]]:
    """The form an item carries as its fields (``FormSpec.schema``): its own custom schema, or its
    ``template`` with the creator's ``template_diff`` and prefilled creator values applied; None for a
    container without a form."""
    try:
        return _spec(item).schema(templates)
    except ValueError as e:
        raise ItemRejected(f"item {item.key!r}: {e}")


def approval_values(item: Item, templates: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """What ``approve`` fills on a ``human`` item: ``yes`` on its first choice field that offers it;
    None when it has no such field or its form does not read."""
    try:
        schema = item_schema(item, templates) or ()
    except ItemRejected:
        return None
    return next(({f.name: "yes"} for f in schema if f.type == "choice" and "yes" in f.options), None)


def report_schema(item: Item, templates: Optional[Mapping[str, Any]] = None,
                  form_defaults: Optional[Mapping[str, Any]] = None) -> Optional[Tuple[Field, ...]]:
    """The fields a REPORT of ``item`` fills: ``item_schema``, else its role's default template.
    ``form_defaults`` fills the creator fields an item added before they were stored lacks."""
    schema = item_schema(item, templates)
    if schema is None and item.role is not None:
        base = default_template_for(item.role, templates)
        if base is not None:
            schema = base.fields
    if schema is not None:
        schema = with_form_defaults(item.key, schema, form_defaults)
    return schema


def with_form_defaults(key: str, schema: Sequence[Field], defaults: Optional[Mapping[str, Any]]) -> Tuple[Field, ...]:
    """``apply_form_defaults``, refusing as ItemRejected a default that its field does not accept."""
    try:
        return apply_form_defaults(schema, defaults)
    except (FormRejected, ValueError) as e:
        raise ItemRejected(f"item {key!r}: invalid form default: {e}")


def _store_defaults(item: Item, templates: Optional[Mapping[str, Any]],
                    defaults: Optional[Mapping[str, Any]]) -> Item:
    """``item`` with the defaults its creator fields take written into its ``form``."""
    if not defaults:
        return item
    schema = item_schema(item, templates)
    if schema is None:
        return item
    taken = {f.name: f.value for old, f in zip(schema, with_form_defaults(item.key, schema, defaults))
             if f.value != old.value}
    if not taken:
        return item
    return replace(item, form=_spec(item).with_values(taken))


def form_values(item: Item) -> Dict[str, Any]:
    """The values prefilled on ``item``'s stored form, by field name."""
    return _spec(item).prefilled()


def _check_new_reserved(item: Item) -> None:
    """Refuse record fields in a new item's form: custom ``form.fields``, ``template_diff.added`` and
    prefilled values."""
    try:
        check_reserved(_spec(item).reserved_names())
    except ValueError as e:
        raise ItemRejected(f"item {item.key!r}: {e}")


def bind_form(item: Item, templates: Optional[Mapping[str, Any]] = None,
              form_defaults: Optional[Mapping[str, Any]] = None) -> Item:
    """Ensure every item with a role carries a valid form (docs/design/work-item-forms.md §4).

    An item with an explicit ``form: {"fields": [...]}`` schema is validated as-is. Otherwise, an
    item with a ``role`` resolves its ``template`` — defaulting to the template matching ``role`` —
    pins the versioned template id (``implementer@1``), and validates ``template_diff`` and any
    creator-prefilled values in ``form``. A role without a default template and without an explicit
    ``template`` or ``form`` is rejected. Role-less containers (``role=None``) carry no form unless
    one is explicitly given. A custom schema beside ``template`` / ``template_diff`` is rejected
    (stored records that carry both still read). ``form_defaults`` are stored on the creator fields the creator left
    empty."""
    if item.form is not None and not isinstance(item.form, Mapping):
        raise ItemRejected(f"item {item.key!r}: form must be an object, got {type(item.form).__name__}")
    _check_new_reserved(item)
    spec = _spec(item)
    if spec.conflicts:
        raise ItemRejected(f"item {item.key!r}: form.fields is a whole schema; it takes no template or template_diff")
    if item.role is None:
        if item.template or item.form:
            item_schema(item, templates)
        return item
    if spec.is_custom:
        item_schema(item, templates)
        return _store_defaults(item, templates, form_defaults)
    if item.template:
        try:
            base = get_template(item.template, templates)
        except ValueError as e:
            raise ItemRejected(f"item {item.key!r}: {e}")
    else:
        base = default_template_for(item.role, templates)
        if base is None:
            raise ItemRejected(
                f"item {item.key!r}: role {item.role!r} has no default form template; pass template or form")
    bound = replace(item, template=base.id)
    item_schema(bound, templates)
    return _store_defaults(bound, templates, form_defaults)


def next_targets(nxt: Any) -> List[str]:
    """Every key (or ``done``) a prefilled ``next`` can lead to: a key, a list, or a {choice: next} mapping."""
    if nxt is None or nxt == "":
        return []
    if isinstance(nxt, str):
        return [nxt]
    if isinstance(nxt, Mapping):
        return [t for v in nxt.values() for t in next_targets(v)]
    if isinstance(nxt, (list, tuple)):
        return [t for v in nxt for t in next_targets(v)]
    raise ItemRejected(f"next must be a key, a list of keys, done or a mapping of choice -> next, got {nxt!r}")


def depth_of(parents: Mapping[str, Optional[str]], key: str) -> int:
    """Nesting depth of ``key`` given {key: parent}: a top-level item is 1."""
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
    """The items of a batch that are new, or ItemRejected: the schema check of every write that
    creates items (docs/design/work-item-forms.md §3, §4).

    Every item with a role is bound to a form via ``bind_form`` (pinning ``<role>@<ver>`` when no
    explicit template or form schema is given, and rejecting roles with no template).

    Rejects: a key that is empty or has ``:`` (or ``@``, unless ``from_handler``); an unknown
    role or a model the role does not allow (a role-less container is fine); a ``parent`` that
    is no item of the board or batch, or a parent cycle; an ``after`` or ``next`` key outside the
    item's own scope (same task, same ``parent``; ``next`` may also be ``done``), unknown,
    dropped, or already run (forward only); a cycle through ``after`` / ``next``; ``done`` in a
    ``next`` nobody gave the right to (see below); a director role unless ``from_handler``; more
    items, nesting or director items than ``limits`` allow; the same key with different content.
    An item identical to one already on the board (or earlier in the batch) is skipped, so
    adding twice is safe.

    ``creator`` is the item whose report (or yield) creates the batch: only its own prefilled
    ``next`` containing ``done`` lets a new item say ``next: done`` (the new items' scope is the
    creator's own, so they are its siblings), except for ``yielding``: the children of a yield
    are the creator's own, and ``done`` is how a branch ends. A step under a role-less thread root
    may always say ``done`` (it ends its thread), and may be added under a done thread root, which
    reopens (``item_changes``; docs/design/branch-routing-and-waterfall.md §3.3A).
    ``roles`` maps every known role to its ``RoleTraits``."""
    entries = _entries(task)
    board = items_of(entries)
    dropped = _dropped(entries)
    states = {k: stored_state(v) for k, v in folded(task).items()}
    new: Dict[str, Item] = {}
    for it in items:
        _check_item(it, roles, from_handler, guide=yielding and _guide_ask(it, creator, roles))
        old = board.get(it.key)
        if old is not None and (old == it or old == bind_form(it, templates)
                                or old == bind_form(it, templates, form_values(old))):
            continue  # added before, whatever the defaults were then
        it = bind_form(it, templates, form_defaults)
        have = board.get(it.key) or new.get(it.key)
        if have is not None:
            if have != it:
                raise ItemRejected(f"item {it.key!r} is already on the board with different content")
            continue
        new[it.key] = it
    ids = {r.get("id") for r in entries}
    every: Dict[str, Item] = {**board, **new}
    scope = lambda k: every[k].parent  # noqa: E731
    may_done = yielding or creator is None or DONE in next_targets(creator.next)
    for it in new.values():
        if it.under and it.under not in ids:
            raise ItemRejected(f"item {it.key!r} is under {it.under!r}, which is no message of the task")
        if it.parent is not None and it.parent not in every:
            raise ItemRejected(f"item {it.key!r} has parent {it.parent!r}, which is no item of the task")
        root = it.parent is not None and every[it.parent].role is None
        if it.parent is not None and states.get(it.parent) in (DONE, DROPPED) and not (
                root and states.get(it.parent) == DONE):  # a done thread root reopens (item_changes)
            raise ItemRejected(f"item {it.key!r}: its parent {it.parent!r} is {states[it.parent]}")
        for a in it.after:
            if a in dropped:
                raise ItemRejected(f"item {it.key!r} waits for {a!r}, which was dropped")
            if a not in every:
                raise ItemRejected(f"item {it.key!r} waits for unknown item {a!r}")
            if scope(a) != it.parent:
                raise ItemRejected(f"item {it.key!r} waits for {a!r}, which is not a sibling "
                                   f"(parent {scope(a)!r}, not {it.parent!r}): after stays in one container")
        for t in next_targets(it.next):
            if t == DONE:
                if not (may_done or root):  # a step of a thread root may end its thread
                    raise ItemRejected(f"item {it.key!r}: only a next its creator prefilled with done may say done")
                continue
            if t == it.key:
                raise ItemRejected(f"item {it.key!r} has itself as next")
            if t in dropped:
                raise ItemRejected(f"item {it.key!r} has next {t!r}, which was dropped")
            if t not in every:
                raise ItemRejected(f"item {it.key!r} has unknown next {t!r}")
            if scope(t) != it.parent:
                raise ItemRejected(f"item {it.key!r} has next {t!r}, which is not a sibling "
                                   f"(parent {scope(t)!r}, not {it.parent!r}): next stays in one container")
            if t in board and states.get(t) not in (STAGED, OPEN):
                raise ItemRejected(f"item {it.key!r} has next {t!r}, which is already {states.get(t)}: next only points forward")
    _check_acyclic(new, every)
    parents = {k: v.parent for k, v in every.items()}
    deepest = max((depth_of(parents, k) for k in new), default=0)
    if deepest > limits.depth:
        raise ItemRejected(f"items nest at most {limits.depth} deep")
    d_roles = [r for r, tr in roles.items() if tr.directs]

    def is_director(it: Item) -> bool:
        # a guide request (a director-role yield child of a worker) is no director item: it runs nothing
        return bool(it.role and roles[it.role].directs) and not is_guide_item(every, it, d_roles)
    if len(board) + len(new) > limits.items:
        raise ItemRejected(f"a task holds at most {limits.items} items")
    directors = sum(1 for it in board.values() if it.role in roles and is_director(it))
    directors += sum(1 for it in new.values() if is_director(it))
    if directors > limits.directors:
        raise ItemRejected(f"a task holds at most {limits.directors} items with a director role")
    return list(new.values())


def _guide_ask(it: Item, creator: Optional[Item], roles: Mapping[str, RoleTraits]) -> bool:
    """``it`` (a child of a yield) is a request to a director from the worker ``creator``: the one
    place a non-handler may add a director-role item (``is_guide_item`` reads it back off the board)."""
    ct = roles.get(creator.role) if creator is not None and creator.role else None
    return bool(it.role) and bool((roles.get(it.role) or RoleTraits()).directs) and ct is not None \
        and not ct.directs and creator.role != HUMAN_ROLE


def _check_item(it: Item, roles: Mapping[str, RoleTraits], from_handler: bool, guide: bool = False) -> None:
    if not isinstance(it.key, str) or not it.key:
        raise ItemRejected("item key must be a non-empty string")
    if ":" in it.key:
        raise ItemRejected(f"item key {it.key!r} may not contain ':'")
    if "@" in it.key and not from_handler:
        raise ItemRejected(f"item key {it.key!r} may not contain '@' (reserved for director items)")
    if it.role is None:  # a container: nothing runs it
        if it.model is not None:
            raise ItemRejected(f"item {it.key!r} has no role, so it has no model")
        traits = RoleTraits()
    else:
        traits = roles.get(it.role) if isinstance(it.role, str) else None
    if traits is None:
        raise ItemRejected(f"item {it.key!r} has unknown role {it.role!r}")
    if it.model is not None:
        raise ItemRejected("configure role models in project settings")
    if traits.directs and not from_handler and not guide:
        raise ItemRejected(f"item {it.key!r}: only the task handler may add {it.role!r} (a director role)")
    if isinstance(it.max_attempts, bool) or not isinstance(it.max_attempts, int) or it.max_attempts < 1:
        raise ItemRejected(f"item {it.key!r}: max_attempts must be a positive integer")
    if it.key in it.after:
        raise ItemRejected(f"item {it.key!r} waits for itself")
    try:
        validate_title(it.title, "the item title")
        validate_goal(it.goal)
        validate_constraints(it.constraints)
        validate_refs(it.refs)
    except ValueError as e:
        raise ItemRejected(f"item {it.key!r}: {e}")


def _check_acyclic(new: Mapping[str, Item], every: Optional[Mapping[str, Item]] = None) -> None:
    """The batch's ``after`` / ``next`` edges (a -> item for ``after``, item -> t for ``next``) form no
    cycle. Items on the board never name a new key, so only edges touching the batch can close one."""
    every = every or new
    edges: Dict[str, List[str]] = {}
    for it in every.values():
        for a in it.after:
            edges.setdefault(a, []).append(it.key)
        for t in next_targets(it.next):
            if t != DONE:
                edges.setdefault(it.key, []).append(t)
    state: Dict[str, int] = {}  # 1 on the current path, 2 finished

    def visit(key: str, path: List[str]) -> None:
        state[key] = 1
        for a in edges.get(key, ()):
            if a not in every:
                continue
            if state.get(a) == 1:
                cycle = path[path.index(a):] + [a] if a in path else [key, a]
                raise ItemRejected("dependency cycle: " + " -> ".join(cycle))
            if a not in state:
                visit(a, path + [a])
        state[key] = 2

    for k in new:
        if k not in state:
            visit(k, [k])


# -- item run context: what the scheduler hands an item run (``item_work``), read by agents/prompting.py ----

MATERIAL_ITEMS, MATERIAL_ITEM_CHARS, MATERIAL_TOTAL_CHARS, MATERIAL_FILE_CHARS = 6, 3000, 12000, 1500  # chars of prompt text
MATERIAL_BUDGETS = (MATERIAL_ITEMS, MATERIAL_ITEM_CHARS, MATERIAL_TOTAL_CHARS, MATERIAL_FILE_CHARS)


def thaw(value: Any) -> Any:
    """``RunAssignment`` freezes ``work`` (mapping proxies, tuples); plain dicts and lists back."""
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    return value


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _is_file(value: Any) -> bool:
    return isinstance(value, Mapping) and value.get("type") == "file" and isinstance(value.get("value"), str)


def _inline_text(value: Any) -> str:
    """A text field's value as the record holds it: the string, or a stored file's preview."""
    value = value.get("preview") if _is_file(value) else value
    return value if isinstance(value, str) else ""


def summary_lines(summary: Any) -> List[str]:
    """A ``{"title", "points"}`` summary as lines: the title, then one ``- point`` per point ([] for none)."""
    summary = thaw(summary)
    title = summary_title(summary)
    return [title] + [f"- {p}" for p in summary_points(summary)] if title else []


def diff_line(git: Any) -> Optional[str]:
    """``diff: refs/<task>/<key>.diff (N files, +a/-b)``, or None when the step changed no file."""
    git = thaw(git) or {}
    if not git.get("diff_ref") or not git.get("files"):
        return None
    return f"diff: {git['diff_ref']} ({_plural(len(git['files']), 'file')}, +{git.get('added') or 0}/-{git.get('deleted') or 0})"


def tests_line(form: Any) -> Optional[str]:
    """``<field>: refs/<task>/<key>.<artifact>.json (counts)`` when a text field cites an artifact ref
    (``blast bb test run``), with its ``<field>_stats`` (legacy: the one ``*_stats`` field); else None."""
    form = thaw(form) or {}
    for name, value in form.items():
        m = ARTIFACT_REF_RE.search(_inline_text(value))
        if m:
            alone = [k for k in form if k.endswith("_stats")]
            stats = _inline_text(form.get(f"{name}_stats") if f"{name}_stats" in form
                                 else form[alone[0]] if len(alone) == 1 else None)
            return f"{m.group(1)}: {m.group(2)}" + (f" ({stats})" if stats.strip() else "")
    return None


def step_gits(entries: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Each item's cumulative git summary (``core.runs.item_gits``) cut to ``files`` (paths), ``added``,
    ``deleted`` and ``diff_ref`` (absent when the item changed nothing)."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, g in item_gits(list(entries)).items():
        files = [f.get("path") if isinstance(f, dict) else f for f in g.get("files") or []]
        out[key] = {"files": [f for f in files if isinstance(f, str)], "added": int(g.get("added") or 0),
                    "deleted": int(g.get("deleted") or 0), **({"diff_ref": g["diff_ref"]} if g.get("diff_ref") else {})}
    return out


def task_total(gits: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the steps changed: ``files`` (distinct, in step order), ``added``, ``deleted`` and ``steps``
    (how many recorded a diff); None when no step changed a file."""
    done = [g for g in gits.values() if g.get("diff_ref") and g.get("files")]
    files = list(dict.fromkeys(f for g in done for f in g["files"]))
    return {"files": files, "added": sum(int(g.get("added") or 0) for g in done),
            "deleted": sum(int(g.get("deleted") or 0) for g in done), "steps": len(done)} if files else None


def _schema(item: Item, templates: Optional[Mapping[str, Any]] = None) -> Sequence[Field]:
    try:
        return item_schema(item, templates) or ()
    except ValueError:
        return ()


def _before_items(form_values: Mapping[str, Any]) -> List[str]:
    """The ``phase: before`` delegates (the tester) a director's role fields settled, as item keys."""
    return [v["item"] for v in (form_values or {}).values()
            if isinstance(v, Mapping) and v.get("phase") == "before" and v.get("item")]


def _before_delegates(task: Mapping[str, Any], keys: Iterable[str]) -> List[str]:
    """The ``phase: before`` delegates that settled for the reported items ``keys`` and have reported."""
    items, reported = folded(task), {r.get("item") for r in _entries(task) if r.get("action") == REPORT}
    return list(dict.fromkeys(k for key in keys for k in _before_items((items.get(key) or {}).get("form_values")
                                                                      or {}) if k in reported))


def _served_items(task: Mapping[str, Any], served: str, reports: Mapping[str, Any]) -> List[str]:
    """What a delegate of item ``served`` reads: every reported planned step of its container, else
    ``served`` and everything it waits for through ``after``."""
    from .delegation import container_of
    items = folded(task)
    scope = container_of(items, served)
    if scope:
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
    """What a yield's return says about itself (``yield_lines``): the YIELD's ``id``; ``children``
    (``{key: {title, goal, choices}}``, ``choices``: ``{field: options}``); ``omitted``: whether some
    item under ``key`` has no result in the return (a delegate is no sub-item it asked for)."""
    entries = _entries(task)
    rec = next((r for r in reversed(list(entries)) if r.get("action") == YIELD and r.get("item") == key), None) or {}
    items = items_of(entries)
    delegates = {r.get("item") for r in entries if r.get("action") == DELEGATE and r.get("delegated_for")}
    children = {k: {"title": items[k].title, "goal": items[k].goal,
                    "choices": {f.name: list(f.options) for f in _schema(items[k]) if f.options}}
                for k in yielded if k in items}
    omitted = any(it.parent == key and k not in yielded and k not in delegates for k, it in items.items())
    return {"id": rec.get("id"), "children": children, "omitted": omitted}


def _form_inputs(item: Item, templates: Optional[Mapping[str, Any]] = None,
                 form_defaults: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The set, locked half of the item's form (``core.forms.locked_inputs``)."""
    try:
        return locked_inputs(apply_form_defaults(item_schema(item, templates) or (), form_defaults))
    except ValueError:
        return []


def _form_outputs(item: Item, templates: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The fields this item's run fills; a locked one that already has a value is an input only."""
    from .delegation import field_role

    schema = _schema(item, templates)
    given = {f["name"] for f in locked_inputs(schema)}
    return [f.to_dict() for f in schema if f.fill == "output" and not (f.is_locked and f.name in given)
            and not (f.type == ROLE and not field_role(f))]


def _reply(task: Mapping[str, Any], key: str, reports: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """``open_reply`` with its tokens resolved: ``expanded`` holds, per ``@KEY`` / ``[[REF]]`` of
    the reply and earlier replies (then the records' other ``refs``), ``{"ref", "item", "report", "summary",
    "refs"}`` for an item's latest REPORT (fields None when it has none) or ``{"ref": VALUE}``."""
    from .blackboard import _reply_refs
    got = open_reply(task, key)
    if got is None:
        return None
    entries = _entries(task)
    items, gits = items_of(entries), step_gits(entries)
    refs = list(dict.fromkeys([r for e in got["earlier"] + [got] for r in _reply_refs(e.get("text") or "", items)]
                              + [str(x.get("value")) for x in got["refs"] if isinstance(x, Mapping)]))
    expanded: List[Dict[str, Any]] = []
    for r in refs:
        if r.startswith("@") and r[1:] in items:
            rep, git = reports.get(r[1:]) or {}, gits.get(r[1:])
            expanded.append({"ref": r, "item": r[1:], "report": rep.get("id"), "summary": rep.get("summary"),
                             "refs": [x for x in rep.get("refs") or [] if x.get("value") != rep.get("id")],
                             **({"git": git} if git else {})})
        else:
            expanded.append({"ref": r})
    return {**got, "expanded": expanded}


def retry_note(entries: Iterable[Mapping[str, Any]], key: str) -> Optional[Dict[str, Any]]:
    """Guidance for the current retry. A failed run can try again with the same note until the
    item reports, yields, blocks or is dropped. A later plain RETRY supersedes a noted retry."""
    for rec in reversed(list(entries)):
        if rec.get("action") == DROP and key in (rec.get("keys") or []):
            return None
        if rec.get("item") != key:
            continue
        if rec.get("action") in (REPORT, YIELD, BLOCKED):
            return None
        if rec.get("action") == RETRY and not rec.get("comment"):  # a comment turn's RETRY is no note
            text = rec.get("prompt")
            return {"retry": rec.get("id"), "author": rec.get("author"), "prompt": text} \
                if isinstance(text, str) and text.strip() else None
    return None


def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = (),
              form_defaults: Optional[Mapping[str, Any]] = None,
              templates: Optional[Mapping[str, Any]] = None,
              read_ref: Optional[Callable[[str], str]] = None, task_id: Optional[str] = None,
              budgets: Tuple[int, int, int, int] = MATERIAL_BUDGETS) -> Dict[str, Any]:
    """What an item run is given for its first prompt: the item, its task, the REPORTs of the items it
    waits for, every item with its state and one-line result, the spend, and ``reply`` (``_reply``).
    The task is read as it was when the item started. ``running``: running item keys (for the states);
    ``form_defaults`` fill creator fields an older item lacks. ``read_ref`` (reads ``refs/<task>/<file>``)
    gives a woken director ``materials`` (``decision_materials``, cut to ``budgets``), never a read outside ``task_id``."""
    from .blackboard import headline
    entries = _entries(task)
    by_action = {a: {r.get("item"): r for r in entries if r.get("action") == a} for a in (REPORT, BLOCKED)}
    reports, blocks, gits = by_action[REPORT], by_action[BLOCKED], step_gits(entries)

    def report(key: str) -> Dict[str, Any]:
        rep, res, git = reports.get(key) or {}, item_result(task, key), gits.get(key)
        form = res["form"] or dict(rep.get("form") or {})  # not done yet (a delegate reads it): the report's own
        return {"item": key, "report": rep.get("id"), "summary": res["summary"] or rep.get("summary"),
                "refs": res["refs"] or list(rep.get("refs") or []), **({"git": git} if git else {}),
                **({"form": form} if form else {})}

    woken = folded(task).get(item.key) or {}  # a director the harness woke: why (WAKE), over the ITEM's own
    wake = woken.get("wake") or item.why
    yielded = yield_return(task, item.key)  # {child: form} when the item resumes after a yield, else None
    last_start = observed_cursor(entries, item.key)  # t94 cursor: the last ok non-comment run, not any start
    changed = list(dict.fromkeys(r["item"] for r in entries[last_start + 1:]
                                 if r.get("action") in (REPORT, BLOCKED) and r.get("item") and r["item"] != item.key))
    served = (woken.get("delegated_for") or {}).get("item")
    upstream = _served_items(task, served, reports) if served else list(item.after)
    if served:  # t112: the reviewer sees the tests too: the tester's diff is not in the implementer's own
        upstream = list(dict.fromkeys(_before_delegates(task, upstream or [served]) + upstream))
    before = [{**report(k), "files": list((gits.get(k) or {}).get("files") or [])}
              for k in _before_items(woken.get("form_values") or {})]  # t112: tester's report
    items, running = [], set(running)
    for key, it in items_of(entries).items():
        state = item_state(task, key, running)
        rec = reports.get(key) if state == "done" else blocks.get(key) if state == "blocked" else None
        git = gits.get(key) if state == "done" else None
        items.append({"key": key, "title": it.title, "role": it.role, "after": list(it.after), "state": state,
                      "result": headline(rec.get("summary")) if rec else None, **({"git": git} if git else {})})
    reply = _reply(task, item.key, reports)
    materials: List[Dict[str, Any]] = []
    if read_ref is not None and (wake or item.why or (reply or {}).get("pending")):
        wk = thaw(wake) or {}
        dead = wk.get("dead_ends") or []
        keys = [s_.get("key") for s_ in wk.get("stops") or []] + [b.get("key") for b in wk.get("blocked") or []] \
            + list(dead) + [c.get("item") for c in wk.get("challenged") or []] + [k for k in changed if k not in dead]
        keys = [k for k in dict.fromkeys(keys) if isinstance(k, str) and k != item.key]
        materials = decision_materials(task, keys[-budgets[0]:], gits, read_ref, task_id or task.get("id"), budgets)
    prefilled = _spec(item).prefilled()
    schema = with_form_defaults(item.key, _schema(item, templates), form_defaults)
    return {"kind": "item", "entry": None, "item": item.key, "title": item.title, "goal": item.goal,
            "constraints": list(item.constraints), "refs": [dict(r) for r in item.refs],
            "role": item.role, "template": item.template, "final": bool(woken.get("final")) or item.final,
            **({"why": dict(wake)} if wake else {}),
            "after": [report(k) for k in upstream], "before": before,
            "handoff": handoff_return(task, item.key), "delegated": served,
            "task": {"title": task.get("title"), "goal": task.get("goal"),
                     "constraints": list(task.get("constraints") or []),
                     "refs": list(task.get("refs") or []), "summary": task.get("summary")},
            "items": items, "materials": materials, "changed": changed,
            "retry_note": retry_note(entries, item.key), "reply": reply,
            "spend": {"cost_usd": round(run_cost(list(entries)), 4), "max_cost_usd": task.get("max_cost_usd")},
            "total": task_total(gits),
            "yielded": yielded, **({"yield_info": _yield_info(task, item.key, yielded)} if yielded is not None else {}),
            "reported": item.key in reports, "form_inputs": _form_inputs(item, templates, form_defaults),
            "field_descriptions": {f.name: f.instructions(prefilled, form_defaults) for f in schema},
            "form_outputs": _form_outputs(item, templates), "next": item.next}


# -- decision materials (the planner's wake, preloaded) ----------------------------------------


def _cut(text: str, limit: int, ref: str) -> str:
    """``text`` cut to ``limit`` chars; a cut says the original length and the ``blast bb ref`` that reads it all."""
    if len(text) <= limit:
        return text
    return f"{text[:max(limit, 0)].rstrip()}\n[truncated: {limit} of {len(text)} chars; full text: `blast bb ref {ref}`]"


def _read_file(ref: str, task_id: Optional[str], read_ref: Callable[[str], str]) -> Dict[str, Any]:
    """One attached ``refs/<task>/<file>`` read for a prompt: ``{"ref", "text"}`` or ``{"ref", "note"}``.
    Never raises; a ref of another task, a malformed one or an unreadable one is named, not read."""
    parts = ref.split("/") if isinstance(ref, str) else []
    if not (len(parts) >= 3 and parts[0] == "refs" and task_id and parts[1] == task_id and ".." not in parts
            and all(parts[2:])):
        return {"ref": str(ref), "note": f"not read: outside this task's refs (`refs/{task_id}/<file>`) or malformed"}
    if ref.endswith(".diff"):
        return {"ref": ref, "note": "diff body not inlined; read with `blast bb ref`"}
    try:
        return {"ref": ref, "text": read_ref(ref)}
    except Exception as exc:  # missing, binary, unreadable: say so
        return {"ref": ref, "note": f"not read: {type(exc).__name__}: file missing or unreadable"}


def decision_materials(task: Mapping[str, Any], keys: Iterable[str], gits: Mapping[str, Mapping[str, Any]],
                       read_ref: Callable[[str], str], task_id: Optional[str],
                       budgets: Tuple[int, int, int, int] = MATERIAL_BUDGETS) -> List[Dict[str, Any]]:
    """The latest REPORT of each of ``keys`` for a planner's wake: summary, form fields, attached files (read
    through ``read_ref``, this task only), the diff index. Each item is cut to ``MATERIAL_ITEM_CHARS`` and the
    whole to ``MATERIAL_TOTAL_CHARS`` (``budgets``: items, item, total and file chars); items past the
    total are listed with their ``blast bb ref`` only."""
    _, item_chars, total_chars, file_chars = budgets
    out: List[Dict[str, Any]] = []
    used = 0
    for key in keys:
        res = item_result(task, key)
        report_id = next((r.get("id") for r in reversed(list(_entries(task)))
                          if r.get("action") in (REPORT, BLOCKED) and r.get("item") == key), None)
        if res["summary"] is None and report_id is None:
            continue
        mat: Dict[str, Any] = {"item": key, "report": report_id}
        left = total_chars - used
        if left <= 0:
            mat["omitted"] = f"total budget {total_chars} chars spent; read with `blast bb ref {report_id}`"
            out.append(mat)
            continue
        budget, fb = min(item_chars, left), report_id or key
        mat["summary"] = _cut("\n".join(summary_lines(res["summary"])), budget, fb)
        used_here = len(mat["summary"])
        form: Dict[str, str] = {}
        files: List[Dict[str, Any]] = []
        for name, value in (res["form"] or {}).items():
            text = value["value"] if _is_file(value) else value if isinstance(value, str) \
                else json.dumps(thaw(value), ensure_ascii=False)
            if re.fullmatch(r"refs/\S+", text.strip()) and "\n" not in text:   # a file-typed field: its text
                files.append({**_read_file(text.strip(), task_id, read_ref), "field": name})
            else:
                form[name] = text
        seen = {f["ref"] for f in files}
        for r in res["refs"]:
            if isinstance(r, Mapping) and r.get("type") == "file" and r.get("value") not in seen:
                files.append(_read_file(str(r.get("value")), task_id, read_ref))
                seen.add(r.get("value"))
        slots = [(form, k, fb) for k in form] + [(f, "text", f["ref"]) for f in files if "text" in f]
        for holder, k, ref in slots:  # each form value and file text takes what is left of the item budget
            room = max(min(budget - used_here, file_chars), 0)
            holder[k] = _cut(holder[k], room, ref) if room else f"[omitted: item budget spent; `blast bb ref {ref}`]"
            used_here += len(holder[k])
        mat["form"], mat["files"] = form, files
        for k, v in (("diff", diff_line(gits.get(key) or {})), ("cited", tests_line(res["form"]))):
            if v:
                mat[k] = v
        used += used_here
        out.append(mat)
    return out


__all__ = [
    "MATERIAL_ITEMS", "MATERIAL_ITEM_CHARS", "MATERIAL_TOTAL_CHARS", "MATERIAL_FILE_CHARS", "item_work", "decision_materials",
    "step_gits", "task_total", "retry_note", "diff_line", "tests_line", "summary_lines", "thaw",
    "YIELD", "STAGED", "ready_containers", "AUTO_TAG", "BLOCKED", "Blocked", "CLOSED", "COMMENT", "DEFAULT_HARNESS_AUTHOR",
    "DEFAULT_LIMITS", "comment_due", "comment_responder", "comment_role", "comment_work", "comments_due",
    "in_comment_turn", "is_comment_run", "open_comment", "root_kind", "TURN_ENV",
    "DEFAULT_MAX_ATTEMPTS", "DEFAULT_MAX_COST_USD", "DEFAULT_PLANNER_AUTHOR", "DEFAULT_PLAN_LIMITS",
    "DEFAULT_STEP_ROLES", "DROP", "HUMAN_REPLY", "HUMAN_ROLE", "ITEM", "Item", "ItemLimits",
    "ItemRejected", "ItemState", "PLAN_ROLES_ENV", "PlanLimits", "REPORT", "RETRY",
    "RoleTraits", "StepRole", "Why", "WhyKind", "dependants", "halts", "is_halted", "route_targets", "unreachable_staged", "held", "idle", "is_runnable_task", "is_directed_task",
    "consecutive_auto_wakes", "drained_waiting", "dead_ends", "routes_done", "is_guide_item", "is_planned_item", "is_sub_item", "report_origin", "is_director_item", "DIRECTOR_ROLES", "directors_of", "WAKE", "blocked_by_tasks",
    "item_state", "items_of", "limits_for_roles", "limits_from_env", "over_budget", "ready", "run_cost",
    "open_reply", "bind_form", "item_schema", "approval_values", "next_targets", "depth_of", "pending_reply", "validate_add", "waits_on_person", "why_idle",
    "blocked_items", "ITEM_UPDATED", "ItemFields", "STATE_FIELDS", "STORED_STATES", "fold", "item_changes", "next_state",
    "branch_returns", "item_result", "yield_return", "DELEGATE", "blocked_delegates", "handoff_return", "stored_state", "unpatched", "waits_how", "Replay", "folded", "replay",
]
