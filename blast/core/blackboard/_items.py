"""Item state query pure functions extracted from BlackboardMixin."""
import hmac
import os
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .. import delegation, transfer
from ..items import (
    DONE as DONE_KEY, DIRECTOR_ROLES, GATE_ENDED, HUMAN_ROLE, ITEM, Item, ItemRejected,
    WAKE, directors_of, flow_gates, folded, is_director_item, items_of,
    board as items_board, stored_state,
    consecutive_auto_wakes, dependants, is_guide_item, item_state,
    open_reply, OPEN, RUNNING, STAGED, DROPPED,
)
from .. import gittree
from ..runs import claim_digest, pair_runs
from ..flow_run import gate_drop, gate_of
from ...setup.settings import RUN_CLOSED, RUN_DRAFT


def run_state(t: Dict[str, Any]) -> str:
    """Whether the task runs now: the settings file's ``run``; a task without one is a draft."""
    return t.get("run") or RUN_DRAFT


def _superseded(state: Mapping[str, Any], task: Mapping[str, Any], item: Mapping[str, Any]):
    """A delegated result can only settle work under the decision it started with."""
    if item.get("delegated_for") and item.get("run"):
        start = state["entries"].get(item["run"]) or {}
        if "ruling_id" in start and start["ruling_id"] != transfer.project(task)[item["key"]]["ruling_id"]:
            return {"started": start["id"], "ruling_id": start["ruling_id"]}
    gate = next((g for g in flow_gates(task["entries"]) if g["reviewer"] == item.get("key")), None)
    if gate and item.get("run"):
        start = state["entries"].get(item["run"]) or {}
        ruling = transfer.project(task)[item["key"]]["ruling_id"]
        if "gate_rounds" in start and (start["gate_rounds"], start.get("ruling_id")) != (gate["rounds"], ruling):
            return {"started": start["id"], "ruling_id": start.get("ruling_id")}
    return None


def _tree_of(t: Mapping[str, Any], key: str) -> Optional[str]:
    """The working tree item ``key`` runs in now, read by the engine (lock 3), or None."""
    _, started = delegation.run_start(t["entries"], key)
    cwd = (started or {}).get("cwd")
    return gittree.tree(cwd) if cwd and os.path.isdir(cwd) else None


def _completion(t: Mapping[str, Any], key: str) -> Dict[str, Any]:
    """How item ``key``, waiting on a delegate with nothing pending left, completes: the settle
    entry's ``result`` / ``next`` / ``activates`` from the REPORT it waits with; ``release`` when
    a person's message it has not read is to be answered first."""
    items = folded(t)
    cur = items[key]
    if open_reply(t, key, pending_only=True) is not None:
        return {"release": True}
    rec = next(r for r in t["entries"] if r.get("id") == cur["delegating"])
    if rec.get("action") != "REPORT":
        return {"release": True}  # a phase: before delegate settled: the item's first run goes on
    nxt = rec.get("next")
    activates = [] if rec.get("followup") else [
        k for k in nxt or () if k in items and stored_state(items[k]) == STAGED]
    return {"result": cur["delegating"], "next": nxt, **({"activates": activates} if activates else {})}


def _item_of(t: Dict[str, Any], key: str) -> Item:
    it = items_of(t["entries"]).get(key) if isinstance(key, str) else None
    if it is None:
        raise ItemRejected(f"task {t['task']!r} has no item {key!r}")
    return it


def _keys(keys: Optional[Iterable[str]], what: str) -> List[str]:
    """Item keys as a de-duplicated list, in the order given."""
    if isinstance(keys, str):
        keys = [keys]
    out: List[str] = []
    for k in keys or ():
        if not isinstance(k, str) or not k:
            raise ItemRejected(f"{what}: item keys must be non-empty strings, got {k!r}")
        if k not in out:
            out.append(k)
    return out


