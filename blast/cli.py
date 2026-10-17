"""blast CLI: the agent-facing bash tool for the blackboard (and a thin LTM query).

Agents drive the turn loop with plain shell commands; every write goes through
BlastEngine, so the turn-order, budget and mechanical stop rules still apply.

    blast bb ls                                  open topics
    blast bb show [TOPIC]                        bounded context for the next turn + what to do next
    blast bb declare TITLE --target ... --constraint ... --budget 3
    blast bb propose  [TOPIC] --title ... --content ...
    blast bb spike    [TOPIC] --finding ... --data '{"rss_mb": 11.8}' --attach report.md
    blast bb critique [TOPIC] --type CHALLENGE --idea b_... --content ...
    blast bb check    [TOPIC]                    mechanical stop rules (read-only)
    blast bb decide   [TOPIC] continue|stop --reason ...
    blast bb resolve  [TOPIC] --conclusion ... --learning ... [--status RESOLVED]
    blast bb compact  [TOPIC] --summary ...
    blast bb extend   [TOPIC] --turns 1 --reason ...     (humans only)
    blast bb ref      b_... | e_... | refs/<file>
    blast mem query TEXT [--repo R] [--k 5]
    blast hook session-start | stop              Claude Code hooks (read hook JSON on stdin)
    blast setup claude [--user] [--blast-home H] install the blast-blackboard skill + hooks

TOPIC may be omitted when $BLAST_TOPIC is set or exactly one topic is open.
Text options accept a literal, "-" for stdin, or "@path" to read a file.
Author defaults to $BLAST_AUTHOR (else "agent"); decide/resolve write as "decider".
Exit codes: 0 ok, 2 bad input, 3 refused by the turn rules (read the "next:" line).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .core import BlastEngine, TopicClosedError, TopicExistsError, TurnOrderError

ACTIONS = ("PROPOSE", "SPIKE_RESULT", "CRITIQUE")
CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")


class CliError(Exception):
    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- helpers

def _text(value: Optional[str]) -> Optional[str]:
    """Literal text, '-' for stdin, or '@path' for a file."""
    if value is None:
        return None
    if value == "-":
        return sys.stdin.read()
    if value.startswith("@") and len(value) > 1:
        p = Path(value[1:]).expanduser()
        try:
            return p.read_text(encoding="utf-8")
        except OSError as e:
            raise CliError(f"cannot read {p}: {e.strerror}")
    return value


def _json_arg(value: Optional[str], what: str) -> Any:
    raw = _text(value)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise CliError(f"{what} is not valid JSON: {e}")


def _split_ids(values: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        out.extend(x.strip() for x in v.split(",") if x.strip())
    return out


def _author(args: argparse.Namespace, default: Optional[str] = None) -> str:
    return args.author or default or os.environ.get("BLAST_AUTHOR") or "agent"


def _is_open(t: Dict[str, Any]) -> bool:
    return t["status"] == "EXPLORING"


def _resolve_topic(eng: BlastEngine, given: Optional[str]) -> str:
    topics = eng.get_blackboard_state()["topics"]
    tid = given or os.environ.get("BLAST_TOPIC")
    if tid:
        if tid not in topics:
            raise CliError(f"unknown topic {tid!r} (blast bb ls --all)")
        return tid
    open_ids = [k for k, t in topics.items() if _is_open(t)]
    if len(open_ids) == 1:
        return open_ids[0]
    if not open_ids:
        raise CliError("no open topic; pass TOPIC or declare one (blast bb declare)")
    raise CliError("several open topics, pass one: " + ", ".join(open_ids))


def _pending_action(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The action record of the current turn that still awaits a DECIDER_CHECK."""
    if not t.get("awaiting_decider"):
        return None
    for rec in reversed(t["entries"]):
        if rec.get("action") in ACTIONS and rec.get("turn") == t["current_turn"]:
            return rec
    return None


def _flag(t: Dict[str, Any]) -> str:
    if not _is_open(t):
        return t["status"]
    if t["awaiting_decider"]:
        return "AWAITING DECIDER"
    if t["halted_by_decider"]:
        return "STOPPED, NEEDS RESOLVE"
    if t["turns_used"] >= t["budget_max_turns"]:
        return "BUDGET EXHAUSTED"
    return "OPEN"


