"""Project meetings. The room log orders events and serializes member cursors.

room.json holds the immutable brief. events.jsonl owns lifecycle, membership,
task links and minutes. members.json stores only cursors and presence.
"""
from __future__ import annotations

import fcntl
import json
import logging
import re
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from .chat import NAME, ONLINE_SECONDS, _identity
from ..core.common import iter_records, write_locked
from ..setup.projects import Project

ROOM = r"r[1-9][0-9]*"
TRANSITIONS = {
    "start": ({"draft"}, "live"),
    "pause": ({"live"}, "paused"),
    "resume": ({"paused"}, "live"),
    "close": ({"draft", "live", "paused"}, "closed"),
}


def _root(project: Project) -> Path:
    root = project.dir / "rooms"
    if root.is_symlink():
        raise ValueError("invalid rooms directory")
    return root


def directory(project: Project, room: str) -> Path:
    if not isinstance(room, str) or not re.fullmatch(ROOM, room):
        raise ValueError("a room id is r<n>, e.g. r1")
    path = _root(project) / room
    if path.is_symlink() or not (path / "room.json").is_file():
        raise ValueError(f"unknown room {room}")
    for child in ("room.json", "events.jsonl", "members.json", "refs"):
        if (path / child).is_symlink():
            raise ValueError(f"unsafe room path: {child}")
    return path


def _check_task(project: Project, task: str):
    board = project.board_file(task)
    if not board.is_file() or board.is_symlink() or board.parent.is_symlink():
        raise ValueError(f"unknown task {task!r} in project {project.id}")


def _replace(path: Path, text: str):
    # Writers hold the room lock. Never follow a stale temporary symlink.
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.unlink(missing_ok=True)
    with temp.open("x", encoding="utf-8") as file:
        file.write(text)
    temp.replace(path)


def create(project: Project, title: str, *, purpose: str = "", tasks: Iterable[str] = (),
           author: str = "human", draft: bool = False) -> dict:
    if not isinstance(title, str) or not title.strip() or not isinstance(purpose, str):
        raise ValueError("supply a room title and optional purpose")
    if not isinstance(author, str) or not author.strip():
        raise ValueError("supply an author")
    if isinstance(tasks, str) or not isinstance(tasks, Iterable):
        raise ValueError("supply task ids as a list")
    links = []
    for task in tasks:
        _check_task(project, task)
        if task not in links:
            links.append(task)
    root = _root(project)
    root.mkdir(exist_ok=True)
    number = max((int(p.name[1:]) for p in root.iterdir() if re.fullmatch(ROOM, p.name)), default=0) + 1
    while True:
        room = f"r{number}"
        path = root / room
        try:
            path.mkdir()
            break
        except FileExistsError:
            number += 1
    created = time.time()
    brief = dict(id=room, title=title.strip(), purpose=purpose, tasks=links, created=created, author=author,
                 state="draft" if draft else "live")
    (path / "refs").mkdir()
    with (path / "events.jsonl").open("x+", encoding="utf-8") as log:
        write_locked(log, dict(id=f"{room}.1", action="CREATE", author=author,
                               text=brief["title"], timestamp=created))
    # Publish only complete rooms, even during concurrent list and create.
    _replace(path / "room.json", json.dumps(brief, ensure_ascii=False))
    return show(project, room)


def list_rooms(project: Project) -> list[dict]:
    rooms = []
    for path in _root(project).glob("r*"):
        if (re.fullmatch(ROOM, path.name) and not path.is_symlink()
                and (path / "room.json").is_file()):
            with _locked(directory(project, path.name), write=False) as (_, _, detail, _, _):
                rooms.append({k: v for k, v in detail.items() if k not in ("members", "events", "minutes")})
    return sorted(rooms, key=lambda room: int(room["id"][1:]), reverse=True)


def _apply(detail: dict, present: dict, event: dict):
    action = event["action"].lower()
    if action in TRANSITIONS:
        detail["state"] = TRANSITIONS[action][1]
    elif action == "link":
        detail["tasks"].append(event["text"])
    elif action == "minutes":
        detail["minutes"] = event["text"]
    elif action == "join":
        present[event["sender"]] = event["author"]
    elif action == "leave":
        present.pop(event["sender"], None)
    detail["events"].append(event)


