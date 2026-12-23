"""threads — board reading, replies, and comment threads."""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set

from ..forms import Field
from ..runs import pair_runs
from .model import (
    ITEM, AGENT_STARTED, AGENT_FINISHED, REPORT, BLOCKED, HUMAN_REPLY, RETRY, DROP, YIELD,
    DONE, HUMAN_ROLE, EARLIER_REPLIES, Item, Entries,
)
from .predicates import (
    _rfind, is_infra_failure, is_comment_run, items_of, director_keys, is_guide_item,
)
from ..common import summary_text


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
    from .state import folded  # local import to avoid circular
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
    from .state import folded  # local import to avoid circular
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

def observed_cursor(entries: Sequence[Mapping[str, Any]], role: str) -> int:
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
    from .state import folded, stored_state, OPEN  # local import to avoid circular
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
    from .state import folded, waits_how  # local import to avoid circular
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
    from .state import folded, waits_how  # local import to avoid circular
    from .forms import _safe_schema  # local import to avoid circular
    entries = task.get("entries") or ()
    items = items_of(entries)
    it = items[key]
    under = next((r for r in entries if it.under and r.get("id") == it.under), {})
    by = it.by if it.role == HUMAN_ROLE and it.by in items else None
    rep_i = _rfind(entries, lambda r: r.get("action") == REPORT and r.get("item") == key)
    report = entries[rep_i] if rep_i >= 0 else {}
    from ..runs import COMMENT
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
    from .forms import _safe_schema  # local import to avoid circular
    from ..forms import locked_inputs, apply_form_defaults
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