def next_step(t: Dict[str, Any]) -> str:
    """One line telling the agent what the protocol expects next."""
    tid = t["topic"]
    if not _is_open(t):
        return f"topic is {t['status']}; nothing to do (a human can reopen it with extend)."
    if t["awaiting_decider"]:
        return (f"turn {t['current_turn']} has its action. End the turn: "
                f"blast bb check {tid}, then blast bb decide {tid} continue|stop --reason \"...\"")
    if t["halted_by_decider"]:
        return (f"decider said STOP. Close it: blast bb resolve {tid} --status RESOLVED|BUDGET_LIMITED|ABANDONED "
                f"--conclusion \"...\" --learning \"...\"")
    if t["turns_used"] >= t["budget_max_turns"]:
        return f"budget used up. blast bb resolve {tid} --status BUDGET_LIMITED --conclusion \"...\" (or ask a human to extend)"
    nt = t["current_turn"] + 1
    return (f"turn {nt}/{t['budget_max_turns']} is open: record exactly one action "
            f"(blast bb propose | spike | critique {tid} ...)")


def _entry_line(e: Dict[str, Any]) -> str:
    act = e.get("action", "?")
    turn = f"T{e['turn']}" if isinstance(e.get("turn"), int) else "--"
    tag = ""
    if act == "DECIDER_CHECK":
        tag = f"[{e.get('verdict')}] "
    elif act == "CRITIQUE":
        tag = f"[{e.get('critique_type', 'CRITIQUE')}] "
    elif act == "RESOLVE_TOPIC":
        tag = f"[{e.get('status')}] "
    elif act == "EXTEND_BUDGET":
        tag = f"[+{e.get('additional_turns', 1)}] "
    target = e.get("idea_id") or e.get("parent_id")
    on = f" -> {target}" if target else ""
    line = f"{e.get('entry_id', '?')} {turn:>3} {act:<15} {e.get('author', '?')}{on}: {tag}{e.get('summary', '')}"
    refs = [r for r in (e.get("refs") or []) if r != target]
    if refs:
        line += f"  (refs: {', '.join(refs)})"
    return line


def _entry_body(e: Dict[str, Any]) -> List[str]:
    out = []
    for key in ("target", "content", "finding", "reason", "conclusion"):
        val = e.get(key)
        if val and val != e.get("summary"):
            body = str(val).strip().replace("\n", "\n      ")
            out.append(f"    {key}: {body}")
    if e.get("data"):
        out.append(f"    data: {json.dumps(e['data'], sort_keys=True)}")
    if e.get("constraints"):
        out.append(f"    constraints: {'; '.join(e['constraints'])}")
    return out


def _attach(eng: BlastEngine, eid: str, paths: Optional[List[str]]) -> List[str]:
    """Copy companion files into $BLAST_HOME/refs/ named after the entry id."""
    rels: List[str] = []
    for i, p in enumerate(paths or []):
        src = Path(p).expanduser()
        if not src.is_file():
            raise CliError(f"--attach: no such file {src}")
        name = f"{eid}{src.suffix or '.md'}" if i == 0 else f"{eid}_{src.stem}{src.suffix}"
        rels.append(f"refs/{name}")
    for p, rel in zip(paths or [], rels):
        shutil.copyfile(Path(p).expanduser(), eng.root / rel)
    return rels


def _unattach(eng: BlastEngine, rels: List[str]) -> None:
    for rel in rels:
        try:
            (eng.root / rel).unlink()
        except OSError:
            pass


