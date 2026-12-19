"""Compiled flows: a flow is a value that compiles to work items (docs/design/work-items.md, Flows).

A flow is built from

    item(key, role, *, input_prompt, input_form=None, output_form=None)   one work item
    seq(*parts)                              each part after the one before it
    par(*parts)                              the parts side by side
    retry(part, n)                           ``max_attempts = n`` on the items of ``part``
    when(pred, then, otherwise=None)         a branch point: ``then`` if ``pred(reports)``
    switch(key_fn, cases, default=None)      a branch point: ``cases[key_fn(reports)]``

``seq``, ``par`` and ``retry`` compile to items: ``seq(a, par(b, c), d)`` gives ``a``, then ``b``
and ``c`` after ``a``, then ``d`` after ``b`` and ``c``. The innermost ``max_attempts`` wins: an
``item``'s own, then the closest ``retry`` around it, else the default.

``when`` and ``switch`` are not items and are not decided when the flow is built: the ``fixed``
idle step (``blast.harness.handlers.reconcile_idle``, for a task with a ``flow``) decides them on idle, one branch point per idle,
with ``next_items``. A static flow (no branch point) also compiles in one go with ``compile``, for
adding it to any task through ``add``.

**Keys.** A leaf's key is its path from the root, joined with ``/``: the optional ``prefix``,
then one segment per container above the leaf except ``retry`` and the root container (the flow's
own, and the one directly inside a branch), then the key the author gave the leaf. A ``seq`` or
``par`` segment is ``seq.<i>`` / ``par.<i>``, ``i`` being its position among its parent's parts; a
branch is ``when.<i>.then`` / ``when.<i>.else`` and ``switch.<i>.<label>`` /
``switch.<i>.default`` (at the root just ``then`` / ``else`` / ``<label>`` / ``default``). So

    seq(a, par(b, c), d)              ->  a, par.1/b, par.1/c, d
    seq(a, when(p, b, c), d) prefix review  ->  review/a, review/when.1.then/b, review/when.1.else/c, review/d

Leaf keys, labels and prefixes are ``[A-Za-z0-9_][A-Za-z0-9_.-]*``, so a key never holds ``:``
or ``@`` (and ``/`` only between segments). The same flow always gives the same keys, so adding it
twice is a no-op in ``add``. Two leaves with the same key (the same leaf key twice in one
container) are an error when the flow is checked (``check_flow``, ``register``, ``compile``).
On the CLI, name such a key with its task (``blast bb retry t3/par.1/b``): a bare ``par.1/b``
reads as TASK/KEY.

**Walking.** ``next_items`` runs only for an idle task that is not stuck or over budget, so every
flow item on the board is done or dropped. A batch's ``after`` names only items of the batch: an
item whose predecessors are on the board (done) has them dropped from ``after``. A branch point
whose predecessors are in the batch being built stops the walk there, and so does everything after
it; the next idle decides it. A branch point inside a ``par`` arm therefore waits until the whole
task is idle, i.e. until the other arms have finished too, and is decided then. A flow item that
would wait for a dropped item is not added (nor is anything after it), as ``drop`` takes the
dependants already on the board.

**Predicates.** ``pred`` and ``key_fn`` receive a ``Reports``: a read-only mapping from the full
key of every done item of the task to the record that made it done (its REPORT; for a ``human``
item its accepting HUMAN_REPLY), plus ``dropped``. ``reports.report("a")`` also finds an item by
its leaf key when that is unambiguous. They must be pure: the handler may call them again for
the same board. A branch is decided once: when the task is idle (so everything before the branch
point is done) and nothing of it or after it is on the board yet; from then on the board says
which branch was taken.

**Registry.** A ``fixed`` task names its flow by the name it is registered under (``register``);
the board keeps only the name, so a flow must be registered at import time under a stable name.
``load_flow_modules`` imports the modules listed in ``$BLAST_FLOWS`` (comma-separated), which is
how the server and the CLI see flows that user code registers.

This module is pure data and functions over ``blast.core``; ``blast.flows`` re-exports it.
"""
from __future__ import annotations

import importlib
import os
import re
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import (Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple,
                    Union)

