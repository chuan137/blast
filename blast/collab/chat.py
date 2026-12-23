"""Task chat. The message log's lock serializes membership, sends and read cursors."""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import time
from contextlib import contextmanager
from pathlib import Path

from ..core.common import iter_records, write_locked

ONLINE_SECONDS = 120
NAME = r"[\w][\w-]{0,63}"


def _identity(session: str) -> str:
    # Session ids can also be credentials elsewhere. Never put them in the transcript.
    return hashlib.sha256(session.encode()).hexdigest()


def _members(directory: Path) -> dict:
    try:
        return json.loads((directory / "chat-members.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def member_name(directory: Path, session: str) -> str | None:
    member = _members(directory).get(_identity(session))
    return member["name"] if member and member["joined"] else None


@contextmanager
def _channel(directory: Path):
    with (directory / "chat.jsonl").open("a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        members = _members(directory)
        before = json.dumps(members)
        yield log, members
        after = json.dumps(members)
        if before != after:
            temp = directory / "chat-members.json.tmp"
            temp.write_text(after, encoding="utf-8")
            temp.replace(directory / "chat-members.json")


def _member(members: dict, identity: str) -> dict:
    member = members.get(identity)
    if not member or not member["joined"]:
        raise ValueError("join the channel first with blast bb join TASK --name NAME")
    return member


def join(directory: Path, session: str, name: str) -> None:
    if not re.fullmatch(NAME, name):
        raise ValueError("use 1–64 letters, digits, underscores or hyphens, starting with a word character")
    identity = _identity(session)
    with _channel(directory) as (_, members):
        for other, member in members.items():
            if other != identity and member["joined"] and member["name"] == name:
                raise ValueError(f"@{name} already joined this channel")
        member = members.setdefault(identity, {"cursor": 0})
        member.update(name=name, joined=True, last_seen=time.time())


def leave(directory: Path, session: str) -> str:
    with _channel(directory) as (_, members):
        member = _member(members, _identity(session))
        member["joined"] = False
        return member["name"]


def list_members(directory: Path) -> list[dict]:
    now = time.time()
    return [{"name": m["name"], "last_seen": m["last_seen"], "online": now - m["last_seen"] < ONLINE_SECONDS}
            for m in _members(directory).values() if m["joined"]]


def send(directory: Path, session: str, text: str) -> dict:
    if not text.strip():
        raise ValueError("send requires a nonempty message")
    identity = _identity(session)
    with _channel(directory) as (log, members):
        member = _member(members, identity)
        member["last_seen"] = time.time()
        mentions = re.findall(rf"(?<![\w@])@({NAME})(?![\w-])", text)
        message = {"author": member["name"], "text": text, "timestamp": member["last_seen"],
                   "mentions": list(dict.fromkeys(mentions))}
        write_locked(log, {**message, "sender": identity})
        return message


def poll(directory: Path, session: str, timeout: float) -> list[dict]:
    """Consume unread messages once per session, releasing the lock between checks."""
    if not 0 <= timeout <= 300:
        raise ValueError("--timeout must be between 0 and 300 seconds")
    identity = _identity(session)
    deadline = time.monotonic() + timeout
    heartbeat = 0.0
    while True:
        with _channel(directory) as (log, members):
            member = _member(members, identity)
            now = time.monotonic()
            log.seek(member["cursor"])
            messages = []
            for message in iter_records(log, directory / "chat.jsonl"):
                if message.pop("sender") != identity:
                    message["mentioned"] = member["name"] in message["mentions"]
                    messages.append(message)
            member["cursor"] = log.tell()
            if now >= heartbeat or messages:
                member["last_seen"] = time.time()
                heartbeat = now + ONLINE_SECONDS / 2
            if messages or now >= deadline:
                return messages
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