def _as_items(items: Optional[Iterable[Union[Item, Mapping[str, Any]]]]) -> List[Item]:
    out: List[Item] = []
    for it in items or ():
        if isinstance(it, Item):
            out.append(it)
        elif isinstance(it, Mapping):
            out.append(Item.from_record(it))
        else:
            raise ItemRejected(f"an item must be an object with key, input_prompt and role, got {it!r}")
    return out


def _batch_of(t: Mapping[str, Any], records: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """The batch id of a write that changes flow state, so every reader sees it whole or not at
    all (declarative-flows.md §3.1); None for any other write."""
    if len(records) < 2:
        return None
    members = {r.get("key") for r in t["entries"] if r.get("action") == ITEM and r.get("flow_id")}
    touched = any(r.get("action") in ("FLOW", "FLOW_LOOP") or r.get("item") in members
                  or members.intersection(r.get("keys") or ()) for r in records)
    return records[0]["id"] if touched else None


def _drop_set(t: Dict[str, Any], keys: Iterable[str]) -> List[str]:
    """``keys`` and their dependants that are neither done nor dropped yet, in board order."""
    named = set(keys)
    if not named:
        return []
    named |= dependants(t, named)
    every = folded(t)  # the guide requests of a dropped item go with it (nobody is left to answer for)
    named |= {k for k, it in every.items() if it.get("parent") in named and is_guide_item(every, it)}
    named |= {k for k, it in folded(t).items() if (it.get("delegated_for") or {}).get("item") in named}
    return [k for k in items_of(t["entries"])
            if k in named and item_state(t, k) not in ("done", "dropped")]


def _check_run(t: Mapping[str, Any], key: str, agent_run: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """An agent's write (``agent_run``: its ``run_id`` and ``item`` from the environment; None
    for a person or the harness) may only touch the item of its own unfinished run
    (docs/design/form-role-fields.md §3.2, lock 2). Without a ``run_id``, ``item`` must be
    ``key`` and ``key`` must have an unfinished run. An external claim always requires
    its run id and credential, even for an otherwise unbound write. Return that claim
    to the caller for terminal processing."""
    live = [r["started"] for r in pair_runs(t["entries"], item=key) if r["finished"] is None]
    run_id = (agent_run or {}).get("run_id")
    token = (agent_run or {}).get("claim_token")
    claim = next((s for s in live if s.get("external")), None)
    if claim or token:
        if not claim or run_id != claim["id"] or not token or not hmac.compare_digest(
                claim_digest(token), claim["claim_digest"]):
            raise ItemRejected(f"item {key!r} requires its active claim credential")
        if time.time() >= claim["expires_at"]:
            raise ItemRejected(f"claim for item {key!r} expired")
        return claim
    if agent_run is None:
        return None
    if run_id:
        ok = any(s.get("id") == run_id for s in live)
    else:
        ok = agent_run.get("item") == key and bool(live)
    if not ok:
        raise ItemRejected(f"item {key!r} is not the item of your active run: an agent run writes "
                           f"only for its own item ($BLAST_ITEM)")
    return None


def _claimed(t: Dict[str, Any], item: str) -> bool:
    return any(r["started"].get("external") and not r["finished"]
               for r in pair_runs(t["entries"], item=item))


def _close_spec(close: Union[None, str, Mapping[str, Any]],
                summary: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any], Any]]:
    """(outcome, summary, learnings) of a director's ``close``: an outcome, or an object with
    ``outcome`` and optional ``summary`` (default: the report's) and ``learnings``."""
    from ..items import CLOSED
    from ._text import _require_summary

    if close is None:
        return None
    spec: Mapping[str, Any] = {"outcome": close} if isinstance(close, str) else close
    if not isinstance(spec, Mapping):
        raise ItemRejected(f"close must be a string outcome or an object, got {close!r}")
    st = str(spec.get("outcome") or "").upper()
    if st not in CLOSED:
        raise ItemRejected(f"close outcome must be one of {CLOSED}, got {spec.get('outcome')!r}")
    text = spec.get("summary")
    return st, (_require_summary(text) if text else summary), spec.get("learnings")


