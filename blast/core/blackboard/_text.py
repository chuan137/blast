"""Module-level pure text/formatting functions for the blackboard subsystem."""
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import flow_ir
from ..common import AGENT_FINISHED, AGENT_STARTED, EVENT, ITEM_UPDATED, TASK_CREATED, TASK_UPDATED, SUMMARY_MAX_CHARS
from ..common import summary_of, summary_text, summary_title, validate_summary
from ..items import HUMAN_ROLE, Item
from ._types import _ITEM_TOKEN, _REF_TOKEN, _SENTENCE_END, Summary


def _reply_refs(text: str, items: Mapping[str, Item]) -> List[str]:
    """The tokens of a reply's text, in order of appearance, without repeats: ``@KEY`` for each
    item of the task named (trailing ``.`` / ``-`` of the token dropped), ``REF`` for each ``[[REF]]``."""
    found: List[Tuple[int, str]] = []
    for m in _ITEM_TOKEN.finditer(text):
        key = m.group(1).rstrip(".-")
        if key in items:
            found.append((m.start(), "@" + key))
    for m in _REF_TOKEN.finditer(text):
        if m.group(1).strip():
            found.append((m.start(), m.group(1).strip()))
    out: List[str] = []
    for _, r in sorted(found):
        if r not in out:
            out.append(r)
    return out


def _require_summary(summary: Optional[Summary]) -> Dict[str, Any]:
    """A summary to write: a ``{"title", "points"}`` object validated as it is, or the code's own text
    split into one (``summary_of``: line 1 the title, the other lines points)."""
    if isinstance(summary, Mapping):
        return validate_summary(summary)
    text = (summary or "").strip()
    if not text:
        raise ValueError("summary is required: a one-line title, and points for the details")
    return validate_summary(summary_of(text))


def _require_reason(reason: Optional[str]) -> str:
    """An event's ``reason``: plain text, at most SUMMARY_MAX_CHARS."""
    text = (reason or "").strip()
    if len(text) > SUMMARY_MAX_CHARS:
        raise ValueError(f"reason is {len(text)} chars (max {SUMMARY_MAX_CHARS})")
    return text


def normalize_tags(tags: Optional[List[str]]) -> List[str]:
    """Lowercase, strip and de-duplicate tags, keeping their order. Rejects empty
    tags and tags containing commas (comma-separated input is split by the CLI)."""
    out: List[str] = []
    for raw in tags or []:
        if not isinstance(raw, str):
            raise ValueError(f"tag must be a string, got {raw!r}")
        tag = raw.strip().lower()
        if not tag:
            raise ValueError("tag must be non-empty")
        if "," in tag:
            raise ValueError(f"tag {raw!r} must not contain a comma")
        if tag not in out:
            out.append(tag)
    return out


def apply_tag_change(tags: List[str], add: Optional[List[str]] = None,
                     remove: Optional[List[str]] = None) -> List[str]:
    """Tags after adding and removing some: removals first, then additions, both idempotent.
    ``blast set --tag`` records the result as a TASK_UPDATED event's new ``tags``."""
    gone = set(remove or [])
    out = [t for t in tags if t not in gone]
    return out + [t for t in (add or []) if t not in out]


def _fmt_change(field: str, value: Any) -> str:
    if isinstance(value, list):
        return f"{field}=[{', '.join(str(v) for v in value)}]"
    return f"{field}={value}"


def event_text(rec: Dict[str, Any]) -> str:
    """One line describing an event (events carry fields, not a summary)."""
    act = rec.get("action")
    if act == TASK_CREATED:
        text = f"created: {rec.get('title') or rec.get('task')}"
        if rec.get("tags"):
            text += f" [{', '.join(rec['tags'])}]"
        return text
    if act == TASK_UPDATED:
        changes = rec.get("changes") or {}
        text = "updated: " + ", ".join(_fmt_change(k, v) for k, v in changes.items())
        return text + (f" ({rec['reason']})" if rec.get("reason") else "")
    if act == AGENT_STARTED:
        if rec.get("external"):
            return f"{rec['author']} claimed item {rec['item']} as {rec['role']}"
        text = f"{rec.get('role')} run started (pid {rec.get('pid')}"
        text += f", item {rec['item']}" if rec.get("item") else ""
        return text + (f", {rec['model']}" if rec.get("model") else "") + ")"
    if act == "CLAIM_RENEWED":
        return f"renewed claim {rec['started']} until {rec['expires_at']}"
    if act == AGENT_FINISHED:
        text = f"{rec.get('role')} run {rec.get('started')} finished: {rec.get('outcome')}"
        cost = rec.get("cost_usd")
        return text + (f" (${cost:.4f})" if isinstance(cost, (int, float)) and not isinstance(cost, bool) else "")
    if act == ITEM_UPDATED:
        return f"item {rec.get('item')}: " + ", ".join(_fmt_change(k, v) for k, v in (rec.get("changes") or {}).items())
    return str(act or "")


def entry_text(rec: Dict[str, Any]) -> str:
    """The record's full text: a message's ``summary`` (its title, then its points as a list), an ITEM's
    headline, or an event's one-line description."""
    if rec.get("kind") == EVENT:
        return event_text(rec)
    if rec.get("action") == "ITEM":
        return Item.from_record(rec).title
    return summary_text(rec.get("summary"))


def headline(text: Any) -> str:
    """A summary's title; for text, its first line, or its first sentence when it is a single line."""
    if isinstance(text, Mapping):
        return summary_title(text)
    text = (text or "").strip()
    first = text.split("\n", 1)[0].strip().lstrip("#").strip()
    m = _SENTENCE_END.search(first)
    return first[: m.end()] if m and "\n" not in text else first


def mount_approval(it: Item) -> List[Item]:
    """``it`` held back for a person (the task's ``approve`` setting; docs/design/work-item-forms.md §3.4):
    the item itself, staged, and the ``human`` approval item ``approve-<key>`` beside it, which waits for
    what ``it`` waits for and whose ``next`` is ``{yes: <it>, no: empty}``. Answering ``yes`` activates
    ``it``; ``no`` leaves the route without a successor, which wakes the planner."""
    ask = Item(key=f"approve-{it.key}", input_prompt=f"Approve {it.key}: {it.title}", role=HUMAN_ROLE,
               after=it.after, parent=it.parent, by=it.by, under=it.under, group=it.group,
               next={"yes": it.key, "no": None},
               output_form=flow_ir.approval_form(it.key))
    return [replace(it, staged=True), ask]


def _as_next(chosen: Any) -> Optional[List[str]]:
    """A stored ``next_chosen`` as a REPORT writes it."""
    if not chosen:
        return None
    return [chosen] if isinstance(chosen, str) else list(chosen)