@contextmanager
def _locked(path: Path, *, write: bool):
    with (path / "events.jsonl").open("r+" if write else "r", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        detail = json.loads((path / "room.json").read_text(encoding="utf-8"))
        detail.update(events=[], minutes="")
        present = {}
        for event in iter_records(log, path / "events.jsonl"):
            _apply(detail, present, event)
        members = path / "members.json"
        activity = json.loads(members.read_text(encoding="utf-8")) if members.exists() else {}
        before = activity.copy()
        yield path, log, detail, present, activity
        if write and before != activity:
            _replace(members, json.dumps(activity))


def _public(detail: dict, present: dict, activity: dict) -> dict:
    now = time.time()
    detail["members"] = []
    for identity, name in present.items():
        seen = activity.get(identity, {}).get("last_seen", 0)
        online = detail["state"] != "closed" and now - seen < ONLINE_SECONDS
        detail["members"].append(dict(name=name, last_seen=seen, online=online))
    for event in detail["events"]:
        event.pop("sender", None)
    return detail


def show(project: Project, room: str, *, session: str = "") -> dict:
    """Refresh a browser member without advancing its poll cursor."""
    with _locked(directory(project, room), write=bool(session)) as (_, _, detail, present, activity):
        if session:
            identity = _identity(session)
            detail["me"] = present.get(identity)
            current = activity.get(identity, {})
            now = time.time()
            if (detail["me"] and detail["state"] != "closed"
                    and now - current.get("last_seen", 0) >= ONLINE_SECONDS / 2):
                activity[identity] = {**current, "last_seen": now}
        return _public(detail, present, activity)


def ref(project: Project, record: str) -> dict:
    if not isinstance(record, str) or not re.fullmatch(rf"{ROOM}\.[1-9][0-9]*", record):
        raise ValueError("a room event id is r<n>.<m>, e.g. r1.2")
    for event in show(project, record.split(".")[0])["events"]:
        if event["id"] == record:
            return event
    raise ValueError(f"unknown room event {record}")


def act(project: Project, room: str, action: str, *, session: str = "", name: str = "",
        text: str = "", task: str = "", author: str = "human") -> dict:
    if not all(isinstance(value, str) for value in (action, session, name, text, author)):
        raise ValueError("room action fields must be strings")
    if action in ("join", "leave", "send") and not session.strip():
        raise ValueError("a session is required")
    identity = _identity(session) if session else ""
    with _locked(directory(project, room), write=True) as (path, log, detail, present, activity):
        state = detail["state"]
        if state == "closed":
            raise ValueError("room is closed")
        member = present.get(identity)
        author = member or author
        append = True
        if action in TRANSITIONS:
            if state not in TRANSITIONS[action][0]:
                raise ValueError(f"cannot {action} a {state} room")
        elif action == "join":
            if not re.fullmatch(NAME, name):
                raise ValueError("use a 1–64 character member name with letters, digits, _ or -")
            if member != name and name in present.values():
                raise ValueError(f"@{name} already joined this room")
            author = name
            append = member != name
        elif action == "leave":
            if not member:
                raise ValueError("join the room first")
        elif action == "link":
            _check_task(project, task)
            text = task
            append = task not in detail["tasks"]
        elif action in ("send", "decision", "minutes", "share"):
            if action == "send" and not member:
                raise ValueError("join the room first")
            if action in ("send", "decision") and state != "live":
                raise ValueError(f"cannot {action} in a {state} room")
            if not text.strip():
                raise ValueError(f"{action} requires nonempty text")
            if action == "share" and (Path(text).name != text or text == ".." or "\\" in text or "\x00" in text):
                raise ValueError("share requires a file name")
        else:
            raise ValueError(f"unknown room action {action!r}")
        if not author.strip():
            raise ValueError("supply an author")
        now = time.time()
        if append:
            number = int(detail["events"][-1]["id"].split(".")[1]) + 1
            event = dict(id=f"{room}.{number}", action=action.upper(),
                         author=author, text=text, timestamp=now, sender=identity)
            if action == "send":
                mentions = re.findall(rf"(?<![\w@])@({NAME})(?![\w-])", text)
                event["mentions"] = list(dict.fromkeys(mentions))
            write_locked(log, event)
            _apply(detail, present, event)
            if action == "minutes":
                _replace(path / "minutes.md", text)
        if member or action == "join":
            activity[identity] = {**activity.get(identity, {}), "last_seen": now}
        return _public(detail, present, activity)


def poll(project: Project, room: str, session: str, timeout: float = 60) -> list[dict]:
    return poll_batch(project, room, session, timeout)["events"]


def poll_batch(project: Project, room: str, session: str, timeout: float = 60) -> dict:
    """Read state and unread events at the same cursor, waiting outside the lock."""
    if not isinstance(session, str) or not session.strip():
        raise ValueError("a session is required")
    if not isinstance(timeout, (float, int)) or not 0 <= timeout <= 300:
        raise ValueError("timeout must be between 0 and 300 seconds")
    identity = _identity(session)
    deadline = time.monotonic() + timeout
    log_path = directory(project, room) / "events.jsonl"
    while True:
        size = log_path.stat().st_size
        with _locked(directory(project, room), write=True) as (_, _, detail, present, activity):
            if identity not in present:
                raise ValueError("join the room first")
            cursor = activity.get(identity, {}).get("cursor", 0)
            unread = []
            for event in detail["events"][cursor:]:
                if event.pop("sender", None) == identity or event["action"] in ("CREATE", "JOIN", "LEAVE"):
                    continue
                event["mentioned"] = present[identity] in event.get("mentions", [])
                unread.append(event)
            activity[identity] = dict(cursor=len(detail["events"]), last_seen=time.time())
            if unread or detail["state"] == "closed" or time.monotonic() >= deadline:
                return dict(room=room, state=detail["state"], events=unread)
        heartbeat = min(deadline, time.monotonic() + ONLINE_SECONDS / 2)
        while time.monotonic() < heartbeat and log_path.stat().st_size == size:
            time.sleep(max(0, min(0.25, heartbeat - time.monotonic())))

def signature(project: Project) -> tuple:
    """Only durable meeting changes refresh task cards. Ignore presence and cursors."""
    stamps = []
    root = project.dir / "rooms"
    if root.is_symlink():
        return ()
    for path in sorted(root.glob("r*")):
        if not re.fullmatch(ROOM, path.name) or path.is_symlink() or not (path / "room.json").is_file():
            continue
        try:
            stat = (path / "events.jsonl").stat()
        except OSError:
            continue
        stamps.append((path.name, stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


@lru_cache(maxsize=256)
def _card(path: Path, version: tuple) -> tuple:
    """Cache only the compact projection, keyed by the log version, never the transcript."""
    with _locked(path, write=False) as (_, _, detail, _, _):
        linked = dict.fromkeys(detail["tasks"], detail["created"])
        decision = ""
        participants = set()
        for event in detail["events"]:
            if event["action"] == "LINK":
                linked[event["text"]] = event["timestamp"]
            elif event["action"] == "DECISION":
                decision = event["text"]
            elif event["action"] == "JOIN":
                participants.add(event["sender"])
        card = {k: detail[k] for k in ("id", "state", "title")}
        card["participants"] = len(participants)
        card["decision"] = decision[:240]
        card["minutes"] = detail["minutes"][:240]
        card["purpose"] = detail["purpose"][:240]
        return linked, card


def task_cards(project: Project) -> dict:
    """One card per linked task, placed when the link was made."""
    cards = {}
    for stamp in signature(project):
        try:
            linked, card = _card(directory(project, stamp[0]), stamp)
        except (ValueError, KeyError, OSError):
            logging.getLogger(__name__).warning("Cannot read meeting %s/%s", project.id, stamp[0], exc_info=True)
            continue
        for task, timestamp in linked.items():
            cards.setdefault(task, []).append({**card, "timestamp": timestamp})
    return cards
