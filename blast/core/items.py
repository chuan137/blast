"""Work items on the board: item records and the state derived from them.

Design: docs/design/work-items.md. Everything here is a pure function of a task's
``entries`` (and, where noted, of the set of running item keys); nothing reads a process
or a file. Which roles direct or write, and which models a role allows, is not known to
core: callers pass it as ``roles`` (see ``RoleTraits``).

Record fields used (all messages on the task):
  ITEM        key, title, role, model, after, max_attempts, final, approve, payload, group
  REPORT      item (the item key)
  BLOCKED     item, reason
  ASK         item, question          (a run asks a person; the item waits for a HUMAN_REPLY)
  HUMAN_REPLY item, text, reject, fresh
  APPROVE     item
  RESOLVE     item                    (a person closes a ``human`` item they were asking about)
  RETRY       item
  DROP        keys, reason
  HOLD / RELEASE
  AGENT_STARTED item             (an event: a run of the item began)

A reply is an accepting HUMAN_REPLY on an item; it is pending while no AGENT_STARTED of the
item comes after it (docs/design/item-threads.md, Derived state). Order is board position.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Any, Dict, FrozenSet, Iterable, List, Literal, Mapping, Optional, Sequence, Set, Tuple

from .common import AGENT_FINISHED, AGENT_STARTED

ITEM = "ITEM"
DROP = "DROP"
RETRY = "RETRY"
HOLD = "HOLD"
RELEASE = "RELEASE"
APPROVE = "APPROVE"
RESOLVE = "RESOLVE"
REPORT = "REPORT"
BLOCKED = "BLOCKED"
ASK = "ASK"
HUMAN_REPLY = "HUMAN_REPLY"

HUMAN_ROLE = "human"
DEFAULT_MAX_ATTEMPTS = 3

AUTO_TAG = "auto"  # the tag of a task the planner runs (``blast bb declare --auto``)
CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")  # the statuses that close a task
DEFAULT_PLANNER_AUTHOR = "claude-planner"
DEFAULT_HARNESS_AUTHOR = "blast"
DEFAULT_MAX_COST_USD = 5.0  # a task's spend cap unless it is declared with another

ItemState = Literal["done", "dropped", "blocked", "running", "ready", "waiting"]
WhyKind = Literal["over_budget", "stuck", "drained", "start"]
Entries = Sequence[Dict[str, Any]]


class ItemRejected(ValueError):
    """An ``add`` that breaks the rules of docs/design/work-items.md (Harness API)."""


@dataclass(frozen=True)
class Item:
    """One unit of work on a task, as stored in an ITEM message."""
    key: str
    title: str
    role: str
    model: Optional[str] = None
    after: Tuple[str, ...] = ()
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    final: bool = False
    approve: bool = False  # needs a person's approval before it starts (set by the harness)
    payload: Any = None  # role-specific, opaque to the harness
    group: Optional[str] = None  # display only
    by: Optional[str] = None  # the director item whose REPORT proposed it (set by the engine)
    under: Optional[str] = None  # the message it is a subthread of: a question hangs under the proposal that raised it

    @classmethod
    def from_record(cls, rec: Mapping[str, Any]) -> "Item":
        """Build an Item from an ITEM record or from a plain dict of its fields."""
        mx = rec.get("max_attempts")
        return cls(
            key=rec.get("key"), title=rec.get("title") or "", role=rec.get("role"),
            model=rec.get("model"), after=tuple(rec.get("after") or ()),
            max_attempts=DEFAULT_MAX_ATTEMPTS if mx is None else mx,
            final=bool(rec.get("final")), approve=bool(rec.get("approve")),
            payload=rec.get("payload"), group=rec.get("group"), by=rec.get("by") or None,
            under=rec.get("under") or None)

    def to_fields(self) -> Dict[str, Any]:
        """The item's fields as they are written on an ITEM record."""
        out = {"key": self.key, "title": self.title, "role": self.role, "model": self.model,
               "after": list(self.after), "max_attempts": self.max_attempts, "final": self.final,
               "approve": self.approve, "payload": self.payload, "group": self.group}
        if self.by:
            out["by"] = self.by
        if self.under:
            out["under"] = self.under
        return out


@dataclass(frozen=True)
class ItemLimits:
    """Per-task caps on ``add``."""
    items: int = 50  # all items on the task
    directors: int = 10  # items with a director role


DEFAULT_LIMITS = ItemLimits()