from ..core.common import validate_input_prompt
from ..core.items import DEFAULT_MAX_ATTEMPTS, HUMAN_ROLE, HUMAN_REPLY, REPORT, Item, folded, items_of, stored_state

FLOWS_ENV = "BLAST_FLOWS"
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def _check_name(what: str, value: Any) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"{what} {value!r} must match [A-Za-z0-9_][A-Za-z0-9_.-]* (no '/', ':', '@' or spaces)")
    return value


# -- the flow values ------------------------------------------------------------------------

@dataclass(frozen=True)
class Leaf:
    """One work item of a flow."""
    key: str
    role: str
    input_prompt: str
    max_attempts: Optional[int] = None  # None: the closest retry's, else the default
    template: Optional[str] = None
    input_form: Optional[Dict[str, Any]] = None
    output_form: Optional[Dict[str, Any]] = None
    next: Any = None


@dataclass(frozen=True)
class Seq:
    parts: Tuple["Flow", ...]


@dataclass(frozen=True)
class Par:
    parts: Tuple["Flow", ...]


@dataclass(frozen=True)
class Retry:
    part: "Flow"
    n: int


@dataclass(frozen=True)
class When:
    pred: Callable[["Reports"], Any]
    then: "Flow"
    otherwise: Optional["Flow"] = None


@dataclass(frozen=True)
class Switch:
    key_fn: Callable[["Reports"], Any]
    cases: Tuple[Tuple[str, "Flow"], ...]
    default: Optional["Flow"] = None


Flow = Union[Leaf, Seq, Par, Retry, When, Switch]
_FLOW_TYPES = (Leaf, Seq, Par, Retry, When, Switch)


def _check_flow_value(what: str, value: Any) -> Flow:
    if not isinstance(value, _FLOW_TYPES):
        raise TypeError(f"{what} must be a flow (item, seq, par, retry, when, switch), not {value!r}")
    return value


def _positive(what: str, n: Any) -> int:
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError(f"{what} must be a positive integer, got {n!r}")
    return n


def item(key: str, role: str, title: Optional[str] = None, *,
         input_prompt: Optional[str] = None, input_form: Optional[Dict[str, Any]] = None,
         output_form: Optional[Dict[str, Any]] = None,
         max_attempts: Optional[int] = None, template: Optional[str] = None,
         form: Optional[Dict[str, Any]] = None, next: Any = None, goal: str = "",
         constraints: Sequence[str] = ()) -> Leaf:
    """Declare one step. The positional title and old form arguments remain valid in registered flows."""
    if not isinstance(role, str) or not role:
        raise ValueError(f"item {key!r}: role must be a non-empty string")
    if input_prompt is None and (not isinstance(title, str) or not title.strip()):
        raise ValueError(f"item {key!r}: title must be a non-empty string")
    if max_attempts is not None:
        _positive(f"item {key!r}: max_attempts", max_attempts)
    declaration = Item(_check_name("item key", key), title, role, input_prompt=input_prompt,
                       input_form=input_form, output_form=output_form, template=template,
                       form=form, goal=goal, constraints=constraints)
    return Leaf(key, role, validate_input_prompt(declaration.input_prompt), max_attempts,
                template, declaration.input_form, declaration.output_form, next)


def seq(*parts: Flow) -> Seq:
    """The parts one after another: each waits for the last items of the one before it."""
    if not parts:
        raise ValueError("seq needs at least one part")
    return Seq(tuple(_check_flow_value("a seq part", p) for p in parts))


def par(*parts: Flow) -> Par:
    """The parts side by side: what follows waits for the last items of every part."""
    if not parts:
        raise ValueError("par needs at least one part")
    return Par(tuple(_check_flow_value("a par part", p) for p in parts))


def retry(part: Flow, n: int) -> Retry:
    """``part`` with ``max_attempts = n`` on its items (an item's own setting, or an inner retry, wins)."""
    return Retry(_check_flow_value("retry's part", part), _positive("retry n", n))


