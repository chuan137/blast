"""Task bookmarks: ``tasks/<T>/bookmarks.json`` = ``{"v":1,"turns":{"<turn_id>":{"ts":...}}}``.

A turn id is ``buddy:<b-id>`` (a ``buddy.jsonl`` turn), ``answer:<b-id>`` (only the reply) or ``planner:<item key>`` (a board item). Records of
turns that no longer exist (a cleared Buddy thread) stay in the file but are not listed or counted."""
from __future__ import annotations
import fcntl
import json
import os
import time
from typing import Any, Dict, List, Tuple

from ..setup.projects import Project
from . import buddy

BOOKMARKS_FILE = "bookmarks.json"
KINDS = ("buddy", "answer", "planner")


def bookmarks_file(project: Project, task: str):
    return project.task_dir(task) / BOOKMARKS_FILE


def valid_turn_id(turn_id: Any) -> bool:
    kind, _, ref = str(turn_id or "").partition(":")
    return kind in KINDS and bool(ref)


def _read(path) -> Dict[str, Any]:
    """The stored turns; ``{}`` only when the file does not exist. An unreadable or corrupt file raises,
    so a write never replaces records it could not read."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(text)
    turns = data.get("turns") if isinstance(data, dict) else None
    if not isinstance(turns, dict):
        raise ValueError(f"{path.name}: no turns table")
    return turns


def set_bookmark(project: Project, task: str, turn_id: str, on: bool) -> bool:
    """Bookmark (``on``) or unbookmark a turn; repeating either is quiet. Returns the new state."""
    path = bookmarks_file(project, task)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(BOOKMARKS_FILE + ".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        turns = _read(path)
        if on:
            turns.setdefault(turn_id, {"ts": time.time()})
        else:
            turns.pop(turn_id, None)
        tmp = path.with_name(BOOKMARKS_FILE + ".tmp")
        tmp.write_text(json.dumps({"v": 1, "turns": turns}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    return bool(on)


def _item_keys(project: Project, task: str) -> set:
    keys = set()
    try:
        lines = project.board_file(task).read_text(encoding="utf-8").splitlines()
    except OSError:
        return keys
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("key"):
            keys.add(str(r["key"]))
    return keys


def list_bookmarks(project: Project, task: str) -> List[str]:
    """The bookmarked turns that still exist, oldest bookmark first."""
    return [row["turn"] for row in _rows(project, task)]


def project_bookmarks(project: Project) -> List[dict]:
    """Newest first across tasks, including closed tasks and branch conversations."""
    rows = (row for path in project.tasks_dir.glob(f"t*/{BOOKMARKS_FILE}")
            for row in _rows(project, path.parent.name))
    return sorted(rows, key=lambda row: row["ts"], reverse=True)


def _rows(project: Project, task: str) -> List[dict]:
    try:
        turns = _read(bookmarks_file(project, task))
    except (OSError, ValueError):
        return []  # reading only: show none, the file stays as it is
    if not turns:
        return []
    chats = {str(t.get("id")): t for t in buddy.buddy_turns(project, task)}
    items = _item_keys(project, task) if any(k.startswith("planner:") for k in turns) else set()
    out = []
    for tid, meta in turns.items():
        kind, _, ref = tid.partition(":")
        row = {"task": task, "turn": tid, "ts": meta.get("ts", 0) if isinstance(meta, dict) else 0}
        if kind in ("buddy", "answer") and ref in chats:
            chat = chats[ref]
            if kind == "answer" and not chat.get("answer"):
                continue
            row.update(answer=chat.get("answer"), anchor=chat.get("anchor_item"))
            if kind == "buddy":
                row["question"] = chat.get("question")
        elif kind != "planner" or ref not in items:
            continue
        out.append(row)
    return sorted(out, key=lambda row: row["ts"])


def signature(project: Project) -> Tuple[Any, ...]:
    """Changes when any task's bookmarks do (the dashboard's live stream)."""
    out = []
    for f in sorted(project.tasks_dir.glob(f"t*/{BOOKMARKS_FILE}")):
        try:
            st = f.stat()
        except OSError:
            continue
        out.append((f.parent.name, st.st_mtime_ns, st.st_size))
    return tuple(out)