@dataclass(frozen=True)
class StepRole:
    """A worker role an item may name: which models it may run on, and whether it writes."""
    models: Tuple[str, ...]
    writes: bool  # implementer writes the working tree; explorer and reviewer must not


DEFAULT_STEP_ROLES: Dict[str, StepRole] = {
    "explorer": StepRole(models=("haiku", "sonnet", "opus"), writes=False),
    "implementer": StepRole(models=("sonnet", "opus"), writes=True),
    "reviewer": StepRole(models=("haiku", "sonnet", "opus"), writes=False),
}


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


def is_auto_task(t: Dict[str, Any]) -> bool:
    """Whether this task participates in planner-managed automatic execution."""
    return bool(t.get("auto"))


def run_cost(entries: Entries) -> float:
    """What the task's agent runs cost so far: the sum of ``cost_usd`` over AGENT_FINISHED."""
    total = 0.0
    for r in entries:
        if r.get("action") == AGENT_FINISHED:
            c = r.get("cost_usd")
            if isinstance(c, (int, float)) and not isinstance(c, bool):
                total += float(c)
    return total


@dataclass(frozen=True)
class RoleTraits:
    """What ``validate_add`` needs to know about a role; supplied by the caller."""
    directs: Optional[str] = None  # the task kind the role directs; set means a director role
    writes: bool = False
    models: Optional[FrozenSet[str]] = None  # None: any model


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
    ``validate_add`` never lets a later one differ."""
    out: Dict[str, Item] = {}
    for rec in entries:
        if rec.get("action") == ITEM and isinstance(rec.get("key"), str) and rec["key"] not in out:
            out[rec["key"]] = Item.from_record(rec)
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
    """The position of the item's last accepting HUMAN_REPLY, or -1."""
    for i in range(len(entries) - 1, -1, -1):
        r = entries[i]
        if r.get("action") == HUMAN_REPLY and r.get("item") == key and not r.get("reject"):
            return i
    return -1


def pending(entries: Entries, key: str) -> bool:
    """The item's last reply has no AGENT_STARTED of the item after it."""
    reply = _last_reply(entries, key)
    return reply >= 0 and reply > _last_index(entries, AGENT_STARTED, key)


def _queued(entries: Entries, key: str) -> bool:
    """The item's pending reply was written while a run of the item was open (its AGENT_STARTED
    before the reply, its AGENT_FINISHED not): that run's REPORT or BLOCKED does not settle it.
    A REPORT or BLOCKED written outside a run (a person's own session) does."""
    if not pending(entries, key):
        return False
    reply = _last_reply(entries, key)
    start = _last_index(entries[:reply], AGENT_STARTED, key)
    if start < 0:
        return False
    sid = entries[start].get("id")
    return not any(r.get("action") == AGENT_FINISHED and r.get("started") == sid for r in entries[start + 1:reply])


def _is_done(entries: Entries, item: Item) -> bool:
    if item.role == HUMAN_ROLE:
        # a question stays open through the conversation (replies written ``open``) until a person
        # resolves it; a reply without the flag (older boards) settled it by itself
        return (_last_index(entries, REPORT, item.key) >= 0 or _last_index(entries, RESOLVE, item.key) >= 0
                or any(r.get("action") == HUMAN_REPLY and r.get("item") == item.key and not r.get("reject")
                       and not r.get("open") for r in entries))
    return (_last_index(entries, REPORT, item.key) > _last_reply(entries, item.key)
            and not _queued(entries, item.key))


def _is_blocked(entries: Entries, key: str) -> bool:
    last = _last_index(entries, BLOCKED, key)
    return (last > _last_index(entries, RETRY, key) and last > _last_reply(entries, key)
            and not _queued(entries, key))


def is_asked(entries: Entries, key: str) -> bool:
    """The item's latest ASK has no answer (an accepting HUMAN_REPLY) or RETRY after it."""
    ask = _last_index(entries, ASK, key)
    if ask < 0:
        return False
    for r in entries[ask + 1:]:
        if r.get("item") == key and (r.get("action") == RETRY or (r.get("action") == HUMAN_REPLY and not r.get("reject"))):
            return False
    return True


