"""blast CLI: the agent-facing bash tool for the blackboard (and a thin LTM query).

Agents work the board with plain shell commands; every write goes through
BlastEngine, so the item state machine and the cost cap still apply.

    blast bb ls [--tag T ...]                    open tasks (with every given tag)
    blast bb watch [TASK ..] [--until-idle]      follow items: one line per change
    blast bb show [TASK]                        bounded context for the next turn + what to do next
    blast bb link [TASK] [--blocks T] [--relates T] [--unlink TYPE=T]   typed task links
    blast bb declare TITLE [--goal ...] [--constraint ...] [--ref REF] [--tag ...] [--no-worktree] [--running] [--max-cost 5]
                     [--flow NAME] [--approve none|writes|all]
    blast bb resolve  [TASK] --summary TITLE [--point ...] --learning ... [--outcome RESOLVED] [--form -]
    blast bb report   [TASK] [--item KEY] --form -                        end a work item (REPORT): the form document on stdin
    blast bb report   [TASK] [--item KEY] --summary TITLE [--point ...] [--field NAME=VALUE] [--ref REF]   the same, short values
    blast bb report   [TASK] [--item KEY] --blocked REASON         it cannot be met (BLOCKED)
    blast bb report   [TASK] --item KEY --decline [--summary TITLE]     a person declines a human item's questions
    blast bb report   [TASK] [--item KEY] --summary TITLE [--items JSON|FILE|-] [--retry K,..] [--drop K,..]
                      [--close STATUS [--learning ...]]                   a director's (planner's) REPORT
    blast bb show     [TASK] --item KEY                 one work item: its declaration, the reports it waits for
    blast bb reply    [TASK] [KEY] --summary TITLE [--point ...]  reply to an item (discuss one that waits for you;
                                                           otherwise unblock, follow up; --mode reject
                                                           refuses it, so it becomes blocked)
    blast bb add      [TASK] (TITLE | --input-prompt TEXT) --role R [--input-form JSON] [--output-form JSON] [--ref REF] [--key K] [--after K,..]
    blast bb drop     [TASK] KEY.. --summary TITLE [--point ..]  cancel items and their dependants
    blast bb retry    [TASK] KEY [--note TEXT]             run a blocked item again
    blast bb check    TASK/KEY FIELD[=VALUE]..             tick a checklist; the last required field reports it
    blast bb todo     TASK TEXT [--cmd CMD]                add a to-do to the task's own checklist
    blast set         [TASK] [--run running|paused|draft] [--director planner|none] [--max-cost USD] [--max-attempts N]
                      [--tag T] [--untag T] [--reason ...]   how a task runs (no option: show it)
    blast bb checkpoint [TASK] --summary TITLE [--point ...]
    blast bb merged   [TASK] [--commit SHA]              record the merge of the task's branch (after a hand merge)
    blast bb context  [TASK] [--cards]    read task cards and document summaries
    blast bb diff     A..B [--scope ITEM]    index messages and refs after A through B
    blast bb refs     [TASK] [FILE]    list task files with previews or read one by name
    blast room create TITLE [--task t12]        open a project discussion
    blast room join r1 --name NAME              join by session, then send and poll
    blast room attend r1 [--name NAME] [--once]  follow a meeting until close or one update
    blast bb ref      t12 | t12.3 | t12#2 | r1.2 | e_... | refs/<task>/<file> | <project>:<ref>
    blast bb ref      --attach FILE [--description TEXT] [--task t12]   copy a file (<= 10 MiB) into refs/
    blast mem query TEXT [--scope project|all] [--repo R] [--k 5]
    blast mem stale | retire ID | replace ID TEXT
    blast code log|show|blame|diff|grep ...      read-only git (every argument checked)
    blast buddy status [TASK] | scan [TASK]                 Buddy's pipeline: watermarks, findings; queue signals
    blast buddy check [TASK] [--mode digest|inspect|maintain_docs] [--focus TEXT]   one Buddy turn now
    blast project init ID [--root DIR] [--repo R ...]
    blast set --project [--lang LANG | --unset-lang] [--env NAME=VALUE | --unset-env NAME | --show-env]
    blast set --project --show-sandbox [--json]   read-only role x model sandbox matrix
    blast project ls | show | add-root ID [DIR] | add-repo ID REPO [...]
    blast hook session-start | stop              Claude Code hooks (read hook JSON on stdin)
    blast hook capture                           opt-in transcript capture (Stop, SessionEnd hooks)
    blast setup claude [--user] [--blast-home H] [--project ID]  configure Claude's BLAST environment
    blast wrap [--bus URL] -- claude ...          run an agent with skill + hooks injected, traffic captured
    blast pipeline run audit [--once] [--task T] [--from-start] [--dry-run FILE]   review boards, silently
    blast pipeline status audit [--json] | retry audit UNIT...|--all-dead        (not `blast mem audit`)
    blast learn proxy | replay FILE...            standalone capture proxy / ingest capture logs
    blast learn run [--gate claude:haiku] [--writer claude:sonnet]  gate + write turns to LTM
    blast bus ls | tail CHANNEL [-f] | publish CHANNEL TYPE [JSON]     the event bus (see blast/bus.py)

Every board lives in a project ($BLAST_HOME/projects/<id>/); long-term memory is shared.
The project is --project, else $BLAST_PROJECT, else the registered project whose root
contains the current directory. bb commands refuse to run when none matches.
TASK may be omitted when $BLAST_TASK is set or exactly one task is open. It is a task
id (t12), a number (12 or #12) or words of the title.
Item commands (reply, drop, retry) take TASK/KEY (t14/lru) for both; else
the first word is the TASK when written as one (t14, 14, #14) and the words the
command needs follow it; every other word is a KEY. Without KEY, reply uses
the task's only item waiting on a person. Messages are
numbered per task (t12.3); events (task updates, runs) separately (t12#2).
--summary is a message's title (one line, max 160 chars), shown in bounded reads; each --point
adds one bullet (max 300 chars, 1500 in all). An agent item's REPORT is held to 300 chars in all
(title and points). A multi-line --summary (or @file) splits: line 1 is the title, every other
non-empty line a point. Long content goes in a form field, never through /tmp.
--form - reads one document from stdin (use a quoted heredoc): a <NAME> ... </NAME> section per form field,
<summary> included, each tag on its own line and the text between taken as it is. --form-json, then --field
and --summary override it. `bb resolve --form -` takes <summary> and <notes>.
--ref takes shorthand, typed at the write: t12 (task), t12.3 (record), e_... (memory), https://...
(url), a path (file), pr:128, commit:SHA; a relation prefix such as follow-up:t46 or spec:docs/x.md.
Text options accept a literal, "-" for stdin (one argument per call), or "@path" to read a file;
A form text over 300 chars is saved as refs/<task>/<key>-<n>-<NAME>.md by itself.
Author defaults to $BLAST_AUTHOR (else "agent"): the agent that decides or resolves signs it.
A running task (--running, alias --auto) runs work items (docs/design/work-items.md):
records on the task (ITEM, REPORT, BLOCKED, ...) that the scheduler starts when they are ready.
Each item is one agent run, with the item key in $BLAST_ITEM, that ends with blast bb report
(or blast bb report --blocked). Each planner instruction or wake creates one director item. Its REPORT
can answer a message, add items, retry blocked ones or close the task.
Exit codes: 0 ok, 2 bad input, 3 refused by the turn or item rules; nothing was written
(read the message and the "next:" line).
"""
from __future__ import annotations