def when(pred: Callable[["Reports"], Any], then: Flow, otherwise: Optional[Flow] = None) -> When:
    """A branch point: ``then`` if ``pred(reports)`` is true, else ``otherwise`` (or nothing)."""
    if not callable(pred):
        raise TypeError("when's pred must be callable")
    _check_flow_value("when's then", then)
    if otherwise is not None:
        _check_flow_value("when's otherwise", otherwise)
    return When(pred, then, otherwise)


def switch(key_fn: Callable[["Reports"], Any], cases: Mapping[str, Flow], default: Optional[Flow] = None) -> Switch:
    """A branch point: ``cases[key_fn(reports)]``, else ``default`` (or nothing). Case labels are
    strings that go into keys (see *Keys*); ``default`` is reserved."""
    if not callable(key_fn):
        raise TypeError("switch's key_fn must be callable")
    if not isinstance(cases, Mapping):
        raise TypeError("switch's cases must be a mapping from label to flow")
    for label, case in cases.items():
        _check_name("switch case label", label)
        if label == "default":
            raise ValueError("switch case label 'default' is reserved for the default branch")
        _check_flow_value(f"switch case {label!r}", case)
    if default is not None:
        _check_flow_value("switch's default", default)
    return Switch(key_fn, tuple(cases.items()), default)


# -- what predicates see -----------------------------------------------------------------------

class Reports(Mapping[str, Mapping[str, Any]]):
    """The done items of a task: full item key -> the record that made it done (a REPORT, or
    for a ``human`` item its accepting HUMAN_REPLY). Read-only. ``dropped`` holds the dropped keys."""

    def __init__(self, records: Mapping[str, Mapping[str, Any]], dropped: FrozenSet[str] = frozenset()) -> None:
        self._records = MappingProxyType({k: MappingProxyType(dict(v)) for k, v in records.items()})
        self.dropped = frozenset(dropped)

    def __getitem__(self, key: str) -> Mapping[str, Any]:
        return self._records[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._records)

    def __len__(self) -> int:
        return len(self._records)

    def report(self, key: str) -> Optional[Mapping[str, Any]]:
        """The record of ``key``, or of the one done item whose leaf key is ``key``
        (``b`` finds ``par.1/b``); None when there is none. ValueError when several match."""
        if key in self._records:
            return self._records[key]
        hits = [k for k in self._records if k.endswith("/" + key)]
        if len(hits) > 1:
            raise ValueError(f"{key!r} is ambiguous: {', '.join(hits)}")
        return self._records[hits[0]] if hits else None

    def summary(self, key: str) -> Optional[Dict[str, Any]]:
        """The ``{"title", "points"}`` summary of ``report(key)``, or None."""
        rec = self.report(key)
        if rec is None:
            return None
        return rec.get("summary")

    def __repr__(self) -> str:
        return f"Reports({dict(self._records)!r}, dropped={sorted(self.dropped)!r})"


def reports_of(task: Mapping[str, Any]) -> Reports:
    """The ``Reports`` of a task as the board has it."""
    entries = task.get("entries") or ()
    items = items_of(entries)
    folded_items = folded(task)
    states = {k: stored_state(folded_items.get(k, {})) for k in items}
    records: Dict[str, Mapping[str, Any]] = {}
    for rec in entries:
        key = rec.get("item")
        if key not in items or key in records or states[key] != "done":
            continue
        if rec.get("action") == REPORT or (rec.get("action") == HUMAN_REPLY and items[key].role == HUMAN_ROLE
                                           and not rec.get("reject")):
            records[key] = rec
    return Reports(records, frozenset(k for k, s in states.items() if s == "dropped"))


# -- keying: the flow with every leaf's item resolved ------------------------------------------

@dataclass(frozen=True)
class _KLeaf:
    item: Item


@dataclass(frozen=True)
class _KSeq:
    parts: Tuple["_Node", ...]


@dataclass(frozen=True)
class _KPar:
    parts: Tuple["_Node", ...]


@dataclass(frozen=True)
class _KBranch:
    choose: Callable[[Reports], Optional[int]]  # the index of the branch to take, None for none
    branches: Tuple[Optional["_Node"], ...]


_Node = Union[_KLeaf, _KSeq, _KPar, _KBranch]