def _settled(entries: Entries, key: str, i: int) -> bool:
    """Reply ``i`` of the item is settled: a REPORT or BLOCKED of the item came after it, other
    than one the run open at the reply wrote (a queued reply outlives that run's outcome)."""
    end = i
    start = _last_index(entries[:i], AGENT_STARTED, key)
    if start >= 0:
        sid = entries[start].get("id")
        fin = next((j for j in range(start + 1, len(entries))
                    if entries[j].get("action") == AGENT_FINISHED and entries[j].get("started") == sid), len(entries))
        if fin > i:
            end = fin
    return any(r.get("item") == key and r.get("action") in (REPORT, BLOCKED) for r in entries[end + 1:])


EARLIER_REPLIES = 5  # earlier replies handed to a run with the reply (open_reply)


def open_reply(entries: Entries, key: str) -> Optional[Dict[str, Any]]:
    """The item's last reply while no REPORT or BLOCKED has settled it, for the item's next run;
    None otherwise. Fields: ``reply`` (the HUMAN_REPLY id), ``text``, ``author``, ``fresh``,
    ``refs`` (the record's), ``ask`` / ``question`` when the reply answers the item's latest ASK
    (no AGENT_STARTED or RETRY of the item between them), ``pending`` (no AGENT_STARTED of the
    item after it: the next run is the reply's turn), ``ran`` (a run of the item came before the
    reply) and ``earlier``: what people wrote before it since the item's last run, the replies
    not settled yet (``reply``, ``author``, ``text``; the last ``EARLIER_REPLIES``).

    A reply stays open after a run that failed, so the restart reads it too (as a RETRY note)."""
    i = _last_reply(entries, key)
    if i < 0 or _settled(entries, key, i):
        return None
    reply = entries[i]
    last_start = _last_index(entries, AGENT_STARTED, key)
    out: Dict[str, Any] = {"ask": None, "question": None, "reply": reply.get("id"),
                           "text": reply.get("text") or reply.get("summary"), "author": reply.get("author"),
                           "fresh": bool(reply.get("fresh")), "refs": list(reply.get("refs") or []),
                           "pending": i > last_start, "ran": _last_index(entries[:i], AGENT_STARTED, key) >= 0,
                           "earlier": []}
    earlier: List[Dict[str, Any]] = []
    for j in range(i - 1, -1, -1):
        r = entries[j]
        if r.get("item") != key:
            continue
        act = r.get("action")
        if act == ASK:
            if out["ask"] is None:
                out["ask"], out["question"] = r.get("id"), r.get("question") or r.get("summary")
            break
        if act in (AGENT_STARTED, RETRY):
            break
        if act == HUMAN_REPLY and not r.get("reject") and not _settled(entries, key, j):
            earlier.append({"reply": r.get("id"), "author": r.get("author"),
                            "text": r.get("text") or r.get("summary")})
    out["earlier"] = list(reversed(earlier[:EARLIER_REPLIES]))
    return out


def pending_reply(entries: Entries, key: str) -> Optional[Dict[str, Any]]:
    """The item's pending reply: ``open_reply`` when no run of the item has started since the
    reply (the next run is the reply's turn), None otherwise."""
    got = open_reply(entries, key)
    return got if got is not None and got["pending"] else None


def _is_approved(entries: Entries, key: str) -> bool:
    return _last_index(entries, APPROVE, key) >= 0


def held(task: Mapping[str, Any]) -> bool:
    """Whether the last HOLD has no RELEASE after it."""
    for r in reversed(_entries(task)):
        if r.get("action") == RELEASE:
            return False
        if r.get("action") == HOLD:
            return True
    return False


def over_budget(task: Mapping[str, Any]) -> bool:
    """The task's run cost has reached its ``max_cost_usd`` (a task without a cap never is)."""
    cap = task.get("max_cost_usd")
    return cap is not None and run_cost(list(_entries(task))) >= cap


class _Board:
    """One pass over a task: items and the facts item state needs."""

    def __init__(self, task: Mapping[str, Any], running: Iterable[str]):
        self.entries = _entries(task)
        self.items = items_of(self.entries)
        self.running = set(running)
        self.dropped = _dropped(self.entries)
        self.held = held(task)
        self.over_budget = over_budget(task)
        self.done = {k for k, it in self.items.items() if _is_done(self.entries, it)}

    def state(self, key: str) -> ItemState:
        item = self.items[key]
        if key in self.done:
            return "done"
        if key in self.dropped:
            return "dropped"
        if _is_blocked(self.entries, key):
            return "blocked"
        if key in self.running:
            return "running"
        if is_asked(self.entries, key):
            return "waiting"
        if (self._deps_done(item) and item.role != HUMAN_ROLE and not self.held
                and (not item.approve or _is_approved(self.entries, key))):
            return "ready"
        return "waiting"

    def _deps_done(self, item: Item) -> bool:
        return all(k in self.done for k in item.after)

    def on_person(self, key: str) -> bool:
        item = self.items[key]
        return (self.state(key) == "waiting" and self._deps_done(item)
                and (item.role == HUMAN_ROLE or is_asked(self.entries, key) or (item.approve and not _is_approved(self.entries, key))))

    def ready(self) -> List[Item]:
        return [it for k, it in self.items.items()
                if self.state(k) == "ready" and (it.final or not self.over_budget)]