def _check_review_retry(items: Mapping[str, Any], key: str, *, human: bool = False, note: str = "") -> None:
    item = items[key]
    served = (item.get("delegated_for") or {}).get("item")
    if served and (items.get(served) or {}).get("review_state") == "human":
        raise ItemRejected(f"item {key!r}: retry the blocked parent {served!r} with --note")
    if item.get("review_state") == "human" and not (human and note.strip()):
        raise ItemRejected(f"item {item['key']!r}: final review allowance spent, "
                           "only a person can retry with a non-empty --note")


def _asked_since_wake(t: Dict[str, Any], key: str) -> bool:
    """Director item ``key`` yielded a ``human`` ask card since its last WAKE and the person settled
    it (done): what lets a woken turn close the task RESOLVED (interactive-planner.md §3.2)."""
    entries = t["entries"]
    since = next((i for i in range(len(entries) - 1, -1, -1)
                  if entries[i].get("action") == WAKE and entries[i].get("item") == key), -1)
    items = folded(t)
    for r in entries[since + 1:]:
        if r.get("action") != "YIELD" or r.get("item") != key:
            continue
        for child in r.get("children") or ():
            it = items.get(child) or {}
            if it.get("role") == HUMAN_ROLE and stored_state(it) == DONE_KEY and not it.get("declined"):
                return True
    return False


def _siblings_active(t: Dict[str, Any], key: str, role: str = "") -> bool:
    """Some worker item other than director ``key`` is still running, ready or waiting (a person's
    card included): the task goes on without the director's next step."""
    b = items_board(t, ())  # an item with an open run reads running from its stored state
    return any(b.state(k) in ("running", "ready", "waiting") for k, it in b.items.items()
               if k != key and it.get("role") and not is_director_item(it, directors_of(t, role)))