import os
import sys
import time  # noqa: F401  (tests patch blast.cli.time.sleep: the shared time module)
from pathlib import Path
from typing import List, Optional

from ..core import BlastEngine, TaskClosedError
from ..core.runs import RUN_ID_ENV, pair_runs
from ..policy import BOARD_READ, MEMORY_READ
from ..core.items import ItemRejected, in_comment_turn
from . import code, style  # noqa: F401  (style is imported from here by tests)
from . import common, views
from .common import CliError, _engine, _project_arg, _resolve_task
from .parser import build_parser
from .report import _form_arg, _new_item_fields  # noqa: F401  (re-exported)
from .views import _env_item, _on_person, next_step  # noqa: F401  (_on_person re-exported)


# Commands a person (or their interactive session) uses to change a task's plan or close it.
# An agent the scheduler runs ($BLAST_ITEM set) changes the plan only through its REPORT, so only
# a director decides what runs next and when the task ends.
PEOPLE_COMMANDS = ("add", "reply", "drop", "retry",
                   "resolve", "merged", "check", "todo")


def _refuse_in_item_run(args) -> None:
    fn = getattr(args, "fn", None)
    if in_comment_turn() and getattr(fn, "__name__", "") == "cmd_ref" and getattr(args, "attach", None) is not None:
        raise CliError("blast bb ref --attach writes a file: a comment turn ($BLAST_TURN=comment) changes "
                       "nothing on the board", code=3)
    if in_comment_turn() and getattr(fn, "__name__", "") in {f"cmd_{c}" for c in PEOPLE_COMMANDS}:
        raise CliError(f"blast bb {args.cmd} is for people: a comment turn ($BLAST_TURN=comment) answers in its "
                       f"final message and changes nothing on the board", code=3)
    if os.environ.get("BLAST_ITEM") and getattr(fn, "__name__", "") in {f"cmd_{c}" for c in PEOPLE_COMMANDS}:
        raise CliError(f"blast bb {args.cmd} is for people: an item run ($BLAST_ITEM={os.environ['BLAST_ITEM']}) "
                       f"changes the task only through blast bb report (a director's --items, --drop, --retry "
                       f"or --close)", code=3)


