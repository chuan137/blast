"""Local task channels for external sessions."""
from __future__ import annotations

import json
import os
import sys

from ..collab import chat
from .common import CliError, _resolve_task


def register_chat(subparsers, common):
    for command, help_text in (
        ("join", "join a task channel with a display name"),
        ("members", "list channel members and presence"),
        ("send", "send a channel message, optionally mentioning @name"),
        ("poll", "receive unread channel messages, waiting up to --timeout seconds"),
        ("leave", "leave a channel, preserving the read position"),
    ):
        parser = subparsers.add_parser(command, parents=[common], help=help_text)
        parser.add_argument("task", nargs="?", help="task (default: $BLAST_TASK or the session's only channel)")
        parser.add_argument("--session", help="stable identity (default: $BLAST_SESSION_ID or $CODEX_THREAD_ID)")
        if command == "join":
            parser.add_argument("--name", required=True, help="channel name for @mentions")
        elif command == "send":
            parser.add_argument("text", help="literal message text")
        elif command == "poll":
            parser.add_argument("--timeout", type=float, default=60, help="0–300 seconds, 0 to check immediately")
        parser.set_defaults(fn=cmd_chat)


def session_id(args) -> str:
    session = (getattr(args, "session", None) or os.getenv("BLAST_SESSION_ID")
               or os.getenv("CODEX_THREAD_ID") or os.getenv("TERM_SESSION_ID"))
    if session and session.strip():
        return session.strip()
    if sys.stdin.isatty():
        return f"shell-{os.getppid()}"
    raise CliError("pass --session ID or set BLAST_SESSION_ID for this session")


def _channel_task(eng, args, session):
    if args.task or os.getenv("BLAST_TASK") or args.cmd == "join":
        return _resolve_task(eng, args.task)
    joined = [tid for tid in eng.task_ids() if chat.member_name(eng.task_dir(tid), session)]
    if len(joined) > 1:
        raise CliError("joined several channels, pass TASK: " + ", ".join(joined))
    return joined[0] if joined else _resolve_task(eng, None)


def cmd_chat(args, eng):
    session = session_id(args)
    task = _channel_task(eng, args, session)
    directory = eng.task_dir(task)
    try:
        if args.cmd == "join":
            chat.join(directory, session, args.name)
            result = {"name": args.name, "members": chat.list_members(directory)}
            text = f"joined {task} as @{args.name}"
        elif args.cmd == "leave":
            name = chat.leave(directory, session)
            result = {"name": name}
            text = f"@{name} left {task}"
        elif args.cmd == "members":
            members = chat.list_members(directory)
            result = {"members": members}
            text = "\n".join(f"@{m['name']}  {'online' if m['online'] else 'offline'}" for m in members)
        elif args.cmd == "send":
            result = chat.send(directory, session, args.text)
            text = f"{task} @{result['author']}: {result['text']}"
        else:
            messages = chat.poll(directory, session, args.timeout)
            result = {"messages": messages}
            text = "\n".join(f"{'* ' if m['mentioned'] else ''}@{m['author']}: {m['text']}" for m in messages)
    except OSError as exc:
        raise CliError(f"cannot access chat for {task}: {exc}") from exc
    if args.json:
        print(json.dumps({"task": task, **result}, ensure_ascii=False))
    elif text:
        print(text)