def _check_director_report(t: Dict[str, Any], item: Item, batch: List[Item], drop: List[str],
                            retry: List[str], closing: Optional[Tuple[str, str, Any]],
                            roles: Mapping[str, Any], answering_guides: bool = False) -> List[str]:
    """The rules of a director's REPORT (docs/design/work-items.md, Director output).
    Returns the keys its DROP names: ``drop`` and ordinary blocked items not in
    ``retry``, with their dependants. Review decisions wait for explicit action."""
    from ..items import RoleTraits
    key = item.key
    cur = folded(t).get(key) or {}
    # a reply turn (a person's message the run answers, not one queued behind it) may only
    # discuss; a turn the harness woke must move the task (interactive-planner.md §3.2)
    wake = cur.get("wake") or item.why or {}
    answering = wake.get("kind") == "message" or (bool(cur.get("reply")) and not cur.get("queued"))
    final = item.final or cur.get("final")
    if closing and not final:
        view = items_board(t, director_roles=directors_of(t, *(r for r, tr in roles.items() if tr.directs)))
        pending = [k for k in view.director_queue if k != key]
        if cur.get("queued"):
            pending.append(key)
        if pending:
            raise ItemRejected(f"cannot close with queued instructions: {', '.join(pending)}. "
                               "Report without closing and let the queue continue.")
    # a woken turn may hold (a summary-only REPORT) while other work still runs, or answer a
    # person's reply in a thread (docs/design/branch-routing-and-waterfall.md §3.3B, §3.3C)
    # a drained / stuck wake may also end waiting: a text-only REPORT with nothing new to add; the task
    # stays running and the planner is not woken again until new input arrives (t94)
    holding = bool(wake) and (wake.get("kind") in ("thread_reply", "drained", "stuck")
                              or _siblings_active(t, key, item.role))
    if not (batch or retry or closing or answering or holding or answering_guides):
        raise ItemRejected(f"the report of director item {key!r} must carry items, retry or close "
                           f"(a text-only report answers a person's message only, or holds while "
                           f"other items still run, or waits after a drained / stuck wake)")
    if (closing and closing[0] == "RESOLVED" and wake and not answering
            and not _asked_since_wake(t, key)):
        raise ItemRejected(
            f"director item {key!r} was woken by the harness, not asked by a person: it may not close "
            f"the task RESOLVED on its own. Yield a `blast bb ask` card so the person confirms closing "
            f"(then close once it is answered), or add the next step; a task whose routes all reach "
            f"done waits for the person by itself")
    if (item.final or cur.get("final")) and not closing:
        raise ItemRejected(f"item {key!r} is final: its report must close the task")
    if closing and (batch or retry):
        raise ItemRejected("a report that closes the task may not add or retry items")
    # Flow-synthesized group containers (inner review groups) carry the creator's director
    # role (flow_id set + children in batch); they are compiled by flow_ir and allowed.
    flow_container_keys_in_batch = {
        it.key for it in batch
        if it.flow_id and (roles.get(it.role) or RoleTraits()).directs
        and any(c.parent == it.key for c in batch)
    }
    for it in batch:
        traits = roles.get(it.role)
        if traits is not None and traits.directs and it.key not in flow_container_keys_in_batch:
            raise ItemRejected(f"item {it.key!r}: a director may not emit an item with director role "
                               f"{it.role!r}; the task handler adds the next director when the task is idle")
    status = items_board(t, director_roles=directors_of(t, item.role))
    states = {k: status.state(k) for k in status.items}
    gates = [g for g in flow_gates(t["entries"]) if g["stage"] not in GATE_ENDED]
    for k in retry:
        if k not in states:
            raise ItemRejected(f"retry: task has no item {k!r}")
        gate = gate_of([g for g in gates if g["review_state"] == "planner" and g["stage"] == "stopped"], k)
        if gate and k in gate["targets"] and states[k] != "blocked":
            _check_review_retry(status.items, gate["card"])
            continue
        if states[k] != "blocked":
            raise ItemRejected(f"retry: item {k!r} is {states[k]}, not blocked")
        _check_review_retry(status.items, k)
    for k in drop:
        if k not in states:
            raise ItemRejected(f"drop: task has no item {k!r}")
        if states[k] == "done":
            raise ItemRejected(f"drop: item {k!r} is done and cannot be dropped")
        if k == key:
            raise ItemRejected(f"drop: item {k!r} is the item reporting")
    drop = gate_drop(t, drop) if drop else drop
    both = [k for k in retry if k in drop]
    if both:
        raise ItemRejected(f"item(s) {', '.join(both)} both retried and dropped")
    # A director answering another branch cannot implicitly discard a pending review.
    awaiting = [k for k, s in states.items() if s == "blocked" and status.items[k].get("review_state")]
    protected = {k for k, it in status.items.items() if
                 (it.get("delegated_for") or {}).get("item") in awaiting}
    members = {k for g in gates for k in (g["card"], *g["targets"], g["reviewer"])}
    blocked = [k for k, s in states.items() if s == "blocked" and k != key and k not in retry
               and k not in awaiting and k not in protected and (k not in members or k in drop)]
    names = _drop_set(t, blocked + drop)
    if protected.intersection(names):
        raise ItemRejected("cannot waive a blocked final review")
    if closing and closing[0] == "RESOLVED" and awaiting:
        raise ItemRejected(f"cannot resolve with blocked reviews: {', '.join(awaiting)}")
    for k in awaiting:
        if k in names and status.items[k]["review_state"] == "human":
            raise ItemRejected(f"item {k!r}: a person must decide after the final review")
    clash = [k for k in names if k in retry or k == key]
    if clash:
        raise ItemRejected(f"item(s) {', '.join(clash)} depend on an item this report drops; retry "
                           f"that item too, or drop them as well")
    return names
