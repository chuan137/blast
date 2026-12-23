"""state — item state machine (fold, stored_state, transitions, Replay)."""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..common import ITEM_UPDATED
from .model import (
    ITEM, ITEM_ACTIONS, _YIELDING_CAUSES,
    AGENT_STARTED, AGENT_FINISHED, REPORT, BLOCKED, HUMAN_REPLY, RETRY, DROP, YIELD,
    WAKE, DELEGATE, FLOW_LOOP,
    STAGED, OPEN, RUNNING, BLOCKED_STATE, DONE, DROPPED, STATE_FIELDS,
    DIRECTOR_ROLES, HUMAN_ROLE,
    Item, ItemFields, Entries,
)
from .predicates import _num, is_comment_run, is_infra_failure


def _merge(item: ItemFields, changes: Mapping[str, Any]) -> None:
    for k, v in changes.items():
        if v is None:
            item.pop(k, None)
        else:
            item[k] = v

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
            raise Exception(f"item {key!r}{msg}")  # ItemRejected imported below to avoid re-import


def next_state(item: Optional[Mapping[str, Any]], event: Mapping[str, Any],
               started: Optional[Mapping[str, Any]] = None, *, guard: bool = True,
               director_roles: Iterable[str] = DIRECTOR_ROLES) -> Dict[str, Any]:
    """Transition table: return changed ``STATE_FIELDS`` on ``item`` caused by ``event``."""
    from .model import ItemRejected
    act, rid = event.get("action"), event.get("id")
    if act == ITEM:
        return {"state": stored_state(Item.from_record(event).to_fields()), "attempts": 0, "turns": 0, "cost_usd": 0.0}
    cur: ItemFields = dict(item or {})
    if guard:
        try:
            _refuse(cur, event, cur.get("state") or stored_state(cur), director_roles=director_roles)
        except Exception as e:
            raise ItemRejected(str(e)) from e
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
