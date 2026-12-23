"""Runtime advance of declarative flows: bindings, review gates, rework and retest rounds.

Pure functions over task entries. ``flow_ir`` compiles a flow into items; this module decides what
happens next. It reads ``items``; ``items`` never imports it.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .items import (
    BLOCKED_STATE, DONE, DROPPED, GATE_ENDED, GATE_RELEASED, RETRY, STAGED, Entries, ItemFields, ItemRejected,
    _activators, _changed_runs, _rfind, diff_versions, flow_bindings, flow_controlled, flow_gates, folded,
    route_targets, step_gits, stored_state, unreachable_staged,
)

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
