"""Internal flow compiler: a declarative flow spec -> standard work items, bindings and review gates.

Pure functions, no I/O and no board writes (docs/design/declarative-flows.md §2). The spec is built from
five primitives: ``step``, ``seq``, ``par``, ``review`` and ``branch``. Only ``step`` and ``review`` make
items; ``seq``/``par``/``branch`` keys only name nodes.

Edges between same-parent siblings are written as ordinary ``next`` / ``after`` (one mechanism per edge).
Edges that cross a parent boundary (container entry, review release, gate exit) are written in
``bindings`` and ``review_gates`` instead, so no item ever points at an item of another parent.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .common import legacy_item_prompt, validate_title
from .forms import ROLE, FormSpec, default_template_for
from .items import (
    DEFAULT_LIMITS, HUMAN_ROLE, Item, ItemLimits, ItemRejected, bind_form, item_schema, next_targets, _spec,
)
from .items.validate import validate_add
from .flow_run import _descendants, _flow_edges

DONE = "done"
FLOW_VERSION = 1
REVIEWER_ROLE = "reviewer"
ON_FAIL = ("route_or_last", "last", "planner")
DEFAULT_MAX_ROUNDS = 2
STEP_FIELDS = frozenset({"type", "key", "role", "input_prompt", "model", "max_attempts", "refs", "template",
                         "template_diff", "input_form", "output_form", "group", "goal", "constraints"})
SEQ_FIELDS = frozenset({"type", "key", "steps"})
PAR_FIELDS = frozenset({"type", "key", "branches"})
REVIEW_FIELDS = frozenset({"type", "key", "title", "work", "reviewer", "max_rounds", "on_fail", "model", "max_attempts",
                           "input_prompt", "refs"})
_ITEM_OPTIONS = ("model", "max_attempts", "refs", "template", "template_diff", "input_form", "output_form", "group")


@dataclass(frozen=True)
class CompiledFlow:
    flow_id: str
    root_keys: Tuple[str, ...]
    items: Tuple[Item, ...]
    bindings: Dict[str, Dict[str, Any]]
    review_gates: Dict[str, Dict[str, Any]]


@dataclass
class _Port:
    """An exit of a fragment: an item that releases a successor, or a review gate that holds it."""
    kind: str                      # "item" | "gate"
    key: str                       # item key, or gate key
    card: Optional[str] = None     # gate: the root item whose completion a non-activating successor waits for
    groups: List[List["_Port"]] = field(default_factory=list)   # kind "all": every group must succeed


@dataclass
class _Frag:
    heads: List[str] = field(default_factory=list)
    # Exit groups. A successor needs every group; inside a group any one port (the chosen branch path) is enough.
    groups: List[List[_Port]] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)   # keys of the steps actually compiled in this fragment


def compile_flow(spec: Any, *, roles: Mapping[str, Any], task: Optional[Mapping[str, Any]] = None,
                 limits: ItemLimits = DEFAULT_LIMITS, approve: str = "none",
                 templates: Optional[Mapping[str, Any]] = None,
                 form_defaults: Optional[Mapping[str, Any]] = None, flow_id: str = "f1",
                 creator: Optional[Item] = None) -> CompiledFlow:
    """Compile ``spec`` into a ``CompiledFlow``; raise ``ItemRejected`` naming the offender. Writes nothing."""
    if approve not in ("none", "writes", "all"):
        raise ItemRejected(f"approve must be 'none', 'writes' or 'all', got {approve!r}")
    return _Compiler(flow_id, approve).run(spec, roles, task, limits, templates, form_defaults, creator)


def approval_form(key: str) -> Dict[str, Any]:
    """The output form of the ``human`` item that approves ``key``."""
    return FormSpec.custom_wire([{"name": "approved", "type": "choice", "label": f"Run {key}?",
                                  "options": ["yes", "no"], "required": True, "fill": "output", "core": True}])


def _reject(msg: str) -> ItemRejected:
    return ItemRejected(msg)


def _leaves(groups: Sequence[Sequence[_Port]]) -> List[_Port]:
    """Item and gate ports of a nested exit structure."""
    out: List[_Port] = []
    for g in groups:
        for p in g:
            out += _leaves(p.groups) if p.kind == "all" else ([] if p.kind == "stop" else [p])
    return out


class _Compiler:
    def __init__(self, flow_id: str, approve: str) -> None:
        self.flow_id, self.approve = flow_id, approve
        self.d: Dict[str, Dict[str, Any]] = {}
        self.bindings: Dict[str, Dict[str, Any]] = {}
        self.gates: Dict[str, Dict[str, Any]] = {}
        self.inner: Dict[str, List[str]] = {}
        self.roles: Mapping[str, Any] = {}
        self.creator_role: Optional[str] = None  # the dispatching director's role; set in run()

    # -- entry ----------------------------------------------------------------------------------------

    def run(self, spec, roles, task, limits, templates, form_defaults, creator=None) -> CompiledFlow:
        self.roles = roles
        self.creator_role = creator.role if creator is not None else None
        # (Y) When a creator is given, its key is the non-minting root parent:
        # top-level items get parent=creator.key; the creator itself is NOT added to self.d.
        entry = creator.key if creator is not None else None
        frag = self.node(spec, entry, False)
        self.activate(frag.heads)
        # Register wiring for the entry node (creator turn as container):
        # inner heads enter through it, so the activate / bindings["enter"] bookkeeping
        # mirrors what review() does for a multi-step inner group card.
        if entry is not None:
            self.inner[entry] = list(frag.heads)
            for h in frag.heads:
                self.bindings.setdefault(h, {}).setdefault("enter", entry)
        for gate_key, gate in self.gates.items():
            if gate_key in self.d and gate_key != gate["card"]:
                raise _reject(f"review gate key {gate_key!r} collides with an item key")
        if creator is not None and DONE not in next_targets(creator.next):
            for gate_key, gate in self.gates.items():
                card = gate["card"]
                # Guard: the card may be the entry (creator turn), not in self.d.
                # Treat entry itself as a container (equiv. to card_key in self.inner).
                if card == entry or card not in self.d:
                    parent = entry  # entry is the container; allowed to exit with done
                else:
                    parent = self.d[card]["parent"]
                # A gate inside a multi-step group container (card_key in self.inner) is allowed
                # to exit with done; otherwise the creator must have prefilled next with done.
                if DONE in gate["exits"] and not (parent is not None and parent in self.inner):
                    raise _reject(f"review gate {gate_key!r}: only a next its creator prefilled with done may say done")
        items = [self.build(d, templates) for d in self.d.values()]
        board = task if task is not None else {"entries": []}
        accepted = {i.key: i for i in validate_add(board, items, roles=roles, limits=limits, creator=creator,
                                                   templates=templates, form_defaults=form_defaults)}
        final = tuple(accepted.get(i.key) or bind_form(i, templates, form_defaults) for i in items)
        gates = {k: {n: v for n, v in g.items() if n != "card"} for k, g in self.gates.items()}
        # Persist the relationship for prompts, freeze checks and guide-driven retests.
        # A plain sequence can have no parent and only a next edge.
        edges = _flow_edges(self.d, self.bindings)
        for source in final:
            if not getattr(roles.get(source.role), "freeze_diff", False):
                continue
            for key in sorted(_descendants(edges, source.key)):
                target = roles.get(self.d[key]["role"])
                if getattr(target, "writes", False) and not getattr(target, "freeze_diff", False):
                    self.bindings.setdefault(key, {}).setdefault("frozen_by", []).append(source.key)
        # Containers (multi-step group roots) are not worker roots: they are closed by the
        # harness once all their children finish; exclude them from the activatable entry set.
        roots = tuple(i.key for i in final if not i.staged and i.role is not None
                      and i.key not in self.inner)
        return CompiledFlow(self.flow_id, roots, final, self.bindings, gates)

    def build(self, d: Mapping[str, Any], templates: Any = None) -> Item:
        opts = {k: d[k] for k in _ITEM_OPTIONS if k in d}
        if "refs" in opts:
            opts["refs"] = tuple(dict(r) for r in opts["refs"])
        item = Item(d["key"], role=d["role"], input_prompt=d["input_prompt"], parent=d["parent"],
                    next=d["next"], after=tuple(d["after"]), staged=d["staged"], flow_id=self.flow_id, **opts)
        return self.own_review(item, templates) if d.get("work") else item

    @staticmethod
    def own_review(item: Item, templates: Any) -> Item:
        """A flow work item takes no implicit review: the flow's gate owns review. Other role fields stay."""
        spec = _spec(item)
        if "review" in spec.prefilled():
            raise _reject(f"step {item.key!r}: review is set by a review node, not by the step's own form")
        schema = item_schema(item, templates)
        if schema is None and item.role is not None:
            base = default_template_for(item.role, templates)
            schema = base.fields if base is not None else None
        schema = schema or ()
        off = {f.name: None for f in schema if f.name == "review" and f.type == ROLE and f.phase == "after"}
        return item.with_form(spec.with_values(off)) if off else item

    def activate(self, heads: Sequence[str]) -> None:
        for h in heads:
            self.d[h]["staged"] = False
            self.activate(self.inner.get(h, ()))

    # -- item bookkeeping -------------------------------------------------------------------------------

    def add(self, key: Any, role: Optional[str], prompt: Any, parent: Optional[str], nxt: Any = DONE,
            **opts: Any) -> Dict[str, Any]:
        if not isinstance(key, str) or not key:
            raise _reject(f"item key must be a non-empty string, got {key!r}")
        if key in self.d:
            raise _reject(f"item key {key!r} is used twice in the flow")
        rec = {"key": key, "role": role, "input_prompt": prompt, "parent": parent, "next": nxt, "after": [],
               "staged": True, **opts}
        self.d[key] = rec
        return rec

    def add_next(self, key: str, head: str) -> None:
        cur = self.d[key]["next"]
        if cur in (None, "", DONE):
            self.d[key]["next"] = head
        elif isinstance(cur, list):
            cur.append(head)
        else:
            self.d[key]["next"] = [cur, head]

    @staticmethod
    def ref(p: _Port) -> Dict[str, Any]:
        if p.kind == "all":
            return {"all": [[_Compiler.ref(q) for q in g] for g in p.groups]}
        if p.kind == "stop":
            return {"stop": True}
        return {p.kind: p.key}

    def release(self, p: _Port, head: str) -> None:
        if p.kind == "item":
            self.add_next(p.key, head)
        else:
            exits = self.gates[p.key]["exits"]
            if DONE in exits:
                exits.remove(DONE)
            exits.append(head)
            self.bindings.setdefault(head, {}).setdefault("gates", []).append(p.key)

    def wait(self, p: _Port, head: str) -> None:
        waits = self.d[head]["after"]
        key = p.key if p.kind == "item" else p.card
        if key not in waits:
            waits.append(key)

    def link(self, groups: Sequence[Sequence[_Port]], heads: Sequence[str]) -> None:
        """Every group must succeed; inside a group one port is enough. Plain edges stay ``next``/``after``;
        a join with a conditional group cannot, so it is written as ``bindings[head]["join"]``."""
        groups = [g for g in groups if g]
        if not groups:
            return
        nested = any(p.kind in ("all", "stop") for g in groups for p in g)
        simple = all(len(g) == 1 and g[0].kind == "item" for g in groups)
        for head in heads:
            if len(groups) == 1 and not nested:
                for p in groups[0]:
                    self.release(p, head)
            elif simple:
                self.release(groups[0][0], head)
                for g in groups[1:]:
                    self.wait(g[0], head)
            else:
                self.bindings.setdefault(head, {}).setdefault("join", []).extend(
                    [self.ref(p) for p in g] for g in groups)

    # -- nodes ------------------------------------------------------------------------------------------

    def node(self, node: Any, parent: Optional[str], in_review: bool) -> _Frag:
        if not isinstance(node, Mapping):
            raise _reject(f"a flow node must be a mapping with a type, got {node!r}")
        kind = node.get("type")
        if not isinstance(kind, str):
            raise _reject(f"flow node field 'type' must be one of step, seq, par, review, branch, got {kind!r}")
        handler = {"step": self.step, "seq": self.seq, "par": self.par, "review": self.review,
                   "branch": self.stray_branch}.get(kind)
        if handler is None:
            raise _reject(f"unknown flow node type {kind!r}")
        return handler(node, parent, in_review)

    def step(self, node: Mapping[str, Any], parent: Optional[str], in_review: bool) -> _Frag:
        key = node.get("key")
        for name in node:
            if name not in STEP_FIELDS:
                raise _reject(f"step {key!r}: unknown field {name!r}")
        role = node.get("role")
        if not isinstance(role, str) or not role:
            raise _reject(f"step {key!r} needs a role")
        if "input_prompt" not in node:
            raise _reject(f"step {key!r} needs an input_prompt")
        opts = {k: node[k] for k in _ITEM_OPTIONS if k in node}
        prompt = node["input_prompt"]
        goal, constraints = node.get("goal", ""), node.get("constraints", ())
        if not isinstance(goal, str) or not isinstance(constraints, (list, tuple)) \
                or not all(isinstance(c, str) for c in constraints):
            raise _reject(f"step {key!r}: goal must be text and constraints a list of text")
        if (goal or constraints) and isinstance(prompt, str):
            prompt = legacy_item_prompt(prompt, goal, constraints)
        self.add(key, role, prompt, parent, work=True, **opts)
        if role != HUMAN_ROLE and (self.approve == "all" or (
                self.approve == "writes" and getattr(self.roles.get(role), "writes", False))):
            ak = f"approve-{key}"
            self.add(ak, HUMAN_ROLE, f"Approve {key}", parent, {"yes": key, "no": None},
                     output_form=approval_form(key))
            return _Frag([ak], [[_Port("item", key)]], [key])
        return _Frag([key], [[_Port("item", key)]], [key])

    def check_fields(self, node: Mapping[str, Any], allowed: frozenset, what: str) -> None:
        for name in node:
            if name not in allowed:
                raise _reject(f"{what} {node.get('key')!r}: unknown field {name!r}")
        if "key" in node and (not isinstance(node["key"], str) or not node["key"]):
            raise _reject(f"{what}: field 'key' must be a non-empty string, got {node['key']!r}")

    def seq(self, node: Mapping[str, Any], parent: Optional[str], in_review: bool) -> _Frag:
        self.check_fields(node, SEQ_FIELDS, "seq")
        steps = node.get("steps")
        if not isinstance(steps, list) or not steps:
            raise _reject(f"seq {node.get('key')!r} needs non-empty steps")
        out: Optional[_Frag] = None
        prev_node: Any = None
        for n in steps:
            if isinstance(n, Mapping) and n.get("type") == "branch":
                b = self.branch(n, parent, in_review, prev_node, out)
                out = _Frag(out.heads, b.groups, out.steps + b.steps)
            else:
                frag = self.node(n, parent, in_review)
                if out is None:
                    out = frag
                else:
                    self.link(out.groups, frag.heads)
                    out = _Frag(out.heads, frag.groups, out.steps + frag.steps)
            prev_node = n
        return out  # type: ignore[return-value]

    def par(self, node: Mapping[str, Any], parent: Optional[str], in_review: bool) -> _Frag:
        self.check_fields(node, PAR_FIELDS, "par")
        branches = node.get("branches")
        if not isinstance(branches, list) or not branches:
            raise _reject(f"par {node.get('key')!r} needs non-empty branches")
        frags = [self.node(b, parent, in_review) for b in branches]
        return _Frag([h for f in frags for h in f.heads], [g for f in frags for g in f.groups],
                     [k for f in frags for k in f.steps])

    def stray_branch(self, node: Mapping[str, Any], parent: Optional[str], in_review: bool) -> _Frag:
        raise _reject("a branch (with its 'on' choices) must follow the step it reads from, inside a seq")

    def branch(self, node: Mapping[str, Any], parent: Optional[str], in_review: bool,
               prev_node: Any, prev: Optional[_Frag]) -> _Frag:
        for name in node:
            if name not in ("type", "key", "from", "on", "default"):
                raise _reject(f"branch: unknown field {name!r}")
        src = node.get("from")
        if not isinstance(src, str) or not src:
            raise _reject("branch needs a 'from' step key")
        if not (isinstance(prev_node, Mapping) and prev_node.get("type") == "step" and prev_node.get("key") == src
                and prev is not None):
            raise _reject(f"branch from {src!r}: it must read the step directly before it in the seq")
        choices = node.get("on")
        if not isinstance(choices, Mapping) or not choices:
            raise _reject("branch 'on' must be a non-empty mapping of choice -> flow or null")
        routes: Dict[str, Any] = {}
        entry_sets: Dict[str, List[str]] = {}
        alts: List[_Port] = []
        steps: List[str] = []
        entries = list(choices.items())
        if "default" in node:
            if "default" in choices:
                raise _reject("branch has a choice named 'default' and a default route")
            entries.append(("default", node["default"]))
        for choice, target in entries:
            label = "default" if choice == "default" and "default" in node else f"choice {choice!r}"
            if target is None:
                routes[choice] = None
                continue
            if not isinstance(target, Mapping):
                raise _reject(f"branch {label} (default or on) must be a flow or null, got {target!r}")
            frag = self.node(target, parent, in_review)
            routes[choice] = frag.heads[0]
            if len(frag.heads) > 1:
                entry_sets[choice] = list(frag.heads)
            steps += frag.steps
            groups = [g for g in frag.groups if g]
            alts.append(groups[0][0] if len(groups) == 1 and len(groups[0]) == 1
                        else _Port("all", "", groups=groups))
        self.d[src]["next"] = routes
        if entry_sets:
            self.bindings.setdefault(src, {})["route_entries"] = entry_sets
        return _Frag([], [alts or [_Port("stop", "")]], steps)

    def review(self, node: Mapping[str, Any], parent: Optional[str], in_review: bool) -> _Frag:
        if in_review:
            raise _reject("review cannot be nested inside another review")
        gkey_given = node.get("key")
        if "key" in node and (not isinstance(gkey_given, str) or not gkey_given):
            raise _reject(f"review: field 'key' must be a non-empty string, got {gkey_given!r}")
        for name in node:
            if name not in REVIEW_FIELDS:
                raise _reject(f"review {gkey_given!r}: unknown field {name!r}")
        max_rounds = node.get("max_rounds", DEFAULT_MAX_ROUNDS)
        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
            raise _reject(f"review {gkey_given!r}: max_rounds must be a positive integer, got {max_rounds!r}")
        on_fail = node.get("on_fail", "route_or_last")
        if on_fail not in ON_FAIL:
            raise _reject(f"review {gkey_given!r}: on_fail must be one of {', '.join(ON_FAIL)}, got {on_fail!r}")
        reviewer = node.get("reviewer", REVIEWER_ROLE)
        if not isinstance(reviewer, str) or not reviewer:
            raise _reject(f"review {gkey_given!r}: reviewer must be a role name")
        work = node.get("work")
        if not isinstance(work, Mapping):
            raise _reject(f"review {gkey_given!r} needs a work flow")
        # Full validation first: compile the subtree in a scratch compiler, derive keys from its result.
        scratch = _Compiler(self.flow_id, self.approve)
        scratch.roles = self.roles
        frag = scratch.node(work, None, True)
        if not frag.steps:
            raise _reject(f"review {gkey_given!r} has no step to review")
        single = len(frag.steps) == 1
        card_key = frag.steps[0] if single else (gkey_given or f"{frag.steps[0]}-group")
        gate_key = gkey_given or card_key
        if gate_key in self.gates:
            raise _reject(f"review gate key {gate_key!r} is used twice in the flow")
        if single and "title" in node:
            raise _reject("review title applies only to multi-step groups")
        if not single:
            title = f"Review group {card_key}"
            if "title" in node:
                try:
                    title = validate_title(node["title"], "review group title")
                except ValueError as exc:
                    raise _reject(str(exc)) from exc
            # Give the container the dispatching director's role (the new container-identity
            # model: role in director_roles + has children, identified by flow_id).
            # Falls back to None when no creator is known (e.g. stand-alone compile_flow tests).
            self.add(card_key, self.creator_role, title, parent)
        # Nested reviews are forbidden, so only items and bindings need to move.
        for key, rec in scratch.d.items():
            if key in self.d:
                raise _reject(f"item key {key!r} is used twice in the flow")
            rec["parent"] = parent if single else card_key
            self.d[key] = rec
        self.bindings.update(scratch.bindings)
        heads = frag.heads
        if not single:
            self.inner[card_key] = list(frag.heads)
            for h in frag.heads:
                self.bindings.setdefault(h, {})["enter"] = card_key
            heads = [card_key]
        for p in _leaves(frag.groups):
            if p.kind == "item":
                self.d[p.key]["next"] = None
        targets = list(frag.steps)
        rkey = f"{card_key}/review"
        ropts = {k: node[k] for k in ("model", "max_attempts", "refs") if k in node}
        prompt = node.get("input_prompt") or f"Review {', '.join(targets)}"
        self.add(rkey, reviewer, prompt, card_key, DONE, **ropts)
        self.gates[gate_key] = {"reviewer": rkey, "targets": targets, "scope": "step" if single else "group",
                                "max_rounds": max_rounds, "on_fail": on_fail, "exits": [DONE], "card": card_key}
        self.bindings[rkey] = {"when": "work_done", "gate": gate_key, "targets": list(targets)}
        return _Frag(heads, [[_Port("gate", gate_key, card_key)]], list(frag.steps))