def _keyed(flow: Flow, path: Tuple[str, ...], index: int, root: bool, attempts: Optional[int]) -> _Node:
    if isinstance(flow, Leaf):
        mx = flow.max_attempts or attempts or DEFAULT_MAX_ATTEMPTS
        return _KLeaf(Item(key="/".join(path + (flow.key,)), input_prompt=flow.input_prompt, role=flow.role,
                           max_attempts=mx, template=flow.template, input_form=flow.input_form,
                           output_form=flow.output_form, next=flow.next))
    if isinstance(flow, Retry):
        return _keyed(flow.part, path, index, root, flow.n)
    if isinstance(flow, (Seq, Par)):
        name = "seq" if isinstance(flow, Seq) else "par"
        inner = path if root else path + (f"{name}.{index}",)
        parts = tuple(_keyed(p, inner, i, False, attempts) for i, p in enumerate(flow.parts))
        return _KSeq(parts) if isinstance(flow, Seq) else _KPar(parts)

    def seg(branch: str) -> Tuple[str, ...]:
        kind = "when" if isinstance(flow, When) else "switch"
        return path + ((branch,) if root else (f"{kind}.{index}.{branch}",))

    def sub(f: Optional[Flow], branch: str) -> Optional[_Node]:
        return None if f is None else _keyed(f, seg(branch), 0, True, attempts)   # the branch is its subtree's root

    if isinstance(flow, When):
        pred = flow.pred
        return _KBranch(lambda r: 0 if pred(r) else 1, (sub(flow.then, "then"), sub(flow.otherwise, "else")))
    if isinstance(flow, Switch):
        labels = [label for label, _ in flow.cases]
        key_fn = flow.key_fn

        def choose(r: Reports) -> Optional[int]:
            label = key_fn(r)
            return labels.index(label) if label in labels else len(labels)
        return _KBranch(choose, tuple(sub(c, label) for label, c in flow.cases) + (sub(flow.default, "default"),))
    raise TypeError(f"not a flow: {flow!r}")


def _leaves(node: Optional[_Node]) -> Iterator[Item]:
    """Every leaf item of ``node``, in every branch."""
    if node is None:
        return
    if isinstance(node, _KLeaf):
        yield node.item
    elif isinstance(node, _KBranch):
        for b in node.branches:
            yield from _leaves(b)
    else:
        for p in node.parts:
            yield from _leaves(p)


def _resolve(flow: Flow, prefix: Optional[str]) -> _Node:
    _check_flow_value("flow", flow)
    path = (_check_name("flow prefix", prefix),) if prefix is not None else ()
    node = _keyed(flow, path, 0, True, None)
    seen: Set[str] = set()
    for it in _leaves(node):
        if it.key in seen:
            raise ValueError(f"two items of the flow have the key {it.key!r}: give them different keys")
        seen.add(it.key)
    return node


def check_flow(flow: Flow, prefix: Optional[str] = None) -> List[str]:
    """Every key the flow can produce, in every branch; ValueError on a duplicate key."""
    return [it.key for it in _leaves(_resolve(flow, prefix))]


def _has_branch(node: Optional[_Node]) -> bool:
    if node is None or isinstance(node, _KLeaf):
        return False
    if isinstance(node, _KBranch):
        return True
    return any(_has_branch(p) for p in node.parts)


# -- walking the flow against the board ---------------------------------------------------------

@dataclass
class _Walk:
    on_board: FrozenSet[str]  # keys of the items on the board
    cut: Set[str]  # dropped items, and leaves not added because they wait for a dropped one
    reports: Optional[Reports]  # None: compiling; a branch point is then an error
    out: List[Item] = field(default_factory=list)


def _touched(node: Optional[_Node], on_board: FrozenSet[str]) -> bool:
    return any(it.key in on_board for it in _leaves(node))