def _emit(args: argparse.Namespace, payload: Dict[str, Any], lines: List[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print("\n".join(lines))


def _wrote(args, eng: BlastEngine, tid: str, eid: str, extra: Optional[List[str]] = None) -> None:
    t = eng.get_blackboard_state(tid)
    rec = next((e for e in reversed(t["entries"]) if e.get("entry_id") == eid), {})
    lines = [f"recorded {_entry_line(rec)}"] + (extra or []) + [f"next: {next_step(t)}"]
    _emit(args, {"entry_id": eid, "topic": tid, "record": rec, "next": next_step(t)}, lines)


# --------------------------------------------------------------------------- bb commands

def cmd_ls(args, eng: BlastEngine) -> None:
    topics = list(eng.get_blackboard_state()["topics"].values())
    if not args.all:
        topics = [t for t in topics if _is_open(t)]
    if args.json:
        print(json.dumps([{k: t[k] for k in ("topic", "title", "status", "current_turn", "turns_used",
                                               "budget_max_turns", "awaiting_decider", "halted_by_decider")}
                          | {"flag": _flag(t)} for t in topics], indent=2))
        return
    if not topics:
        print("no open topics" + ("" if args.all else " (--all shows closed ones)"))
        return
    for t in topics:
        print(f"{t['topic']}  {t['turns_used']}/{t['budget_max_turns']} turns  {_flag(t):<22} {t['title']}")


def cmd_show(args, eng: BlastEngine) -> None:
    tid = _resolve_topic(eng, args.topic)
    ctx = eng.get_topic_turn_context(tid, workspace=args.workspace, repo=args.repo, include_ltm=args.ltm)
    t = eng.get_blackboard_state(tid)
    if args.json:
        print(json.dumps(ctx | {"next": next_step(t)}, indent=2, default=str))
        return
    out = [
        f"# {tid}: {ctx['title']}",
        f"status {_flag(t) if _is_open(t) else ctx['status']}, turns used {ctx['turns_used']}/{ctx['budget_max_turns']}, "
        f"{ctx['turns_remaining']} remaining",
        f"target: {ctx['target'] or '-'}",
    ]
    if ctx["constraints"]:
        out.append("constraints:")
        out += [f"  - {c}" for c in ctx["constraints"]]
    cp = ctx["checkpoint"] or {}
    if cp.get("action") == "COMPACT_SUMMARY":
        out.append(f"checkpoint {cp.get('entry_id')} (T{cp.get('turn')}): {cp.get('summary')}")
    out.append("")
    entries = ctx["subsequent_entries"]
    if args.last and len(entries) > args.last:
        out.append(f"... {len(entries) - args.last} earlier entries hidden (--last 0 shows all)")
        entries = entries[-args.last:]
    if not entries:
        out.append("(no entries since the checkpoint)")
    for e in entries:
        out.append(_entry_line(e))
        if args.full:
            out += _entry_body(e)
    if ctx.get("ltm_memories"):
        out.append("")
        out.append(f"long-term memory ({ctx.get('ltm_source')}):")
        for m in ctx["ltm_memories"]:
            out.append(f"  {m.get('id')} [{m.get('category')}] {m.get('summary')}")
    out += ["", f"next: {next_step(t)}"]
    print("\n".join(out))


def cmd_declare(args, eng: BlastEngine) -> None:
    tid = args.topic or BlastEngine._new_topic_id()
    try:
        eid = eng.declare_topic(
            tid, title=args.title, target=_text(args.target) or "",
            constraints=args.constraint, budget_max_turns=args.budget,
            author=_author(args), summary=args.summary, refs=_split_ids(args.ref),
        )
    except TopicExistsError as e:
        raise CliError(str(e))
    _wrote(args, eng, tid, eid, [f"topic {tid}"])


def _record(args, eng: BlastEngine, action: str, **fields) -> None:
    tid = _resolve_topic(eng, args.topic)
    eid = BlastEngine._new_entry_id(eng.get_blackboard_state()["entries"])
    rels = _attach(eng, eid, args.attach)
    try:
        eng.record_turn(
            tid, action, entry_id=eid, turn=args.turn, summary=args.summary,
            refs=_split_ids(args.ref) + rels, author=_author(args), **fields,
        )
    except BaseException:
        _unattach(eng, rels)
        raise
    _wrote(args, eng, tid, eid)


def cmd_propose(args, eng):
    _record(args, eng, "PROPOSE", title=args.title, content=_text(args.content) or "",
            parent_id=args.parent, confidence=args.confidence,
            metadata=_json_arg(args.meta, "--meta"))


def cmd_spike(args, eng):
    _record(args, eng, "SPIKE_RESULT", finding=_text(args.finding), title=args.title,
            idea_id=args.idea, data=_json_arg(args.data, "--data"),
            confidence=args.confidence, confidence_delta=args.confidence_delta)


def cmd_critique(args, eng):
    _record(args, eng, "CRITIQUE", content=_text(args.content) or "", idea_id=args.idea,
            critique_type=args.type.upper(), title=args.title,
            data=_json_arg(args.data, "--data"), confidence_delta=args.confidence_delta)


def cmd_check(args, eng):
    tid = _resolve_topic(eng, args.topic)
    res = eng.check_turn_stop_rules(tid, max_stagnant_turns=args.max_stagnant,
                                    target_answered=args.target_answered)
    if args.json:
        print(json.dumps(res, indent=2))
        return
    lines = [f"{res['verdict']}" + (f" ({res['rule']})" if res["rule"] else "") + f": {res['reason']}",
             f"turn {res['turn']}, {res['turns_used']} used, {res['budget_remaining']} remaining"]
    if res["should_stop"]:
        lines.append(f"next: blast bb decide {tid} stop --reason \"...\", then resolve "
                     f"--status {res['recommended_status']}")
    else:
        lines.append(f"decider: {res['decider_prompt_hint']}")
        lines.append(f"next: blast bb decide {tid} stop|continue --reason \"<the specific open question, or why it is done>\"")
    print("\n".join(lines))


def cmd_decide(args, eng):
    tid = _resolve_topic(eng, args.topic)
    eid = BlastEngine._new_entry_id(eng.get_blackboard_state()["entries"])
    eng.decide_turn(
        tid, args.verdict.upper(), reason=_text(args.reason), turn=args.turn,
        summary=args.summary, refs=_split_ids(args.ref), author=_author(args, "decider"),
        target_answered=args.target_answered, max_stagnant_turns=args.max_stagnant, entry_id=eid,
    )
    rec = eng.get_blackboard_state(tid)["last_decider_check"] or {}
    extra = []
    if rec.get("verdict") != args.verdict.upper():
        extra.append(f"note: verdict forced to {rec.get('verdict')} by a mechanical stop rule")
    _wrote(args, eng, tid, eid, extra)


def _learnings(args) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for s in args.learning or []:
        items.append({"summary": _text(s)})
    if args.learnings:
        loaded = _json_arg(args.learnings, "--learnings")
        if not isinstance(loaded, list):
            raise CliError("--learnings must be a JSON list of {summary, category?, tags?, repo?, workspace?}")
        for it in loaded:
            items.append({"summary": it} if isinstance(it, str) else dict(it))
    for it in items:
        if not it.get("summary"):
            raise CliError("every learning needs a summary")
        it.setdefault("category", args.category)
        if args.repo:
            it.setdefault("repo", args.repo)
        if args.workspace:
            it.setdefault("workspace", args.workspace)
        if args.tag:
            it.setdefault("tags", list(args.tag))
    return items


def cmd_resolve(args, eng):
    tid = _resolve_topic(eng, args.topic)
    learnings = _learnings(args)
    t = eng.get_blackboard_state(tid)
    eid = BlastEngine._new_entry_id(eng.get_blackboard_state()["entries"])
    eng.resolve_topic(
        tid, conclusion=_text(args.conclusion), chosen_idea_id=args.chosen, status=args.status.upper(),
        turn=t["current_turn"] or None, learnings=learnings or None, summary=args.summary,
        refs=_split_ids(args.ref), author=_author(args, "decider"), entry_id=eid,
    )
    extra = [f"learnings -> long-term memory: {len(learnings)}"] if learnings else []
    _wrote(args, eng, tid, eid, extra)


def cmd_compact(args, eng):
    tid = _resolve_topic(eng, args.topic)
    sup = _split_ids(args.supersedes)
    if not sup:  # default: everything since the previous checkpoint
        ctx = eng.get_topic_turn_context(tid)
        sup = [e["entry_id"] for e in ctx["subsequent_entries"] if e.get("entry_id")]
    eid = eng.compact_topic(tid, summary=_text(args.summary), supersedes_refs=sup,
                            author=_author(args), refs=_split_ids(args.ref))
    _wrote(args, eng, tid, eid, [f"supersedes {len(sup)} entries"])


def cmd_extend(args, eng):
    tid = _resolve_topic(eng, args.topic)
    try:
        eid = eng.extend_topic_budget(tid, additional_turns=args.turns, reason=_text(args.reason) or "",
                                      author=args.author or "human")
    except PermissionError as e:
        raise CliError(str(e))
    _wrote(args, eng, tid, eid)


def cmd_ref(args, eng):
    try:
        res = eng.resolve_ref(args.ref)
    except ValueError as e:
        raise CliError(str(e))
    if res is None:
        raise CliError(f"ref {args.ref!r} not found")
    if res["type"] == "file" and not args.json:
        print(res["content"], end="" if res["content"].endswith("\n") else "\n")
    else:
        rec = dict(res.get("record") or res)
        rec.pop("embedding", None)
        print(json.dumps(rec, indent=2, default=str))


def cmd_mem_query(args, eng):
    res = eng.query_events(args.text, top_k=args.k, filter_workspace=args.workspace,
                           filter_repo=args.repo, filter_category=args.category)
    if args.json:
        print(json.dumps([{k: v for k, v in r.items() if k != "embedding"} for r in res], indent=2, default=str))
        return
    if not res:
        print("no matching memories")
    for r in res:
        score = r.get("score")
        s = f"{score:.2f} " if isinstance(score, (int, float)) else ""
        print(f"{s}{r.get('id')} [{r.get('category')}] {r.get('repo') or '-'}: {r.get('summary')}")


# --------------------------------------------------------------------------- hooks

def _read_hook_input() -> Dict[str, Any]:
    try:
        data = json.load(sys.stdin)
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def hook_session_start(args, eng) -> None:
    """Claude Code SessionStart: stdout becomes context. Silent when nothing is open."""
    topics = [t for t in eng.get_blackboard_state()["topics"].values() if _is_open(t)]
    if not topics:
        return
    lines = [f"blast blackboard at {eng.root.resolve()}:{len(topics)} open topic(s)"]
    for t in topics:
        lines.append(f"- {t['topic']} \"{t['title']}\" {t['turns_used']}/{t['budget_max_turns']} turns, {_flag(t)}")
    lines.append("Work on a topic with the blast-blackboard skill; `blast bb show <topic>` gives the turn context.")
    print("\n".join(lines))


def owed_by_transcript(eng: BlastEngine, transcript: str) -> List[str]:
    """Topics where this session wrote the pending record but has not finished the turn."""
    owed = []
    for t in eng.get_blackboard_state()["topics"].values():
        if not _is_open(t):
            continue
        pend = _pending_action(t)
        if pend and pend.get("entry_id") and pend["entry_id"] in transcript:
            owed.append(f"{t['topic']}: turn {t['current_turn']} action {pend['entry_id']} has no decider check. "
                        f"Run `blast bb check {t['topic']}` then `blast bb decide {t['topic']} continue|stop --reason ...`.")
            continue
        dc = t.get("last_decider_check") or {}
        if t["halted_by_decider"] and dc.get("verdict") == "STOP" and dc.get("entry_id", "") in transcript:
            owed.append(f"{t['topic']}: decider {dc['entry_id']} said STOP but the topic is not resolved. "
                        f"Run `blast bb resolve {t['topic']} --conclusion ... --learning ...`.")
    return owed


def hook_stop(args, eng) -> None:
    """Claude Code Stop / SubagentStop: block ending while this session owes a decider step."""
    data = _read_hook_input()
    if data.get("stop_hook_active"):
        return  # already blocked once this stop; never loop
    path = data.get("agent_transcript_path") if data.get("hook_event_name") == "SubagentStop" else None
    path = path or data.get("transcript_path")
    if not path:
        return
    try:
        transcript = Path(path).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    owed = owed_by_transcript(eng, transcript)
    if owed:
        reason = "blast turn protocol: finish the turn before stopping.\n" + "\n".join(owed)
        print(json.dumps({"decision": "block", "reason": reason}))


# --------------------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="blast", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--home", help="blast home (default $BLAST_HOME, else ~/.blast)")
    sub = p.add_subparsers(dest="group", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")

    def write_opts(sp, topic=True):
        if topic:
            sp.add_argument("topic", nargs="?", help="t_... (default: $BLAST_TOPIC or the only open topic)")
        sp.add_argument("--summary", help="one-line gist shown in bounded reads")
        sp.add_argument("--ref", action="append", help="b_/e_ id or refs/ path (repeat or comma-separate)")
        sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")

    def action_opts(sp):
        write_opts(sp)
        sp.add_argument("--attach", action="append", help="copy a file into refs/<entry_id>.<ext> and ref it")
        sp.add_argument("--turn", type=int, help="assert the turn number")
        sp.add_argument("--title")

    bb = sub.add_parser("bb", help="blackboard").add_subparsers(dest="cmd", required=True)

    sp = bb.add_parser("ls", parents=[common], help="list topics")
    sp.add_argument("--all", action="store_true", help="include closed topics")
    sp.set_defaults(fn=cmd_ls)

    sp = bb.add_parser("show", parents=[common], help="bounded context for the next turn")
    sp.add_argument("topic", nargs="?")
    sp.add_argument("--full", action="store_true", help="include content/finding/reason bodies")
    sp.add_argument("--last", type=int, default=0, help="only the last N entries since the checkpoint")
    sp.add_argument("--ltm", action="store_true", help="inject long-term memory (turn 1 only)")
    sp.add_argument("--repo")
    sp.add_argument("--workspace")
    sp.set_defaults(fn=cmd_show)

    sp = bb.add_parser("declare", parents=[common], help="declare a topic")
    sp.add_argument("title")
    sp.add_argument("--topic", help="topic id (default: generated t_<8hex>)")
    sp.add_argument("--target", help="what counts as answered")
    sp.add_argument("--constraint", action="append", help="repeatable")
    sp.add_argument("--budget", type=int, default=3, help="max turns (default 3)")
    write_opts(sp, topic=False)
    sp.set_defaults(fn=cmd_declare)

    sp = bb.add_parser("propose", parents=[common], help="turn action: propose an idea")
    action_opts(sp)
    sp.add_argument("--content", help="the proposal (text, -, or @file)")
    sp.add_argument("--parent", help="idea this refines")
    sp.add_argument("--confidence", type=float)
    sp.add_argument("--meta", help="JSON object")
    sp.set_defaults(fn=cmd_propose)

    sp = bb.add_parser("spike", parents=[common], help="turn action: record an empirical result")
    action_opts(sp)
    sp.add_argument("--finding", required=True, help="what was measured (text, -, or @file)")
    sp.add_argument("--idea", help="idea this tests")
    sp.add_argument("--data", help="JSON object of measurements")
    sp.add_argument("--confidence", type=float)
    sp.add_argument("--confidence-delta", type=float)
    sp.set_defaults(fn=cmd_spike)

    sp = bb.add_parser("critique", parents=[common], help="turn action: critique or endorse an idea")
    action_opts(sp)
    sp.add_argument("--type", default="CHALLENGE", help="CHALLENGE | ENDORSEMENT | ... (default CHALLENGE)")
    sp.add_argument("--idea", help="idea under review")
    sp.add_argument("--content", required=True, help="the critique (text, -, or @file)")
    sp.add_argument("--data", help="JSON object")
    sp.add_argument("--confidence-delta", type=float)
    sp.set_defaults(fn=cmd_critique)

    sp = bb.add_parser("check", parents=[common], help="mechanical stop rules (read-only)")
    sp.add_argument("topic", nargs="?")
    sp.add_argument("--target-answered", action="store_true")
    sp.add_argument("--max-stagnant", type=int, default=2)
    sp.set_defaults(fn=cmd_check)

    sp = bb.add_parser("decide", parents=[common], help="end the turn with a decider verdict")
    sp.add_argument("topic", nargs="?")
    sp.add_argument("verdict", type=str.lower, choices=["continue", "stop"])
    sp.add_argument("--reason", required=True)
    sp.add_argument("--target-answered", action="store_true")
    sp.add_argument("--max-stagnant", type=int, default=2)
    sp.add_argument("--turn", type=int)
    write_opts(sp, topic=False)
    sp.set_defaults(fn=cmd_decide)

    sp = bb.add_parser("resolve", parents=[common], help="close a topic, pushing learnings to LTM")
    write_opts(sp)
    sp.add_argument("--conclusion", required=True)
    sp.add_argument("--status", default="RESOLVED", type=str.upper,
                    choices=["RESOLVED", "ABANDONED", "BUDGET_LIMITED"])
    sp.add_argument("--chosen", help="winning idea b_...")
    sp.add_argument("--learning", action="append", help="one distilled, reusable fact (repeatable)")
    sp.add_argument("--learnings", help="JSON list (text, -, or @file) of {summary, category, tags, repo, workspace}")
    sp.add_argument("--category", default="decision", help="category for --learning items (default decision)")
    sp.add_argument("--tag", action="append", help="tag for --learning items")
    sp.add_argument("--repo")
    sp.add_argument("--workspace")
    sp.set_defaults(fn=cmd_resolve)

    sp = bb.add_parser("compact", parents=[common], help="checkpoint: collapse entries into one summary")
    write_opts(sp)
    sp.add_argument("--supersedes", action="append", help="ids (default: all since the last checkpoint)")
    sp.set_defaults(fn=cmd_compact)

    sp = bb.add_parser("extend", parents=[common], help="add turns / reopen (humans only)")
    sp.add_argument("topic", nargs="?")
    sp.add_argument("--turns", type=int, default=1)
    sp.add_argument("--reason", default="")
    sp.add_argument("--author", help="'human' (default) or 'decider'")
    sp.set_defaults(fn=cmd_extend)

    sp = bb.add_parser("ref", parents=[common], help="resolve b_/e_ ids or refs/ files")
    sp.add_argument("ref")
    sp.set_defaults(fn=cmd_ref)

    mem = sub.add_parser("mem", help="long-term memory").add_subparsers(dest="cmd", required=True)
    sp = mem.add_parser("query", parents=[common], help="hybrid search over active memories")
    sp.add_argument("text")
    sp.add_argument("--k", type=int, default=5)
    sp.add_argument("--repo")
    sp.add_argument("--workspace")
    sp.add_argument("--category")
    sp.set_defaults(fn=cmd_mem_query)

    hook = sub.add_parser("hook", help="Claude Code hook handlers").add_subparsers(dest="cmd", required=True)
    hook.add_parser("session-start").set_defaults(fn=hook_session_start, is_hook=True)
    hook.add_parser("stop").set_defaults(fn=hook_stop, is_hook=True)

    setup = sub.add_parser("setup", help="install agent integrations").add_subparsers(dest="cmd", required=True)
    sp = setup.add_parser("claude", help="install the skill + hooks into .claude/")
    sp.add_argument("--dir", help="project directory (default: $CLAUDE_PROJECT_DIR, else the git root, else cwd)")
    sp.add_argument("--user", action="store_true", help="install into ~/.claude instead")
    sp.add_argument("--blast-home", help="pin BLAST_HOME for this project (settings.local.json)")
    sp.set_defaults(fn=cmd_setup_claude, no_engine=True)
    return p


def cmd_setup_claude(args, eng=None) -> None:
    from .setup_claude import setup_claude
    for line in setup_claude(args.dir, user=args.user, blast_home=args.blast_home):
        print(line)
    print("restart Claude Code (or open /hooks) to load the hooks")


def main(argv: Optional[List[str]] = None, engine: Optional[BlastEngine] = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "is_hook", False):
        # Hooks must never break the agent session: fail open, silently.
        try:
            args.fn(args, engine or BlastEngine(root_dir=args.home))
        except Exception as e:  # noqa: BLE001
            print(f"blast hook {args.cmd}: {e}", file=sys.stderr)
        return 0
    if getattr(args, "no_engine", False):
        args.fn(args)
        return 0
    try:
        eng = engine or BlastEngine(root_dir=args.home)
        args.fn(args, eng)
        return 0
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code
    except (TurnOrderError, TopicClosedError) as e:
        print(f"refused: {e}", file=sys.stderr)
        tid = getattr(args, "topic", None) or os.environ.get("BLAST_TOPIC")
        try:
            tid = _resolve_topic(eng, tid)
            print(f"next: {next_step(eng.get_blackboard_state(tid))}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return 3
    except (ValueError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
