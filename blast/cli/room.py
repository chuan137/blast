"""Project meetings, independent of task assignment and worker lifetimes."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

from .chat import session_id
from .common import CliError, _author, _text


def register_room(sub, common):
    commands = sub.add_parser("room", help="project meetings and their records").add_subparsers(
        dest="cmd", required=True)

    def command(name, help_text, *, session=False):
        parser = commands.add_parser(name, parents=[common], help=help_text)
        parser.set_defaults(fn=cmd_room)
        if name not in ("ls", "create", "ref"):
            parser.add_argument("room", help="room ID, e.g. r1")
        if session:
            parser.add_argument("--session", help="stable identity (default: $BLAST_SESSION_ID or $CODEX_THREAD_ID)")
        elif name not in ("ls", "show", "members", "ref", "read"):
            parser.add_argument("--author", help="default: $BLAST_AUTHOR or human")
        return parser

    create = command("create", "create a live meeting or a draft")
    create.add_argument("title")
    create.add_argument("--purpose", default="")
    create.add_argument("--task", action="append", default=[], help="link an existing task, repeatable")
    create.add_argument("--draft", action="store_true")
    command("ls", "list meetings")
    command("show", "read the full meeting history")
    command("ref", "read a meeting event").add_argument("record", help="event ID, e.g. r1.2")
    command("members", "list participants and presence")
    command("join", "join a meeting", session=True).add_argument("--name", required=True)
    command("leave", "leave a meeting", session=True)
    command("send", "send a message", session=True).add_argument("text", help="literal text, including @mentions")
    command("poll", "receive unread events", session=True).add_argument(
        "--timeout", type=float, default=60, help="seconds to wait, 0 to check immediately")
    attend = command("attend", "follow until close, reply with room send in the same session", session=True)
    attend.add_argument("--name", help="join under this name first (otherwise already joined)")
    attend.add_argument("--once", action="store_true", help="return after one nonempty batch or close")
    attend.description = ("Follow unread events until close. --json streams one object per batch "
                          "(room, state, events). Use --once for tools without streaming output.")
    command("link", "associate a task with the meeting").add_argument("task")
    command("decision", "record a decision").add_argument("text")
    command("minutes", "read or replace meeting minutes").add_argument(
        "text", nargs="?", help="Markdown, - for stdin or @file")
    command("share", "attach a local file").add_argument("file", type=Path)
    command("read", "read a shared file to stdout").add_argument("file")
    for action in ("start", "pause", "resume", "close"):
        command(action, f"{action} the meeting")


def _summary(room):
    return f"{room['id']}  {room['state']}  {room['title']}  {', '.join(room['tasks'])}".rstrip()


def _event(event):
    return f"{event['id']}  {event['action']}  {event['author']}  {event['text']}".rstrip()


def _attend(args, eng):
    from . import _check_run_policy
    from ..collab import rooms

    session = session_id(args)
    if args.name is not None and rooms.show(eng.project, args.room, session=session)["me"] != args.name:
        rooms.act(eng.project, args.room, "join", session=session, name=args.name)
    while True:
        batch = rooms.poll_batch(eng.project, args.room, session)
        closed = batch["state"] == "closed"
        if batch["events"] or closed:
            if args.json:
                print(json.dumps(batch, ensure_ascii=False), flush=True)
            else:
                print(f"{args.room}  {batch['state']}", flush=True)
                for event in batch["events"]:
                    print(("* " if event["mentioned"] else "") + _event(event), flush=True)
            if args.once or closed:
                return
        # A long meeting can outlive a worker's original lease.
        _check_run_policy(args, eng)


def cmd_room(args, eng):
    from ..collab import rooms

    project = eng.project
    action = args.cmd
    try:
        if action == "attend":
            try:
                return _attend(args, eng)
            except KeyboardInterrupt:
                raise CliError("stopped attending", code=130) from None
        if action == "ls":
            result = rooms.list_rooms(project)
            text = "\n".join(map(_summary, result)) or "No rooms."
        elif action == "create":
            result = rooms.create(project, args.title, purpose=args.purpose, tasks=args.task,
                                  author=_author(args, "human"), draft=args.draft)
            text = _summary(result)
        elif action == "ref":
            result = rooms.ref(project, args.record)
            text = _event(result)
        elif action == "show":
            result = rooms.show(project, args.room)
            text = "\n".join([_summary(result), result["purpose"], *map(_event, result["events"])])
        elif action == "members":
            result = rooms.show(project, args.room)["members"]
            text = "\n".join(f"@{m['name']}  {'online' if m['online'] else 'offline'}" for m in result)
        elif action == "poll":
            result = rooms.poll(project, args.room, session_id(args), args.timeout)
            text = "\n".join(map(_event, result))
        elif action == "minutes" and args.text is None:
            result = text = rooms.show(project, args.room)["minutes"]
        elif action == "read":
            from ..collab.room_files import read
            data = read(project, args.room, args.file)
            if args.json:
                print(json.dumps({"name": args.file, "base64": base64.b64encode(data).decode("ascii")}))
            else:
                sys.stdout.buffer.write(data)
            return
        else:
            if action == "share":
                from ..collab.room_files import share
                detail = share(project, args.room, args.file.expanduser(), _author(args, "human"))
            elif action in ("join", "send", "leave"):
                detail = rooms.act(project, args.room, action, session=session_id(args),
                                   name=getattr(args, "name", ""), text=getattr(args, "text", ""))
            else:
                detail = rooms.act(project, args.room, action, author=_author(args, "human"),
                                   task=getattr(args, "task", ""),
                                   text=_text(args.text) if action == "minutes" else getattr(args, "text", ""))
            # Joining twice or linking an existing task can leave the log unchanged.
            if action == "join":
                result = {"room": args.room, "name": args.name, "members": detail["members"]}
                text = f"joined {args.room} as @{args.name}"
            elif action == "link":
                result = {"room": args.room, "tasks": detail["tasks"]}
                text = _summary(detail)
            else:
                result = detail["events"][-1]
                text = _event(result)
    except OSError as exc:
        raise CliError(str(exc)) from exc
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif text:
        print(text)
