"""Immutable copies of materials explicitly shared in a project meeting."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from . import rooms
from ..setup.projects import Project

MAX_FILE_BYTES = 2 * 1024 * 1024


def _path(project: Project, room: str, name: str) -> Path:
    if (not name or name in (".", "..") or Path(name).name != name or "\\" in name
            or not name.isprintable() or len(name.encode()) > 255):
        raise ValueError("invalid room filename")
    refs = rooms.directory(project, room) / "refs"
    if refs.is_symlink() or not refs.is_dir():
        raise ValueError("invalid room attachment directory")
    return refs / name


def share(project: Project, room: str, path: str | Path, author: str) -> dict:
    source = Path(path)
    if not source.is_file():
        raise ValueError("share requires a regular file")
    with source.open("rb") as stream:
        return upload(project, room, source.name, stream.read(MAX_FILE_BYTES + 1), author)


def upload(project: Project, room: str, name: str, data: bytes, author: str) -> dict:
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("room attachments must be at most 2 MiB")
    target = _path(project, room, name)
    try:
        stream = target.open("xb")
    except FileExistsError:
        raise ValueError(f"{name} already shared, choose a new filename") from None
    try:
        with stream:
            stream.write(data)
        return rooms.act(project, room, "share", text=name, author=author)
    except Exception:
        target.unlink(missing_ok=True)
        raise


def read(project: Project, room: str, name: str) -> bytes:
    target = _path(project, room, name)
    events = rooms.show(project, room)["events"]
    if not any(event["action"] == "SHARE" and event["text"] == name for event in events):
        raise FileNotFoundError("unknown room attachment")
    if target.is_symlink() or not target.is_file():
        raise FileNotFoundError("missing room attachment")
    with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            raise ValueError("invalid room attachment")
        return stream.read(MAX_FILE_BYTES)