def board(task: Mapping[str, Any], running: Iterable[str] = ()) -> _Board:
    """One pass over a task, for callers that ask about many items: ``.state(key)`` and
    ``.on_person(key)`` are ``item_state`` and ``waits_on_person`` without re-reading the
    task for every item."""
    return _Board(task, running)


def item_state(task: Mapping[str, Any], key: str, running: Iterable[str] = ()) -> ItemState:
    """done | dropped | blocked | running | ready | waiting; the first matching row wins.

    ``running`` is the set of running item keys (active runs and reserved slots). A held task
    has no ready items. Whether the task budget keeps a ready item back is ``ready``'s concern.
    KeyError when ``key`` is not an item of the task."""
    return _Board(task, running).state(key)


def waits_on_person(task: Mapping[str, Any], key: str) -> bool:
    """A waiting item whose ``after`` keys are all done and which is a ``human`` item or an
    unapproved ``approve`` item."""
    return _Board(task, ()).on_person(key)


def ready(task: Mapping[str, Any], running: Iterable[str] = ()) -> List[Item]:
    """Items to start now, in board order. An over-budget task has only its ``final`` items."""
    return _Board(task, running).ready()


def idle(task: Mapping[str, Any], running: Iterable[str] = ()) -> bool:
    """No running items, no ready items, no items waiting on a person, and not held. An item in
    ``running`` counts even when its run already wrote its REPORT: until the run is finished its
    cost is not on the board, and the task's idle kind (drained or over budget) could be wrong."""
    b = _Board(task, running)
    if b.held:
        return False
    keys = list(b.items)
    return (not any(b.state(k) == "running" or k in b.running for k in keys) and not b.ready()
            and not any(b.on_person(k) for k in keys))


def why_idle(task: Mapping[str, Any]) -> Why:
    """Why an idle task is idle; the first matching row wins. ``blocked`` is filled for every
    kind. A task that is not idle and matches no row (items still waiting, nothing blocked)
    reads as ``stuck``."""
    b = _Board(task, ())
    blocked = tuple(Blocked(k, _block_reason(b.entries, k), it.role)
                    for k, it in b.items.items() if b.state(k) == "blocked")
    last = b.entries[-1].get("id") if b.entries else None
    if b.over_budget:
        kind: WhyKind = "over_budget"
    elif blocked:
        kind = "stuck"
    elif not b.items:
        kind = "start"
    elif all(b.state(k) in ("done", "dropped") for k in b.items):
        kind = "drained"
    else:
        kind = "stuck"
    return Why(kind, blocked, last)


def _block_reason(entries: Entries, key: str) -> str:
    i = _last_index(entries, BLOCKED, key)
    rec = entries[i] if i >= 0 else {}
    return str(rec.get("reason") or rec.get("summary") or "")


def dependants(task: Mapping[str, Any], keys: Iterable[str]) -> Set[str]:
    """Every item that depends on ``keys``, directly or not, excluding ``keys`` themselves."""
    items = items_of(_entries(task))
    start = set(keys)
    found: Set[str] = set()
    grew = True
    while grew:
        grew = False
        for k, it in items.items():
            if k not in found and k not in start and any(a in start or a in found for a in it.after):
                found.add(k)
                grew = True
    return found


# -- validation of ``add`` ------------------------------------------------------------------

