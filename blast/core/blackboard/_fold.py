"""Board state folding: record creation, compaction, state application."""
from typing import Any, Dict, IO, List, Optional

from ..common import (
    AGENT_STARTED, EVENT, ITEM_UPDATED, MSG,
    TASK_CREATED, TASK_CREATED_OPTIONAL, TASK_UPDATED,
    apply_task_changes, batch_lines, compact_record, new_record,
    next_record_id, task_label, write_locked, write_locked_many,
)
from ...setup.settings import RUN_DRAFT, RUN_CLOSED
from ._text import entry_text


def _next_id(state: Dict[str, Any], task: str, kind: str) -> str:
    """The id for the next ``kind`` record of ``task``: tN.<k> for a message, tN#<k> for
    an event. Callers hold the board's LOCK_EX, so two writers never take the same id."""
    t = state["tasks"][task]
    taken = t["entries"] + t["patches"] if kind == EVENT else t["entries"]  # patches are events too
    rid = next_record_id(task_label(task), taken, kind)
    if rid in state["entries"]:
        raise ValueError(f"record id {rid!r} already exists")
    return rid


def _msg(state: Dict[str, Any], task: str, action: str, **fields: Any) -> Dict[str, Any]:
    """A new message record of ``task`` with its id assigned (not yet written)."""
    return new_record(MSG, action, _next_id(state, task, MSG), task, **fields)


def _event(state: Dict[str, Any], task: str, action: str, **fields: Any) -> Dict[str, Any]:
    """A new event record of ``task`` with its id assigned (not yet written)."""
    return new_record(EVENT, action, _next_id(state, task, EVENT), task, **fields)


def _compact(state: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
    """``entry`` as the board stores it (compact_record): ``state`` keeps the whole record."""
    return compact_record(entry, state["entries"].get(entry.get("started")) if entry.get("started") else None)


def _new_task_state(rec: Dict[str, Any]) -> Dict[str, Any]:
    tid = rec["task"]
    return {
        "task": tid,
        "created_id": rec.get("id"),
        "title": rec.get("title", tid),
        "goal": rec.get("goal") or "",
        "constraints": list(rec.get("constraints") or []),
        "refs": list(rec.get("refs") or []),
        "summary": rec.get("summary"),  # what a carried task says is done and pending, or None
        "tags": list(rec.get("tags") or []),
        "links": [],
        "approve": rec.get("approve") or TASK_CREATED_OPTIONAL[TASK_CREATED]["approve"],
        "flow": rec.get("flow") or TASK_CREATED_OPTIONAL[TASK_CREATED]["flow"],
        "worktree": bool(rec.get("worktree", TASK_CREATED_OPTIONAL[TASK_CREATED]["worktree"])),
        "run": RUN_DRAFT,  # the settings file decides (apply_settings)
        "outcome": None,
        "max_cost_usd": None,  # the settings file's (apply_settings)
        "max_attempts": None,  # the file's: runs per item, over each item's own
        "director": None,  # set by the settings file: "planner" directs the task
        "models": {},  # the file's: role -> model, under an item's own
        "merge": None,  # set by TASK_UPDATED: {"commit", "from", "base", "branch"} once the branch is merged
        "latest_checkpoint": None,
        "chosen_idea_id": None,
        "conclusion": None,
        "learning_ids": [],
        "entries": [],
        "messages": [],
        "events": [],
        "patches": [],
        "resolve_count": 0,
    }


def _fold_event(t: Dict[str, Any], rec: Dict[str, Any]) -> None:
    """Apply an event to task state ``t``. Only TASK_UPDATED changes it: its new field
    values replace the old ones."""
    if rec.get("action") != TASK_UPDATED:
        return
    apply_task_changes(t, rec.get("changes") or {})


def _fold_message(t: Dict[str, Any], rec: Dict[str, Any]) -> None:
    """Apply a message to task state ``t``: the latest checkpoint and the conclusion (the state
    itself, ``run`` and ``outcome``, is the settings file's)."""
    action = rec.get("action")
    if action == "CHECKPOINT":
        t["latest_checkpoint"] = rec
    elif action == "RESOLVE_TASK":
        t["conclusion"] = entry_text(rec)
        t["chosen_idea_id"] = rec.get("chosen_idea_id")
        t["learning_ids"] = list(rec.get("learning_ids") or [])
        t["resolve_count"] = t.get("resolve_count", 0) + 1


def _apply(state: Dict[str, Any], entry: Dict[str, Any]) -> None:
    """Fold a record about to be written into ``state``, so later checks (and ids) in
    the same locked write see it."""
    t = state["tasks"].get(entry.get("task"))
    if t is not None and entry.get("action") == ITEM_UPDATED:
        t["patches"].append(entry)
    elif t is not None:
        t["entries"].append(entry)
        if entry.get("kind") == EVENT:
            t["events"].append(entry)
        else:
            t["messages"].append(entry)
            if entry.get("action") == "RESOLVE_TASK":
                t["run"], t["outcome"] = RUN_CLOSED, entry["outcome"]
    state["entries"][entry["id"]] = entry


def _commit(f: IO[str], state: Dict[str, Any], entry: Dict[str, Any]) -> None:
    """Append ``entry`` (the caller holds LOCK_EX)."""
    write_locked(f, _compact(state, entry))


def _commit_many(f: IO[str], state: Dict[str, Any], entries: List[Dict[str, Any]],
                 batch: Optional[str] = None) -> None:
    """Append several records in one locked write; with ``batch`` (its id), as one atomic batch."""
    lines = [_compact(state, e) for e in entries]
    write_locked_many(f, batch_lines(batch, lines) if batch else lines)