def _expand(node: _Node, after: Tuple[str, ...], later: bool, w: _Walk) -> Tuple[Tuple[str, ...], bool]:
    """Add the items of ``node`` that are not on the board yet to ``w.out``, each after ``after``
    (the last items of what precedes it). Returns ``node``'s last item keys, and whether the walk
    stopped at a branch point that waits for items of this batch. ``later``: some item that comes
    after ``node`` is on the board, so a branch point in ``node`` was already decided."""
    if isinstance(node, _KLeaf):
        key = node.item.key
        if key not in w.on_board:
            if any(a in w.cut for a in after):
                w.cut.add(key)   # it would wait for a dropped item: dropped with it, as drop does
            else:   # what is on the board is done (the task is idle and not stuck): a batch names only itself
                w.out.append(replace(node.item, after=tuple(a for a in after if a not in w.on_board)))
        return (key,), False
    if isinstance(node, _KSeq):
        for i, part in enumerate(node.parts):
            rest = later or any(_touched(p, w.on_board) for p in node.parts[i + 1:])
            after, stop = _expand(part, after, rest, w)
            if stop:
                return after, True
        return after, False
    if isinstance(node, _KPar):
        ends: List[str] = []
        stopped = False
        for part in node.parts:
            e, s = _expand(part, after, later, w)
            ends += [k for k in e if k not in ends]
            stopped = stopped or s
        return tuple(ends), stopped
    taken = next((i for i, b in enumerate(node.branches) if _touched(b, w.on_board)), None)
    if taken is None:
        if later or any(a in w.cut for a in after):
            return after, False   # decided before with no items, or cut by a drop
        if any(a not in w.on_board for a in after):
            return after, True    # waits for items of this batch: decided on a later idle
        if w.reports is None:
            raise ValueError("the flow has a branch point (when / switch): run it as a fixed task")
        taken = node.choose(w.reports)
        if taken is None or node.branches[taken] is None:
            return after, False   # no branch: the walk goes on past it
    return _expand(node.branches[taken], after, later, w)


def compile(flow: Flow, prefix: Optional[str] = None) -> List[Item]:  # noqa: A001 - the plan's name
    """The items of a flow without branch points, in flow order, with ``after`` from ``seq`` /
    ``par`` and ``max_attempts`` from ``retry``. ValueError for a duplicate key or a branch point."""
    node = _resolve(flow, prefix)
    if _has_branch(node):
        raise ValueError("the flow has a branch point (when / switch): run it as a fixed task")
    w = _Walk(frozenset(), set(), None)
    _expand(node, (), False, w)
    return w.out


def next_items(flow: Flow, task: Mapping[str, Any], prefix: Optional[str] = None) -> List[Item]:
    """The flow's next items for an idle task that is not stuck or over budget: walk past what is
    on the board, decide the next branch point(s) on the task's reports, and return the items up
    to the following branch point. Empty when the flow has nothing left. A predicate's exception
    propagates."""
    node = _resolve(flow, prefix)
    entries = task.get("entries") or ()
    on_board = frozenset(items_of(entries))
    reports = reports_of(task)
    w = _Walk(on_board, set(reports.dropped), reports)
    _expand(node, (), False, w)
    return w.out


# -- the registry ---------------------------------------------------------------------------------

FLOWS: Dict[str, Flow] = {}


def register(name: str, flow: Flow, *, replace: bool = False) -> Flow:
    """Register ``flow`` under ``name`` for ``fixed`` tasks; returns ``flow``. The flow is checked
    (duplicate keys). Registering another flow under a taken name is an error unless ``replace``."""
    _check_name("flow name", name)
    check_flow(flow)
    have = FLOWS.get(name)
    if have is not None and have != flow and not replace:
        raise ValueError(f"a different flow is already registered as {name!r}")
    FLOWS[name] = flow
    return flow


def load_flow_modules(env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Import the modules named in ``$BLAST_FLOWS`` (comma-separated), which register their flows
    when imported. Returns their names. An import error propagates."""
    raw = (os.environ if env is None else env).get(FLOWS_ENV) or ""
    names = [n.strip() for n in raw.split(",") if n.strip()]
    for n in names:
        importlib.import_module(n)
    return names


__all__ = ["FLOWS", "FLOWS_ENV", "Flow", "Leaf", "Par", "Reports", "Retry", "Seq", "Switch", "When", "check_flow",
           "compile", "item", "load_flow_modules", "next_items", "par", "register", "reports_of", "retry", "seq",
           "switch", "when"]