def validate_add(task: Mapping[str, Any], items: Iterable[Item], *, roles: Mapping[str, RoleTraits],
                 from_handler: bool = False, limits: ItemLimits = DEFAULT_LIMITS) -> List[Item]:
    """The items of a batch that are new, or ItemRejected.

    Rejects: a key that is empty or has ``:`` (or ``@``, unless ``from_handler``); an unknown
    role or a model the role does not allow; an ``after`` key that is neither on the board nor
    in the batch, or is dropped; a cycle; a director role unless ``from_handler``; more items
    than ``limits`` allow; the same key with different content. An item identical to one
    already on the board (or earlier in the batch) is skipped, so adding twice is safe.
    ``roles`` maps every known role to its ``RoleTraits``."""
    entries = _entries(task)
    board = items_of(entries)
    dropped = _dropped(entries)
    new: Dict[str, Item] = {}
    for it in items:
        _check_item(it, roles, from_handler)
        have = board.get(it.key) or new.get(it.key)
        if have is not None:
            if have != it:
                raise ItemRejected(f"item {it.key!r} is already on the board with different content")
            continue
        new[it.key] = it
    ids = {r.get("id") for r in entries}
    for it in new.values():
        if it.under and it.under not in ids:
            raise ItemRejected(f"item {it.key!r} is under {it.under!r}, which is no message of the task")
        for a in it.after:
            if a in dropped:
                raise ItemRejected(f"item {it.key!r} waits for {a!r}, which was dropped")
            if a not in board and a not in new:
                raise ItemRejected(f"item {it.key!r} waits for unknown item {a!r}")
    _check_acyclic(new)
    def is_director(it: Item) -> bool:
        return bool(roles[it.role].directs)
    if len(board) + len(new) > limits.items:
        raise ItemRejected(f"a task holds at most {limits.items} items")
    directors = sum(1 for it in board.values() if it.role in roles and is_director(it))
    directors += sum(1 for it in new.values() if is_director(it))
    if directors > limits.directors:
        raise ItemRejected(f"a task holds at most {limits.directors} items with a director role")
    return list(new.values())


def _check_item(it: Item, roles: Mapping[str, RoleTraits], from_handler: bool) -> None:
    if not isinstance(it.key, str) or not it.key:
        raise ItemRejected("item key must be a non-empty string")
    if ":" in it.key:
        raise ItemRejected(f"item key {it.key!r} may not contain ':'")
    if "@" in it.key and not from_handler:
        raise ItemRejected(f"item key {it.key!r} may not contain '@' (reserved for director items)")
    traits = roles.get(it.role) if isinstance(it.role, str) else None
    if traits is None:
        raise ItemRejected(f"item {it.key!r} has unknown role {it.role!r}")
    if it.model is not None and traits.models is not None and it.model not in traits.models:
        raise ItemRejected(f"role {it.role!r} does not allow model {it.model!r}")
    if traits.directs and not from_handler:
        raise ItemRejected(f"item {it.key!r}: only the task handler may add {it.role!r} (a director role)")
    if isinstance(it.max_attempts, bool) or not isinstance(it.max_attempts, int) or it.max_attempts < 1:
        raise ItemRejected(f"item {it.key!r}: max_attempts must be a positive integer")
    if it.key in it.after:
        raise ItemRejected(f"item {it.key!r} waits for itself")


def _check_acyclic(new: Mapping[str, Item]) -> None:
    """Only items of the batch can form a cycle: items on the board never name a new key."""
    state: Dict[str, int] = {}  # 1 on the current path, 2 finished

    def visit(key: str, path: List[str]) -> None:
        state[key] = 1
        for a in new[key].after:
            if a not in new:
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


__all__ = [
    "APPROVE", "RESOLVE", "ASK", "AUTO_TAG", "BLOCKED", "Blocked", "CLOSED", "DEFAULT_HARNESS_AUTHOR", "DEFAULT_LIMITS",
    "DEFAULT_MAX_ATTEMPTS", "DEFAULT_MAX_COST_USD", "DEFAULT_PLANNER_AUTHOR", "DEFAULT_PLAN_LIMITS",
    "DEFAULT_STEP_ROLES", "DROP", "HOLD", "HUMAN_REPLY", "HUMAN_ROLE", "ITEM", "Item", "ItemLimits",
    "ItemRejected", "ItemState", "PLAN_ROLES_ENV", "PlanLimits", "RELEASE", "REPORT", "RETRY",
    "RoleTraits", "StepRole", "Why", "WhyKind", "dependants", "held", "idle", "is_auto_task",
    "item_state", "items_of", "limits_for_roles", "limits_from_env", "over_budget", "ready", "run_cost",
    "is_asked", "open_reply", "pending", "pending_reply", "validate_add", "waits_on_person", "why_idle",
]
