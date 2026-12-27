"""blast learn / bus: the capture -> gate -> write flow and the bus between them.

    blast learn proxy [--port 9787] [--upstream URL]   standalone capture proxy
    blast learn replay FILE...                         feed proxy/logger_proxy.py logs through
    blast learn audit [--from-start | --since ID | --since-time T] [--json]
    blast learn run [--gate claude:haiku] [--writer claude:sonnet] [--from-start] [--once] [--limit N] [--until ID]
                    [--dry-run FILE]
    blast learn status [--consumer NAME] [--json]      cursor position and ledger: states, dead units, circuits
    blast learn retry UNIT... | --all-dead [--consumer NAME]   queue dead units again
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

from ..setup.projects import default_home, project_for_path
from .common import CliError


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


def _logging(level: int, path: Optional[Path] = None) -> None:
    """Log to stderr, or append to ``path`` (made if missing) when the terminal belongs to someone else."""
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    if path is None:
        logging.basicConfig(level=level, format=fmt, stream=sys.stderr)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=level, format=fmt, filename=path, encoding="utf-8")


def _extractor(args, session_id: str, agent: Optional[str] = None, task: Optional[str] = None,
               item: Optional[str] = None):
    from ..extract import Extractor
    home = _home(args)
    cwd = os.getcwd()
    return Extractor(_bus(args), channel=args.channel, session_id=session_id, project=_project(args, home, cwd),
                     cwd=cwd, agent=agent, task=task, item=item,
                     log_path=args.log,
                     event_log_path=getattr(args, "event_log", None),
                     require_tools=not args.all_requests, textstream=True)


def _announce(ex) -> None:
    """Say where events go, so a BLAST_HOME / --bus mismatch with the pipeline shows at once."""
    bus = ex.bus
    where = bus.path(ex.channel) if hasattr(bus, "path") else f"{bus.url} channel {ex.channel}"
    print(f"[blast] session {ex.session_id}: publishing to {where}", file=sys.stderr)


# -- extract ---------------------------------------------------------------------------------

def cmd_extract_proxy(args) -> None:
    from ..extract import new_session_id, serve
    from ..extract.proxy import ANTHROPIC_URL
    _logging(logging.INFO)
    ex = _extractor(args, args.session or new_session_id(), agent=args.agent_name,
                    task=os.environ.get("BLAST_TASK"), item=os.environ.get("BLAST_ITEM"))
    _announce(ex)
    serve(ex, args.upstream or ANTHROPIC_URL, host=args.host, port=args.port)


def cmd_extract_replay(args) -> None:
    _logging(logging.WARNING)
    total = 0
    for f in args.files:
        ex = _extractor(args, args.session or Path(f).stem, agent=args.agent_name)
        n = ex.replay(f)
        if ex.textstream:
            n = ex.published_textstream
        total += n
        print(f"{f}: {n} turn(s) -> bus channel {ex.channel}")
    if len(args.files) > 1:
        print(f"total: {total}")


def cmd_audit(args) -> None:
    from ..extract.audit import audit
    bus = _bus(args)
    if args.since_time is not None:
        events = [e for e in bus.read(args.channel, 0)[0] if e.ts >= args.since_time]
    else:
        events = bus.read(args.channel, 0 if args.from_start else args.since or 0)[0]
    report = audit(events, samples=args.samples, seed=args.seed)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    print(f"{report['turns']} turns, {report['sessions']} sessions, {report['conversations']} conversations "
          f"(git {report['git']['commit']}{' dirty' if report['git']['dirty'] else ''})")
    for c, n in report["categories"].items():
        print(f"  user {c:<18} {n:>4}  {' '.join(report['turn_ids'][c][:3])}")
    print(f"  harness markers: {report['marker_hits'] or 'none'}; merged steps: {report['merged_steps']['count']}")
    print(f"  user chars: {report['user_chars']}; exchanges {report['exchanges']} "
          f"(no tools {report['exchanges_without_tools']}, kinds {report['exchange_kinds']}); "
          f"problems {report['parse_problems']}")
    for s in report["samples"]:
        print(f"  sample {s['turn_id']}: {s['user'][:100]!r}")


# -- pipeline --------------------------------------------------------------------------------

def cmd_pipeline_run(args) -> None:
    from ..pipeline import SkillError, build_pipeline
    from ..pipeline.skill import INPUTS
    _logging(logging.DEBUG if args.verbose else logging.INFO)
    home = _home(args)
    include = tuple(x.strip() for x in (args.include or "").split(",") if x.strip())
    if set(include) - set(INPUTS):
        raise CliError(f"--include takes {', '.join(INPUTS)} (comma separated)", 2)
    if args.include is not None and not (include and args.dry_run):
        raise CliError("--include is for dry runs: name the inputs and pass --dry-run FILE", 2)
    try:
        pipe = build_pipeline(home, bus=_bus(args), gate=args.gate, writer=args.writer, dry_run=args.dry_run,
                              gate_on_error=args.gate_on_error, consumer=args.consumer,
                              extractors=(args.gate_extractor,), include=include)
    except SkillError as e:
        raise CliError(str(e)) from e
    since = 0 if args.from_start else args.since
    stop = threading.Event()
    bounded = args.once or args.limit is not None or args.until is not None
    print(f"[blast] pipeline: {pipe.bus} channel {pipe.source} -> gate {pipe.gate.engine.name}, writer "
          f"{pipe.writer.engine.name} -> {args.dry_run or 'long-term memory'}", file=sys.stderr)
    try:
        pipe.run(stop=stop, since=since, timeout=args.idle if bounded else None, limit=args.limit,
                 until=args.until)
    except KeyboardInterrupt:
        stop.set()
    except SkillError as e:  # edited while running
        raise CliError(str(e)) from e
    s = pipe.stats
    print(f"[blast] turns {s['turns']}, kept {s['kept']}, memories written {s['written']}, failed {s['failed']}",
          file=sys.stderr)
    if bounded:
        b = pipe.backlog()
        print(f"[blast] cursor {b['cursor']}: {b['done']}/{b['total']} turns done, {b['pending']} pending",
              file=sys.stderr)
        waiting = pipe.summary()["states"]["waiting"]
        if waiting:
            print(f"[blast] {waiting} unit(s) waiting to be retried; a later `blast learn run` picks them up",
                  file=sys.stderr)


def _ledger_pipeline(args, bus=None, extractors=None):
    """A pipeline with no engines, to read or requeue its ledger. Creates nothing."""
    from ..pipeline import DEFAULT_EXTRACTORS, Pipeline
    return Pipeline(bus, None, None, None, home=_home(args), consumer=args.consumer,
                    extractors=extractors or DEFAULT_EXTRACTORS)


def cmd_pipeline_status(args) -> None:
    """Read only: nothing is migrated, created or locked."""
    pipe = _ledger_pipeline(args, _bus(args), (args.gate_extractor,))
    b = pipe.backlog()
    summary = pipe.summary()
    units = pipe.ledger.units
    b["ledger"] = pipe.ledger.path.exists()
    b["states"] = summary["states"]
    b["skipped"] = summary["skipped"]
    b["waiting"] = summary["states"]["waiting"]
    b["projects"] = summary["projects"]
    b["dead"] = [{"unit": i, "turn_id": units[i].turn_id, "error": units[i].error} for i in summary["dead"]]
    # per stage, the engine used last: a replaced one is not listed
    b["open_circuits"] = sorted({pipe.ledger.stage_engine[s] for s, is_open in summary["circuit"].items() if is_open})
    if args.json:
        print(json.dumps(b, indent=2))
        return
    print(f"consumer {args.consumer} on channel {pipe.source}: cursor {b['cursor'] if b['cursor'] is not None else 'none'}"
          f" (channel head {b['head']})")
    print(f"  {b['done']}/{b['total']} turns done, {b['pending']} pending"
          + (f"; next event {b['next']}" if b["next"] is not None else ""))
    if b["cursor"] is None and b["total"] and not b["ledger"]:  # with a ledger they are registered
        print("  no cursor yet: `blast learn run` without --from-start starts at the channel head and "
              "skips these; use --from-start (or --since ID) for the first batch")
    reasons = lambda counts: ", ".join(f"{r} {n}" for r, n in sorted(counts.items()))  # noqa: E731
    for project, row in sorted(b["projects"].items()):
        print(f"  project {project or '(none)'}: collected {row['collected']}"
              + (f"; skipped: {reasons(row['skipped'])}" if row["skipped"] else "")
              + (f"; not readable: {reasons(row['unreadable'])}" if row["unreadable"] else ""))
    if not b["ledger"]:
        print("  no ledger yet: `blast learn run` creates it")
        return
    states = b["states"]
    print("  finished: " + ", ".join(f"{s} {states[s]}" for s in ("done", "dropped", "skipped", "dead")))
    if b["skipped"]:
        print("  skipped because: " + ", ".join(f"{r} {n}" for r, n in sorted(b["skipped"].items())))
    print(f"  not finished: pending {states['pending']}, waiting to be retried {b['waiting']}")
    if b["open_circuits"]:
        print("  circuit open: " + ", ".join(b["open_circuits"]))
    for d in b["dead"]:
        print(f"  dead {d['unit']} (turn {d['turn_id']}): {' '.join((d['error'] or 'no error recorded').split())[:200]}")
    if b["dead"]:
        print("  queue them again with `blast learn retry UNIT...` or `--all-dead`"
              + (f" (--consumer {args.consumer})" if args.consumer != "pipeline" else ""))


def cmd_pipeline_retry(args) -> None:
    if bool(args.units) == args.all_dead:
        raise CliError("name the units to retry, or pass --all-dead (not both)", 2)
    pipe = _ledger_pipeline(args)
    ledger = pipe.ledger
    if not ledger.path.exists():  # taking the lock would create the state directory
        if args.all_dead:
            print(f"consumer {args.consumer} has no ledger yet: no dead units")
            return
        raise CliError(f"consumer {args.consumer} has no ledger yet: no unit {', '.join(args.units)}")
    with ledger.lock():
        ids = ledger.summary()["dead"] if args.all_dead else list(dict.fromkeys(args.units))
        problems = []
        for i in ids:
            u = ledger.units.get(i)
            if u is None:
                problems.append(f"no unit {i}")
            elif u.state != "dead":
                problems.append(f"{i} is {u.state or ('waiting to be retried' if u.fails else 'pending')}, not dead")
        if problems:
            raise CliError(f"consumer {args.consumer}: {'; '.join(problems)}. Nothing was requeued")
        for i in ids:
            ledger.requeue(i)
    if not ids:
        print("no dead units")
        return
    print(f"queued again: {' '.join(ids)}. A running pipeline picks them up; else run `blast learn run --once`")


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

def bus_opt(sp) -> None:
    sp.add_argument("--bus", metavar="URL", help="blast-server URL to publish/follow over HTTP+SSE "
                                                   "(default $BLAST_BUS_URL, else the home's bus files)")


def extract_opts(sp, *, log_help: Optional[str] = None, log_enable: bool = False) -> None:
    bus_opt(sp)
    sp.add_argument("--channel", default="extract", help="bus channel to publish to (default extract)")
    sp.add_argument("--session", help="session id (default: generated)")
    if log_enable:
        sp.add_argument("--log-file", metavar="FILE", help=log_help)
        sp.add_argument("--log", action="store_true",
                        help="enable raw capture logging at the default session path")
    else:
        sp.add_argument("--log", help=log_help or "also append raw request/reply records to this JSONL file "
                                                  "(proxy/logger_proxy.py format; replayable)")
    sp.add_argument("--all-requests", action="store_true",
                    help="also assemble turns from requests without tools (title generation, quota checks)")


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    from ..pipeline import DEFAULT_EXTRACTORS
    learn = sub.add_parser("learn", help="capture agent traffic, gate it, write long-term memory").add_subparsers(
        dest="cmd", required=True)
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

    sp = learn.add_parser("audit", parents=[common], help="check what the extracted turns' user fields hold")
    bus_opt(sp)
    sp.add_argument("--channel", default="extract")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--from-start", action="store_true", help="the whole channel")
    g.add_argument("--since", type=int, help="events after this id")
    g.add_argument("--since-time", type=float, help="events after this unix time")
    sp.add_argument("--samples", type=int, default=5, help="random turns to show (default 5)")
    sp.add_argument("--seed", type=int, default=0)
    sp.set_defaults(fn=cmd_audit, no_engine=True)

    sp = learn.add_parser("run", parents=[common], help="follow the extract channel and process turns")
    bus_opt(sp)
    sp.add_argument("-v", "--verbose", action="store_true",
                    help="debug log: each turn, the gate's verdict, the writer's memories")
    sp.add_argument("--gate", help="light engine for the yes/no gate (default: the ltm skill's pipeline.yaml, "
                                   "built in claude:haiku)")
    sp.add_argument("--writer", help="engine that writes memories (default: the ltm skill's pipeline.yaml, "
                                     "built in claude:sonnet)")
    sp.add_argument("--gate-on-error", choices=["retry", "drop", "keep"], default="retry",
                    help="what a failed gate call means: retry the turn later (default), drop it, or keep it")
    sp.add_argument("--dry-run", metavar="FILE",
                    help="append memories to FILE instead of long-term memory; keeps its own ledger and cursor "
                         "(<consumer>.dry-run), so real progress is not affected")
    sp.add_argument("--include", metavar="lead,explorer",
                    help="with --dry-run only: read these transcript inputs (lead: your own sessions; explorer: explorer "
                         "runs) even if pipeline.yaml has them off; "
                         "no scan and no start time, projects and credentials still checked")
    sp.add_argument("--gate-extractor", choices=["turns", "textstream"], default=DEFAULT_EXTRACTORS[0],
                    help="which extractor's turns the gate reads for Claude Code (default textstream: reply text with "
                         "[CALL FAILED] context; turns is the old step-log transcript, still published for scoring). "
                         "Other agents always use turns")
    sp.add_argument("--consumer", default="pipeline", help="cursor name (default pipeline)")
    g = sp.add_mutually_exclusive_group()
    rerun = ("; turns already seen run again, except those that have memories; the rest ask the model "
             "again, which costs money")
    g.add_argument("--from-start", action="store_true", help="process the channel from its first event" + rerun)
    g.add_argument("--since", type=int, help="process events after this id" + rerun)
    sp.add_argument("--once", action="store_true", help="exit once caught up (after --idle quiet seconds)")
    sp.add_argument("--limit", type=int, metavar="N",
                    help="stop after N turns (resumes from the saved cursor next run); implies --once. Repeating "
                         "--from-start --limit N stops in the same batch: for the next batch of a rerun, pass "
                         "--since with its starting id")
    sp.add_argument("--until", type=int, metavar="ID", help="stop before the first event after this id; implies --once")
    sp.add_argument("--idle", type=float, default=3.0, help="quiet seconds that end --once (default 3)")
    sp.set_defaults(fn=cmd_pipeline_run, no_engine=True)

    sp = learn.add_parser("status", parents=[common], help="the pipeline cursor and ledger: turns done, pending, dead")
    bus_opt(sp)
    sp.add_argument("--consumer", default="pipeline", help="cursor name (default pipeline)")
    sp.add_argument("--gate-extractor", choices=["turns", "textstream"], default=DEFAULT_EXTRACTORS[0],
                    help="count the turns this extractor feeds the gate (as in `learn run`)")
    sp.set_defaults(fn=cmd_pipeline_status, no_engine=True)

    sp = learn.add_parser("retry", parents=[common], help="queue dead units again, with their attempts reset")
    sp.add_argument("units", nargs="*", metavar="UNIT", help="unit ids, as `learn status` lists them")
    sp.add_argument("--all-dead", action="store_true", help="every dead unit")
    sp.add_argument("--consumer", default="pipeline", help="cursor name (default pipeline)")
    sp.set_defaults(fn=cmd_pipeline_retry, no_engine=True)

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
