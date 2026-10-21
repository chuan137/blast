"""blast learn / bus: the capture -> gate -> write flow and the bus between them.

    blast learn wrap [--log FILE] -- claude ...        run an agent through a capture proxy
    blast learn proxy [--port 9787] [--upstream URL]   standalone capture proxy
    blast learn replay FILE...                         feed proxy/logger_proxy.py logs through
    blast learn run [--gate claude:haiku] [--writer claude:sonnet] [--from-start] [--once] [--dry-run FILE]
    blast bus ls
    blast bus tail CHANNEL [-f] [--from-start | --since ID] [--types a,b] [--json]
    blast bus publish CHANNEL TYPE [JSON] [--source NAME]

The bus is the home's files (LocalBus) unless --bus URL or $BLAST_BUS_URL names a
blast-server, in which case events go over HTTP and SSE.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from ..projects import default_home, project_for_path


def _home(args) -> Path:
    return default_home(args.home)


def _bus(args):
    from ..bus import open_bus
    return open_bus(_home(args), getattr(args, "bus", None))


def _project(args, home: Path, cwd: str) -> Optional[str]:
    explicit = getattr(args, "project_sub", None) or args.project or os.environ.get("BLAST_PROJECT")
    if explicit:
        return explicit
    p = project_for_path(home, cwd)
    return p.id if p else None


def _logging(level: int) -> None:
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)


def _extractor(args, session_id: str, agent: Optional[str] = None):
    from ..extract import Extractor
    home = _home(args)
    cwd = os.getcwd()
    return Extractor(_bus(args), channel=args.channel, session_id=session_id, project=_project(args, home, cwd),
                     cwd=cwd, agent=agent, log_path=args.log, require_tools=not args.all_requests)


def _announce(ex) -> None:
    """Say where events go, so a BLAST_HOME / --bus mismatch with the pipeline shows at once."""
    bus = ex.bus
    where = bus.path(ex.channel) if hasattr(bus, "path") else f"{bus.url} channel {ex.channel}"
    print(f"[blast] session {ex.session_id}: publishing to {where}", file=sys.stderr)


# -- extract ---------------------------------------------------------------------------------

def cmd_extract_wrap(args) -> None:
    from ..extract import new_session_id, wrap
    cmd = args.agent[1:] if args.agent[:1] == ["--"] else args.agent
    if not cmd:
        raise SystemExit("blast learn wrap: give the agent command after --, e.g. blast learn wrap -- claude")
    _logging(logging.WARNING)  # the agent owns the terminal
    ex = _extractor(args, args.session or new_session_id(), agent=Path(cmd[0]).name)
    _announce(ex)
    rc = wrap(cmd, ex, upstream=args.upstream, port=args.port)
    print(f"[blast] session {ex.session_id}: {ex.published} turn(s) published to bus channel {ex.channel}",
          file=sys.stderr)
    sys.exit(rc)


def cmd_extract_proxy(args) -> None:
    from ..extract import new_session_id, serve
    from ..extract.proxy import ANTHROPIC_URL
    _logging(logging.INFO)
    ex = _extractor(args, args.session or new_session_id(), agent=args.agent_name)
    _announce(ex)
    serve(ex, args.upstream or ANTHROPIC_URL, host=args.host, port=args.port)


def cmd_extract_replay(args) -> None:
    _logging(logging.WARNING)
    total = 0
    for f in args.files:
        ex = _extractor(args, args.session or Path(f).stem, agent=args.agent_name)
        n = ex.replay(f)
        total += n
        print(f"{f}: {n} turn(s) -> bus channel {ex.channel}")
    if len(args.files) > 1:
        print(f"total: {total}")


# -- pipeline --------------------------------------------------------------------------------

def cmd_pipeline_run(args) -> None:
    from ..pipeline import build_pipeline
    _logging(logging.DEBUG if args.verbose else logging.INFO)
    home = _home(args)
    pipe = build_pipeline(home, bus=_bus(args), gate=args.gate, writer=args.writer, dry_run=args.dry_run,
                          gate_on_error=args.gate_on_error, consumer=args.consumer)
    since = 0 if args.from_start else args.since
    stop = threading.Event()
    print(f"[blast] pipeline: {pipe.bus} channel {pipe.source} -> gate {pipe.gate.engine.name}, writer "
          f"{pipe.writer.engine.name} -> {args.dry_run or 'long-term memory'}", file=sys.stderr)
    try:
        pipe.run(stop=stop, since=since, timeout=args.idle if args.once else None)
    except KeyboardInterrupt:
        stop.set()
    s = pipe.stats
    print(f"[blast] turns {s['turns']}, kept {s['kept']}, memories written {s['written']}, failed {s['failed']}",
          file=sys.stderr)


# -- bus -------------------------------------------------------------------------------------

def _print_event(ev, as_json: bool) -> None:
    if as_json:
        print(json.dumps(ev.to_dict(), ensure_ascii=False), flush=True)
        return
    data = json.dumps(ev.data, ensure_ascii=False)
    print(f"{ev.id:>10}  {ev.type:<18} {data[:160]}{'...' if len(data) > 160 else ''}", flush=True)


def cmd_bus_ls(args) -> None:
    chans = _bus(args).channels()
    if args.json:
        print(json.dumps(chans, indent=2))
        return
    for c in chans:
        print(f"{c['name']:<24} {c['bytes']:>12} bytes")
    if not chans:
        print("no channels yet")


def cmd_bus_tail(args) -> None:
    bus = _bus(args)
    since = 0 if args.from_start else args.since
    types = args.types or None
    try:
        if args.follow:
            for ev in bus.subscribe(args.channel, since=since, types=types):
                _print_event(ev, args.json)
        else:
            if since is None:  # last N events
                events, _ = bus.read(args.channel, 0, types)
                events = events[-args.n:]
            else:
                events, _ = bus.read(args.channel, since, types, limit=args.n)
            for ev in events:
                _print_event(ev, args.json)
    except KeyboardInterrupt:
        pass


def cmd_bus_publish(args) -> None:
    data: Any = {}
    if args.data:
        raw = sys.stdin.read() if args.data == "-" else args.data
        data = json.loads(raw)
    ev = _bus(args).publish(args.channel, args.type, data, source=args.source)
    _print_event(ev, args.json)


# -- parser ----------------------------------------------------------------------------------

def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    def bus_opt(sp):
        sp.add_argument("--bus", metavar="URL", help="blast-server URL to publish/follow over HTTP+SSE "
                                                       "(default $BLAST_BUS_URL, else the home's bus files)")

    def extract_opts(sp):
        bus_opt(sp)
        sp.add_argument("--channel", default="extract", help="bus channel to publish to (default extract)")
        sp.add_argument("--session", help="session id (default: generated)")
        sp.add_argument("--log", help="also append raw request/reply records to this JSONL file "
                                      "(proxy/logger_proxy.py format; replayable)")
        sp.add_argument("--all-requests", action="store_true",
                        help="also assemble turns from requests without tools (title generation, quota checks)")

    learn = sub.add_parser("learn", help="capture agent traffic, gate it, write long-term memory").add_subparsers(
        dest="cmd", required=True)
    sp = learn.add_parser("wrap", parents=[common], help="run an agent through a capture proxy",
                       description="Run AGENT with its model API traffic going through a capture proxy on a "
                                   "free port (ANTHROPIC_BASE_URL, or OPENAI_BASE_URL for codex).")
    extract_opts(sp)
    sp.add_argument("--port", type=int, default=0, help="proxy port (default: any free port)")
    sp.add_argument("--upstream", help="model API base URL (default: by agent)")
    sp.add_argument("agent", nargs=argparse.REMAINDER, help="-- AGENT [ARGS...]")
    sp.set_defaults(fn=cmd_extract_wrap, no_engine=True)

    sp = learn.add_parser("proxy", parents=[common], help="standalone capture proxy (foreground)")
    extract_opts(sp)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=9787)
    sp.add_argument("--upstream", help="model API base URL (default https://api.anthropic.com)")
    sp.add_argument("--agent", dest="agent_name", help="label for the captured agent")
    sp.set_defaults(fn=cmd_extract_proxy, no_engine=True)

    sp = learn.add_parser("replay", parents=[common], help="extract turns from capture logs")
    extract_opts(sp)
    sp.add_argument("files", nargs="+", help="JSONL logs from proxy/logger_proxy.py or --log")
    sp.add_argument("--agent", dest="agent_name", help="label for the captured agent")
    sp.set_defaults(fn=cmd_extract_replay, no_engine=True)

    sp = learn.add_parser("run", parents=[common], help="follow the extract channel and process turns")
    bus_opt(sp)
    sp.add_argument("-v", "--verbose", action="store_true",
                    help="debug log: each turn, the gate's verdict, the writer's memories")
    sp.add_argument("--gate", default="claude:haiku", help="light engine for the yes/no gate (default claude:haiku)")
    sp.add_argument("--writer", default="claude:sonnet", help="engine that writes memories (default claude:sonnet)")
    sp.add_argument("--gate-on-error", choices=["drop", "keep"], default="drop",
                    help="what a failed gate call means (default drop)")
    sp.add_argument("--dry-run", metavar="FILE", help="append memories to FILE instead of long-term memory")
    sp.add_argument("--consumer", default="pipeline", help="cursor name (default pipeline)")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--from-start", action="store_true", help="process the channel from its first event")
    g.add_argument("--since", type=int, help="process events after this id")
    sp.add_argument("--once", action="store_true", help="exit once caught up (after --idle quiet seconds)")
    sp.add_argument("--idle", type=float, default=3.0, help="quiet seconds that end --once (default 3)")
    sp.set_defaults(fn=cmd_pipeline_run, no_engine=True)

    bus = sub.add_parser("bus", help="the event bus between extractor and pipeline").add_subparsers(
        dest="cmd", required=True)
    sp = bus.add_parser("ls", parents=[common], help="channels")
    bus_opt(sp)
    sp.set_defaults(fn=cmd_bus_ls, no_engine=True)
    sp = bus.add_parser("tail", parents=[common], help="print a channel's events")
    bus_opt(sp)
    sp.add_argument("channel")
    sp.add_argument("-f", "--follow", action="store_true", help="keep printing new events")
    sp.add_argument("-n", type=int, default=20, help="how many (without -f; default 20)")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--from-start", action="store_true")
    g.add_argument("--since", type=int)
    sp.add_argument("--types", help="comma-separated event types")
    sp.set_defaults(fn=cmd_bus_tail, no_engine=True)
    sp = bus.add_parser("publish", parents=[common], help="publish one event")
    bus_opt(sp)
    sp.add_argument("channel")
    sp.add_argument("type")
    sp.add_argument("data", nargs="?", help="JSON object, or - for stdin")
    sp.add_argument("--source")
    sp.set_defaults(fn=cmd_bus_publish, no_engine=True)


__all__ = ["add_parsers"]
