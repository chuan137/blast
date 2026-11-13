"""blast CLI: the agent-facing bash tool for the blackboard (and a thin LTM query).

Agents drive the turn loop with plain shell commands; every write goes through
BlastEngine, so the turn-order, budget and mechanical stop rules still apply.

    blast bb ls [--tag T ...]                    open tasks (with every given tag)
    blast bb number                              no-op: every task is numbered when created
    blast bb show [TASK]                        bounded context for the next turn + what to do next
    blast bb declare TITLE --target ... --constraint ... --tag ... --budget 3 [--auto [--max-cost 5]]
    blast bb record [TASK] --kind propose|spike|critique --summary ...
    blast bb check    [TASK]                    optional preview of mechanical stop rules
    blast bb decide   [TASK] continue|stop --summary ...
    blast bb resolve  [TASK] --summary ... --learning ... [--status RESOLVED] [--attach FILE] [--handoff TEXT]
    blast bb report   [TASK] [--item KEY] --summary ... [--handoff TEXT]  end a work item (REPORT)
    blast bb report   [TASK] [--item KEY] --blocked --reason TEXT         it cannot be met (BLOCKED)
    blast bb report   [TASK] [--item KEY] --summary ... [--items JSON|FILE|-] [--retry K,..] [--drop K,..]
                      [--close STATUS [--learning ...]]                   a director's (planner's) REPORT
    blast bb show     [TASK] --item KEY                 one work item: payload, the reports it waits for
    blast bb plan     [TASK] --decision ... / blast bb block [TASK] --step ID --reason ...  (legacy plan steps)
    blast bb reply    [TASK] --summary ...                 answer the planner's question
    blast bb checkpoint [TASK] --summary ...
    blast bb extend   [TASK] --turns 1 --summary ...     (humans only)
    blast bb tag      [TASK] --add T ... --remove T ...  change a task's tags (no turn)
    blast bb ref      t12.3 | t12#2 | e_... | refs/<file> | <project>:<ref>
    blast mem query TEXT [--scope project|all] [--repo R] [--k 5]
    blast project init ID [--root DIR] [--repo R ...]
    blast project ls | show | add-root ID [DIR] | add-repo ID REPO [...] | migrate ID [--root DIR]
    blast hook session-start | stop              Claude Code hooks (read hook JSON on stdin)
    blast setup claude [--user] [--blast-home H] [--project ID]  configure Claude's BLAST environment
    blast wrap [--bus URL] -- claude ...          run an agent with skill + hooks injected, traffic captured
    blast learn proxy | replay FILE...            standalone capture proxy / ingest capture logs
    blast learn run [--gate claude:haiku] [--writer claude:sonnet]  gate + write turns to LTM
    blast bus ls | tail CHANNEL [-f] | publish CHANNEL TYPE [JSON]     the event bus (see blast/bus.py)

Every board lives in a project ($BLAST_HOME/projects/<id>/); long-term memory is shared.
The project is --project, else $BLAST_PROJECT, else the registered project whose root
contains the current directory. bb commands refuse to run when none matches.
TASK may be omitted when $BLAST_TASK is set or exactly one task is open. It is a task
id (t12, or a hand-written id), a number (12 or #12) or words of the title. Messages are
numbered per task (t12.3); events (task updates, step starts, runs) separately (t12#2).
--summary is a message's only text (Markdown, max 1500 chars): the first line is the
headline shown in bounded reads, the rest elaborates. Longer material goes in --attach.
Text options accept a literal, "-" for stdin, or "@path" to read a file.
Author defaults to $BLAST_AUTHOR (else "agent"): the agent that decides or resolves signs it.
Agents only work on tasks tagged auto. An --auto task runs work items (docs/design/work-items.md):
records on the task (ITEM, REPORT, BLOCKED, ...) that the scheduler starts when they are ready.
Each item is one agent run, with the item key in $BLAST_ITEM, that ends with blast bb report
(or blast bb report --blocked). The planner is the director item: its REPORT adds items,
retries blocked ones, or closes the task.
Exit codes: 0 ok, 2 bad input, 3 refused by the turn, item or plan rules; nothing was written
(read the message and the "next:" line).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core import (
    BlastEngine,
    PlanRejected,
    TaskClosedError,
    TaskExistsError,
    TurnOrderError,
    entry_text,
    headline,
    normalize_tags,
)
from ..agents.prompting import after_lines, item_line, item_work, payload_lines
from ..agents.runs import running_keys
from ..agents.traits import AVAILABLE_ROLES_ENV, default_role_traits
from ..core.common import task_label
from ..core.items import DROP, ITEM, RETRY, ItemRejected, RoleTraits, item_state, items_of
from ..core.plans import is_auto_task, limits_from_env, plan_status, run_cost, step_report_entry
from ..core.projects import (
    NoProjectError,
    Project,
    ProjectError,
    add_repo,
    add_root,
    default_home,
    init_project,
    legacy_board,
    list_projects,
    load_project,
    migrate_legacy,
    project_for_path,
    resolve_project,
)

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
    """Who writes: --author, else $BLAST_AUTHOR (set for every agent run), else ``default``."""
    return args.author or os.environ.get("BLAST_AUTHOR") or default or "agent"


def _is_open(t: Dict[str, Any]) -> bool:
    return t["status"] == "EXPLORING"


def _resolve_task(eng: BlastEngine, given: Optional[str]) -> str:
    """TASK as typed: an id (t12, hand-written), a number (12, #12) or words of its title."""
    tid = given or os.environ.get("BLAST_TASK")
    if tid:
        try:
            return eng.find_task(tid)
        except LookupError as e:
            raise CliError(f"{e} (blast bb ls --all)")
    tasks = eng.get_blackboard_state()["tasks"]
    open_ids = [k for k, t in tasks.items() if _is_open(t)]
    if len(open_ids) == 1:
        return open_ids[0]
    if not open_ids:
        raise CliError("no open task; pass TASK or declare one (blast bb declare)")
    raise CliError("several open tasks, pass one: " + "; ".join(f"{k} {tasks[k]['title']!r}" for k in open_ids))


def _label(t: Dict[str, Any]) -> str:
    """tN once the task has a number, else its stored id."""
    return task_label(t["task"], t.get("number"))


def _ident(t: Dict[str, Any]) -> str:
    """The number, then the stored id when it differs: `t3  t_20094df9`."""
    return _label(t) if _label(t) == t["task"] else f"{_label(t)}  {t['task']}"


def _pending_action(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The action record of the current turn that still awaits a DECIDER_CHECK."""
    if not t.get("awaiting_decider"):
        return None
    for rec in reversed(t["messages"]):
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


def _roles() -> Dict[str, RoleTraits]:
    """The role -> traits mapping the engine validates items against: the built-in roles
    (shared with the scheduler), limited to $BLAST_PLAN_ROLES in a planner run."""
    raw = os.environ.get(AVAILABLE_ROLES_ENV)
    return default_role_traits(None if raw is None else [r.strip() for r in raw.split(",") if r.strip()])


def _directs(t: Dict[str, Any], key: str) -> bool:
    item = items_of(t["entries"]).get(key)
    return item is not None and bool((default_role_traits().get(item.role) or RoleTraits()).directs)


def _item_next(t: Dict[str, Any], key: Optional[str]) -> str:
    """next step on an open auto task: what the run of item ``key`` still owes, or (no item)
    where the task's items stand."""
    tid = _label(t)
    items = items_of(t["entries"])
    if key and key in items:
        st = item_state(t, key, running_keys(t["entries"]))
        if st in ("done", "blocked", "dropped"):
            return f"item {key} is {st}: its run is over. Reply with one line and stop."
        if _directs(t, key):
            return (f"end item {key} with one REPORT: blast bb report --summary \"...\" and --items '[...]', "
                    f"--retry KEY or --close STATUS")
        return (f"end item {key}: blast bb report --summary \"...\" --handoff \"...\" when its success "
                f"criterion is met, or blast bb report --blocked --reason \"...\" when it cannot be met")
    if not items:
        return "auto task with no items yet: the scheduler adds a planner item on its next scan."
    running = running_keys(t["entries"])
    counts: Dict[str, int] = {}
    for k in items:
        st = item_state(t, k, running)
        counts[st] = counts.get(st, 0) + 1
    where = ", ".join(f"{n} {st}" for st, n in counts.items())
    return f"auto task, items: {where}. The scheduler starts ready items; blast bb show {tid} --item KEY shows one."


def next_step(t: Dict[str, Any], tasks: Optional[Dict[str, Dict[str, Any]]] = None,
              item: Optional[str] = None) -> str:
    """One line telling the agent what the protocol expects next. On an auto task, ``item`` is
    the work item the caller runs ($BLAST_ITEM)."""
    tid = _label(t)
    if is_auto_task(t) and _is_open(t):
        return _item_next(t, item)
    if not _is_open(t):
        return f"task is {t['status']}; nothing to do (a human can reopen it with extend)."
    if t["awaiting_decider"]:
        return (f"turn {t['current_turn']} has its action. End the turn with "
                f"blast bb decide {tid} continue|stop --summary \"...\" "
                f"(optional preview: blast bb check {tid})")
    if t["halted_by_decider"]:
        return (f"decider said STOP. Close it: blast bb resolve {tid} --status RESOLVED|BUDGET_LIMITED|ABANDONED "
                f"--summary \"...\" --learning \"...\"")
    if t["turns_used"] >= t["budget_max_turns"]:
        return f"budget used up. blast bb resolve {tid} --status BUDGET_LIMITED --summary \"...\" (or ask a human to extend)"
    nt = t["current_turn"] + 1
    return (f"turn {nt}/{t['budget_max_turns']} is open: record exactly one action "
            f"(blast bb record {tid} --kind propose|spike|critique ...)")


def _entry_line(e: Dict[str, Any]) -> str:
    act = e.get("action", "?")
    turn = f"T{e['turn']}" if isinstance(e.get("turn"), int) else "--"
    tag = ""
    if act == "DECIDER_CHECK":
        tag = f"[{e.get('verdict')}] "
    elif act == "CRITIQUE":
        tag = f"[{e.get('critique_type', 'CRITIQUE')}] "
    elif act == "RESOLVE_TASK":
        tag = f"[{e.get('status')}] "
    elif act == "PLAN":
        tag = f"[{e.get('decision')}" + (
            " " + ", ".join(f"{s['id']}x{len(s['steps'])}" for s in e.get("stages") or [])
            if e.get("stages") else "") + "] "
    links = e.get("links") or []
    if links:
        link_text = ", ".join(f"{link['relation']} {link['id']}" for link in links)
        targets = {link["id"] for link in links}
    else:
        target = e.get("idea_id") or e.get("parent_id")
        link_text = target or ""
        targets = {target} if target else set()
    on = f" -> {link_text}" if link_text else ""
    line = f"{e.get('id', '?')} {turn:>3} {act:<15} {e.get('author') or '-'}{on}: {tag}{headline(entry_text(e))}"
    refs = [r for r in (e.get("refs") or []) if r not in targets]
    if refs:
        line += f"  (refs: {', '.join(refs)})"
    return line


def _entry_body(e: Dict[str, Any]) -> List[str]:
    out = []
    text, head = entry_text(e), headline(entry_text(e))
    rest = text[text.find(head) + len(head):].strip() if head in text else text
    if rest:  # the entry line already shows the headline
        out.append("    " + rest.replace("\n", "\n    "))
    if e.get("target"):
        out.append(f"    target: {e['target']}")
    if e.get("data") and e.get("action") not in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
        out.append(f"    data: {json.dumps(e['data'], sort_keys=True)}")
    if e.get("constraints"):
        out.append(f"    constraints: {'; '.join(e['constraints'])}")
    if e.get("action") == "TASK_CREATED" and e.get("tags"):
        out.append(f"    tags: {', '.join(e['tags'])}")
    return out


def _check_attachments(paths: Optional[List[str]]) -> None:
    for p in paths or []:
        if not Path(p).expanduser().resolve().is_file():
            raise CliError(f"--attach: no such file {Path(p).expanduser().resolve()}")


def _attach(eng: BlastEngine, eid: str, paths: Optional[List[str]]) -> tuple[List[str], List[str]]:
    """Register project files in place and copy external files into refs/."""
    rels: List[str] = []
    copied: List[tuple[Path, str]] = []
    for i, p in enumerate(paths or []):
        src = Path(p).expanduser().resolve()
        if not src.is_file():
            raise CliError(f"--attach: no such file {src}")
        try:
            rel = src.relative_to(eng.refs_dir.resolve()).as_posix()
            rel = f"refs/{rel}"
        except ValueError:
            name = f"{eid}{src.suffix or '.md'}" if i == 0 else f"{eid}_{src.stem}{src.suffix}"
            rel = f"refs/{name}"
            copied.append((src, rel))
        rels.append(rel)
    for src, rel in copied:
        shutil.copyfile(src, eng.project_dir / rel)
    return rels, [rel for _, rel in copied]


def _unattach(eng: BlastEngine, rels: List[str]) -> None:
    for rel in rels:
        try:
            (eng.project_dir / rel).unlink()
        except OSError:
            pass


def _ltm_scope(eng: BlastEngine, scope: Optional[str], repo: Optional[str]) -> Any:
    """LTM repo filter: explicit --repo wins, else the project's repos (or None for --scope all)."""
    explicit_repos = _split_ids([repo]) if repo is not None else []
    explicit_repo: Any = (explicit_repos[0] if len(explicit_repos) == 1 else explicit_repos) if explicit_repos else repo
    p = eng.project
    if p is None or (scope or "project") == "all":
        return explicit_repo
    proj_repo: Any = p.repos if len(p.repos) > 1 else p.repo
    return explicit_repo if repo is not None else proj_repo


def _emit(args: argparse.Namespace, payload: Dict[str, Any], lines: List[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print("\n".join(lines))


def _wrote(args, eng: BlastEngine, tid: str, eid: str, extra: Optional[List[str]] = None,
           payload: Optional[Dict[str, Any]] = None, item: Optional[str] = None) -> None:
    tasks = eng.get_blackboard_state()["tasks"]
    t = tasks[tid]
    rec = next((e for e in reversed(t["entries"]) if e.get("id") == eid), {})
    nxt = next_step(t, tasks, item)
    lines = [f"recorded {_entry_line(rec)}"] + (extra or []) + [f"next: {nxt}"]
    _emit(args, {"id": eid, "task": tid, "record": rec, "next": nxt, **(payload or {})}, lines)


# --------------------------------------------------------------------------- bb commands

def _tags(values: Optional[List[str]]) -> List[str]:
    """Repeatable, comma-separable tag options, normalized (lowercase, stripped).
    An empty piece ("", " ", "a,,b") is an error, not silently dropped."""
    try:
        return normalize_tags([piece for v in values or [] for piece in v.split(",")])
    except ValueError as e:
        raise CliError(str(e))


def cmd_ls(args, eng: BlastEngine) -> None:
    tasks = list(eng.get_blackboard_state()["tasks"].values())
    if not args.all:
        tasks = [t for t in tasks if _is_open(t)]
    want = _tags(getattr(args, "tag", None))
    if want:  # every given tag must be on the task
        tasks = [t for t in tasks if set(want) <= set(t["tags"])]
    if args.json:
        print(json.dumps([{k: t[k] for k in ("task", "number", "title", "status", "current_turn", "turns_used",
                                               "budget_max_turns", "awaiting_decider", "halted_by_decider", "tags")}
                          | {"label": _label(t), "flag": _flag(t)} for t in tasks], indent=2))
        return
    if not tasks:
        what = "open tasks" if not args.all else "tasks"
        print(f"no {what} in project {eng.project_id}" + (f" tagged {', '.join(want)}" if want else "")
              + ("" if args.all else " (--all shows closed ones)"))
        return
    board = eng.get_blackboard_state()["tasks"]
    for t in tasks:
        tags = f"  [{', '.join(t['tags'])}]" if t["tags"] else ""
        if is_auto_task(t):
            ps = plan_status(t)
            where = f"auto, {ps['plans']} plan(s), ${ps['cost_usd']:.2f}/${ps['max_cost_usd']:.2f}"
            print(f"{_ident(t)}  {where:<26} {_flag(t):<22} {t['title']}{tags}")
            continue
        turns = f"{t['turns_used']}/{t['budget_max_turns']} turns"
        print(f"{_ident(t)}  {turns:<10} {_flag(t):<22} {t['title']}{tags}")


def cmd_number(args, eng: BlastEngine) -> None:
    """Every task is numbered when it is created; kept so scripts calling it still work."""
    assigned = eng.number_tasks()
    if args.json:
        print(json.dumps({"assigned": assigned}, indent=2))
        return
    if not assigned:
        print(f"all tasks in project {eng.project_id} are already numbered")
        return
    titles = eng.get_blackboard_state()["tasks"]
    print(f"numbered {len(assigned)} task(s) in project {eng.project_id}:")
    for tid, n in assigned.items():
        print(f"{_ident(titles[tid])}  {titles[tid]['title']}")


def _env_item(eng: BlastEngine, tid: str, given_task: Optional[str]) -> Optional[str]:
    """$BLAST_ITEM, when it belongs to task ``tid``: no TASK was typed, or it is $BLAST_TASK."""
    key = os.environ.get("BLAST_ITEM")
    if not key or not given_task:
        return key or None
    env_task = os.environ.get("BLAST_TASK")
    try:
        return key if env_task and eng.find_task(env_task) == tid else None
    except LookupError:
        return None


def cmd_show(args, eng: BlastEngine) -> None:
    tid = _resolve_task(eng, args.task)
    key = getattr(args, "item", None) or _env_item(eng, tid, args.task)
    if key:
        _show_item(args, eng, tid, key)
        return
    repo = _ltm_scope(eng, "project", args.repo)
    ctx = eng.get_task_turn_context(tid, repo=repo, include_ltm=args.ltm)
    board = eng.get_blackboard_state()["tasks"]
    t = board[tid]
    ps = plan_status(t) if is_auto_task(t) else None
    if getattr(args, "all", False):  # interleave events with the messages since the checkpoint
        records = t["entries"]
        cp_id = (ctx["checkpoint"] or {}).get("id")
        if cp_id:
            records = records[next(i for i, r in enumerate(records) if r.get("id") == cp_id) + 1:]
        ctx["subsequent_entries"] = records
    if args.json:
        extra = {"plan_status": ps} if ps is not None else {}
        print(json.dumps(ctx | {"next": next_step(t, board)} | extra, indent=2, default=str))
        return
    out = [
        f"# {_label(t)}: {ctx['title']}" + (f" ({tid})" if _label(t) != tid else ""),
        f"status {_flag(t) if _is_open(t) else ctx['status']}, turns used {ctx['turns_used']}/{ctx['budget_max_turns']}, "
        f"{ctx['turns_remaining']} remaining",
        f"target: {ctx['target'] or '-'}",
    ]
    if ctx["tags"]:
        out.append(f"tags: {', '.join(ctx['tags'])}")
    if ctx["constraints"]:
        out.append("constraints:")
        out += [f"  - {c}" for c in ctx["constraints"]]
    if ps is not None:
        out += _plan_block(t, board, ps)
    cp = ctx["checkpoint"] or {}
    if cp.get("action") in ("CHECKPOINT", "COMPACT_SUMMARY"):
        out.append(f"checkpoint {cp.get('id')} (T{cp.get('turn')}): {cp.get('summary')}")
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
    out += ["", f"next: {next_step(t, board)}"]
    print("\n".join(out))


def _show_item(args, eng: BlastEngine, tid: str, key: str) -> None:
    """One work item: its fields and state, payload, and the REPORTs of the items it waits for.
    A director item also shows ``why``, every item of the task with its state and result, and
    the spend against the budget."""
    t = eng.get_blackboard_state()["tasks"][tid]
    item = items_of(t["entries"]).get(key)
    if item is None:
        raise CliError(f"task {tid} has no item {key!r} (blast bb show {tid} lists the task)")
    work = item_work(item, t, running_keys(t["entries"]))
    state = next(it["state"] for it in work["items"] if it["key"] == key)
    directs = _directs(t, key)
    nxt = next_step(t, None, key)
    if args.json:
        print(json.dumps({"task": tid, "item": key, "state": state, "directs": directs, "work": work,
                          "next": nxt}, indent=2, default=str))
        return
    out = [f"# {_label(t)} item {key}: {item.title}",
           f"task {_label(t)}: {t['title']} ({t['status']})" + (f", target: {t['target']}" if t.get("target") else "")]
    facts = [f"role {item.role}", f"state {state}"]
    if item.model:
        facts.append(f"model {item.model}")
    if item.after:
        facts.append(f"after {', '.join(item.after)}")
    facts.append(f"max_attempts {item.max_attempts}")
    if item.final:
        facts.append("final")
    if item.approve:
        facts.append("needs approval")
    out.append(", ".join(facts))
    if directs:
        why = (item.payload or {}).get("why") if isinstance(item.payload, dict) else None
        why = why or {}
        out += ["", f"why: {why.get('kind') or '-'}" + (f" (basis {why['basis_id']})" if why.get("basis_id") else "")]
        out += [f"  blocked {b.get('key')} ({b.get('role')}): {b.get('reason') or 'no reason given'}"
                for b in why.get("blocked") or []]
        cap = t.get("max_cost_usd")
        out.append(f"spend: ${run_cost(t['entries']):.2f}" + (f" of ${cap:.2f}" if cap is not None else " (no budget)"))
        others = [it for it in work["items"] if it["key"] != key]
        out += ["", "items:" if others else "items: none yet"] + [item_line(it) for it in others]
    else:
        out += ["", "payload:"] + [f"  {line}" for p in payload_lines(item.payload) for line in p.splitlines()]
        out += [""] + after_lines(work["after"])
    out += ["", f"next: {nxt}"]
    print("\n".join(out))


def _plan_block(t: Dict[str, Any], board: Dict[str, Dict[str, Any]], ps: Dict[str, Any]) -> List[str]:
    """The parent's plan as `blast bb show` prints it: spend, the latest decision, each
    stage of the running plan with its steps' tasks, their reports and how they closed."""
    out = [f"auto task: {ps['plans']} plan(s), spent ${ps['cost_usd']:.2f} of ${ps['max_cost_usd']:.2f}"]
    latest, plan = ps["latest"], ps["plan"]
    if latest is None:
        return out + ["plan: none yet"]
    out.append(f"latest decision {latest.get('id')}: {latest.get('decision')} by {latest.get('author')}"
               + (f" - {latest['question']}" if latest.get("question") else ""))
    if plan is None:
        return out
    out.append(f"plan {plan.get('id')}:")
    entries = t.get("messages") or []
    for i, st in enumerate(plan.get("stages") or []):
        if ps["stage_index"] is None or i > ps["stage_index"]:
            state = "not started"
        elif i < ps["stage_index"]:
            state = "done"
        else:
            state = "done" if ps["stage_done"] else "working"
        out.append(f"  stage {st['id']} ({state}):")
        for s in st["steps"]:
            sid = s["id"]
            rep_ = step_report_entry(entries, sid)
            blk = next((e for e in reversed(entries) if e.get("action") == "BLOCKED" and e.get("step") == sid), None)
            if rep_ is not None:
                where = "reported"
            elif blk is not None:
                where = "BLOCKED"
            elif i == ps["stage_index"] and sid in (ps["waiting"] or []):
                where = "working"
            else:
                where = "-"
            out.append(f"    {sid:<10} {s['role']:<11} {where:<22} {s['title']}")
            if rep_ is not None:
                files = [r for r in rep_.get("refs") or [] if str(r).startswith("refs/")]
                out.append(f"      report {rep_.get('id')}: {headline(entry_text(rep_))}"
                           + (f"  (handoff: {', '.join(files)})" if files else ""))
            elif blk is not None:
                out.append(f"      blocked {blk.get('id')}: {headline(entry_text(blk))}")
    for o in plan.get("outlook") or []:
        out.append(f"  later: {o}")
    return out


def cmd_declare(args, eng: BlastEngine) -> None:
    try:
        eid = eng.declare_task(
            args.task or None, title=args.title, target=_text(args.target) or "",
            constraints=args.constraint, budget_max_turns=args.budget,
            author=_author(args), summary=_text(args.summary), refs=_split_ids(args.ref),
            tags=_tags(args.tag), auto=args.auto, max_cost_usd=args.max_cost,
        )
    except (TaskExistsError, ValueError) as e:
        raise CliError(str(e))
    tid = eng.get_blackboard_state()["entries"][eid]["task"]
    _wrote(args, eng, tid, eid, [f"task {tid}: {args.title}"])


def _record(args, eng: BlastEngine, action: str, **fields) -> None:
    tid = _resolve_task(eng, args.task)
    copied_rels: List[str] = []

    def attach(msg_id: str) -> List[str]:  # under the board lock, once the id is assigned
        rels, copied = _attach(eng, msg_id, args.attach)
        copied_rels.extend(copied)
        return rels

    _check_attachments(args.attach)
    try:
        eid = eng.record_turn(
            tid, action, _text(args.summary), before_write=attach,
            refs=_split_ids(args.ref), author=_author(args),
            **fields,
        )
    except BaseException:
        _unattach(eng, copied_rels)
        raise
    _wrote(args, eng, tid, eid)


def cmd_record(args, eng):
    relation = {"propose": "refines", "spike": "tests", "critique": "reviews"}[args.kind]
    links = []
    for value in args.link or []:
        link_relation, separator, msg_id = value.partition("=")
        if not separator or not msg_id:
            raise CliError("--link must be RELATION=MESSAGE_ID")
        if link_relation != relation:
            raise CliError(f"--kind {args.kind} accepts --link {relation}=MESSAGE_ID")
        links.append({"relation": link_relation, "id": msg_id})

    if args.kind == "critique":
        if args.confidence is not None:
            raise CliError("--confidence is only valid for propose or spike actions")
        _record(args, eng, "CRITIQUE", links=links,
                critique_type=(args.verdict or "CHALLENGE").upper())
    elif args.kind == "propose":
        if args.verdict is not None:
            raise CliError("--verdict is only valid for critique actions")
        _record(args, eng, "PROPOSE", links=links, confidence=args.confidence)
    else:
        if args.verdict is not None:
            raise CliError("--verdict is only valid for critique actions")
        _record(args, eng, "SPIKE_RESULT", links=links, confidence=args.confidence)


def cmd_check(args, eng):
    tid = _resolve_task(eng, args.task)
    res = eng.check_turn_stop_rules(tid, max_stagnant_turns=args.max_stagnant)
    if args.json:
        print(json.dumps(res, indent=2))
        return
    lines = [f"{res['verdict']}" + (f" ({res['rule']})" if res["rule"] else "") + f": {res['reason']}",
             f"turn {res['turn']}, {res['turns_used']} used, {res['budget_remaining']} remaining"]
    if res["should_stop"]:
        lines.append(f"next: blast bb decide {tid} stop --summary \"...\", then resolve "
                     f"--status {res['recommended_status']}")
    else:
        lines.append(f"decider: {res['decider_prompt_hint']}")
        lines.append(f"next: blast bb decide {tid} stop|continue --summary \"<the specific open question, or why it is done>\"")
    print("\n".join(lines))


def cmd_decide(args, eng):
    tid = _resolve_task(eng, args.task)
    eid = eng.decide_turn(
        tid, args.verdict.upper(), _text(args.summary), turn=args.turn, refs=_split_ids(args.ref), author=_author(args),
        max_stagnant_turns=args.max_stagnant,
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
            raise CliError("--learnings must be a JSON list of {summary, category?, tags?, repo?}")
        for it in loaded:
            items.append({"summary": it} if isinstance(it, str) else dict(it))
    for it in items:
        if not it.get("summary"):
            raise CliError("every learning needs a summary")
        it.setdefault("category", args.category)
        if getattr(args, "repo", None):
            it.setdefault("repo", args.repo)
        if args.tag:
            it.setdefault("tags", list(args.tag))
    return items


def _attacher(eng: BlastEngine, args, text: Optional[str] = None, suffix: str = "note") -> tuple:
    """(before_write callback, list of copied refs to remove if the write is refused).

    ``text`` (from --note / --handoff) is written as refs/<entry id>-<suffix>.md, so an
    agent without a file-writing tool can still attach one."""
    copied_rels: List[str] = []

    def attach(msg_id: str) -> List[str]:  # under the board lock, once the id is assigned
        rels, copied = _attach(eng, msg_id, args.attach)
        copied_rels.extend(copied)
        if text and text.strip():
            rel = f"refs/{msg_id}-{suffix}.md"
            eng.refs_dir.mkdir(parents=True, exist_ok=True)
            (eng.project_dir / rel).write_text(text.rstrip("\n") + "\n", encoding="utf-8")
            copied_rels.append(rel)
            rels = rels + [rel]
        return rels

    _check_attachments(args.attach)
    return attach, copied_rels


def _new_tasks(eng: BlastEngine, before: set) -> List[Dict[str, Any]]:
    tasks = eng.get_blackboard_state()["tasks"]
    return [t for k, t in tasks.items() if k not in before]


def cmd_resolve(args, eng):
    tid = _resolve_task(eng, args.task)
    learnings = _learnings(args)
    board = eng.get_blackboard_state()["tasks"]
    t = board[tid]
    attach, copied = _attacher(eng, args, _text(args.handoff), "handoff")
    try:
        eid = eng.resolve_task(
            tid, _text(args.summary), chosen_idea_id=args.chosen, status=args.status.upper(),
            turn=t["current_turn"] or None, learnings=learnings or None,
            refs=_split_ids(args.ref), author=_author(args), before_write=attach,
        )
    except BaseException:
        _unattach(eng, copied)
        raise
    extra = [f"learnings -> long-term memory: {len(learnings)}"] if learnings else []
    _wrote(args, eng, tid, eid, extra)


def cmd_plan(args, eng):
    tid = _resolve_task(eng, args.task)
    stages = _json_arg(args.stages, "--stages") if args.stages else None
    if isinstance(stages, dict) and "stages" in stages:  # a whole plan document is fine too
        stages = stages["stages"]
    attach, copied = _attacher(eng, args, _text(args.note), "note")
    try:
        eid = eng.record_plan(
            tid, args.decision, _text(args.summary), stages=stages, question=_text(args.question),
            outlook=args.outlook, refs=_split_ids(args.ref), before_write=attach,
            learnings=_learnings(args) or None,
            author=_author(args, "claude-planner"), limits=limits_from_env(),
        )
    except BaseException:
        _unattach(eng, copied)
        raise
    extra = []
    closed = eng.get_blackboard_state()["tasks"][tid]["status"]
    if closed != "EXPLORING":
        extra.append(f"task closed ({closed})")
    _wrote(args, eng, tid, eid, extra)


ITEM_FIELDS = ("key", "title", "role", "model", "after", "max_attempts", "payload", "group")


def _items_arg(value: str) -> List[Dict[str, Any]]:
    """--items: a JSON array of item objects, inline, from a file (a path or @path), or "-" for
    stdin. Only the fields a director may set are accepted."""
    if value == "-" or value.startswith("@") or value.lstrip().startswith(("[", "{")):
        raw = _text(value)
    else:
        path = Path(value).expanduser()
        if not path.is_file():
            raise CliError(f"--items: no such file {path} (pass a JSON array inline, a file, or - for stdin)")
        raw = path.read_text(encoding="utf-8")
    try:
        items = json.loads(raw or "")
    except json.JSONDecodeError as e:
        raise CliError(f"--items is not valid JSON: {e}")
    if isinstance(items, list) and not items:
        raise CliError("--items is an empty array: leave --items out, or list the items to add")
    if not isinstance(items, list):
        raise CliError("--items must be a JSON array of item objects: "
                       "[{\"key\": ..., \"title\": ..., \"role\": ..., \"after\": [...], \"payload\": {...}}]")
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise CliError(f"--items[{i}] must be an object with key, title and role, got {it!r}")
        name = it.get("key") or f"#{i}"
        extra = sorted(set(it) - set(ITEM_FIELDS))
        if extra:
            raise CliError(f"--items: item {name!r} has unknown field(s) {', '.join(extra)}; "
                           f"an item has {', '.join(ITEM_FIELDS)}")
        missing = [f for f in ("key", "title", "role") if not it.get(f)]
        if missing:
            raise CliError(f"--items: item {name!r} needs {', '.join(missing)}")
        after = it.get("after", [])
        if not isinstance(after, list) or not all(isinstance(a, str) and a for a in after):
            raise CliError(f"--items: item {name!r}: after must be a list of item keys, got {after!r}")
    return items


def _check_available(items: List[Dict[str, Any]], roles: Dict[str, RoleTraits]) -> None:
    """A role the board knows but this server does not run ($BLAST_PLAN_ROLES): refuse it with
    the roles that do run, before the engine calls it unknown."""
    for it in items:
        role = it.get("role")
        if role not in roles and role in default_role_traits():
            raise ItemRejected(f"item {it.get('key')!r}: role {role!r} does not run on this server "
                               f"(roles: {', '.join(sorted(roles))})")


def _report_effects(eng: BlastEngine, tid: str, eid: str) -> List[str]:
    """What a director REPORT wrote with it: added items, retries, drops, the close."""
    entries = eng.get_blackboard_state()["tasks"][tid]["entries"]
    idx = next(i for i, e in enumerate(entries) if e.get("id") == eid)
    after = entries[idx + 1:]
    added = [e["key"] for e in after if e.get("action") == ITEM]
    retried = [e["item"] for e in after if e.get("action") == RETRY]
    dropped = [k for e in after if e.get("action") == DROP for k in e.get("keys") or []]
    closed = next((e for e in after if e.get("action") == "RESOLVE_TASK"), None)
    out = []
    if added:
        out.append(f"added items: {', '.join(added)}")
    if retried:
        out.append(f"retried: {', '.join(retried)}")
    if dropped:
        out.append(f"dropped: {', '.join(dropped)}")
    if closed:
        out.append(f"task closed ({closed.get('status')})")
    return out


def cmd_report(args, eng):
    """End a work item: a REPORT (its success criterion was met), or with --blocked a BLOCKED
    (it cannot be met). A director's REPORT may add items, retry or drop blocked ones, or close
    the task; the engine validates it and writes it in one append, or writes nothing."""
    tid = _resolve_task(eng, args.task)
    key = args.item or _env_item(eng, tid, args.task)
    if not key:
        raise CliError("blast bb report ends a work item: pass --item KEY (an item run has it in $BLAST_ITEM)")
    directing = [f for f, v in (("--items", args.items is not None), ("--drop", args.drop), ("--retry", args.retry),
                                ("--close", args.close)) if v]
    learns = args.learning or args.learnings
    if args.blocked:
        others = directing + [f for f, v in (("--summary", args.summary), ("--handoff", args.handoff),
                                             ("--attach", args.attach), ("--learning", learns)) if v]
        if others:
            raise CliError(f"--blocked takes only --reason, not {', '.join(others)}")
        reason = _text(args.reason) or ""
        if not reason.strip():
            raise CliError("--blocked needs --reason: why the item's success criterion cannot be met")
        eid = eng.block_item(tid, key, reason, author=_author(args))
        _wrote(args, eng, tid, eid, item=key)
        return
    if args.reason is not None:
        raise CliError("--reason goes with --blocked; a REPORT says what was done in --summary")
    summary = _text(args.summary)
    if not summary or not summary.strip():
        raise CliError("blast bb report needs --summary (or --blocked --reason ... when the item cannot be met)")
    if learns and not args.close:
        raise CliError("--learning and --learnings go with --close")
    roles = _roles()
    items = _items_arg(args.items) if args.items is not None else None
    if items:
        _check_available(items, roles)
    close = {"status": args.close, "learnings": _learnings(args) or None} if args.close else None
    attach, copied = _attacher(eng, args, _text(args.handoff), "handoff")
    try:
        eid = eng.report_item(tid, key, summary, roles=roles, items=items, drop=_split_ids(args.drop),
                              retry=_split_ids(args.retry), close=close, refs=_split_ids(args.ref),
                              author=_author(args), before_write=attach)
    except BaseException:
        _unattach(eng, copied)
        raise
    extra = _report_effects(eng, tid, eid) if directing else []
    _wrote(args, eng, tid, eid, extra, item=key)


def cmd_reply(args, eng):
    tid = _resolve_task(eng, args.task)
    eid = eng.reply_task(tid, _text(args.summary), author=_author(args, "human"), refs=_split_ids(args.ref))
    _wrote(args, eng, tid, eid)


def cmd_block(args, eng):
    """Record BLOCKED on a legacy plan step. A work item ends blocked with blast bb report --blocked."""
    tid = _resolve_task(eng, args.task)
    step_id = args.step
    if not step_id:
        raise CliError("blast bb block requires --step <step-id>; a work item ends with "
                       "blast bb report --blocked --reason ...")
    reason = _text(args.reason) or ""
    if not reason.strip():
        raise CliError("blast bb block requires --reason")
    eid = eng.block_step(tid, step_id, reason, author=_author(args))
    _wrote(args, eng, tid, eid)


def cmd_checkpoint(args, eng):
    tid = _resolve_task(eng, args.task)
    eid = eng.checkpoint_task(tid, summary=_text(args.summary) or "",
                               author=_author(args), refs=_split_ids(args.ref))
    _wrote(args, eng, tid, eid)


def cmd_extend(args, eng):
    tid = _resolve_task(eng, args.task)
    try:
        eid = eng.extend_task_budget(tid, additional_turns=args.turns, summary=_text(args.summary) or "",
                                      author=args.author or "human")
    except PermissionError as e:
        raise CliError(str(e))
    _wrote(args, eng, tid, eid)


def cmd_tag(args, eng):
    tid = _resolve_task(eng, args.task)
    add, remove = _tags(args.add), _tags(args.remove)
    if not add and not remove:
        raise CliError("pass --add and/or --remove")
    eid = eng.tag_task(tid, add=add, remove=remove, summary=_text(args.summary) or "", author=_author(args))
    if eid is None:
        tags = eng.get_blackboard_state(tid)["tags"]
        _emit(args, {"id": None, "task": tid, "tags": tags},
              [f"no change: {tid} tags are {', '.join(tags) or '(none)'}"])
        return
    _wrote(args, eng, tid, eid, [f"tags: {', '.join(eng.get_blackboard_state(tid)['tags']) or '(none)'}"])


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
    repo = _ltm_scope(eng, args.scope, args.repo)
    res = eng.query_memories(args.text, top_k=args.k,
                           filter_repo=repo, filter_category=args.category)
    if args.json:
        print(json.dumps([{k: v for k, v in r.items() if k != "embedding"} for r in res], indent=2, default=str))
        return
    if not res:
        print("no matching memories")
    for r in res:
        score = r.get("score")
        s = f"{score:.2f} " if isinstance(score, (int, float)) else ""
        repo = (r.get("metadata") or {}).get("repo") or r.get("repo") or "-"
        print(f"{s}{r.get('id')} [{r.get('category')}] {repo}: {r.get('summary')}")


# --------------------------------------------------------------------------- hooks

def _hook_debug(message: str, **fields: Any) -> None:
    if os.environ.get("BLAST_HOOK_DEBUG") == "1":
        print(f"[blast hook] {message} {json.dumps(fields, default=str)}", file=sys.stderr)


def _read_hook_input() -> Dict[str, Any]:
    _hook_debug("waiting for JSON on stdin")
    try:
        data = json.load(sys.stdin)
        if isinstance(data, dict):
            _hook_debug("received input", keys=sorted(data), cwd=data.get("cwd"),
                        event=data.get("hook_event_name"))
        else:
            _hook_debug("ignoring non-object input", input_type=type(data).__name__)
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError) as error:
        _hook_debug("cannot read hook input", error=str(error))
        return {}


def _hook_project_engine(args, eng: BlastEngine, data: Dict[str, Any]) -> Optional[BlastEngine]:
    """The session's project: the engine's own, else --project / $BLAST_PROJECT / the hook's cwd."""
    if eng.project is not None:
        return eng
    cwd = data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    explicit = _project_arg(args)
    try:
        proj, _ = resolve_project(eng.root, explicit=explicit, cwd=cwd)
    except ProjectError:
        if explicit:
            return None
        proj = project_for_path(eng.root, cwd)
        if proj is None:
            return None
    return eng.for_project(proj.id)


def hook_session_start(args, eng) -> None:
    """Claude Code SessionStart: stdout becomes context. Lists the open tasks of this
    session's project only; silent when there are none or no project matches."""
    data = _read_hook_input()
    context = _session_context(args, eng, data)
    if context:
        print(context)


def hook_copilot_session_start(args, eng) -> None:
    """Copilot CLI sessionStart consumes JSON additionalContext, not plain text."""
    data = _read_hook_input()
    context = _session_context(args, eng, data)
    if context:
        print(json.dumps({"additionalContext": context}))


def _session_context(args, eng, data: Dict[str, Any]) -> Optional[str]:
    _hook_debug("resolving session project", home=eng.root,
                cwd=data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    peng = _hook_project_engine(args, eng, data)
    if peng is None:
        legacy = legacy_board(eng.root)
        _hook_debug("no matching project", legacy_board=legacy)
        if legacy:
            return (f"blast: {legacy} is a pre-project board, and blast bb commands refuse to run until it is "
                    f"moved into a project: blast project migrate <id> --root <repo dir>")
        return
    tasks = [t for t in peng.get_blackboard_state()["tasks"].values() if _is_open(t)]
    _hook_debug("project resolved", project=peng.project_id, open_tasks=len(tasks))
    if not tasks:
        _hook_debug("no open tasks; no context emitted")
        return
    lines = [f"blast project {peng.project_id} ({peng.project_dir}): {len(tasks)} open task(s)"]
    for t in tasks:
        lines.append(f"- {_ident(t)} \"{t['title']}\" {t['turns_used']}/{t['budget_max_turns']} turns, {_flag(t)}")
    lines.append("Work on a task with the blast-blackboard skill; `blast bb show <task>` gives the turn context.")
    _hook_debug("session context emitted", tasks=[t["task"] for t in tasks])
    return "\n".join(lines)


def owed_by_transcript(eng: BlastEngine, transcript: str) -> List[str]:
    """Tasks of eng's project where this session wrote the pending record but has not
    finished the turn."""
    owed = []
    pid = eng.project_id

    def wrote(eid: str) -> bool:  # the line _wrote prints; a bare id also shows up in reads (show, ls refs/)
        # Bounded: "recorded t1.1" must not match "recorded t1.12".
        # A full stop may end the sentence ("recorded t1.1."); a digit after it may not.
        return bool(eid) and re.search(rf"recorded {re.escape(eid)}(?!\w|\.\d)", transcript) is not None

    for t in eng.get_blackboard_state()["tasks"].values():
        if not _is_open(t):
            continue
        tid = t["task"]
        pend = _pending_action(t)
        if pend and wrote(pend.get("id", "")):
            owed.append(f"{pid}:{tid}: turn {t['current_turn']} action {pend['id']} has no decider check. "
                        f"Run `blast bb decide {tid} continue|stop --summary ... --project {pid}` "
                        f"(optional preview: `blast bb check {tid} --project {pid}`).")
            continue
        dc = t.get("last_decider_check") or {}
        if t["halted_by_decider"] and dc.get("verdict") == "STOP" and wrote(dc.get("id", "")):
            handoff = " --handoff ..." if t.get("plan_link") else ""
            owed.append(f"{pid}:{tid}: decider {dc['id']} said STOP but the task is not resolved. "
                        f"Run `blast bb resolve {tid} --summary ... --learning ...{handoff} --project {pid}`"
                        + (" (a plan step needs its handoff doc)." if handoff else "."))
    return owed


def hook_stop(args, eng) -> None:
    """Claude/Copilot stop: block ending while this session owes a decider step.
    Checks every project of the home: a session can write to another project with --project."""
    data = _read_hook_input()
    if data.get("stop_hook_active"):
        return  # already blocked once this stop; never loop
    path = data.get("agent_transcript_path") if data.get("hook_event_name") == "SubagentStop" else None
    path = path or data.get("transcript_path") or data.get("transcriptPath")
    if not path:
        return
    try:
        transcript = Path(path).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    owed: List[str] = []
    for p in list_projects(eng.root):
        peng = eng if p.id == eng.project_id else eng.for_project(p.id)
        owed += owed_by_transcript(peng, transcript)
    if owed:
        reason = "blast turn protocol: finish the turn before stopping.\n" + "\n".join(owed)
        print(json.dumps({"decision": "block", "reason": reason}))


# --------------------------------------------------------------------------- projects

def _home(args) -> Path:
    return default_home(args.home)


def _project_arg(args) -> Optional[str]:
    return getattr(args, "project_sub", None) or getattr(args, "project", None)


def _default_root() -> str:
    from .setup_claude import project_root
    return str(project_root())


def _resolve_roots(args) -> List[str]:
    if args.no_root:
        return []
    if args.root:
        return [str(Path(r).expanduser().resolve()) for r in args.root]
    return [_default_root()]


def _project_line(p: Project, open_count: Optional[int] = None, current: bool = False) -> str:
    repos_str = ", ".join(p.repos) if p.repos else (p.repo or "-")
    n = "" if open_count is None else f"  {open_count} open"
    roots = ", ".join(p.roots) or "(no roots: --project / $BLAST_PROJECT only)"
    return f"{'*' if current else ' '} {p.id:<20} repo {repos_str}{n}  roots {roots}"


def _open_count(home: Path, p: Project) -> int:
    eng = BlastEngine(str(home), project=p.id)
    return sum(1 for t in eng.get_blackboard_state()["tasks"].values() if _is_open(t))


def _legacy_note(home: Path) -> List[str]:
    legacy = legacy_board(home)
    if not legacy:
        return []
    return [f"note: {legacy} is a pre-project board; move it into a project with "
            f"`blast project migrate <id> --root <repo dir>`"]


def _default_repos(args, roots: List[str]) -> List[str]:
    given = _split_ids(args.repo if isinstance(args.repo, list) else ([args.repo] if args.repo else []))
    if given:
        return given
    from_roots = [Path(r).name for r in roots if Path(r).name]
    return from_roots or [args.id]


def cmd_project_init(args) -> None:
    home = _home(args)
    roots = _resolve_roots(args)
    repos = _default_repos(args, roots)
    p = init_project(home, args.id, roots=roots, name=args.name, repos=repos)
    lines = [f"project {p.id} registered at {p.dir}", _project_line(p)]
    _emit(args, {"project": p.to_dict(), "dir": str(p.dir)}, lines + _legacy_note(home))


def cmd_project_add_root(args) -> None:
    p = add_root(_home(args), args.id, str(Path(args.dir).expanduser()) if args.dir else _default_root())
    _emit(args, {"project": p.to_dict()}, [_project_line(p)])


def cmd_project_add_repo(args) -> None:
    repos = _split_ids(args.repos)
    if not repos:
        raise CliError("pass at least one repo name")
    p = add_repo(_home(args), args.id, repos)
    _emit(args, {"project": p.to_dict()}, [_project_line(p)])


def cmd_project_ls(args) -> None:
    home = _home(args)
    try:
        current = resolve_project(home, explicit=_project_arg(args))[0].id
    except (NoProjectError, ValueError):
        current = None
    projects = list_projects(home)
    if args.json:
        print(json.dumps([p.to_dict() | {"dir": str(p.dir), "open_tasks": _open_count(home, p),
                                         "current": p.id == current} for p in projects], indent=2))
        return
    lines = [_project_line(p, _open_count(home, p), p.id == current) for p in projects]
    if not projects:
        lines = [f"no projects in {home} (blast project init <id>)"]
    print("\n".join(lines + _legacy_note(home)))


def cmd_project_show(args) -> None:
    home = _home(args)
    p, how = resolve_project(home, explicit=_project_arg(args))
    repos_str = ", ".join(p.repos) if p.repos else (p.repo or "-")
    _emit(args, {"project": p.to_dict(), "dir": str(p.dir), "resolved_by": how},
          [f"{p.id} (from {how})", f"dir       {p.dir}",
           f"repo      {repos_str}", f"roots     {', '.join(p.roots) or '-'}"])


def cmd_project_migrate(args) -> None:
    home = _home(args)
    roots = _resolve_roots(args)
    given = _split_ids(args.repo if isinstance(args.repo, list) else ([args.repo] if args.repo else []))
    try:
        load_project(home, args.id)
        repos = given
    except ValueError:
        repos = _default_repos(args, roots)
    res = migrate_legacy(home, args.id, roots=roots, name=args.name, repos=repos)
    _emit(args, res, [f"moved {len(res['moved'])} item(s) into {res['dir']}"] +
          [f"  {m}" for m in res["moved"][:20]] +
          ([f"  ... {len(res['moved']) - 20} more"] if len(res["moved"]) > 20 else []))


# --------------------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="blast", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--home", help="blast home (default $BLAST_HOME, else ~/.blast)")
    p.add_argument("--project", help="project id (default $BLAST_PROJECT, else the project whose root holds cwd)")
    sub = p.add_subparsers(dest="group", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    # Also accepted after the subcommand; a separate dest so it can't clobber the global one.
    common.add_argument("--project", dest="project_sub", metavar="ID", help=argparse.SUPPRESS)

    def write_opts(sp, task=True, summary_required=True):
        if task:
            sp.add_argument("task", nargs="?", help="t12, 12, #12, a hand-written id, or title words (default: $BLAST_TASK or the only open task)")
        sp.add_argument("--summary", required=summary_required,
                        help="the entry's text, Markdown (text, -, or @file; max 1500 chars): "
                             "headline first line, then the elaboration")
        sp.add_argument("--ref", action="append", help="message id (t12.3), e_ id or refs/ path (repeat or comma-separate)")
        sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")

    def record_opts(sp):
        write_opts(sp)
        sp.add_argument("--attach", action="append", help="attach a project file in place, or copy an external file into refs/")

    bb = sub.add_parser("bb", help="blackboard").add_subparsers(dest="cmd", required=True)

    sp = bb.add_parser("ls", parents=[common], help="list tasks")
    sp.add_argument("--all", action="store_true", help="include closed tasks")
    sp.add_argument("--tag", action="append", help="only tasks with this tag (repeatable: all must match)")
    sp.set_defaults(fn=cmd_ls)

    sp = bb.add_parser("number", parents=[common],
                       help="no-op kept for scripts: every task is numbered when it is created")
    sp.set_defaults(fn=cmd_number)

    sp = bb.add_parser("show", parents=[common], help="bounded context for the next turn, or one work item")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--item", help="show this work item: payload, the reports it waits for "
                                   "(default $BLAST_ITEM in an item run)")
    sp.add_argument("--full", action="store_true", help="full summaries, not just headlines")
    sp.add_argument("--last", type=int, default=0, help="only the last N records since the checkpoint")
    sp.add_argument("--all", action="store_true",
                    help="also show events (task updates, step starts, agent runs) between the messages")
    sp.add_argument("--ltm", action="store_true", help="inject long-term memory (turn 1 only)")
    sp.add_argument("--repo")
    sp.set_defaults(fn=cmd_show)

    sp = bb.add_parser("declare", parents=[common], help="declare a task")
    sp.add_argument("title")
    sp.add_argument("--task", help="hand-written task id, no '.' '#' ':' '/' (default: the next number, t1, t2, ...)")
    sp.add_argument("--target", help="what counts as answered")
    sp.add_argument("--constraint", action="append", help="repeatable")
    sp.add_argument("--budget", type=int, default=3, help="max turns (default 3)")
    sp.add_argument("--tag", action="append", help="task tag (repeatable or comma-separated)")
    sp.add_argument("--auto", action="store_true",
                    help="hand the task to the planner: it plans, and child tasks do the work")
    sp.add_argument("--max-cost", type=float, metavar="USD",
                    help="with --auto: what all its agent runs may spend (default 5)")
    write_opts(sp, task=False, summary_required=False)
    sp.set_defaults(fn=cmd_declare)

    sp = bb.add_parser("record", parents=[common], help="record a turn contribution")
    sp.add_argument("--kind", required=True, choices=["propose", "spike", "critique"],
                    help="action kind")
    record_opts(sp)
    sp.add_argument("--link", action="append", metavar="RELATION=ENTRY_ID",
                    help="typed link: refines=ID, tests=ID, or reviews=ID, ID a message id like t12.3 (repeatable)")
    sp.add_argument("--verdict", choices=["CHALLENGE", "ENDORSEMENT"],
                    type=str.upper, help="critique judgment")
    sp.add_argument("--confidence", type=float, help="proposal or spike confidence")
    sp.set_defaults(fn=cmd_record)

    sp = bb.add_parser("check", parents=[common], help="optional read-only preview of mechanical stop rules")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--max-stagnant", type=int, default=2)
    sp.set_defaults(fn=cmd_check)

    sp = bb.add_parser("decide", parents=[common], help="end the turn with a decider verdict")
    sp.add_argument("task", nargs="?")
    sp.add_argument("verdict", type=str.lower, choices=["continue", "stop"])
    sp.add_argument("--max-stagnant", type=int, default=2)
    sp.add_argument("--turn", type=int)
    write_opts(sp, task=False)
    sp.set_defaults(fn=cmd_decide)

    sp = bb.add_parser("resolve", parents=[common], help="close a task, pushing learnings to LTM")
    record_opts(sp)
    sp.add_argument("--status", default="RESOLVED", type=str.upper,
                    choices=["RESOLVED", "ABANDONED", "BUDGET_LIMITED"])
    sp.add_argument("--chosen", help="winning idea message id (t12.3)")
    sp.add_argument("--learning", action="append", help="one distilled, reusable fact (repeatable)")
    sp.add_argument("--learnings", help="JSON list (text, -, or @file) of {summary, category, tags, repo}")
    sp.add_argument("--category", default="decision", help="category for --learning items (default decision)")
    sp.add_argument("--tag", action="append", help="tag for --learning items")
    sp.add_argument("--repo")
    sp.add_argument("--handoff", help="handoff doc text (text, -, or @file), saved as refs/<entry>-handoff.md")
    sp.set_defaults(fn=cmd_resolve)

    sp = bb.add_parser("plan", parents=[common], help="the planner's decision on an --auto task")
    record_opts(sp)
    sp.add_argument("--decision", required=True, type=str.lower,
                    choices=["plan", "next", "escalate", "done", "give_up", "ask"])
    sp.add_argument("--stages", help="with --decision plan: JSON list of stages (text, -, or @file); "
                                     "see docs/design/planner.md")
    sp.add_argument("--question", help="with --decision ask: what to ask the person (text, -, or @file)")
    sp.add_argument("--outlook", action="append", help="a later step not planned yet (repeatable)")
    sp.add_argument("--note", help="optional planner note: analysis worth keeping (text, -, or @file), "
                                   "saved as refs/<entry>-note.md")
    sp.add_argument("--learning", action="append", help="with done/give_up: one reusable fact for LTM (repeatable)")
    sp.add_argument("--learnings", help="with done/give_up: JSON list (text, -, or @file) of {summary, category, tags, repo}")
    sp.add_argument("--category", default="decision", help="category for --learning items (default decision)")
    sp.add_argument("--tag", action="append", help="tag for --learning items")
    sp.set_defaults(fn=cmd_plan)

    sp = bb.add_parser("report", parents=[common],
                       help="end a work item: a REPORT (its success criterion was met) or --blocked")
    write_opts(sp, summary_required=False)
    sp.add_argument("--item", help="the item key (default $BLAST_ITEM)")
    sp.add_argument("--attach", action="append", help="attach a project file in place, or copy an external file into refs/")
    sp.add_argument("--handoff", help="handoff doc text (text, -, or @file), saved as refs/<entry>-handoff.md")
    sp.add_argument("--blocked", action="store_true",
                    help="the success criterion cannot be met: write BLOCKED with --reason instead of a REPORT")
    sp.add_argument("--reason", help="with --blocked: why (text, -, or @file)")
    sp.add_argument("--items", metavar="JSON|FILE|-",
                    help="director only: a JSON array of items to add (inline, a file, or - for stdin); "
                         "fields key, title, role, model, after, max_attempts, payload, group")
    sp.add_argument("--drop", action="append", metavar="KEY[,KEY]",
                    help="director only: drop these items and their dependants (repeat or comma-separate)")
    sp.add_argument("--retry", action="append", metavar="KEY[,KEY]",
                    help="director only: run these blocked items again (repeat or comma-separate)")
    sp.add_argument("--close", type=str.upper, choices=list(CLOSED),
                    help="director only: close the task with this status; the summary is the task's result")
    sp.add_argument("--learning", action="append", help="with --close: one reusable fact for LTM (repeatable)")
    sp.add_argument("--learnings", help="with --close: JSON list (text, -, or @file) of {summary, category, tags, repo}")
    sp.add_argument("--category", default="decision", help="category for --learning items (default decision)")
    sp.add_argument("--tag", action="append", help="tag for --learning items")
    sp.add_argument("--repo", help="repo for --learning items")
    sp.set_defaults(fn=cmd_report)

    sp = bb.add_parser("block", parents=[common],
                       help="record a legacy plan step as blocked (a work item: blast bb report --blocked)")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--step", required=False, help="step id")
    sp.add_argument("--reason", help="why the step is blocked (text, -, or @file)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")
    sp.set_defaults(fn=cmd_block)

    sp = bb.add_parser("reply", parents=[common], help="answer the planner's question on an --auto task")
    write_opts(sp)
    sp.set_defaults(fn=cmd_reply)

    sp = bb.add_parser("checkpoint", parents=[common], help="replace prior turn context with a cumulative summary")
    write_opts(sp)
    sp.set_defaults(fn=cmd_checkpoint)

    sp = bb.add_parser("extend", parents=[common], help="add turns / reopen (humans only)")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--turns", type=int, default=1)
    sp.add_argument("--summary", default="", help="why (text, -, or @file)")
    sp.add_argument("--author", help="must be 'human' (the default): only people extend a budget")
    sp.set_defaults(fn=cmd_extend)

    sp = bb.add_parser("tag", parents=[common], help="add or remove task tags (takes no turn)")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--add", action="append", help="tag to add (repeatable or comma-separated)")
    sp.add_argument("--remove", action="append", help="tag to remove (repeatable or comma-separated)")
    sp.add_argument("--summary", default="", help="why (text, -, or @file; default lists the change)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")
    sp.set_defaults(fn=cmd_tag)

    sp = bb.add_parser("ref", parents=[common], help="resolve board ids (t12.3, t12#2), e_ ids, refs/ files, or <project>:<ref>")
    sp.add_argument("ref")
    sp.set_defaults(fn=cmd_ref, project_mode="optional")

    mem = sub.add_parser("mem", help="long-term memory").add_subparsers(dest="cmd", required=True)
    sp = mem.add_parser("query", parents=[common], help="hybrid search over active memories")
    sp.add_argument("text")
    sp.add_argument("--k", type=int, default=5)
    sp.add_argument("--scope", choices=["project", "all"], default="project",
                    help="project = its repo(s); all = no repo filter (default project, "
                         "or all outside a project)")
    sp.add_argument("--repo")
    sp.add_argument("--category")
    sp.set_defaults(fn=cmd_mem_query, project_mode="optional")

    proj = sub.add_parser("project", help="projects: one blackboard each, shared LTM").add_subparsers(
        dest="cmd", required=True)
    sp = proj.add_parser("init", parents=[common], help="register a project")
    sp.add_argument("id", help="a-z 0-9 . _ - (e.g. blast)")
    sp.add_argument("--root", action="append",
                    help="directory whose subtree uses this project (repeatable; default: the git root, else cwd)")
    sp.add_argument("--no-root", action="store_true", help="no root: reachable via --project / $BLAST_PROJECT only")
    sp.add_argument("--name")
    sp.add_argument("--repo", action="append",
                    help="LTM repo(s) for this project (repeatable or comma-separated; default: the root's dir name)")
    sp.set_defaults(fn=cmd_project_init, no_engine=True)
    sp = proj.add_parser("ls", parents=[common], help="list projects (* = the current one)")
    sp.set_defaults(fn=cmd_project_ls, no_engine=True)
    sp = proj.add_parser("show", parents=[common], help="the current project and how it was resolved")
    sp.set_defaults(fn=cmd_project_show, no_engine=True)
    sp = proj.add_parser("add-root", parents=[common], help="add a directory to a project")
    sp.add_argument("id")
    sp.add_argument("dir", nargs="?", help="default: the git root, else cwd")
    sp.set_defaults(fn=cmd_project_add_root, no_engine=True)
    sp = proj.add_parser("add-repo", parents=[common], help="associate additional LTM repo name(s) with a project")
    sp.add_argument("id")
    sp.add_argument("repos", nargs="+", help="repo name(s) to include in this project's LTM scope")
    sp.set_defaults(fn=cmd_project_add_repo, no_engine=True)
    sp = proj.add_parser("migrate", parents=[common],
                         help="move a pre-project home's blackboard and refs/ into a project")
    sp.add_argument("id")
    sp.add_argument("--root", action="append", help="as for init")
    sp.add_argument("--no-root", action="store_true")
    sp.add_argument("--name")
    sp.add_argument("--repo", action="append")
    sp.set_defaults(fn=cmd_project_migrate, no_engine=True)

    hook = sub.add_parser("hook", help="agent hook handlers").add_subparsers(dest="cmd", required=True)
    hook.add_parser("session-start", parents=[common]).set_defaults(fn=hook_session_start, is_hook=True)
    hook.add_parser("copilot-session-start", parents=[common]).set_defaults(
        fn=hook_copilot_session_start, is_hook=True)
    hook.add_parser("stop", parents=[common]).set_defaults(fn=hook_stop, is_hook=True)

    setup = sub.add_parser("setup", help="configure agent environment").add_subparsers(dest="cmd", required=True)
    sp = setup.add_parser("claude", help="configure BLAST_HOME and BLAST_PROJECT for Claude Code")
    sp.add_argument("--dir", help="project directory (default: $CLAUDE_PROJECT_DIR, else the git root, else cwd)")
    sp.add_argument("--user", action="store_true", help="configure ~/.claude instead")
    sp.add_argument("--blast-home", help="set env.BLAST_HOME in settings.local.json")
    sp.add_argument("--project", dest="pin_project", metavar="ID",
                    help="pin BLAST_PROJECT (settings.local.json); otherwise pinned if dir belongs to a project")
    sp.set_defaults(fn=cmd_setup_claude, no_engine=True)

    from .learn import add_parsers as add_learn_parsers
    add_learn_parsers(sub, common)
    from .wrap import add_parsers as add_wrap_parsers
    add_wrap_parsers(sub, common)
    return p


def cmd_setup_claude(args, eng=None) -> None:
    from .setup_claude import project_root, setup_claude
    home = default_home(args.blast_home or args.home)
    pin = args.pin_project
    root = None if args.user else (Path(args.dir).expanduser().resolve() if args.dir else project_root())
    if pin:
        load_project(home, pin)  # refuse to pin a project that doesn't exist
    elif root is not None:
        matched = project_for_path(home, root)
        if matched is not None:
            pin = matched.id
    for line in setup_claude(args.dir, user=args.user, blast_home=str(home), project=pin):
        print(line)
    if not pin and root is not None:
        print(f"note: no blast project in {home} claims {root}; blast bb commands will refuse to run there "
              f"until you run `blast project init <id> --root {root}`" +
              (f" (or `blast --home {args.blast_home} project init ...`)" if args.blast_home else ""))
    print("restart Claude Code to load the configured BLAST environment")


def _engine(args) -> BlastEngine:
    """An engine on the resolved project. Commands with project_mode="optional" fall back
    to an unbound engine (long-term memory only) when no project matches."""
    home = default_home(args.home)
    try:
        proj, _ = resolve_project(home, explicit=_project_arg(args))
    except NoProjectError:
        if getattr(args, "project_mode", "required") == "optional":
            return BlastEngine(str(home), project="")
        raise
    return BlastEngine(str(home), project=proj.id)


def main(argv: Optional[List[str]] = None, engine: Optional[BlastEngine] = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "is_hook", False):
        # Hooks must never break the agent session: fail open, silently.
        try:
            eng = engine
            if eng is None:
                try:
                    eng = BlastEngine(
                        root_dir=args.home,
                        project=_project_arg(args) or os.environ.get("BLAST_PROJECT") or "",
                    )
                except ValueError:  # a pinned project that doesn't exist: the stop hook still checks the rest
                    eng = BlastEngine(root_dir=args.home, project="")
            args.fn(args, eng)
        except Exception as e:  # noqa: BLE001
            print(f"blast hook {args.cmd}: {e}", file=sys.stderr)
        return 0
    try:
        if getattr(args, "no_engine", False):
            args.fn(args)
            return 0
        eng = engine or _engine(args)
        args.fn(args, eng)
        return 0
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code
    except (TurnOrderError, TaskClosedError, PlanRejected, ItemRejected) as e:
        print(f"refused: {e}" + (" (nothing was written)" if isinstance(e, ItemRejected) else ""), file=sys.stderr)
        tid = getattr(args, "task", None) or os.environ.get("BLAST_TASK")
        try:
            tid = _resolve_task(eng, tid)
            tasks = eng.get_blackboard_state()["tasks"]
            item = getattr(args, "item", None) or _env_item(eng, tid, getattr(args, "task", None))
            print(f"next: {next_step(tasks[tid], tasks, item)}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return 3
    except (ValueError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