def _check_run_policy(args, eng: BlastEngine) -> None:
    """Check scheduled CLI writes against the pinned run, independent of the model adapter."""
    run_id = os.environ.get(RUN_ID_ENV)
    if not run_id or args.group not in ("bb", "mem", "room"):
        return
    # Use the handler, since bb test run --cmd replaces args.cmd with arbitrary text.
    op = args.fn.__name__.removeprefix("cmd_")
    if args.group == "room":
        if args.cmd not in ("join", "leave", "send", "poll", "attend", "members", "show", "ref", "ls"):
            raise CliError("manage rooms outside a worker run", code=3)
        op = "chat"
    elif args.group == "mem":
        op = op.removeprefix("mem_")
    elif op == "test_run":
        op = "test run"
    writes = op == "ref" and args.attach is not None  # bb ref reads, except --attach
    if op in (MEMORY_READ if args.group == "mem" else BOARD_READ) and not writes:
        _check_read(args.group, op, run_id, eng)
        return

    project = os.environ.get("BLAST_PROJECT")
    if project and project != eng.project_id:
        raise CliError("sandbox policy: the command must target the run's project", code=3)
    task = os.environ.get("BLAST_TASK")
    if not task or not run_id.startswith(task + "#") or _resolve_task(eng, getattr(args, "task", None)) != task:
        raise CliError("sandbox policy: the command must target the run's task", code=3)
    entries = eng.get_blackboard_state(task)["entries"]
    start = next((r["started"] for r in pair_runs(entries)
                  if r["started"]["id"] == run_id and r["finished"] is None), None)
    if not start or (os.environ.get("BLAST_ITEM") and os.environ["BLAST_ITEM"] != start.get("item")):
        raise CliError("sandbox policy: no matching active run", code=3)
    if start.get("external"):
        token = os.environ.get("BLAST_CLAIM_TOKEN")
        eng._check_run({"entries": entries}, start["item"], {"run_id": run_id, "claim_token": token})
        if op == "chat":
            from .chat import session_id
            if session_id(args) != start["session_id"]:
                raise CliError("chat session must match the claim", code=3)
            if args.cmd in ("poll", "attend") and start["expires_at"] - time.time() < 900:
                eng.renew_claim(task, run_id, token)
    if "sandbox_policy" not in start:  # runs already in flight at upgrade
        return
    policy = start["sandbox_policy"]
    key = "memory_ops" if args.group == "mem" else "board_ops"
    allowed = policy.get(key) if isinstance(policy, dict) else None
    if not isinstance(allowed, list) or op not in allowed:
        raise CliError(f"sandbox policy: run {run_id} cannot use blast {args.group} {op}", code=3)


def _check_read(group: str, op: str, run_id: str, eng: BlastEngine) -> None:
    """A read may name any task, but the run's own snapshot says whether it may read at all.
    Without an active run or a recorded list (older boards) there is nothing to check against."""
    project = os.environ.get("BLAST_PROJECT") or eng.project_id
    board = eng if project == eng.project_id else BlastEngine(str(eng.root), project=project)
    task = run_id.partition("#")[0]
    state = board.get_blackboard_state(task) if task else None
    start = next((r["started"] for r in pair_runs(state["entries"] if state else [])
                  if r["started"]["id"] == run_id and r["finished"] is None), None)
    policy = (start or {}).get("sandbox_policy")
    allowed = policy.get("memory_ops" if group == "mem" else "board_ops") if isinstance(policy, dict) else None
    if isinstance(allowed, list) and op not in allowed:
        raise CliError(f"sandbox policy: run {run_id} cannot use blast {group} {op}", code=3)


def main(argv: Optional[List[str]] = None, engine: Optional[BlastEngine] = None) -> int:
    common._stdin_used = False
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["code"]:  # its own allow list reads every argument; argparse would eat some
        return code.main(argv[1:])
    args = build_parser().parse_args(argv)
    gateway = "BLAST_GATEWAY_SOCKET" in os.environ or "BLAST_GATEWAY_TOKEN" in os.environ
    if getattr(args, "is_hook", False):
        if gateway:
            return 0  # hooks must not open a local engine in a gateway session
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
        if gateway:
            from .gateway import forward
            forward(args)
            return 0
        _refuse_in_item_run(args)
        if getattr(args, "no_engine", False):
            args.fn(args)
            return 0
        eng = engine or _engine(args)
        _check_run_policy(args, eng)
        views._HOME = Path(eng.root)
        args.fn(args, eng)
        return 0
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code
    except (TaskClosedError, ItemRejected) as e:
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
