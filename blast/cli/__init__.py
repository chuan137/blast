"""blast CLI: the agent-facing bash tool for the blackboard (and a thin LTM query).

Agents work the board with plain shell commands; every write goes through
BlastEngine, so the item state machine and the cost cap still apply.

    blast bb ls [--tag T ...]                    open tasks (with every given tag)
    blast bb watch [TASK ..] [--until-idle]      follow items: one line per change
    blast bb show [TASK]                        bounded context for the next turn + what to do next
    blast bb link [TASK] [--blocks T] [--part-of T] [--relates T] [--unlink TYPE=T]   typed task links
    blast bb declare TITLE [--goal ...] [--constraint ...] [--ref REF] [--tag ...] [--running [--max-cost 5]]
                     [--flow NAME] [--approve none|writes|all]
    blast bb resolve  [TASK] --summary TITLE [--point ...] --learning ... [--outcome RESOLVED] [--attach TEXT|@FILE|-]
    blast bb report   [TASK] [--item KEY] --summary TITLE [--point ...] [--ref REF] [--attach TEXT|@FILE|-]  end a work item (REPORT)
    blast bb report   [TASK] [--item KEY] --blocked --reason TEXT         it cannot be met (BLOCKED)
    blast bb report   [TASK] [--item KEY] --ask TEXT                      a person's answer would unblock it (yields a human item)
    blast bb report   [TASK] [--item KEY] --summary TITLE [--items JSON|FILE|-] [--retry K,..] [--drop K,..]
                      [--close STATUS [--learning ...]]                   a director's (planner's) REPORT
    blast bb show     [TASK] --item KEY                 one work item: its declaration, the reports it waits for
    blast bb reply    [TASK] [KEY] --summary TITLE [--point ...]  reply to an item (discuss one that waits for you;
                                                           otherwise unblock, follow up)
    blast bb settle   [TASK] [KEY] [--note TEXT]           alias: bb report on the human item you answer
    blast bb approve  [TASK] [KEY]                         alias: bb report answering yes on an approval card
    blast bb reject   [TASK] [KEY] --reason ...            alias: bb reply --mode reject (it becomes blocked)
    blast bb add      [TASK] TITLE --role R [--goal ...] [--constraint ...] [--ref REF] [--key K] [--after K,..] [--group G]
    blast bb drop     [TASK] KEY.. --summary TITLE [--point ..]  cancel items and their dependants
    blast bb retry    [TASK] KEY                           run a blocked item again
    blast set         [TASK] [--run running|paused|draft] [--director planner|chair|none] [--tier trivial|standard|complex] [--max-cost USD] [--max-attempts N]
                      [--tag T] [--untag T] [--reason ...]   how a task runs (no option: show it); also blast bb set
    blast bb checkpoint [TASK] --summary TITLE [--point ...]
    blast bb merged   [TASK] [--commit SHA]              record the merge of the task's branch (after a hand merge)
    blast bb ref      t12 | t12.3 | t12#2 | e_... | refs/<task>/<file> | <project>:<ref>
    blast mem query TEXT [--scope project|all] [--repo R] [--k 5]
    blast mem stale | retire ID | replace ID TEXT
    blast code log|show|blame|diff|grep ...      read-only git (every argument checked)
    blast project init ID [--root DIR] [--repo R ...]
    blast set --project [--lang LANG | --unset-lang] [--env NAME=VALUE | --unset-env NAME | --show-env]
    blast project ls | show | add-root ID [DIR] | add-repo ID REPO [...]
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
id (t12), a number (12 or #12) or words of the title.
Item commands (reply, approve, reject, drop, retry) take TASK/KEY (t14/lru) for both; else
the first word is the TASK when written as one (t14, 14, #14) and the words the
command needs follow it; every other word is a KEY. Without KEY, reply/approve/reject use
the task's only item waiting on a person. Messages are
numbered per task (t12.3); events (task updates, runs) separately (t12#2).
--summary is a message's title (one line, max 160 chars), shown in bounded reads; each --point
adds one bullet (max 300 chars, 1500 in all). An agent item's REPORT is held to 300 chars in all
(title and points). A multi-line --summary (or @file) splits: line 1 is the title, every other
non-empty line a point. Long content goes in a form field or --attach, never through /tmp.
--ref takes shorthand, typed at the write: t12 (task), t12.3 (record), e_... (memory), https://...
(url), a path (file), pr:128, commit:SHA; a relation prefix such as follow-up:t46 or spec:docs/x.md.
Text options accept a literal, "-" for stdin (one argument per call), or "@path" to read a file;
--attach - and --field NAME=- read stdin too. A long --field text for a field that takes a file is
saved as refs/<task>/<key>-<n>-<NAME>.md by itself.
Author defaults to $BLAST_AUTHOR (else "agent"): the agent that decides or resolves signs it.
A running task (--running, alias --auto) runs work items (docs/design/work-items.md):
records on the task (ITEM, REPORT, BLOCKED, ...) that the scheduler starts when they are ready.
Each item is one agent run, with the item key in $BLAST_ITEM, that ends with blast bb report
(or blast bb report --blocked). The planner is the director item: its REPORT adds items,
retries blocked ones, or closes the task.
Exit codes: 0 ok, 2 bad input, 3 refused by the turn or item rules; nothing was written
(read the message and the "next:" line).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional
from blast.core.forms import Field

from ..core import (
    BlastEngine,
    TaskClosedError,
    TaskExistsError,
    entry_text,
    headline,
    normalize_tags,
)
from . import code, style
from ..agents.prompting import (
    after_lines, declaration_lines, item_line, item_work, ref_text, retry_lines,
    diff_line, step_gits, summary_lines, task_total, total_line,
)
from ..harness import gitstate
from ..agents import proxycost
from ..agents.runs import run_summary, running_keys
from ..agents.traits import AVAILABLE_ROLES_ENV, default_role_traits
from ..core.config import default_language
from ..core import liveness
from ..core.common import (
    TITLE_MAX_CHARS, file_ref, parse_ref, split_summary, summary_of, summary_title, task_label,
    validate_constraints, validate_goal, validate_summary, validate_title,
)
from ..core.forms import FormSpec, accepts_file, default_template_for, file_value, text_too_long, type_label
from ..core.runs import pair_runs
from ..core.common import TASK_APPROVE_MODES
from ..core.settings import RUN_CLOSED, RUN_DRAFT, RUN_PAUSED, RUN_RUNNING, TIERS
from ..core.items import (
    in_comment_turn,
    is_directed_task,
    AUTO_TAG,
    DEFAULT_HARNESS_AUTHOR,
    blocked_items,
    DROP,
    HUMAN_ROLE,
    ITEM,
    RETRY,
    Item,
    ItemRejected,
    RoleTraits,
    drained_waiting,
    is_director_item,
    held,
    idle,
    item_state,
    item_result,
    item_schema,
    approval_values,
    report_schema,
    items_of,
    over_budget,
    run_cost,
    run_costs,
    waits_on_person,
    why_idle,
)
from ..core.projects import (
    NoProjectError,
    Project,
    ProjectError,
    add_repo,
    add_root,
    update_project_settings,
    default_home,
    init_project,
    list_projects,
    load_project,
    project_for_path,
    resolve_project,
)

CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")


class CliError(Exception):
    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- helpers

_stdin_used = False  # reset by main(): one argument of a call may read stdin


def _read_stdin() -> str:
    global _stdin_used
    if _stdin_used:
        raise CliError("only one argument of a call may read stdin (-): pass the others inline or as @FILE")
    _stdin_used = True
    return sys.stdin.read()


class _Inline(str):
    """An ``--attach`` value read from stdin: always text, never a path."""


def _text(value: Optional[str]) -> Optional[str]:
    """Literal text, '-' for stdin, or '@path' for a file."""
    if value is None:
        return None
    if value == "-":
        return _read_stdin()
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


def _summary(text: Optional[str], points: Optional[List[str]] = None, *, what: str = "--summary",
             required: bool = True) -> Optional[Dict[str, Any]]:
    """``--summary TITLE`` and its ``--point``s as ``{"title", "points"}``: a multi-line text (or @file)
    splits, line 1 the title and every other non-empty line a point. None when not ``required`` and empty.
    A ``--reason`` or ``--note`` (``what``) may be one long line: its first sentence becomes the title
    (``summary_of``); a ``--summary`` title over 160 chars is refused."""
    if not (text or "").strip():
        if points:
            raise CliError(f"--point goes with {what}: the title comes first")
        if required:
            raise CliError(f"{what} is required: a one-line title (and --point for the details)")
        return None
    try:
        if what == "--summary":
            return validate_summary(split_summary(text, points))
        s = summary_of(text)
        return validate_summary({"title": s["title"], "points": s["points"] + [p for p in points or () if p.strip()]})
    except ValueError as e:
        raise CliError(f"{what}: {e}")


def _refs(eng: Optional[BlastEngine], values: Optional[List[str]]) -> List[Dict[str, str]]:
    """``--ref`` values (repeatable; comma-separated except in a URL) as typed refs (``parse_ref``)."""
    projects = [p.id for p in list_projects(eng.root)] if eng is not None and values else []
    out: List[Dict[str, str]] = []
    for v in values or []:
        parts = [v] if "://" in v else v.split(",")
        for x in parts:
            if x.strip():
                try:
                    out.append(parse_ref(x, projects))
                except ValueError as e:
                    raise CliError(f"--ref: {e}")
    return out


def _title_goal(text: str) -> tuple:
    """(title, goal) of free text a person typed as one thing (a question): text that fits a title is the
    title alone; else the title is its first line, cut at a sentence or a word, and the goal the whole text."""
    text = (text or "").strip()
    if "\n" not in text and len(text) <= TITLE_MAX_CHARS:
        return text, ""
    first = text.splitlines()[0].strip()
    if len(first) > TITLE_MAX_CHARS:
        m = re.search(r"[.!?](?=\s)", first[:TITLE_MAX_CHARS])
        first = first[:m.end()] if m and m.start() >= 16 else first[:TITLE_MAX_CHARS - 1].rsplit(" ", 1)[0] + "…"
    return first, text


def _author(args: argparse.Namespace, default: Optional[str] = None) -> str:
    """Who writes: --author, else $BLAST_AUTHOR (set for every agent run), else ``default``."""
    return args.author or os.environ.get("BLAST_AUTHOR") or default or "agent"


def _via(args: argparse.Namespace, author: str) -> Optional[str]:
    """Who typed a person's words for them: --via (empty: nobody), else "claude" when this runs inside an
    interactive Claude Code session ($CLAUDECODE) writing as someone other than an agent. Agent runs set
    $BLAST_AUTHOR and write as themselves, so they never get one."""
    given = getattr(args, "via", None)
    if given is not None:
        return given.strip() or None
    if os.environ.get("CLAUDECODE") and not os.environ.get("BLAST_AUTHOR") and author != "agent":
        return "claude"
    return None


def _typed_for_a_person() -> bool:
    """True inside an interactive Claude Code session ($CLAUDECODE), not an agent run ($BLAST_AUTHOR):
    what it declares is the person's goal, typed by Claude."""
    return bool(os.environ.get("CLAUDECODE")) and not os.environ.get("BLAST_AUTHOR")


def _is_open(t: Dict[str, Any]) -> bool:
    return t["run"] != "closed"


def _closed_label(outcome: Optional[str]) -> str:
    """How a closed task reads everywhere: ``closed · OUTCOME``."""
    return f"closed · {outcome}" if outcome else "closed"


def _resolve_task(eng: BlastEngine, given: Optional[str]) -> str:
    """TASK as typed: an id (t12), a number (12, #12) or words of its title."""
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
    """The task id, t<n>."""
    return task_label(t["task"])


def _flag(t: Dict[str, Any]) -> str:
    """A task's status as the data says it: ``blocked`` for an open task holding a live blocked item
    (it waits for a person to retry or drop it; derived, docs/design/blocked-item-report.md §2.3), else
    its run setting (draft, running, paused), or once closed its outcome (RESOLVED, ABANDONED,
    BUDGET_LIMITED)."""
    if t["run"] == "closed":
        return t["outcome"] or "closed"
    return "blocked" if blocked_items(t) else t["run"]


def _roles(eng: Optional[BlastEngine] = None) -> Dict[str, RoleTraits]:
    """The role -> traits mapping the engine validates items against: the project's fleet roles
    (shared with the scheduler), limited to $BLAST_PLAN_ROLES in a director run."""
    raw = os.environ.get(AVAILABLE_ROLES_ENV)
    avail = None if raw is None else [r.strip() for r in raw.split(",") if r.strip()]
    if eng is not None:
        return eng.fleet().role_traits(avail)
    return default_role_traits(avail)


def _directs(t: Dict[str, Any], key: str, eng: Optional[BlastEngine] = None) -> bool:
    item = items_of(t["entries"]).get(key)
    traits = eng.fleet().role_traits() if eng is not None else default_role_traits()
    return item is not None and bool((traits.get(item.role) or RoleTraits()).directs)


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
        return (f"end item {key}: blast bb report --summary \"...\" when its success "
                f"criterion is met, blast bb report --ask \"...\" when only a person's answer unblocks it, or "
                f"blast bb report --blocked --reason \"...\" when it cannot be met")
    return _task_hint(t, hints=True)


# -- items, for people ------------------------------------------------------------------------

STATE_ORDER = ("running", "ready", "waiting", "blocked", "done", "dropped")


def _item_states(t: Dict[str, Any], workers: bool = False) -> Dict[str, str]:
    """{key: state} of every item of ``t``, with its running items; ``workers`` leaves out the task's
    persistent director item (progress reads over worker items only)."""
    running = running_keys(t["entries"])
    return {k: item_state(t, k, running) for k, it in items_of(t["entries"]).items()
            if not (workers and is_director_item(it))}


def _state_counts(states: Dict[str, str]) -> str:
    """`running 1/3, done 2/3`: counts by state, in STATE_ORDER."""
    n = len(states)
    return ", ".join(f"{st} {c}/{n}" for st in STATE_ORDER
                     for c in [sum(1 for s in states.values() if s == st)] if c)


def _drained_waiting(t: Dict[str, Any]) -> bool:
    """A person-directed task whose worker items are all finished: it waits on a person."""
    return _is_open(t) and drained_waiting(t, running_keys(t["entries"]))


def _waits_for(it: Item, t: Dict[str, Any]) -> str:
    """What an item waiting on a person waits for."""
    return "an answer"


def _on_person(t: Dict[str, Any]) -> List[Item]:
    """The items of ``t`` waiting on a person, in board order."""
    return [it for k, it in items_of(t["entries"]).items() if waits_on_person(t, k)]


def _last_hold(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The record that paused the task: the TASK_UPDATED that set ``run`` to paused."""
    for e in reversed(t["entries"]):
        if e.get("action") == "TASK_UPDATED" and (e.get("changes") or {}).get("run") == "paused":
            return e
    return None


def _started(t: Dict[str, Any]) -> bool:
    """The task was started once: its ``run`` is running, paused or closed (not a draft)."""
    return t.get("run") in ("running", "paused", "closed")


def _task_tags(t: Dict[str, Any]) -> List[str]:
    """The task's tags (running a task is the ``run`` setting, not a tag)."""
    return list(t.get("tags") or [])


def _last_of(t: Dict[str, Any], action: str, key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for e in reversed(t["entries"]):
        if e.get("action") == action and (key is None or e.get("item") == key):
            return e
    return None


def _result_line(t: Dict[str, Any], key: str, state: str) -> Optional[str]:
    """`report t1.5: <headline>` for a done item, `blocked t1.9: <reason>` for a blocked one."""
    if state == "done":
        rec = _last_of(t, "REPORT", key) or _last_of(t, "HUMAN_REPLY", key)
        word = "report" if rec is not None and rec.get("action") == "REPORT" else "answer"
    elif state == "blocked":
        rec, word = _last_of(t, "BLOCKED", key), "blocked"
    else:
        return None
    if rec is None:
        return None
    return f"{word} {rec.get('id')}: {headline(rec.get('summary') or entry_text(rec))}"


def _handler_acts(t: Dict[str, Any]) -> bool:
    """Whether the scheduler's idle step does something on this started task: a flow's handler runs, or
    the planner is on duty (``is_directed_task``); a person-directed task just waits."""
    return _started(t) and (bool(t.get("flow")) or is_directed_task(t))


def _handler_word(t: Dict[str, Any]) -> str:
    return "calls the task handler" if t.get("flow") else "wakes the planner"


_HOME: Optional[Path] = None  # the blast home of this command, set by main(); None skips the server check


def _server_problem() -> Optional[str]:
    """One line saying no live, current blast-server will run auto tasks (and the fix), else None."""
    return liveness.problem(_HOME) if _HOME is not None else None


def _warn_unserved(tasks) -> None:
    """Print the server warning once when one of ``tasks`` is an open, unheld auto task."""
    if any(_is_open(t) and _started(t) and not held(t) for t in tasks):
        why = _server_problem()
        if why:
            print(f"warning: {why}", flush=True)


def _task_hint(t: Dict[str, Any], hints: bool = False) -> str:
    """What happens next on an open item task, or what a person can do."""
    tid = _label(t)
    items = items_of(t["entries"])
    started = _started(t)
    if held(t):
        return (f"{tid} is held: nothing new starts and no planner is added; running items finish. "
                f"blast set {tid} --run running resumes it.")
    if not items:
        if _handler_acts(t):
            return (f"running task with no items yet: "
                    + (_server_problem() or f"the scheduler {_handler_word(t)} on its next scan."))
        return f"{tid} has no items."
    states = _item_states(t, workers=True)
    where = ", ".join(f"{sum(1 for s in states.values() if s == st)} {st}" for st in STATE_ORDER
                      if st in states.values())
    out = f"running task, items: {where}." if started else f"items: {where}."
    person = _on_person(t)
    if person:
        out += " Waiting for you: " + "; ".join(f"{tid}/{it.key} ({_waits_for(it, t)})" for it in person) + \
               " (blast bb reply to discuss, blast bb report --item KEY --summary to answer, or blast bb reply --mode reject)."
    if not started:
        return out + f" {tid} is a draft: the scheduler does not run it (blast set {tid} --run running starts it)."
    if hints and t.get("run") == "running":
        out += _interactive_hints(t)
    ready_ = [k for k, s in states.items() if s == "ready"
              and (items[k].role != HUMAN_ROLE) and (items[k].final or not over_budget(t))]
    if ready_:
        out += " " + (_server_problem() or f"The scheduler starts {', '.join(ready_)} on its next scan.")
    elif idle(t, running_keys(t["entries"])):
        out += f" The task is idle ({why_idle(t).kind}): " + (
            _server_problem() or f"the scheduler {_handler_word(t)} on its next scan.")
    return out


def _interactive_hints(t: Dict[str, Any]) -> str:
    """What a person can do on a running task: message its planner, take over or hand back the direction, close it."""
    tid = _label(t)
    lead = f" Waiting on you: all items are finished;" if _drained_waiting(t) else ""
    drive = (f"blast set {tid} --director none stops the planner waking on its own" if is_directed_task(t)
             else f"blast set {tid} --director planner puts the planner on duty")
    return (f"{lead} blast bb msg {tid} \"...\" talks to the planner; {drive}; "
            f"blast bb resolve {tid} closes it.")


def _item_hint(t: Dict[str, Any], key: str) -> str:
    """What happens next to item ``key``, or what a person can do with it."""
    tid = _label(t)
    if not _is_open(t):
        return f"task is {_closed_label(t['outcome'])}; nothing more runs."
    items = items_of(t["entries"])
    it = items[key]
    st = item_state(t, key, running_keys(t["entries"]))
    if st == "done":
        return f"{key} is done. " + _task_hint(t)
    if st == "dropped":
        return f"{key} is dropped. " + _task_hint(t)
    if st == "blocked":
        return (f"{key} is blocked: blast bb retry {tid}/{key} runs it again; otherwise the planner gets it "
                f"(why: stuck) when nothing else on {tid} runs.")
    if st == "running":
        return f"{key} is running."
    if waits_on_person(t, key):
        discuss = f"blast bb reply {tid}/{key} --summary \"...\" discusses it (the agent answers with a comment)"
        return (f"{key} waits for an answer: {discuss}; blast bb report {tid} --item {key} --summary \"...\" [--field "
                f"NAME=VALUE] closes it (or blast bb reply {tid}/{key} --mode reject --summary \"...\").")
    if held(t):
        return f"{tid} is held: {key} can start after blast set {tid} --run running."
    if not _started(t):
        return f"{tid} is not started: the scheduler does not start {key} (blast set {tid} --run running)."
    pending = [a for a in it.after if item_state(t, a) != "done"]
    if st == "waiting" and pending:
        return f"{key} starts when {', '.join(pending)} {'is' if len(pending) == 1 else 'are'} done."
    if st == "ready" and over_budget(t) and not it.final:
        return f"{tid} is over budget: {key} does not start."
    return _server_problem() or f"the scheduler starts {key} on its next scan."


def next_step(t: Dict[str, Any], tasks: Optional[Dict[str, Dict[str, Any]]] = None,
              item: Optional[str] = None) -> str:
    """One line telling the agent what the protocol expects next. On an auto task, ``item`` is
    the work item the caller runs ($BLAST_ITEM)."""
    tid = _label(t)
    if _started(t) and _is_open(t):
        return _item_next(t, item)
    if not _is_open(t):
        mg = t.get("merge")
        if mg and mg.get("commit"):
            msg = f"task is {_closed_label(t['outcome'])}, merged as {str(mg['commit'])[:10]}"
            if t.get("worktree"):
                from ..harness.worktree import WORKTREES_DIR
                path = f"{WORKTREES_DIR}/{t['task']}"
                return f"{msg}; remove the worktree if it still exists: git worktree remove {path}."
            return f"{msg}; nothing to do."
        if t.get("worktree"):
            from ..harness.worktree import WORKTREES_DIR, branch_name
            path, branch = f"{WORKTREES_DIR}/{t['task']}", branch_name(t["task"])
            return (f"task is {_closed_label(t['outcome'])}. Its changes are uncommitted in {path}: review with "
                    f"git -C {path} diff, commit there, merge {branch}; then git worktree remove {path}.")
        return f"task is {_closed_label(t['outcome'])}; nothing to do (a person can reopen it with blast set --run running)."
    n = len(items_of(t["entries"]))
    if n:
        return f"{n} item(s) on {tid}; blast set {tid} --run running runs them"
    return f"no items on {tid}: read it with blast bb show {tid}; close it: blast bb resolve {tid} --outcome RESOLVED|BUDGET_LIMITED|ABANDONED --summary \"...\""


def _entry_line(e: Dict[str, Any]) -> str:
    act = e.get("action", "?")
    turn = f"T{e['turn']}" if isinstance(e.get("turn"), int) else "--"
    tag = ""
    if act == "RESOLVE_TASK":
        tag = f"[{e.get('outcome')}] "
    links = e.get("links") or []
    if links:
        link_text = ", ".join(f"{link['relation']} {link['id']}" for link in links)
        targets = {link["id"] for link in links}
    else:
        target = e.get("idea_id") or e.get("parent_id")
        link_text = target or ""
        targets = {target} if target else set()
    on = f" -> {link_text}" if link_text else ""
    turn_col = f" {turn:>3}" if turn != "--" else ""   # item tasks have no turns
    line = (f"{e.get('id', '?'):<6}{turn_col} {style.action(act, 13)} {style.paint(e.get('author') or '-', 'dim')}"
            f"{on}: {tag}{headline(e.get('summary') or entry_text(e))}")
    refs = [ref_text(r) for r in (e.get("refs") or []) if isinstance(r, dict) and r.get("value") not in targets]
    if refs:
        line += style.paint(f"  (refs: {', '.join(refs)})", "dim")
    return line


def _entry_body(e: Dict[str, Any]) -> List[str]:
    out = []
    points = summary_lines(e.get("summary"))[1:]  # the entry line already shows the title
    out += [f"    {p}" for p in points]
    if e.get("goal") and e.get("action") in ("TASK_CREATED", "ITEM"):
        out.append("    goal: " + str(e["goal"]).replace("\n", "\n    "))
    if e.get("data"):
        out.append(f"    data: {json.dumps(e['data'], sort_keys=True)}")
    if e.get("constraints"):
        out.append(f"    constraints: {'; '.join(e['constraints'])}")
    if e.get("action") == "TASK_CREATED" and e.get("tags"):
        out.append(f"    tags: {', '.join(e['tags'])}")
    return out


def _is_attach_file(item: str) -> tuple[bool, Optional[Path]]:
    """Classify a ``--attach`` value:
    - ``@<path>``: always a file path (missing file raises CliError).
    - bare existing file path (legacy compatibility): treated as a file path.
    - otherwise (and ``-``, read from stdin): inline text saved as ``refs/<task>/<entry>-handoff.md``."""
    if isinstance(item, _Inline):
        return False, None
    if item.startswith("@"):
        return True, Path(item[1:]).expanduser().resolve()
    if "\n" not in item and len(item) <= 512:
        try:
            p = Path(item).expanduser().resolve()
            if p.is_file():
                return True, p
        except OSError:
            pass
    return False, None


def _check_attachments(items: Optional[List[str]]) -> None:
    for raw in items or []:
        if raw.startswith("@"):
            src = Path(raw[1:]).expanduser().resolve()
            if not src.is_file():
                raise CliError(f"--attach: no such file {src}")


def _attach(eng: BlastEngine, eid: str, items: Optional[List[str]], suffix: str = "handoff") -> tuple[List[str], List[str]]:
    """Attach files (``@<path>`` or existing file path) into the task's ``refs/`` and write inline
    text attachments as ``<eid>-<suffix>.md`` (``-2.md``, ... if multiple). The task is the one in
    the message id ``eid`` (t12 for t12.3); each ref comes back as ``refs/<task>/<name>``. A file
    already inside the task's ``refs/`` is cited in place."""
    task = re.split(r"[.#]", eid, maxsplit=1)[0]
    rels: List[str] = []
    copied: List[tuple[Path, str]] = []
    inline_texts: List[str] = []
    file_idx = 0
    for raw in items or []:
        is_file, src = _is_attach_file(raw)
        if is_file and src is not None:
            if not src.is_file():
                raise CliError(f"--attach: no such file {src}")
            try:
                rel = f"refs/{task}/{src.relative_to(eng.refs_dir(task).resolve()).as_posix()}"
            except ValueError:
                name = f"{eid}{src.suffix or '.md'}" if file_idx == 0 else f"{eid}_{src.stem}{src.suffix}"
                rel = f"refs/{task}/{name}"
                copied.append((src, rel))
            file_idx += 1
            rels.append(rel)
        elif raw and raw.strip():
            inline_texts.append(raw)
    if copied or inline_texts:
        eng.refs_dir(task).mkdir(parents=True, exist_ok=True)
    for src, rel in copied:
        shutil.copyfile(src, eng.resolve_ref_path(rel))
    created = [rel for _, rel in copied]
    for idx, txt in enumerate(inline_texts):
        rel = f"refs/{task}/{eid}-{suffix}.md" if idx == 0 else f"refs/{task}/{eid}-{suffix}-{idx + 1}.md"
        eng.resolve_ref_path(rel).write_text(txt.rstrip("\n") + "\n", encoding="utf-8")
        created.append(rel)
        rels.append(rel)
    return rels, created


def _unattach(eng: BlastEngine, rels: List[str]) -> None:
    for rel in rels:
        try:
            eng.resolve_ref_path(rel).unlink()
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
    lines = [f"recorded {_entry_line(rec)}"] + (extra or []) + [f"{_next_label()} {nxt}"]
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
        tasks = [t for t in tasks if set(want) <= set(_task_tags(t))]
    if args.json:
        print(json.dumps([{k: t[k] for k in ("task", "number", "title", "run", "outcome", "tags")}
                          | {"label": _label(t), "flag": _flag(t)} | _ls_items_json(t) for t in tasks], indent=2))
        return
    if not tasks:
        what = "open tasks" if not args.all else "tasks"
        print(f"no {what} in project {eng.project_id}" + (f" tagged {', '.join(want)}" if want else "")
              + ("" if args.all else " (--all shows closed ones)"))
        return
    if getattr(args, "attention", True):
        attention = _attention_lines([t for t in tasks if _is_open(t)])
        if attention:
            print("\n".join([style.paint("blocked or waiting on a person:", "yellow", "bold")] + attention + [""]))
    _warn_unserved(tasks)
    rows = [_ls_row(t) for t in tasks]
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    for (ident, flag, progress, cost, title, tags), t in zip(rows, tasks):
        over = _started(t) and over_budget(t)
        head = (f"{style.paint(f'{ident:<{widths[0]}}', 'bold')}  {style.status(flag, widths[1])}  "
                f"{progress:<{widths[2]}}  {style.paint(f'{cost:>{widths[3]}}', 'red' if over else 'dim')}  ")
        pad = " " * (sum(widths) + 8)
        text = title + (f"  {style.paint(tags.strip(), 'dim')}" if tags else "")
        print("\n".join(style.wrap(text, pad, head)))
        if getattr(args, "items", False):
            print("\n".join(_item_lines(t, Path(eng.root))))


def _ls_row(t: Dict[str, Any]) -> tuple:
    """(ident, flag, progress, cost, title, tags) of one `blast bb ls` line."""
    shown = t["tags"]
    tags = f"  [{', '.join(shown)}]" if shown else ""
    if _started(t) or items_of(t["entries"]):
        cap = t.get("max_cost_usd")
        cost = f"${run_cost(t['entries']):.2f}" + (f"/${cap:.2f}" if cap is not None else "")
        counts = _state_counts(_item_states(t, workers=True)) or "no items"
        if _drained_waiting(t):
            counts += "  (waiting on you: blast bb msg)"
        return _label(t), _flag(t), counts, cost, t["title"], tags
    return (_label(t), _flag(t), "", "", t["title"], tags)


def _ls_items_json(t: Dict[str, Any]) -> Dict[str, Any]:
    if not _started(t) and not items_of(t["entries"]):
        return {}
    states = _item_states(t, workers=True)
    return {"items": {st: sum(1 for s in states.values() if s == st) for st in STATE_ORDER if st in states.values()},
            "held": held(t), "drained_waiting": _drained_waiting(t),
            "waiting_on_person": [it.key for it in _on_person(t)],
            "blocked": [k for k, s in states.items() if s == "blocked"],
            "item_list": _item_rows(t)}


def _item_rows(t: Dict[str, Any], now: Optional[float] = None, home: Optional[Path] = None) -> List[Dict[str, Any]]:
    """One dict per item of ``t`` that is not dropped, in board order: state, role, key, title,
    ``elapsed`` seconds since the active run started (running items, else None), ``cost_usd`` of the
    item's finished runs plus, given ``home``, what the capture proxy saw its in-flight run spend so far,
    and ``reason`` (blocked items, else None)."""
    now = time.time() if now is None else now
    entries = t["entries"]
    runs = pair_runs(entries)
    costs = run_costs(entries)
    active = running_keys(entries)
    rows = []
    for k, it in items_of(entries).items():
        st = item_state(t, k, active)
        if st == "dropped":
            continue
        mine = [r for r in runs if r["started"].get("item") == k]
        cost = sum(costs.get(r["finished"].get("id")) or 0.0 for r in mine if r["finished"])
        if home is not None and st == "running":
            for r in mine:
                if r["finished"] is None:
                    lv = proxycost.live(home, run_summary(r), now)
                    cost += float((lv or {}).get("cost_usd") or 0)
        elapsed = None
        if st == "running":
            stamps = [r["started"].get("timestamp") for r in mine if r["finished"] is None]
            stamps = [x for x in stamps if isinstance(x, (int, float))]
            elapsed = max(0.0, now - max(stamps)) if stamps else None
        reason = None
        if st == "blocked":
            rec = _last_of(t, "BLOCKED", k) or {}
            reason = headline(rec.get("summary") or "") or None
        rows.append({"key": k, "state": st, "role": it.role, "title": it.title,
                     "elapsed": elapsed, "cost_usd": round(cost, 4), "reason": reason})
    return rows


def _duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def _item_lines(t: Dict[str, Any], home: Optional[Path] = None) -> List[str]:
    """`  running  implementer  parser  Fix it  3m05s  $0.42`: the lines `bb ls --items` prints under a task."""
    rows = _item_rows(t, home=home)
    if not rows:
        return []
    sw = max(len(r["state"]) for r in rows)
    rw = max(len(r["role"]) for r in rows)
    kw = max(len(r["key"]) for r in rows)
    out = []
    for r in rows:
        extra = [_duration(r["elapsed"])] if r["elapsed"] is not None else []
        extra.append(f"${r['cost_usd']:.2f}")
        if r["reason"]:
            extra.append(f"blocked: {r['reason'] if len(r['reason']) <= 60 else r['reason'][:57] + '...'}")
        out.append(f"    {style.state(r['state'], sw)}  {r['role']:<{rw}}  {style.paint(r['key'].ljust(kw), 'bold')}  "
                   f"{r['title']}  {style.paint('  '.join(extra), 'dim')}")
    return out


def _attention_lines(tasks: List[Dict[str, Any]]) -> List[str]:
    """`  t1/check  waits for an approval  Check LRU`: the items of ``tasks`` that wait on a person,
    then the blocked ones, each with what it waits for and its title."""
    rows: List[tuple] = []
    for t in tasks:
        for it in _on_person(t):
            rows.append((0, f"{_label(t)}/{it.key}", f"waits for {_waits_for(it, t)}", it.title))
    for t in tasks:
        items = items_of(t["entries"])
        for k, st in _item_states(t).items():
            if st == "blocked":
                rec = _last_of(t, "BLOCKED", k) or {}
                reason = headline(rec.get("summary") or "")
                reason = reason if len(reason) <= 60 else reason[:57] + "..."
                rows.append((1, f"{_label(t)}/{k}", f"blocked: {reason}", items[k].title))
    if not rows:
        return []
    kw = max(len(r[1]) for r in rows)
    ww = max(len(r[2]) for r in rows)
    return [f"  {style.paint(f'{r[1]:<{kw}}', 'bold')}  {style.paint(f'{r[2]:<{ww}}', 'yellow' if r[0] == 0 else 'red')}"
            f"  {r[3]}" for r in sorted(rows, key=lambda r: r[0])]


# -- bb watch -----------------------------------------------------------------------------------

def _watch_view(t: Dict[str, Any], home: Optional[Path] = None) -> Dict[str, Any]:
    """What `bb watch` compares between two polls: the task's status and, per live item, its
    state, role, cost, what it waits on a person for, and its report headline or blocked reason."""
    rows = {r["key"]: r for r in _item_rows(t, home=home)}
    people = {it.key: it for it in _on_person(t)}
    items = {}
    for k, r in rows.items():
        line = _result_line(t, k, r["state"]) if r["state"] == "done" else None
        items[k] = {"state": r["state"], "role": r["role"], "title": r["title"], "cost": r["cost_usd"],
                    "reason": r["reason"], "result": line.split(": ", 1)[1] if line else None,
                    "result_id": line.split(" ")[1].rstrip(":") if line else None,
                    "waits": f"waits for {_waits_for(people[k], t)}" if k in people else None}
    return {"label": _label(t), "run": t["run"], "outcome": t["outcome"], "held": held(t), "items": items}


def _watch_events(before: Optional[Dict[str, Any]], now: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The changes from view ``before`` (None: not seen yet) to ``now``, as event dicts, in order.
    On the first sight, items that are done are not announced."""
    out: List[Dict[str, Any]] = []
    task = now["label"]
    old_items = before["items"] if before else {}
    for k, it in now["items"].items():
        old = old_items.get(k)
        was = old["state"] if old else None
        if was != it["state"] and not (old is None and before is None and it["state"] == "done"):
            out.append({"event": "state", "task": task, "key": k, "role": it["role"], "from": was,
                        "to": it["state"], "cost_usd": it["cost"]})
            if it["state"] == "done" and it["result"]:
                out.append({"event": "report", "task": task, "key": k, "id": it["result_id"], "headline": it["result"]})
            if it["state"] == "blocked":
                out.append({"event": "blocked", "task": task, "key": k, "reason": it["reason"] or ""})
        if it["waits"] and not (old and old["waits"]):
            out.append({"event": "waiting", "task": task, "key": k, "for": it["waits"][len("waits for "):],
                        "title": it["title"]})
    if now["run"] == "closed" and (before is None or before["run"] != "closed"):
        out.append({"event": "resolved", "task": task, "outcome": now["outcome"]})
    return out


def _watch_line(ev: Dict[str, Any]) -> str:
    e, who = ev["event"], f"{ev['task']}/{ev.get('key')}"
    if e == "state":
        return f"{who} {ev['role']} {ev['from'] or 'new'}->{ev['to']} ${ev['cost_usd']:.2f}"
    if e == "report":
        return f"{who} report {ev['id']}: {ev['headline']}"
    if e == "blocked":
        return f"{who} blocked: {ev['reason']}"
    if e == "waiting":
        return f"{who} waits for {ev['for']}: {ev['title']}"
    return f"{ev['task']} {ev['outcome']}"


def _watch_idle(views: Dict[str, Dict[str, Any]]) -> tuple:
    """(idle, blocked or waiting 'task/key' list): nothing of the open tasks runs or is ready
    (ready items of a held task do not count, nor do items waiting on a person)."""
    busy, attention = False, []
    for v in views.values():
        for k, it in v["items"].items():
            if it["state"] == "blocked" or it["waits"]:
                attention.append(f"{v['label']}/{k}")
            elif v["run"] != "closed" and (it["state"] == "running" or (it["state"] == "ready" and not v["held"])):
                busy = True
    return not busy, attention


def cmd_watch(args, eng: BlastEngine) -> None:
    """Poll the board and print one flushed line per change (see build_parser for the flags)."""
    state = eng.get_blackboard_state()["tasks"]
    if args.tasks:
        ids = [_resolve_task(eng, g) for g in args.tasks]
    else:
        ids = [k for k, t in state.items() if _is_open(t) and _started(t)]
        if not ids:
            raise CliError(f"no open auto task in project {eng.project_id}; pass TASK (blast bb ls --all)")
    seen: Dict[str, Dict[str, Any]] = {}
    if not args.json:
        _warn_unserved([state[i] for i in ids if i in state])
    try:
        while True:
            tasks = eng.get_blackboard_state()["tasks"]
            views = {tid: _watch_view(tasks[tid], Path(eng.root)) for tid in ids if tid in tasks}
            for tid, v in views.items():
                for ev in _watch_events(seen.get(tid), v):
                    print(json.dumps(ev) if args.json else _watch_line(ev), flush=True)
            seen = views
            if args.until_idle:
                idle, attention = _watch_idle(views)
                if idle:
                    if attention:
                        raise CliError("blocked or waiting for a person: " + ", ".join(attention), code=4)
                    return
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return


def _next_label() -> str:
    return style.paint("next:", "bold")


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
    given, key = args.task, getattr(args, "item", None)
    if given and "/" in given:  # <task>/<item>: split on the first "/" (item keys such as planner@t1.7 have none)
        given, short = given.split("/", 1)
        if not given or not short:
            raise CliError(f"bad item reference {args.task!r}: use <task>/<item>")
        if key and key != short:
            raise CliError(f"{args.task!r} and --item {key!r} name different items")
        key = short
    tid = _resolve_task(eng, given)
    key = key or _env_item(eng, tid, given)
    if key:
        _show_item(args, eng, tid, key)
        return
    repo = _ltm_scope(eng, "project", args.repo)
    ctx = eng.get_task_turn_context(tid, repo=repo, include_ltm=args.ltm)
    board = eng.get_blackboard_state()["tasks"]
    t = board[tid]
    with_items = _started(t) or bool(items_of(t["entries"]))
    if getattr(args, "all", False):  # interleave events with the messages since the checkpoint
        records = t["entries"]
        cp_id = (ctx["checkpoint"] or {}).get("id")
        if cp_id:
            records = records[next(i for i, r in enumerate(records) if r.get("id") == cp_id) + 1:]
        ctx["subsequent_entries"] = records
    total = task_total(step_gits(t["entries"]))
    if args.json:
        extra = {"items": _items_json(t)} if with_items else {}
        print(json.dumps(ctx | {"next": next_step(t, board), "total": total} | extra, indent=2, default=str))
        return
    _warn_unserved([t])
    status = f"status {style.status(_flag(t))}"
    tags = _task_tags(t)
    if tags:
        status += style.paint(f"  [{', '.join(tags)}]", "dim")
    out = [
        style.paint(f"# {_label(t)}: {ctx['title']}" + (f" ({tid})" if _label(t) != tid else ""), "bold"),
        status,
        *style.wrap(ctx['goal'] or '-', "      ", "goal: "),
    ]
    if t.get("flow"):
        out.append(f"flow: {t['flow']}")
    if ctx["constraints"]:
        out.append("constraints:")
        out += [line for c in ctx["constraints"] for line in style.wrap(c, "    ", "  - ")]
    if ctx.get("refs"):
        out.append("refs: " + ", ".join(ref_text(r) for r in ctx["refs"]))
    said = summary_lines(t.get("summary"))
    if said:
        out += [line for x in said for line in style.wrap(x, "    ", "  " if x.startswith("- ") else "said: ")]
    stream = with_items and not args.full and not getattr(args, "all", False)
    if with_items:
        # by default one stream in time order: each item with its own records, and the task's
        # records between them; --full lists the items, then every record
        out += [""] + _items_block(t, ctx["subsequent_entries"] if stream else None)
    cp = ctx["checkpoint"] or {}
    if cp.get("action") == "CHECKPOINT":
        out.append(f"checkpoint {cp.get('id')}: {summary_title(cp.get('summary'))}")
    entries = [] if stream else ctx["subsequent_entries"]
    if not stream:
        out.append("")
    if args.last and len(entries) > args.last:
        out.append(f"... {len(entries) - args.last} earlier entries hidden (--last 0 shows all)")
        entries = entries[-args.last:]
    if not entries and not stream:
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
    out += [""] + style.wrap(next_step(t, board), "      ", f"{_next_label()} ")
    wt = _worktree_line(eng, t)
    tl = _real_total_line(eng, t) or total_line(total)
    if wt or tl:
        out.append("")
        out += [x for x in (wt, tl) if x]
    print("\n".join(style.fit(out)))


def _recorded_prompt(eng: BlastEngine, entries: List[Dict[str, Any]], key: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """The latest recorded verbatim prompt for item ``key``: ``(run_id, prompt_ref, text)``,
    or ``(None, None, None)`` if no run recorded one (or the file is missing)."""
    for e in reversed(entries):
        if e.get("action") == "AGENT_STARTED" and e.get("item") == key and e.get("prompt_ref"):
            rel = str(e["prompt_ref"])
            try:
                path = eng.resolve_ref_path(rel)
                if path.is_file():
                    return str(e.get("id") or ""), rel, path.read_text(encoding="utf-8").rstrip("\n")
            except OSError:
                continue
    return None, None, None


def _show_item(args, eng: BlastEngine, tid: str, key: str) -> None:
    """One work item: its declaration and upstream context, its form key-values, its own records
    (reports, blocks, replies, diff), and the verbatim recorded prompt if it ran. A director item
    also shows ``why``, every item of the task with its state and result, and the spend."""
    t = eng.get_blackboard_state()["tasks"][tid]
    item = items_of(t["entries"]).get(key)
    if item is None:
        raise CliError(f"task {tid} has no item {key!r} (blast bb show {tid} lists the task)")
    templates = eng.fleet().templates()
    work = item_work(item, t, running_keys(t["entries"]), form_defaults=eng.form_defaults(),
                     templates=templates)
    state = next(it["state"] for it in work["items"] if it["key"] == key)
    directs = _directs(t, key, eng)
    nxt = next_step(t, None, key)
    fields = _item_fields(t, item, templates=templates)
    records = [e for e in t["entries"]
               if e.get("action") in _ITEM_RECORDS | {"YIELD"} and key in _record_keys(e)]
    prompt_run, prompt_ref, prompt = _recorded_prompt(eng, t["entries"], key)
    if args.json:
        print(json.dumps({"task": tid, "item": key, "state": state, "directs": directs, "work": work,
                          "title": item.title, "goal": item.goal, "constraints": list(item.constraints),
                          "refs": [dict(r) for r in item.refs], "fields": fields, "records": records,
                          "prompt_ref": prompt_ref, "prompt": prompt, "next": nxt},
                         indent=2, default=str))
        return
    out = [style.paint(f"# {_label(t)} item {key}: {item.title}", "bold")]
    wt = _worktree_line(eng, t)
    if wt:
        out.append(wt + "  (work there: cd into it before editing)")
    tl = total_line(work.get("total"))
    if tl:
        out.append(tl)
    facts = [f"role {style.paint(item.role or 'container', 'magenta')}", f"state {style.state(state)}"]
    if item.template:
        facts.append(f"template {item.template}")
    if item.after:
        facts.append(f"after {', '.join(item.after)}")
    if item.next not in (None, "", {}):
        facts.append(f"next {json.dumps(item.next, ensure_ascii=False)}")
    facts.append(f"max_attempts {item.max_attempts}")
    if item.final:
        facts.append("final")
    out.append(", ".join(facts))
    if directs:
        why = item.why or {}
        out += ["", f"why: {why.get('kind') or '-'}" + (f" (basis {why['basis_id']})" if why.get("basis_id") else "")]
        out += [f"  blocked {b.get('key')} ({b.get('role')}): {b.get('reason') or 'no reason given'}"
                for b in why.get("blocked") or []]
        if why.get("dead_ends"):
            out.append("  stopped routes: " + ", ".join(why["dead_ends"]))
        out += [f"  failed review {c.get('item')}: {c.get('summary') or '(no summary)'}"
                for c in why.get("challenged") or []]
        cap = t.get("max_cost_usd")
        out.append(f"spend: ${run_cost(t['entries']):.2f}" + (f" of ${cap:.2f}" if cap is not None else " (no budget)"))
        others = [it for it in work["items"] if it["key"] != key]
        out += ["", "items:" if others else "items: none yet"] + [item_line(it) for it in others]
        decl = declaration_lines(work.get("goal"), work.get("constraints"), work.get("refs"))
        if decl:
            out += [""] + decl
    else:
        decl = declaration_lines(work.get("goal"), work.get("constraints"), work.get("refs"))
        if decl:
            out += [""] + decl
        out += [""] + after_lines(work["after"])
        guidance = retry_lines(work.get("retry_note"))
        if guidance:
            out += [""] + guidance
    if state == "blocked":
        out += [""] + _blocked_lines(t, key)
    if fields:
        out += ["", "fields:"] + _field_lines(fields)
    dl = diff_line(step_gits(t["entries"]).get(key))
    if records or dl:
        out += ["", "activity:"]
        for e in records:
            out.append("  " + _entry_line(e))
            out += ["  " + line for line in _entry_body(e)]
        if dl:
            out.append("  " + style.paint(dl, "dim"))
    if prompt is not None:
        meta = ", ".join(x for x in (prompt_run, prompt_ref) if x)
        out += ["", f"prompt ({meta}):" if meta else "prompt:"] + prompt.splitlines()
    out += [""] + style.wrap(nxt, "      ", f"{_next_label()} ")
    print("\n".join(style.fit(out)))


def _blocked_lines(t: Dict[str, Any], key: str) -> List[str]:
    """`blocked (t5.2, by blast): <title>` and one `  - <point>` line per point: the BLOCKED record
    that blocks item ``key`` (`bb show <task>/<item>` of a blocked item)."""
    rec = _last_of(t, "BLOCKED", key)
    if rec is None:
        return [style.paint("blocked:", "red", "bold") + " (no BLOCKED record)"]
    summary = rec.get("summary") if isinstance(rec.get("summary"), dict) else split_summary(entry_text(rec))
    who = ", ".join(x for x in (rec.get("id"), f"by {rec['author']}" if rec.get("author") else "") if x)
    out = style.wrap(str(summary.get("title") or "(no title)"), "  ",
                     style.paint("blocked", "red", "bold") + (f" ({who})" if who else "") + ": ")
    for p in summary.get("points") or []:
        out += style.wrap(str(p), "    ", "  - ")
    return out


def _item_fields(t: Dict[str, Any], item: Item, templates: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """Every field of the item's form (its template, with the creator's diff and prefill): ``name``,
    ``kind`` (``output`` when the item's run fills it, else ``input``), ``fill``, ``type``, ``required``
    and ``value`` (the creator's prefill, or the latest REPORT's value; None when unset)."""
    try:
        schema = item_schema(item, templates)
    except ItemRejected:
        return []
    reported = item_result(t, item.key)["form"]
    out = []
    for f in schema or ():
        output = f.fill == "agent"
        value = reported.get(f.name) if output else f.value
        if value in ("", [], {}):
            value = None
        if output and value is None and f.value not in (None, "", []):
            value = f.value
        out.append({"name": f.name, "kind": "output" if output else "input", "fill": f.fill, "type": f.type,
                    "required": bool(f.required), "value": value, **({"label": f.label} if f.label else {})})
    return out


def _field_lines(fields: List[Dict[str, Any]]) -> List[str]:
    out = []
    for f in fields:
        v = f["value"]
        text = ("(unset)" if v is None else v if isinstance(v, str)
                else v["value"] if isinstance(v, dict) and v.get("type") == "file" else json.dumps(v, ensure_ascii=False))
        head = f"  {f['name']} ({f['kind']}, {'required' if f['required'] else 'optional'}, {type_label(f['type'])}): "
        out += style.wrap(text, "      ", head)
    return out


def _items_json(t: Dict[str, Any]) -> Dict[str, Any]:
    """The items of ``t`` for `show --json`: each with its state and result, plus held, spend
    and why the task is idle."""
    states = _item_states(t)
    person = {it.key: _waits_for(it, t) for it in _on_person(t)}
    hold = _last_hold(t) if held(t) else None
    running = running_keys(t["entries"])
    is_idle = _is_open(t) and idle(t, running)
    return {"flow": t.get("flow"), "approve": t.get("approve"), "held": hold.get("reason") if hold else None,
            "cost_usd": round(run_cost(t["entries"]), 4), "max_cost_usd": t.get("max_cost_usd"),
            "idle": why_idle(t).kind if is_idle else None,
            "items": [_declared(it) | {"state": states[k], "waits_for": person.get(k),
                                       "result": _result_line(t, k, states[k])}
                      for k, it in items_of(t["entries"]).items()]}


def _declared(it: Item) -> Dict[str, Any]:
    """An item as `show --json` gives it: the declaration a task carries too (``title``, ``goal``,
    ``constraints``, ``refs``; empty ones included, as on the task), then the rest of its fields."""
    out = it.to_state()
    return {"key": out.pop("key"), "title": out.pop("title"), "goal": out.pop("goal", ""),
            "constraints": out.pop("constraints", []), "refs": out.pop("refs", []), **out}


def _items_block(t: Dict[str, Any], stream: Optional[List[Dict[str, Any]]] = None) -> List[str]:
    """The task's items as `blast bb show` prints them: spend, held, why it is idle, then each
    item with its state, role, key, title and notes. With ``stream`` (the task's records), each
    item is followed by its own records (report, approval, block, ...) and the other records of
    ``stream`` sit between the items, all in board order; without it each item shows its result."""
    data = _items_json(t)
    gits = step_gits(t["entries"])
    cap = data["max_cost_usd"]
    spend = f"spent ${data['cost_usd']:.2f}" + (f" of ${cap:.2f}" if cap is not None else " (no budget)")
    if over_budget(t):
        spend = style.paint(spend + ", over budget", "red")
    out = [f"{style.paint('items', 'bold')} (approve {data['approve']}): {spend}"]
    if data["held"] is not None:
        out.append(f"held: {data['held']} (blast set {_label(t)} --run running)")
    if data["idle"]:
        blocked = [b.key for b in why_idle(t).blocked]
        out.append(f"idle: {data['idle']}" + (f", blocked {', '.join(blocked)}" if blocked else "")
                   + ("; " + (_server_problem() or f"the scheduler {_handler_word(t)} on its next scan")
                      if _handler_acts(t) else ""))
    items = data["items"]
    if not items:
        return out + ["  (no items yet)"]
    keys = {it["key"] for it in items}
    own: Dict[str, List[Dict[str, Any]]] = {k: [] for k in keys}   # item key -> its records
    added: Dict[str, int] = {}                                       # item key -> index of its ITEM
    for i, e in enumerate(t["entries"]):
        act = e.get("action")
        if act == "ITEM" and e.get("key") in keys:
            added.setdefault(e["key"], i)
        elif stream is not None and act in _ITEM_RECORDS:
            for k in _record_keys(e):
                if k in own:
                    own[k].append(e)
    others = [] if stream is None else [
        e for e in stream if e.get("action") not in _ITEM_RECORDS | {"ITEM"} or not set(_record_keys(e)) & keys]
    pos = {e.get("id"): i for i, e in enumerate(t["entries"])}
    # one line per item: `role  state  [key] title`; under it its records: `who  label  [id] text`
    rows = {k: [_event_row(e) for e in own[k]] for k in keys}
    if stream is None:
        rows = {it["key"]: [_result_row(it["result"])] if it["result"] else [] for it in items}
    by_id = {e.get("id"): e for e in t["entries"]}
    task_rows = [(pos.get(e.get("id"), len(t["entries"])), _event_row(e, by_id)) for e in others]
    every = [r for rs in rows.values() for r in rs] + [r for _, r in task_rows]
    rw = max([len(it["role"] or "-") for it in items] + [len(r[0]) for r in every])
    sw = max([len(it["state"]) for it in items] + [len(r[1]) for r in every] + [len("report")])
    indent = " " * (2 + rw + 2 + sw + 2)

    def emit(row) -> None:
        who, label, rid, text, styles = row
        first = (f"  {style.paint(f'{who:<{rw}}', 'magenta')}  {style.paint(f'{label:<{sw}}', *styles)}  "
                 f"{style.paint(f'[{rid}]', 'dim')}" + (" " if text else ""))
        out.extend(style.wrap(text, indent + " " * (len(rid) + 3), first,
                              *(("cyan",) if label in ("", "report") else ())))

    order = sorted(items, key=lambda it: added.get(it["key"], len(t["entries"])))
    kids: Dict[str, List[Dict[str, Any]]] = {}
    for it in order:
        if it.get("parent") in keys and it["parent"] != it["key"]:
            kids.setdefault(it["parent"], []).append(it)
    depth: Dict[str, int] = {}
    topo: List[Dict[str, Any]] = []

    def walk(it, d) -> None:
        if it["key"] in depth:
            return
        depth[it["key"]] = d
        topo.append(it)
        for c in kids.get(it["key"], []):
            walk(c, d + 1)

    for it in order:
        if not (it.get("parent") in keys and it["parent"] != it["key"]):
            walk(it, 0)
    for it in order:   # a parent cycle: still show every item
        walk(it, 0)
    for it in topo:
        at = added.get(it["key"], len(t["entries"]))
        while task_rows and task_rows[0][0] < at:
            emit(task_rows.pop(0)[1])
        notes = []
        if it["after"]:
            notes.append(f"after {', '.join(it['after'])}")
        if it["waits_for"]:
            notes.append(f"waits for {it['waits_for']}")
        if it["group"]:
            notes.append(f"group {it['group']}")
        role = f"{it['role'] or '-':<{rw}}"
        first = f"  {style.paint(role, 'magenta')}  {style.state(it['state'], sw)}  {style.paint('[' + it['key'] + ']', 'dim')} "
        arrow = "  " * (depth[it["key"]] - 1) + "↳ " if depth[it["key"]] else ""
        lines = style.wrap(arrow + it["title"], indent + " " * (len(it["key"]) + 3), first)
        if notes:
            lines[-1] += style.paint(f"  ({'; '.join(notes)})", "yellow")
        out.extend(lines)
        dl = diff_line(gits.get(it["key"]))
        after_own = True   # the last line printed is the item's or its own run's
        for row, e in zip(rows[it["key"]], own[it["key"]] if stream is not None else [None] * len(rows[it["key"]])):
            if not row[0] and not after_own and e is not None:
                # the item's own record after someone else's (e.g. a report after an approval): name it
                row = (_who(e) or it["role"] or "-", row[1] or "report") + row[2:]
            after_own = not row[0] or (e is not None and e.get("action") in ("REPORT", "BLOCKED"))
            emit(row)
        if dl:
            out.append(" " * (rw + 4 + sw) + style.paint(dl, "dim"))
    for _, row in task_rows:
        emit(row)
    return out


# records about one item, shown under it in `blast bb show`
_ITEM_RECORDS = {"REPORT", "BLOCKED", "RETRY", "DROP", "HUMAN_REPLY", "REJECT", "PROGRESS"}
# the label a record gets in the role column; a REPORT has none (its text is cyan)
_EVENT_LABEL = {"REPORT": "", "BLOCKED": "blocked", "RETRY": "retry",
                "DROP": "dropped", "PROGRESS": "progress", "HUMAN_REPLY": "answer", "REJECT": "rejected", "RESOLVE_TASK": "closed"}


def _record_keys(e: Dict[str, Any]) -> List[str]:
    """The item keys a record is about: its ``item`` (``key`` on an ITEM), else its ``keys`` (DROP)."""
    if e.get("item") or e.get("key"):
        return [e.get("item") or e["key"]]
    return [k for k in e.get("keys") or [] if isinstance(k, str)]


def _who(e: Dict[str, Any]) -> str:
    """The author of a record as a short name: `claude-planner` -> `planner`; the engine -> ''."""
    author = str(e.get("author") or "")
    return "" if author in ("blast", DEFAULT_HARNESS_AUTHOR) else author.removeprefix("claude-")


def _event_row(e: Dict[str, Any], by_id: Optional[Dict[str, Dict[str, Any]]] = None) -> tuple:
    """(who, label, id, text, styles) of a record shown in the items stream. A record by the
    item's own run (its REPORT or BLOCKED) has no `who`: it sits under the item it belongs to."""
    act = e.get("action", "?")
    label = _EVENT_LABEL.get(act, act.lower())
    text = summary_title(e.get("summary")) if e.get("summary") else headline(entry_text(e))
    who = "" if act in ("REPORT", "BLOCKED") else _who(e)
    styles = {"blocked": ("red",), "rejected": ("red",)}.get(label, ("yellow",))
    if act == "RESOLVE_TASK":
        label = str(e.get("outcome") or "closed").lower()
        styles = style.STATUS_STYLE.get(str(e.get("outcome")), ("bold",))
        # a close made by a REPORT carries that report's summary, shown just above: don't repeat it
        reports = [by_id[r["value"]] for r in e.get("refs") or [] if by_id and r.get("type") == "record"
                   and r.get("value") in by_id and by_id[r["value"]].get("action") == "REPORT"]
        if any(summary_title(r.get("summary")) == text for r in reports):
            text = ""
    elif act == "RETRY" and isinstance(e.get("prompt"), str) and e["prompt"].strip():
        text = f"note: {headline(e['prompt'])}"
    elif act == "DROP":
        text = text.removeprefix("dropped ")
    return who, label, str(e.get("id", "?")), text, styles


def _result_row(result: str) -> tuple:
    label, text = _result_parts(result)
    word, _, rid = label.rpartition(" ")
    return "", word, rid, text, (("red",) if word == "blocked" else ())


def _result_parts(result: str) -> tuple:
    """(`t1.5`, text) of a report line, (`blocked t1.9`, reason) or (`answer t1.4`, text) otherwise."""
    word, _, text = result.partition(": ")
    return (word[len("report "):] if word.startswith("report ") else word), text


def _check_flow_arg(args) -> None:
    """``--flow`` names a registered flow. The registry is filled by
    importing the modules in $BLAST_FLOWS, the same ones the server imports."""
    if args.flow is None:
        return
    from ..harness.flowspec import FLOWS, FLOWS_ENV, load_flow_modules
    try:
        modules = load_flow_modules()
    except ImportError as e:
        raise CliError(f"cannot import the flow modules in ${FLOWS_ENV}: {e}")
    if args.flow not in FLOWS:
        known = ", ".join(sorted(FLOWS)) or "none"
        where = f"the modules in ${FLOWS_ENV} ({', '.join(modules)})" if modules else f"${FLOWS_ENV} is not set"
        raise CliError(f"no flow is registered as {args.flow!r} (registered: {known}; {where}). Name the "
                       f"modules that register your flows in ${FLOWS_ENV}, for this command and the server.")


def _check_worktree_arg(args, eng: BlastEngine) -> None:
    """Resolve ``args.worktree`` (None = flag not given, default on) to a bool.

    An explicit ``--worktree`` needs the project root to be a git work tree: refuse it when filing.
    The default (no flag) quietly falls back to no worktree when the project has no git root."""
    wt = getattr(args, "worktree", None)
    if wt is False:
        return
    from ..harness.worktree import is_git_worktree
    explicit = wt is True
    roots = list(eng.project.roots) if eng.project is not None else []
    if not roots:
        if explicit:
            raise CliError("--worktree needs a project with a root directory (blast project add-root)")
        args.worktree = False
        return
    if not is_git_worktree(roots[0]):
        if explicit:
            raise CliError(f"--worktree: {roots[0]} is not a git work tree")
        args.worktree = False
        return
    args.worktree = True


def _real_total_line(eng: BlastEngine, t: Dict[str, Any]) -> Optional[str]:
    """``task changes:`` from git (the merge commit or the live worktree), or None to fall back."""
    roots = list(eng.project.roots) if eng.project is not None else []
    if not roots or not (t.get("worktree") or t.get("merge")):
        return None
    try:
        res = gitstate.task_total(roots, t["task"], t.get("merge"))
    except Exception:
        return None
    n = len(res.get("files") or [])
    if res.get("source") == "none" or not n:
        return None
    where = {"commit": f"merged {str(res.get('commit') or '')[:7]}", "worktree": "live worktree",
             "branch": "unmerged branch"}.get(res["source"], res["source"])
    return f"task changes: {n} file{'' if n == 1 else 's'}, +{res['added']}/-{res['deleted']} ({where})"


def _worktree_line(eng: BlastEngine, t: Dict[str, Any]) -> Optional[str]:
    if not t.get("worktree"):
        return None
    from ..harness.worktree import branch_name, worktree_path
    roots = list(eng.project.roots) if eng.project is not None else []
    if not roots:
        return f"worktree: (no project root) branch {branch_name(t['task'])}"
    path = worktree_path(roots[0], t["task"])
    shown = path.relative_to(Path(roots[0]).expanduser().resolve()) if path.is_relative_to(
        Path(roots[0]).expanduser().resolve()) else path
    made = "" if path.exists() else ", made on its first run"
    return f"worktree: {shown} (branch {branch_name(t['task'])}{made})"


def cmd_declare(args, eng: BlastEngine) -> None:
    _check_flow_arg(args)
    _check_worktree_arg(args, eng)
    author = _author(args, "human" if _typed_for_a_person() else None)
    try:
        eid = eng.declare_task(
            args.task or None, title=args.title, goal=_text(args.goal) or "",
            constraints=args.constraint,
            author=author, summary=_summary(_text(args.summary), args.point, required=False),
            refs=_refs(eng, args.ref),
            tags=_tags(args.tag),
            run="running" if (args.auto or args.running) else None, max_cost_usd=args.max_cost,
            approve=args.approve, flow=args.flow, worktree=args.worktree,
            via=_via(args, author), tier=args.tier,
        )
    except (TaskExistsError, ValueError) as e:
        raise CliError(str(e))
    tid = re.split(r"[.#]", eid, maxsplit=1)[0]
    _wrote(args, eng, tid, eid, [f"task {tid}: {args.title}"])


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


def _learning_source(learnings: List[Dict[str, Any]], task: str, item: Optional[str] = None) -> None:
    from ..core.freshness import memory_source

    source = memory_source(os.getcwd(), task=task, item=item)
    if not source:
        return
    for learning in learnings:
        payload = dict(learning.get("payload") or {})
        payload["source"] = source
        learning["payload"] = payload
        if not learning.get("repo") and source.get("repo"):
            learning["repo"] = Path(source["repo"]).name


def _attacher(eng: BlastEngine, args, suffix: str = "note") -> tuple:
    """(before_write callback, list of copied refs to remove if the write is refused).

    ``--attach`` accepts ``@<path>`` (a file copied into ``refs/``) or inline markdown text
    (saved as ``refs/<task>/<entry id>-<suffix>.md``)."""
    copied_rels: List[str] = []
    items = list(args.attach or [])
    for i, raw in enumerate(items):
        if raw == "-":  # read now, before the board lock
            items[i] = _Inline(_read_stdin())
            if not items[i].strip():
                raise CliError("--attach -: stdin is empty")

    def attach(msg_id: str) -> List[Dict[str, str]]:  # under the board lock, once the id is assigned
        rels, copied = _attach(eng, msg_id, items, suffix=suffix)
        copied_rels.extend(copied)
        return [file_ref(r) for r in rels]

    _check_attachments(args.attach)
    return attach, copied_rels


def _new_tasks(eng: BlastEngine, before: set) -> List[Dict[str, Any]]:
    tasks = eng.get_blackboard_state()["tasks"]
    return [t for k, t in tasks.items() if k not in before]


def cmd_resolve(args, eng):
    tid = _resolve_task(eng, args.task)
    learnings = _learnings(args)
    _learning_source(learnings, tid, os.environ.get("BLAST_ITEM"))
    attach, copied = _attacher(eng, args, "handoff")
    try:
        eid = eng.resolve_task(
            tid, _summary(_text(args.summary), args.point), chosen_idea_id=args.chosen, outcome=args.outcome.upper(),
            learnings=learnings or None,
            refs=_refs(eng, args.ref), author=_author(args), before_write=attach,
        )
    except BaseException:
        _unattach(eng, copied)
        raise
    extra = [f"learnings -> long-term memory: {len(learnings)}"] if learnings else []
    _wrote(args, eng, tid, eid, extra)


ITEM_FIELDS = ("key", "title", "goal", "constraints", "refs", "role", "model", "after", "max_attempts", "group",
               "parent", "next", "template", "template_diff", "form", "staged")

FORM_ITEM_FIELDS = ITEM_FIELDS


def _items_arg(value: str, fields=FORM_ITEM_FIELDS, flag: str = "--items") -> List[Dict[str, Any]]:
    """--items (or --add, --child): a JSON array of item objects, inline, from a file (a path or @path), or "-" for
    stdin. Only the fields allowed by ``fields`` are accepted."""
    if value == "-" or value.startswith("@") or value.lstrip().startswith(("[", "{")):
        raw = _text(value)
    else:
        path = Path(value).expanduser()
        if not path.is_file():
            raise CliError(f"{flag}: no such file {path} (pass a JSON array inline, a file, or - for stdin)")
        raw = path.read_text(encoding="utf-8")
    try:
        items = json.loads(raw or "")
    except json.JSONDecodeError as e:
        raise CliError(f"{flag} is not valid JSON: {e}")
    if isinstance(items, list) and not items:
        raise CliError(f"{flag} is an empty array: leave {flag} out, or list the items to add")
    if not isinstance(items, list):
        raise CliError(f"{flag} must be a JSON array of item objects: "
                       "[{\"key\": ..., \"title\": ..., \"goal\": ..., \"constraints\": [...], \"role\": ..., \"next\": ...}]")
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise CliError(f"{flag}[{i}] must be an object with key, title and role, got {it!r}")
        name = it.get("key") or f"#{i}"
        if "payload" in it:
            raise CliError(f"{flag}: item {name!r} has a payload; an item has none: say what it is for in "
                           f"title, goal and constraints")
        extra = sorted(set(it) - set(fields))
        if extra:
            raise CliError(f"{flag}: item {name!r} has unknown field(s) {', '.join(extra)}; "
                           f"an item has {', '.join(fields)}")
        missing = []
        if not it.get("key"):
            missing.append("key")
        if not it.get("title"):
            missing.append("title (one line; the rest goes in goal and constraints)")
        if "role" not in it or (it["role"] is not None and not it["role"]):
            missing.append("role")
        if missing:
            raise CliError(f"{flag}: item {name!r} needs {', '.join(missing)}")
        after = it.get("after", [])
        if not isinstance(after, list) or not all(isinstance(a, str) and a for a in after):
            raise CliError(f"{flag}: item {name!r}: after must be a list of item keys, got {after!r}")
        cons = it.get("constraints", [])
        if not isinstance(cons, list) or not all(isinstance(c, str) for c in cons):
            raise CliError(f"{flag}: item {name!r}: constraints must be a list of strings, got {cons!r}")
        refs = it.get("refs", [])
        if not isinstance(refs, list):
            raise CliError(f"{flag}: item {name!r}: refs must be a list, got {refs!r}")
        try:  # shorthand strings are typed here, at the write boundary
            it["refs"] = [parse_ref(r) if isinstance(r, str) else r for r in refs]
        except ValueError as e:
            raise CliError(f"{flag}: item {name!r}: {e}")
        if not it["refs"]:
            del it["refs"]
    return items


def _check_available(items: List[Dict[str, Any]], roles: Dict[str, RoleTraits],
                     eng: Optional[BlastEngine] = None) -> None:
    """A role the board knows but this server does not run ($BLAST_PLAN_ROLES): refuse it with
    the roles that do run, before the engine calls it unknown."""
    known = eng.fleet().role_traits() if eng is not None else default_role_traits()
    for it in items:
        role = it.get("role")
        if role not in roles and role in known:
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
        out.append(f"task closed ({closed.get('outcome')})")
    return out


def _form_arg(args) -> Dict[str, Any]:
    """The form a report fills: ``--form-json`` (an object, inline, @file or -) then ``--field k=v``
    (repeatable; the value is text, or JSON when it parses to a list or number)."""
    form: Dict[str, Any] = {}
    if getattr(args, "form_json", None):
        try:
            data = json.loads(_text(args.form_json) or "")
        except json.JSONDecodeError as e:
            raise CliError(f"--form-json is not valid JSON: {e}")
        if not isinstance(data, dict):
            raise CliError("--form-json must be a JSON object {field: value}")
        form.update(data)
    for pair in getattr(args, "field", None) or []:
        name, eq, value = pair.partition("=")
        if not eq or not name.strip():
            raise CliError(f"--field {pair!r}: write NAME=VALUE")
        v: Any = value
        if value == "-" or (value.startswith("@") and len(value) > 1):
            form[name.strip()] = _text(value)  # stdin or file content verbatim, never JSON-parsed
            if value == "-" and not form[name.strip()].strip():
                raise CliError(f"--field {name.strip()}=-: stdin is empty")
            continue
        if value.startswith(("[", "{")) or re.fullmatch(r"-?\d+(\.\d+)?", value):
            try:
                v = json.loads(value)
            except json.JSONDecodeError:
                v = value
        form[name.strip()] = v
    return form


def _parse_booleans(args, form: Dict[str, Any], fields: Mapping[str, Field]) -> None:
    """``--field NAME=true|false`` (any case) as a bool where the field NAME is boolean; every other
    field keeps its text, and --form-json brings JSON booleans of its own."""
    for pair in getattr(args, "field", None) or []:
        name = pair.partition("=")[0].strip()
        value = form.get(name)
        if name in fields and fields[name].type == "boolean" and isinstance(value, str):
            word = value.strip().lower()
            if word in ("true", "false"):
                form[name] = word == "true"


def _new_item_fields(eng: BlastEngine, item: Mapping[str, Any], form: Mapping[str, Any]) -> Dict[str, Field]:
    """The fields of an item being added, by name: its custom schema, else its template's ({} when
    neither reads; adding the item then reports why)."""
    try:
        # the schema alone: the values in ``form`` are still raw text, so only a custom schema is read from it
        custom = FormSpec.parse(None, None, form).is_custom
        new = Item.from_record({**item, "form": form if custom else None})
        templates = None if custom else eng.fleet().templates()
        if not custom and not new.template:
            base = default_template_for(new.role, templates)
            new = replace(new, template=base.id if base is not None else None)
        flds = item_schema(new, templates) or ()
    except (TypeError, ValueError):  # ItemRejected is a ValueError
        return {}
    return {f.name: f for f in flds}


def _report_fields(eng: BlastEngine, tid: str, key: str) -> Dict[str, Field]:
    """The fields of the item's report form by name ({} when it has none)."""
    item = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    try:
        schema = report_schema(item, eng.fleet().templates()) if item is not None else None
    except ItemRejected:
        schema = None
    return {f.name: f for f in schema or ()}


def _save_field_files(eng: BlastEngine, tid: str, key: str, args, form: Mapping[str, Any],
                      fields: Mapping[str, Field], created: List[str]) -> Dict[str, str]:
    """Keep as ``refs/<task>/<key>-<n>-<NAME>.md`` (n = the item's run number, as in ``-<n>-prompt.md``)
    each ``--field`` read from ``@PATH`` or stdin (``-``), and each inline text too long for a field that
    accepts a file; a shared draft path another task overwrites then loses nothing. A retry is a new run,
    so it never overwrites an earlier attempt's copy. Returns ``{NAME: refs path}``; ``created`` gets the
    paths that did not exist before."""
    wanted: Dict[str, str] = {}
    for pair in getattr(args, "field", None) or []:
        name, _, value = pair.partition("=")
        name = name.strip()
        text = form.get(name)
        if not name or not isinstance(text, str):
            continue
        read = value == "-" or (value.startswith("@") and len(value) > 1)
        if read or (name in fields and text_too_long(fields[name], text)):
            wanted[name] = text
        else:
            wanted.pop(name, None)  # a later --field of the same name wins
    if not wanted:
        return {}
    entries = eng.get_blackboard_state()["tasks"][tid]["entries"]
    n = max(1, sum(1 for e in entries if e.get("action") == "AGENT_STARTED" and e.get("item") == key))
    base = key.replace("/", "_")
    saved: Dict[str, str] = {}
    for name, text in wanted.items():
        rel = f"refs/{tid}/{base}-{n}-{name.replace('/', '_')}.md"
        path = eng.resolve_ref_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            created.append(rel)
        path.write_text(text, encoding="utf-8")
        saved[name] = rel
    return saved


def _file_fields(form: Dict[str, Any], fields: Mapping[str, Field], saved: Mapping[str, str]) -> None:
    """A saved value whose field accepts a file (a union with a ``file`` variant) stores the refs copy,
    not the content."""
    for name, rel in saved.items():
        if name in fields and accepts_file(fields[name]):
            form[name] = file_value(rel)


def _next_arg(value: Optional[str]) -> Any:
    """--next: None when not given, "" to leave it empty on purpose, a key or ``done``, or keys separated by commas."""
    if value is None:
        return None
    keys = [k.strip() for k in value.split(",") if k.strip()]
    return keys if len(keys) > 1 else (keys[0] if keys else "")


def _add_next_arg(value: Optional[str]) -> Any:
    """--next on `blast bb add`: a key, comma-separated keys, ``done``, a JSON mapping/list, or empty."""
    if value is None:
        return None
    s = value.strip()
    if not s:
        return None
    if s.startswith(("{", "[")):
        try:
            return json.loads(s)
        except json.JSONDecodeError as e:
            raise CliError(f"--next is not valid JSON: {e}")
    return _next_arg(s)


def _warn_duplicate(eng: BlastEngine, tid: str, summary: Dict[str, Any]) -> None:
    """A summary whose title is the item's title, an action name or a record id repeats what the
    board shows already (docs/design/work-item-forms.md §6.1): warn on stderr, write it anyway."""
    first = summary_title(summary).strip().lower()
    t = eng.get_blackboard_state()["tasks"][tid]
    titles = {it.title.strip().lower() for it in items_of(t["entries"]).values() if it.title}
    actions = {"report", "reported", "blocked", "yield", "yielded", "reply", "replied", "item", "done"}
    word = re.split(r"[\s:,.\-–—]+", first, maxsplit=1)[0] if first else ""
    if (first in titles or word in actions or re.match(r"^(t\d+[.#]\d+|e_[0-9a-z]+)\b", first)
            or any(first.startswith(x) for x in titles if len(x) > 12)):
        print("warning: the summary repeats the title, an action name or a record id the board shows already; "
              "start with what happened and what comes next", file=sys.stderr)


def _last_yield(eng: BlastEngine, tid: str, key: str) -> Optional[str]:
    entries = eng.get_blackboard_state()["tasks"][tid]["entries"]
    return next((e["id"] for e in reversed(entries) if e.get("action") == "YIELD" and e.get("item") == key), None)


def cmd_yield(args, eng):
    """The running item hands sub-items to the harness and waits: its session is resumed with their forms."""
    tid = _resolve_task(eng, args.task)
    key = args.item or _env_item(eng, tid, args.task)
    if not key:
        raise CliError("blast bb yield needs --item KEY (an item run has it in $BLAST_ITEM)")
    if in_comment_turn():
        raise CliError("blast bb yield is refused in a comment turn: it writes nothing to the board", code=3)
    roles = _roles(eng)
    items = _items_arg(args.items, FORM_ITEM_FIELDS, "--items")
    _check_available(items, roles, eng)
    keys = eng.yield_items(tid, key, items, roles=roles,
                           summary=_summary(_text(args.summary), args.point, required=False),
                           author=_author(args))
    _wrote(args, eng, tid, _last_yield(eng, tid, key),
           [f"yielded: {', '.join(keys)}; end the run now: you resume in this session with their forms."], item=key)


def questions_to_fields(raw: Any) -> List[Dict[str, Any]]:
    """``blast bb ask --questions``: a JSON array of ``{id, text, background, options: [{value, note}],
    recommended, allow_other}`` compiled to the person-filled choice fields of the card's form. Every
    question needs its background and at least two options; ``allow_other`` defaults to true."""
    if not isinstance(raw, list) or not raw:
        raise CliError("--questions must be a non-empty JSON array of questions")
    fields: List[Dict[str, Any]] = []
    for i, q in enumerate(raw):
        if not isinstance(q, dict):
            raise CliError(f"--questions[{i}] must be an object, got {q!r}")
        extra = sorted(set(q) - {"id", "text", "background", "options", "recommended", "allow_other"})
        if extra:
            raise CliError(f"--questions[{i}]: unknown attributes {', '.join(extra)}")
        qid = q.get("id") or ""
        if not str(q.get("text") or "").strip():
            raise CliError(f"--questions[{i}] ({qid or '?'}): text is required")
        if not str(q.get("background") or "").strip():
            raise CliError(f"--questions[{i}] ({qid or '?'}): background is required: say why it is asked, with evidence (file:line)")
        opts = q.get("options")
        if not isinstance(opts, list) or len(opts) < 2:
            raise CliError(f"--questions[{i}] ({qid or '?'}): give at least two options")
        values: List[str] = []
        notes: Dict[str, str] = {}
        for o in opts:
            v, n = (o, "") if isinstance(o, str) else ((o.get("value"), o.get("note") or "") if isinstance(o, dict) else (None, ""))
            if not isinstance(v, str) or not v.strip():
                raise CliError(f"--questions[{i}] ({qid or '?'}): an option is a text or {{value, note}}, got {o!r}")
            values.append(v)
            if n:
                notes[v] = str(n)
        rec = q.get("recommended")
        if rec not in values:
            raise CliError(f"--questions[{i}] ({qid or '?'}): recommended must be one of the options")
        fld: Dict[str, Any] = {"name": qid, "type": "choice", "label": str(q["text"]).strip(),
                               "background": str(q["background"]).strip(), "options": values, "recommended": rec,
                               "required": True, "fill": "person"}
        if notes:
            fld["option_notes"] = notes
        if q.get("allow_other", True):
            fld["allow_other"] = True
        try:
            Field.from_dict(fld)
        except ValueError as e:
            raise CliError(f"--questions[{i}]: {e}")
        fields.append(fld)
    names = [f["name"] for f in fields]
    if len(set(names)) != len(names):
        raise CliError("--questions: ids must be unique")
    return fields


def _ask_person(args, eng, tid: str, key: str, question: str, fields: Optional[List[Dict[str, Any]]] = None) -> None:
    """A yield of one ``human`` child: a question card; the answer resumes this item's session."""
    taken = {it.key for it in items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).values()}
    title, goal = _title_goal(question)
    child = {"key": _derive_key(f"{key} ask {title}", taken), "title": title, "role": HUMAN_ROLE,
             "template": "human", "next": "done", **({"goal": goal} if goal else {})}
    if fields:
        child.pop("template")
        child["form"] = FormSpec.custom_wire(fields)
    keys = eng.yield_items(tid, key, [child], roles=_roles(eng), author=_author(args))
    _wrote(args, eng, tid, _last_yield(eng, tid, key),
           [f"asked a person: {keys[0]}; end the run now: you resume in this session with their answer."], item=key)


def cmd_ask(args, eng):
    """Sugar for a yield of one ``human`` child (``_ask_person``)."""
    tid = _resolve_task(eng, args.task)
    key = args.item or _env_item(eng, tid, args.task)
    if not key:
        raise CliError("blast bb ask needs --item KEY (an item run has it in $BLAST_ITEM)")
    if in_comment_turn():
        raise CliError("blast bb ask is refused in a comment turn: it writes nothing to the board", code=3)
    question = (_text(" ".join(args.question)) if args.question else None) or ""
    if not question.strip():
        raise CliError("blast bb ask needs the question for a person")
    fields = None
    if getattr(args, "questions", None) is not None:
        try:
            fields = questions_to_fields(json.loads(_text(args.questions) or ""))
        except json.JSONDecodeError as e:
            raise CliError(f"--questions is not valid JSON: {e}")
    _ask_person(args, eng, tid, key, question, fields)


def _fill_tests_from_ref(eng: BlastEngine, tid: str, key: str, form: Dict[str, Any]) -> None:
    """Fill ``tests`` / ``test_stats`` from this item's tests ref (``blast bb test run``) when the form
    has them, the caller left them out, and the ref was run on the tree now in the checkout. Values
    given explicitly win; no matching ref changes nothing."""
    want = [n for n in ("tests", "test_stats") if n not in form]
    if not want:
        return
    try:
        from ..agents import gitsnap, testrun
        from ..harness.worktree import task_cwd
        item = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
        schema = report_schema(item, eng.fleet().templates()) if item is not None else None
        names = {f.name for f in schema or ()}
        want = [n for n in want if n in names]
        rel = f"refs/{tid}/{key.replace('/', '_')}.tests.json"
        path = eng.resolve_ref_path(rel)
        roots = list(eng.project.roots) if eng.project is not None else []
        if not want or not roots or not path.exists():
            return
        res = json.loads(path.read_text(encoding="utf-8"))
        cwd = task_cwd(roots[0], tid, eng.get_blackboard_state()["tasks"][tid])
        if not res.get("tree") or res["tree"] != gitsnap.tree(cwd):
            return
        line = testrun.summary_line(res)
    except Exception:
        return
    if "test_stats" in want:
        form["test_stats"] = line
    if "tests" in want:
        form["tests"] = f"{res.get('cmd')}: {line}\ntests: {rel}"


def cmd_report(args, eng):
    """End a work item: a REPORT (its success criterion was met), or with --blocked a BLOCKED
    (it cannot be met). A director's REPORT may add items, retry or drop blocked ones, or close
    the task; the engine validates it and writes it in one append, or writes nothing."""
    tid = _resolve_task(eng, args.task)
    key = args.item or _env_item(eng, tid, args.task)
    if in_comment_turn():
        raise CliError("blast bb report is refused in a comment turn ($BLAST_TURN=comment): it answers in its "
                       "final message and writes nothing to the board; only a person resolves the thread", code=3)
    if not key:
        raise CliError("blast bb report ends a work item: pass --item KEY (an item run has it in $BLAST_ITEM)")
    if os.environ.get("BLAST_ITEM") == key:  # an agent's run: a question's comment turn only talks
        it = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
        if it is not None and it.role == HUMAN_ROLE:
            raise CliError(f"item {key!r} is a question for a person: a comment turn answers in its final "
                           f"message and writes nothing to the board; only a person resolves it", code=3)
    directing = [f for f, v in (("--items", args.items is not None), ("--drop", args.drop), ("--retry", args.retry),
                                ("--close", args.close)) if v]
    learns = args.learning or args.learnings
    if args.ask is not None:
        if args.blocked:
            raise CliError("--ask and --blocked are exclusive: ask when a person's answer unblocks the item, "
                           "block when it cannot be met")
        others = directing + [f for f, v in (("--summary", args.summary), ("--point", args.point),
                                             ("--attach", args.attach), ("--reason", args.reason),
                                             ("--learning", learns)) if v]
        if others:
            raise CliError(f"--ask takes only the question, not {', '.join(others)}")
        question = _text(args.ask) or ""
        if not question.strip():
            raise CliError("--ask needs the question for a person")
        _ask_person(args, eng, tid, key, question)
        return
    if args.blocked:
        others = directing + [f for f, v in (("--summary", args.summary),
                                             ("--attach", args.attach), ("--learning", learns)) if v]
        if others:
            raise CliError(f"--blocked takes only --reason (and --point), not {', '.join(others)}")
        reason = _text(args.reason) or ""
        if not reason.strip():
            raise CliError("--blocked needs --reason: why the item's success criterion cannot be met")
        eid = eng.block_item(tid, key, _summary(reason, args.point, what="--reason"), author=_author(args))
        _wrote(args, eng, tid, eid, item=key)
        return
    if args.reason is not None:
        raise CliError("--reason goes with --blocked; a REPORT says what was done in --summary")
    form = _form_arg(args)
    text = _text(args.summary)
    if not (text or "").strip():
        raise CliError("blast bb report needs --summary TITLE (or --blocked --reason ... when the item cannot be met)")
    summary = _summary(text, args.point)
    if learns and not args.close:
        raise CliError("--learning and --learnings go with --close")
    cur = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    roles = _roles(eng)
    if args.items is not None and args.add is not None:
        raise CliError("--items and --add are exclusive: --items is a director's, --add a worker's new siblings")
    items = _items_arg(args.items) if args.items is not None else None
    if args.add is not None:
        items = _items_arg(args.add, FORM_ITEM_FIELDS, "--add")
    if items:
        _check_available(items, roles, eng)
    _warn_duplicate(eng, tid, summary)
    close_learnings = _learnings(args) if args.close else []
    if close_learnings:
        _learning_source(close_learnings, tid, key or os.environ.get("BLAST_ITEM"))
    close = {"outcome": args.close, "learnings": close_learnings or None} if args.close else None
    attach, copied = _attacher(eng, args, "handoff")
    # saved last, after every argument that can refuse the call was read
    fields = _report_fields(eng, tid, key)
    _parse_booleans(args, form, fields)
    _file_fields(form, fields, _save_field_files(eng, tid, key, args, form, fields, copied))
    _fill_tests_from_ref(eng, tid, key, form)
    try:
        eid = eng.report_item(tid, key, summary, roles=roles, items=items, drop=_split_ids(args.drop),
                              retry=_split_ids(args.retry), close=close, refs=_refs(eng, args.ref),
                              author=_author(args, "human") if cur is not None and cur.role == HUMAN_ROLE
                              else _author(args), before_write=attach,
                              form=form or None, next_=_next_arg(args.next))
    except BaseException:
        _unattach(eng, copied)
        raise
    extra = _report_effects(eng, tid, eid) if directing else []
    if cur is not None and cur.role == HUMAN_ROLE:  # a person closes it: what happens next, not an agent's stop
        _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key), extra)
        return
    _wrote(args, eng, tid, eid, extra, item=key)


# -- a person steers an item task: add, approve, reject, reply, drop, retry, hold, release ----

ITEM_ARGS_RULE = (
    "TASK and KEY: TASK/KEY names both (t14/lru). Otherwise the first word is the TASK when it is "
    "written as one (t14, 14, #14 or a stored task id; not title words) and the words the command "
    "needs still follow it; every other word is a KEY. Without a TASK: $BLAST_TASK, else the only "
    "open task.")
_TASK_FORM = re.compile(r"#?\d+|t\d+")


def _looks_like_task(eng: BlastEngine, word: str) -> bool:
    return bool(_TASK_FORM.fullmatch(word)) or word in eng.get_blackboard_state()["tasks"]


def _item_target(args, eng: BlastEngine, words: Optional[List[str]], need: int, most: Optional[int] = None,
                 split: bool = True) -> tuple:
    """(task id, the other words) from an item command's positional words, by ITEM_ARGS_RULE.
    ``need``: how many words the command requires after the TASK; ``most``: how many it takes;
    ``split``: whether a word may be TASK/KEY (not for a title). Sets ``args.task`` to the task
    id, so a refusal's next: hint names the task."""
    words = list(words or [])
    task: Optional[str] = None
    if split:
        rest = []
        for w in words:
            if "/" in w:
                t_, _, k = w.partition("/")
                if not t_:
                    raise CliError(f"{w!r}: write TASK/KEY, e.g. t14/lru")
                if task is not None and _resolve_task(eng, t_) != _resolve_task(eng, task):
                    raise CliError(f"{w!r} names another task than {task!r}")
                task = t_
                w = k
                if not w:
                    continue
            rest.append(w)
        words = rest
    if task is None and len(words) > need and _looks_like_task(eng, words[0]):
        task = words.pop(0)
    if most is not None and len(words) > most:
        raise CliError(f"too many arguments: {' '.join(words)} ({ITEM_ARGS_RULE})")
    if len(words) < need:
        raise CliError(f"missing KEY ({ITEM_ARGS_RULE})")
    tid = _resolve_task(eng, task)
    args.task = tid
    return tid, words


def _person_key(eng: BlastEngine, tid: str, key: Optional[str], cmd: str) -> str:
    """KEY as given, else the task's only item waiting on a person; with none or several
    waiting, a CliError (several: each with its title and what it waits for)."""
    if key:
        return key
    t = eng.get_blackboard_state()["tasks"][tid]
    person = _on_person(t)
    if len(person) == 1:
        return person[0].key
    label = _label(t)
    if not person:
        raise CliError(f"nothing on {label} waits on a person; pass KEY (blast bb show {label} lists the items)")
    kw = max(len(it.key) for it in person) + len(label) + 1
    lines = [f"  {label + '/' + it.key:<{kw}}  waits for {_waits_for(it, t):<11}  {it.title}" for it in person]
    raise CliError(f"{len(person)} items of {label} wait on a person; pass one "
                   f"(blast bb {cmd} {label}/KEY):\n" + "\n".join(lines))


def _wrote_item(args, eng: BlastEngine, tid: str, eid: Optional[str], hint, extra: Optional[List[str]] = None) -> None:
    """Print what a person's command wrote and the next: hint ``hint(task)``."""
    tasks = eng.get_blackboard_state()["tasks"]
    t = tasks[tid]
    rec = next((e for e in reversed(t["entries"]) if e.get("id") == eid), {}) if eid else {}
    nxt = hint(t)
    lines = ([f"recorded {_entry_line(rec)}"] if rec else []) + (extra or []) + [f"next: {nxt}"]
    _emit(args, {"id": eid, "task": tid, "record": rec, "next": nxt}, lines)


def cmd_reply(args, eng):
    """Reply to an item (HUMAN_REPLY). On an item that waits for a person (a
    ``human`` item) it discusses (``open``: the agent answers with a comment, nothing changes);
    otherwise it clears a block, follows up or adds to the brief. ``--answer`` writes a plain
    reply (not ``open``) that closes a ``human`` item."""
    tid, words = _item_target(args, eng, args.words, need=0, most=1)
    summary = _summary(_text(args.summary), args.point)
    key = _person_key(eng, tid, words[0] if words else None, "reply")
    author = _author(args, "human")
    eid = eng.reply_task(tid, summary, author=author, refs=_refs(eng, args.ref), item=key,
                         fresh=args.fresh, roles=eng.fleet().role_traits(), via=_via(args, author),
                         open=False if getattr(args, "answer", False) else None,
                         mode=getattr(args, "mode", None))
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key))


def cmd_msg(args, eng):
    """``blast bb msg TASK TEXT``: a person's message to the task's planner (HUMAN_REPLY on the
    planner item, made on the first message); it wakes the planner whatever the task's ``auto``."""
    tid = _resolve_task(eng, args.task)
    author = _author(args, "human")
    text = _text(args.text)
    summary = _summary(text, args.point, what="message")
    try:
        eid = eng.message_planner(tid, summary, author=author, fresh=args.fresh, refs=_refs(eng, args.ref),
                                  via=_via(args, author))
    except (ItemRejected, TaskClosedError, ValueError) as e:
        raise CliError(str(e))
    _wrote(args, eng, tid, eid, [])


def _person_report(args, eng, form: Optional[Dict[str, Any]], note: Optional[str], cmd: str,
                   *, declined: bool = False) -> None:
    """A person closes a ``human`` item: a REPORT of it (docs/design/work-item-forms.md §3.4), with
    ``form`` filled in (or ``declined=True`` to decline all questions). There are no APPROVE / RESOLVE records."""
    tid, words = _item_target(args, eng, args.words, need=0, most=1)
    key = _person_key(eng, tid, words[0] if words else None, cmd)
    it = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    if it is None or it.role != HUMAN_ROLE:
        raise CliError(f"item {key!r} is no question for a person: only a {HUMAN_ROLE!r} item is closed this way")
    if form is not None and not declined:  # approve: the item's yes/no choice field
        form = approval_values(it, eng.fleet().templates())
    author = _author(args, "human")
    default_summary = "Declined" if declined else ("approved" if cmd == "approve" else "resolved")
    eid = eng.report_item(tid, key, _summary(note or default_summary, what="--note"),
                          roles=_roles(eng), author=author, form=None if declined else form, declined=declined)
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key))


def cmd_approve(args, eng):
    """Sugar: a person answers ``yes`` on an approval card (a REPORT of the human item)."""
    _person_report(args, eng, {}, None, "approve")


def cmd_settle(args, eng):
    """Sugar: a person closes a ``human`` item with a note or --decline (a REPORT of it)."""
    _person_report(args, eng, None, _text(args.note) if getattr(args, "note", None) else None, "settle",
                   declined=bool(getattr(args, "decline", False)))


def cmd_reject(args, eng):
    tid, words = _item_target(args, eng, args.words, need=0, most=1)
    reason = _text(args.reason) or ""
    if not reason.strip():
        raise CliError("blast bb reject needs --reason: why the item is refused")
    key = _person_key(eng, tid, words[0] if words else None, "reject")
    author = _author(args, "human")
    eid = eng.reply_task(tid, _summary(reason, what="--reason"), author=author, refs=_refs(eng, args.ref),
                         item=key, reject=True,
                         via=_via(args, author))
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key))


def _derive_key(title: str, taken) -> str:
    """A short key from ``title``: its first words, lowercase, `-` separated, made unique
    against ``taken`` with -2, -3, ..."""
    words = re.findall(r"[a-z0-9]+", title.lower())
    base = "-".join(words[:4])[:32].strip("-") or "item"
    key, n = base, 2
    while key in taken:
        key, n = f"{base}-{n}", n + 1
    return key


def _entry_id(tid: str, ref: Optional[str]) -> Optional[str]:
    """``--under``: a message id as written (t14.6) or without the task (6)."""
    if not ref:
        return None
    ref = ref.strip()
    return ref if "." in ref else f"{tid}.{ref}"


def _add_item_dict(args, eng: BlastEngine, key: str, title: str, *, after: List[str],
                   under: Optional[str]) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "key": key, "title": title, "goal": _text(getattr(args, "goal", None)) or "",
        "constraints": list(getattr(args, "constraint", None) or []), "refs": _refs(eng, getattr(args, "ref", None)),
        "role": args.role, "after": after, "group": args.group, "under": under,
    }
    if getattr(args, "parent", None):
        item["parent"] = args.parent
    if getattr(args, "template", None):
        item["template"] = args.template
    form = _form_arg(args)
    if form:
        _parse_booleans(args, form, _new_item_fields(eng, item, form))
        item["form"] = form
    nxt = _add_next_arg(getattr(args, "next", None))
    if nxt is not None:
        item["next"] = nxt
    if getattr(args, "staged", False):
        item["staged"] = True
    return item


def cmd_add(args, eng):
    """A person adds an item; it runs through the gates like any other. Not gated by approve.
    With ``--new`` the words are the title of a new task that holds just this item;
    ``--running`` (alias ``--auto``) starts the new task with the item already on it."""
    if args.new:
        return _add_new(args, eng)
    for flag, value in (("--auto", args.auto), ("--running", args.running), ("--task-goal", args.task_goal), ("--max-cost", args.max_cost),
                        ("--worktree", args.worktree is True)):
        if value:
            raise CliError(f"{flag} goes with --new: it creates a new task for this item")
    tid, words = _item_target(args, eng, args.words, need=1, split=False)
    title = " ".join(words).strip()
    if not title:
        raise CliError("blast bb add needs a TITLE: one line for people (the rest goes in --goal and --constraint)")
    t = eng.get_blackboard_state()["tasks"][tid]
    key = args.key or _derive_key(title, items_of(t["entries"]))
    item = _add_item_dict(args, eng, key, title, after=_split_ids(args.after), under=_entry_id(tid, args.under))
    roles = _roles(eng)
    _check_available([item], roles, eng)
    added = eng.add_items(tid, [item], roles=roles, author=_author(args, "human"))
    if not added:
        _emit(args, {"id": None, "task": tid, "added": []},
              [f"no change: item {key} is already on {_label(t)}", f"next: {_item_hint(t, key)}"])
        return
    rec = next(e for e in reversed(eng.get_blackboard_state()["tasks"][tid]["entries"]) if e.get("key") == key)
    _wrote_item(args, eng, tid, rec["id"], lambda t: _item_hint(t, key), [f"added item {key}"])


def _add_new(args, eng: BlastEngine) -> None:
    """``blast bb add --new TITLE --role R [--running]``: a new task with one item."""
    title = " ".join(args.words or []).strip()
    if not title:
        raise CliError("blast bb add --new needs a TITLE: one line for people")
    if args.after or args.under:
        raise CliError("--after and --under name things of the same task; a new task has none yet")
    author = _author(args, "human")
    roles = _roles(eng)
    key = args.key or _derive_key(title, {})
    item = _add_item_dict(args, eng, key, title, after=[], under=None)
    _check_available([item], roles, eng)
    _check_worktree_arg(args, eng)
    try:
        validate_title(item["title"], "the item title")
        validate_goal(item.get("goal", ""))
        validate_constraints(item.get("constraints"))
        eid = eng.declare_task(None, title=title, goal=_text(args.task_goal) or "", author=author,
                               tags=_tags(args.tag), run="running" if (args.auto or args.running) else None,
                               max_cost_usd=args.max_cost, approve=args.approve, worktree=args.worktree,
                               via=_via(args, author), tier=args.tier)
    except (TaskExistsError, ValueError) as e:
        raise CliError(str(e))
    tid = re.split(r"[.#]", eid, maxsplit=1)[0]
    args.task = tid
    eng.add_items(tid, [item], roles=roles, author=author)
    extra = [f"task {tid}: {title}", f"added item {key}"]
    if args.auto or args.running:
        extra.append("started: the scheduler runs it")
    rec = next(e for e in reversed(eng.get_blackboard_state()["tasks"][tid]["entries"]) if e.get("key") == key)
    _wrote_item(args, eng, tid, rec["id"], lambda t: _item_hint(t, key), extra)


def cmd_drop(args, eng):
    tid, keys = _item_target(args, eng, args.words, need=1)
    reason = _text(args.reason) or ""
    if not reason.strip():
        raise CliError("blast bb drop needs --summary: why the items go")
    before = eng.get_blackboard_state()["tasks"][tid]
    running = running_keys(before["entries"])
    eid = eng.drop_items(tid, keys, _summary(reason, args.point, what="--reason"), author=_author(args, "human"))
    if eid is None:
        _emit(args, {"id": None, "task": tid}, [f"no change: {', '.join(keys)} already dropped",
                                                f"next: {_task_hint(before)}"])
        return
    rec = next(e for e in eng.get_blackboard_state()["tasks"][tid]["entries"] if e.get("id") == eid)
    stopped = [k for k in rec.get("keys") or [] if k in running]
    extra = [f"dropped: {', '.join(rec.get('keys') or [])}"]
    if stopped:
        extra.append(f"the scheduler stops the run of {', '.join(stopped)} on its next scan")
    _wrote_item(args, eng, tid, eid, _task_hint, extra)


def cmd_retry(args, eng):
    tid, words = _item_target(args, eng, args.words, need=1, most=1)
    key = words[0]
    note = _text(args.prompt) if args.prompt is not None else None
    if args.prompt is not None and not (note or "").strip():
        raise CliError("--prompt is empty: give the note for the next attempt, or leave --prompt out")
    eid = eng.retry_item(tid, key, author=_author(args, "human"), prompt=note)
    extra = [f"{key}: block cleared, attempt count restarts"]
    if note:
        extra.append("the note is appended to the first prompt of its next attempt")
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key), extra)


def cmd_checkpoint(args, eng):
    tid = _resolve_task(eng, args.task)
    eid = eng.checkpoint_task(tid, summary=_summary(_text(args.summary), args.point),
                               author=_author(args), refs=_refs(eng, args.ref))
    _wrote(args, eng, tid, eid)


def _links(args) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """(add, remove) link specs from --blocks/--part-of/--relates and --unlink TYPE=TASK."""
    add = [{"type": t, "task": v} for t, vals in (("blocks", args.blocks), ("part-of", args.part_of),
                                                  ("relates", args.relates)) for v in vals or []]
    remove = []
    for spec in args.unlink or []:
        typ, eq, other = spec.partition("=")
        if not eq or not other:
            raise CliError(f"--unlink takes TYPE=TASK (e.g. blocks=t5), got {spec!r}")
        remove.append({"type": typ.strip(), "task": other.strip()})
    return add, remove


def cmd_link(args, eng):
    """blast bb link: typed links from a task to others (TASK_UPDATED links). Only blocks holds a task back."""
    tid = _resolve_task(eng, args.task)
    author = _author(args, "human")
    add, remove = _links(args)
    tasks = eng.get_blackboard_state()["tasks"]
    try:
        for ln in add + remove:
            ln["task"] = eng.find_task(ln["task"])
    except LookupError as e:
        raise CliError(str(e))
    if not (add or remove):
        mine = tasks[tid].get("links") or []
        back = [{"type": x["type"], "task": k} for k, t in tasks.items() for x in t.get("links") or []
                if x["task"] == tid]
        lines = [f"{tid} {x['type']} {x['task']}" for x in mine] + [f"{x['task']} {x['type']} {tid}" for x in back]
        _emit(args, {"task": tid, "links": mine, "linked_from": back}, lines or [f"{tid}: no links"])
        return
    try:
        eid = eng.link_task(tid, add=add, remove=remove, summary=_text(args.reason) or "", author=author)
    except ValueError as e:
        raise CliError(str(e))
    if eid is None:
        _emit(args, {"id": None, "task": tid}, [f"no change: {tid} already has these links"])
        return
    _wrote(args, eng, tid, eid)


def cmd_merged(args, eng):
    """Record where the task's branch was merged, so its diff stays reviewable after the worktree is gone."""
    from ..harness.gitstate import merge_record
    tid = _resolve_task(eng, args.task)
    roots = list(eng.project.roots) if eng.project is not None else []
    try:
        rec = merge_record(roots, tid, args.commit)
    except ValueError as e:
        raise CliError(str(e))
    eid = eng.record_merge(tid, rec["commit"], base=rec["base"] or "", branch=rec["branch"] or "",
                           from_sha=rec["from"] or "", author=args.author or "human")
    if eid is None:
        raise CliError(f"task {tid} already has a merge recorded")
    _wrote(args, eng, tid, eid, [f"merge {rec['commit'][:10]} (from {(rec['from'] or '-')[:10]}) "
                                 f"of {rec['branch']} into {rec['base']}"], payload={"merge": rec})


def cmd_commit(args, eng):
    """Commit uncommitted changes in a task's checkout (its worktree if --worktree, else project root)."""
    from ..harness.gitstate import commit_task
    if in_comment_turn():
        raise CliError("blast bb commit is not allowed in a comment turn", code=3)
    tid = _resolve_task(eng, args.task)
    t = eng.get_blackboard_state()["tasks"][tid]
    roots = list(eng.project.roots) if eng.project is not None else []
    msg = (_text(args.message) or "").strip() or f"{tid}: {t.get('title') or 'changes'}"
    try:
        rec = commit_task(roots, tid, bool(t.get("worktree")), msg)
    except ValueError as e:
        raise CliError(str(e), code=3)
    if args.json:
        _print_json({"task": tid, **rec})
    else:
        print(f"committed {rec['commit'][:10]} on {rec['branch']}: {rec['message']}")


def cmd_merge(args, eng):
    """Commit (if dirty) and merge a worktree task's branch into the main checkout, recording the merge."""
    from ..harness.gitstate import merge_task
    if in_comment_turn():
        raise CliError("blast bb merge is not allowed in a comment turn", code=3)
    tid = _resolve_task(eng, args.task)
    t = eng.get_blackboard_state()["tasks"][tid]
    roots = list(eng.project.roots) if eng.project is not None else []
    msg = (_text(args.message) or "").strip() or f"{tid}: {t.get('title') or 'changes'}"
    try:
        rec = merge_task(roots, tid, bool(t.get("worktree")),
                         commit_message=msg, remove_worktree=not args.keep_worktree)
    except ValueError as e:
        raise CliError(str(e), code=3)
    eid = eng.record_merge(tid, rec["commit"], base=rec["base"] or "", branch=rec["branch"] or "",
                           from_sha=rec["from"] or "", author=args.author or _author(args, "human"))
    lines = [f"merged {rec['branch']} into {rec['base']} ({rec['commit'][:10]})"]
    if rec.get("worktree_removed"):
        lines.append("removed worktree")
    if args.json:
        _print_json({"task": tid, "id": eid, **rec})
    else:
        for line in lines:
            print(line)


_RUN_WORDS = {"running": RUN_RUNNING, "start": RUN_RUNNING, "resume": RUN_RUNNING,
              "paused": RUN_PAUSED, "pause": RUN_PAUSED, "hold": RUN_PAUSED,
              "draft": RUN_DRAFT, "idle": RUN_DRAFT, "stop": RUN_DRAFT, "closed": RUN_CLOSED}


def _settings_view(eng: BlastEngine, tid: str) -> Dict[str, Any]:
    t = eng.get_blackboard_state()["tasks"][tid]
    return {"run": eng.run_state(t), "max_cost_usd": t.get("max_cost_usd"), "spent_usd": round(run_cost(t["entries"]), 4),
            "max_attempts": t.get("max_attempts"), "director": t.get("director"),
            "tags": list(t["tags"])}


def _settings_lines(tid: str, v: Dict[str, Any]) -> List[str]:
    cap = f"${v['max_cost_usd']:.2f}" if v["max_cost_usd"] else "none"
    attempts = v["max_attempts"] or "each item's own"
    return [f"settings of {tid}:",
            f"  run       {v['run']}",
            f"  max-cost  {cap}  (spent ${v['spent_usd']:.2f})",
            f"  attempts  {attempts}",
            f"  director  {'none (a person)' if v.get('director') == 'none' else v.get('director') or 'planner (default)'}",
            f"  tags      {', '.join(v['tags']) or '(none)'}"]


def cmd_set(args, eng):
    task = args.task
    if args.task_scope is not None:
        if task and args.task_scope:
            raise CliError("pass the task ID once")
        task = args.task_scope or task
    task_scope = bool(task) or args.task_scope is not None
    task_flags = (args.run, args.director, args.tier, args.max_cost, args.max_attempts,
                  args.tag, args.untag, args.reason, args.author)
    project_scope = args.project_sub == "" or args.show_env
    project_write = (args.model or args.effort or args.lang is not None or args.unset_lang or args.env or args.unset_env
                     or args.max_running is not None or args.unset_max_running
                     or getattr(args, "fleet", None) is not None or getattr(args, "unset_fleet", False)
                     or getattr(args, "test_cmd", None) is not None or getattr(args, "unset_test_cmd", False))
    project_only = project_scope or project_write
    task_only = task_scope or any(value is not None for value in task_flags)
    if task_only and project_only:
        raise CliError("pass either project or task settings in one invocation")
    if task_only:
        args.task = task
        return cmd_task_set(args, eng)

    pid = eng.project_id
    if not pid:
        raise CliError("resolve a project before viewing or updating settings")
    if project_write:
        env = {}
        for assignment in args.env or ():
            name, sep, value = assignment.partition("=")
            if not sep:
                raise CliError("--env takes NAME=VALUE")
            env[name] = value
        def role_values(specs, flag, metavar):
            values = {}
            for spec in specs or ():
                role, sep, value = spec.partition("=")
                if not sep:
                    raise CliError(f"{flag} takes ROLE={metavar}")
                values[role] = value or None
            return values

        p = update_project_settings(eng.root, pid, lang=args.lang,
                                    models=role_values(args.model, "--model", "MODEL"),
                                    efforts=role_values(args.effort, "--effort", "LEVEL"),
                                    max_running=args.max_running, unset_max_running=args.unset_max_running,
                                    fleet=getattr(args, "fleet", None),
                                    unset_fleet=bool(getattr(args, "unset_fleet", False)),
                                    unset_lang=args.unset_lang, env=env,
                                    test_cmd=getattr(args, "test_cmd", None),
                                    unset_test_cmd=bool(getattr(args, "unset_test_cmd", False)),
                                    unset_env_names=tuple(args.unset_env or ()))
    else:
        p = load_project(eng.root, pid)
    env_names = sorted(p.env)
    payload = {"project": p.id, "lang": p.lang, "env_names": env_names}
    language = p.lang or f"{default_language(eng.root)} (global default)"
    lines = [f"project settings for {p.id}:", f"  lang      {language}",
             f"  env       {', '.join(env_names) or '(none)'}"]
    if p.test_cmd:
        payload["test_cmd"] = p.test_cmd
        lines.append(f"  test-cmd  {p.test_cmd}")
    if p.fleet:
        payload["fleet"] = p.fleet
        lines.append(f"  fleet     {p.fleet}")
    if p.models:
        payload["models"] = dict(p.models)
        lines.extend(f"  {role} model  {model}" for role, model in sorted(p.models.items()))
    if p.max_running is not None:
        payload["max_running"] = p.max_running
        lines.append(f"  max running  {p.max_running}")
    if p.efforts:
        payload["efforts"] = dict(p.efforts)
        lines.extend(f"  {role} effort  {level}" for role, level in sorted(p.efforts.items()))
    if args.show_env:
        payload["env"] = dict(p.env)
        lines.extend(f"    {name}={p.env[name]}" for name in env_names)
    if not project_only:
        try:
            tid = _resolve_task(eng, None)
        except CliError:
            pass
        else:
            view = _settings_view(eng, tid)
            payload.update(task=tid, settings=view)
            lines += ["", *_settings_lines(tid, view)]
    _emit(args, payload, lines)


def cmd_task_set(args, eng):
    """blast set: one place for how a task runs. Settings go to the task's file (core/settings.py) and
    one TASK_UPDATED line to the thread; tags are board metadata (TASK_UPDATED). No option: show them."""
    tid = _resolve_task(eng, args.task)
    author = _author(args, "human")
    changes: Dict[str, Any] = {}
    if args.run:
        changes["run"] = _RUN_WORDS[args.run]
    if args.director:
        changes["director"] = args.director
    if args.tier:
        changes["tier"] = args.tier
    if args.max_cost is not None:
        changes["max_cost_usd"] = args.max_cost
    if args.max_attempts is not None:
        if args.max_attempts.lower() in ("each", "none", "item", "default"):
            changes["max_attempts"] = None
        else:
            try:
                changes["max_attempts"] = int(args.max_attempts)
            except ValueError:
                raise CliError("--max-attempts takes a whole number, or 'each' for each item's own")
    add, remove = _tags(args.tag), _tags(args.untag)
    if not (changes or add or remove):
        view = _settings_view(eng, tid)
        _emit(args, {"task": tid, "settings": view}, _settings_lines(tid, view))
        return
    ids: List[str] = []
    try:
        if changes:
            eid = eng.set_task_settings(tid, changes, author=author, note=(_text(args.reason) or "").strip())
            ids += [eid] if eid else []
        if add or remove:
            eid = eng.tag_task(tid, add=add, remove=remove, summary=_text(args.reason) or "", author=author)
            ids += [eid] if eid else []
    except ValueError as e:  # a refused value: nothing of it was written
        raise CliError(str(e))
    view = _settings_view(eng, tid)
    if not ids:
        _emit(args, {"id": None, "task": tid, "settings": view}, ["no change: " + _settings_lines(tid, view)[0]] + _settings_lines(tid, view)[1:])
        return
    _wrote(args, eng, tid, ids[-1], _settings_lines(tid, view), {"settings": view})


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


def _check_may_run_tests(eng, tid: str, key: Optional[str]) -> None:
    """Only a run of a workspace-write item (or a person, no $BLAST_ITEM) may execute tests. The role
    comes from the item on the board, never from an environment variable an agent could change."""
    if not key:
        return
    t = eng.get_blackboard_state()["tasks"][tid]
    item = items_of(t["entries"]).get(key)
    role = item.role if item else None
    try:
        caps = eng.fleet().roles[role].capabilities if role else None
    except (KeyError, AttributeError):
        caps = None
    if caps != "workspace-write":
        raise CliError(f"blast bb test run is for implementers: item {key!r} (role {role or 'unknown'}) "
                       f"only reads the tests ref (blast bb ref refs/{tid}/<KEY>.tests.json)", code=3)


def cmd_test_run(args, eng):
    """blast bb test run: execute the test command once per (checkout, tree, command); reuse the result."""
    from ..agents import gitsnap, testrun
    from ..harness.worktree import task_cwd
    tid = _resolve_task(eng, None)
    key = os.environ.get("BLAST_ITEM") or None
    _check_may_run_tests(eng, tid, key)
    configured = load_project(eng.root, eng.project.id).test_cmd if eng.project else None
    cmd = (args.cmd or configured or "").strip()
    if not cmd:
        raise CliError("no test command: pass --cmd or set one (blast set --test-cmd CMD)")
    roots = list(eng.project.roots) if eng.project is not None else []
    if not roots:
        raise CliError("blast bb test run needs a project with a root directory")
    t = eng.get_blackboard_state()["tasks"][tid]
    try:
        cwd = task_cwd(roots[0], tid, t)
    except Exception as e:
        raise CliError(str(e))
    tree = gitsnap.tree(cwd)
    if not tree:
        raise CliError(f"{cwd} is not a git work tree: cannot key the result by content")
    ck = testrun.cache_key(cwd, tree, cmd)
    cache = eng.resolve_ref_path(f"refs/{tid}/tests/{ck}.json")
    cached = False
    res = None
    if cache.exists() and not args.force:
        try:
            res = json.loads(cache.read_text(encoding="utf-8"))
            cached = True
        except ValueError:
            res = None
    if res is None:
        res = {"cmd": cmd, "cwd": cwd, "tree": tree, **testrun.run_tests(cmd, cwd, timeout=args.timeout)}
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    name = (key or "manual").replace("/", "_")
    rel = f"refs/{tid}/{name}.tests.json"
    copy = eng.resolve_ref_path(rel)
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps({**res, "ref": rel, "cached": cached}, indent=2))
    else:
        print(f"tests: {rel} ({'cached' if cached else 'ran'}) {testrun.summary_line(res)}")
    if res.get("exit_code") != 0:
        raise CliError(f"tests failed: {testrun.summary_line(res)}", code=1)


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


def cmd_mem_stale(args, eng):
    from ..core.freshness import find_stale_memories, records_for_repo

    scope = _ltm_scope(eng, args.scope, args.repo)
    records = records_for_repo(eng.active_memory_records(), scope)
    stale = find_stale_memories(records, eng.project)
    now = time.time()
    for memory in stale:
        memory["age_days"] = max(0, int((now - float(memory["timestamp"])) / 86400)) \
            if memory.get("timestamp") else 0
    if args.json:
        print(json.dumps(stale, indent=2, default=str))
        return
    if not stale:
        print("no stale memories")
        return
    for memory in stale:
        task = f" task={memory['task']}" if memory.get("task") else ""
        print(f"{memory['id']} ({memory['age_days']}d){task} changed={','.join(memory['changed_paths'])}: "
              f"{memory['summary']}")


def cmd_mem_retire(args, eng):
    try:
        eid = eng.supersede_memory(args.id, reason=_text(args.reason) or "", author=_author(args, "human"))
    except ValueError as e:
        raise CliError(str(e))
    print(f"retired {args.id} ({eid})")


def cmd_mem_replace(args, eng):
    from ..core.freshness import memory_source

    summary = _text(args.summary) or ""
    if not summary.strip():
        raise CliError("blast mem replace needs non-empty replacement text")
    source = memory_source(os.getcwd(), task=os.environ.get("BLAST_TASK"),
                           item=os.environ.get("BLAST_ITEM"))
    try:
        eid = eng.replace_memory(args.id, summary, author=_author(args, "human"), source=source)
    except ValueError as e:
        raise CliError(str(e))
    print(f"replaced {args.id} with {eid}")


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
        _hook_debug("no matching project")
        return
    tasks = [t for t in peng.get_blackboard_state()["tasks"].values() if _is_open(t)]
    _hook_debug("project resolved", project=peng.project_id, open_tasks=len(tasks))
    if not tasks:
        _hook_debug("no open tasks; no context emitted")
        return
    lines = [f"blast project {peng.project_id} ({peng.project_dir}): {len(tasks)} open task(s)"]
    for t in tasks:
        lines.append(f"- {_label(t)} \"{t['title']}\" {_flag(t)}")
    lines.append("Work on a task with the blast-blackboard skill; `blast bb show <task>` gives the task and its items.")
    _hook_debug("session context emitted", tasks=[t["task"] for t in tasks])
    return "\n".join(lines)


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
    lang = f"  lang {p.lang}" if p.lang else ""
    return f"{'*' if current else ' '} {p.id:<20} repo {repos_str}{n}{lang}  roots {roots}"


def _open_count(home: Path, p: Project) -> int:
    eng = BlastEngine(str(home), project=p.id)
    return sum(1 for t in eng.get_blackboard_state()["tasks"].values() if _is_open(t))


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
    p = init_project(home, args.id, roots=roots, name=args.name, repos=repos, fleet=getattr(args, "fleet", None))
    lines = [f"project {p.id} registered at {p.dir}", _project_line(p)]
    _emit(args, {"project": p.to_dict(), "dir": str(p.dir)}, lines)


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
    print("\n".join(lines))


def cmd_project_show(args) -> None:
    home = _home(args)
    p, how = resolve_project(home, explicit=_project_arg(args))
    repos_str = ", ".join(p.repos) if p.repos else (p.repo or "-")
    _emit(args, {"project": p.to_dict(), "dir": str(p.dir), "resolved_by": how},
          [f"{p.id} (from {how})", f"dir       {p.dir}",
           f"repo      {repos_str}", f"roots     {', '.join(p.roots) or '-'}",
           f"lang      {p.lang or '-'}"])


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

    REF_HELP = ("a typed ref (repeatable): t12 task, t12.3 record, e_... memory, https://... url, a path file, "
                "pr:128, commit:SHA; prefix a relation: follow-up:t46, spec:docs/x.md")

    def write_opts(sp, task=True, summary_required=True):
        if task:
            sp.add_argument("task", nargs="?", help="t12, 12, #12, or title words (default: $BLAST_TASK or the only open task)")
        sp.add_argument("--summary", required=summary_required, metavar="TITLE",
                        help="the summary's title: one line, max 160 chars (text, -, or @file; a multi-line "
                             "text splits: line 1 the title, the other lines points)")
        sp.add_argument("--point", action="append", metavar="TEXT",
                        help="one point of the summary (repeatable; max 300 chars each, 1500 with the title; "
                             "an agent item's REPORT: 300 with the title)")
        sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
        sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")

    def record_opts(sp):
        write_opts(sp)
        sp.add_argument("--attach", action="append", metavar="TEXT|@FILE|-",
                        help="attach markdown text, inline or - for stdin (saved as refs/<task>/<entry>-handoff.md), or a file via @<path> (repeatable)")

    bb = sub.add_parser("bb", help="blackboard").add_subparsers(dest="cmd", required=True)

    sp = bb.add_parser("ls", parents=[common], help="list tasks")
    sp.add_argument("--all", action="store_true", help="include closed tasks")
    sp.add_argument("--tag", action="append", help="only tasks with this tag (repeatable: all must match)")
    sp.add_argument("--items", action="store_true",
                    help="under each task, one line per item that is not dropped: state, role, key, title, "
                         "elapsed time (running), cost so far, the reason (blocked)")
    sp.set_defaults(fn=cmd_ls)

    sp = bb.add_parser("watch", parents=[common],
                       help="follow tasks: one line per item state change, report, blocked reason, ask")
    sp.add_argument("tasks", nargs="*", metavar="TASK", help="tasks to follow (default: every open auto task)")
    sp.add_argument("--until-idle", action="store_true",
                    help="exit 0 once no watched item is running or ready; exit 4 if any is blocked or waits for a person")
    sp.add_argument("--interval", type=float, default=2.0, metavar="SECONDS", help="poll period (default 2)")
    sp.set_defaults(fn=cmd_watch)

    sp = bb.add_parser("show", parents=[common], help="bounded context for the next turn, or one work item")
    sp.add_argument("task", nargs="?", help="a task, or TASK/ITEM for one of its work items")
    sp.add_argument("--item", help="show this work item: its declaration, the reports it waits for "
                                   "(default $BLAST_ITEM in an item run)")
    sp.add_argument("--full", action="store_true", help="full summaries, not just headlines")
    sp.add_argument("--last", type=int, default=0, help="only the last N records since the checkpoint")
    sp.add_argument("--all", action="store_true",
                    help="also show events (task updates, agent runs) between the messages")
    sp.add_argument("--ltm", action="store_true", help="inject long-term memory (turn 1 only)")
    sp.add_argument("--repo")
    sp.set_defaults(fn=cmd_show)

    sp = bb.add_parser("declare", parents=[common], help="declare a task")
    sp.add_argument("title")
    sp.add_argument("--via", help="who typed it for the author (default: 'claude' inside a Claude Code session; '' for nobody)")
    # inside a Claude Code session the author defaults to 'human': the goal is the person's, Claude typed it
    sp.add_argument("--task", help="claim this task number, t<n>; refused when taken (default: the next free number)")
    sp.add_argument("--goal", help="what the task is for: the body under the title (text, -, or @file)")
    sp.add_argument("--constraint", action="append", help="a constraint or acceptance criterion (repeatable)")
    sp.add_argument("--tag", action="append", help="task tag (repeatable or comma-separated)")
    sp.add_argument("--auto", action="store_true",
                    help="alias of --running (there is no auto setting: a running task's planner is on duty)")
    sp.add_argument("--running", action="store_true",
                    help="start it at once: its items run and its planner is on duty (default: a draft, started by "
                         "`blast set TASK --run running`, `blast bb msg` or the dashboard's Start)")
    sp.add_argument("--max-cost", type=float, metavar="USD",
                    help="what all its agent runs may spend (default 5)")
    sp.add_argument("--flow", metavar="NAME",
                    help="the registered flow the task runs instead of a planner (modules in $BLAST_FLOWS)")
    sp.add_argument("--approve", default="none", choices=list(TASK_APPROVE_MODES),
                    help="which items a director (the planner) emits wait for a person's approval: "
                         "none (default), writes (items with a writing role), all")
    sp.add_argument("--tier", choices=list(TIERS), help="cost tier: expands into director and models (trivial: no planner, implementer on sonnet; standard: today's defaults; complex: explorer on opus)")
    sp.add_argument("--worktree", action="store_const", const=True, dest="worktree", default=None,
                    help="run the task's items in their own git worktree, .worktrees/<task> on branch "
                         "blast/<task> (the default for a git project; kept for compatibility)")
    sp.add_argument("--no-worktree", action="store_const", const=False, dest="worktree",
                    help="opt out: run the task's items in the project checkout instead of a worktree")
    write_opts(sp, task=False, summary_required=False)
    sp.set_defaults(fn=cmd_declare)

    sp = bb.add_parser("resolve", parents=[common], help="close a task, pushing learnings to LTM")
    record_opts(sp)
    sp.add_argument("--outcome", default="RESOLVED", type=str.upper,
                    choices=["RESOLVED", "ABANDONED", "BUDGET_LIMITED"])
    sp.add_argument("--chosen", help="winning idea message id (t12.3)")
    sp.add_argument("--learning", action="append", help="one distilled, reusable fact (repeatable)")
    sp.add_argument("--learnings", help="JSON list (text, -, or @file) of {summary, category, tags, repo}")
    sp.add_argument("--category", default="decision", help="category for --learning items (default decision)")
    sp.add_argument("--tag", action="append", help="tag for --learning items")
    sp.add_argument("--repo")
    sp.set_defaults(fn=cmd_resolve)

    sp = bb.add_parser("report", parents=[common],
                       help="end a work item: submit its filled form as a REPORT, or --blocked")
    write_opts(sp, summary_required=False)
    sp.add_argument("--item", help="the item key (default $BLAST_ITEM)")
    sp.add_argument("--attach", action="append", metavar="TEXT|@FILE|-",
                    help="attach markdown text, inline or - for stdin (saved as refs/<task>/<entry>-handoff.md), or a file via @<path> (repeatable)")
    sp.add_argument("--blocked", action="store_true",
                    help="the goal cannot be met: write BLOCKED with --reason instead of a REPORT")
    sp.add_argument("--reason", help="with --blocked: why, the summary's title (text, -, or @file); --point adds details")
    sp.add_argument("--field", action="append", metavar="NAME=VALUE|@FILE|-",
                    help="fill a field of the item's form (repeatable); NAME=- reads stdin, NAME=@FILE a file, both "
                         "verbatim; long text for a field that takes a file is saved under refs/ by itself")
    sp.add_argument("--form-json", metavar="JSON|@FILE|-", help="the form as a JSON object {field: value}")
    sp.add_argument("--next", help="which sibling runs next: a key, keys separated by commas, `done`, or '' for nobody "
                                   "(default: the creator's prefilled next)")
    sp.add_argument("--add", metavar="JSON|FILE|-",
                    help="new sibling items for the route (a JSON array: key, title, goal, constraints, refs, role, after, next, "
                         "template, form, staged, ...); they stay staged until a next names them")
    sp.add_argument("--ask", metavar="QUESTION",
                    help="(older; prefer `blast bb ask`) a person's decision would unblock the item: yield a human item with this question; "
                         "the person answers it with a REPORT and this item runs again resuming this session (text, -, or @file)")
    sp.add_argument("--items", metavar="JSON|FILE|-",
                    help="director only: a JSON array of form items to add (inline, a file, or - for stdin); "
                         "fields key, title, goal, constraints, refs, role, model, after, next, staged, template, "
                         "template_diff, form, parent, max_attempts, group")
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

    sp = bb.add_parser("yield", parents=[common],
                       help="the form is not filled yet: hand child items to the harness and wait for their forms")
    sp.add_argument("task", nargs="?", help="default: $BLAST_TASK")
    sp.add_argument("--item", help="the item key (default $BLAST_ITEM)")
    sp.add_argument("--items", required=True, metavar="JSON|FILE|-",
                    help="a JSON array of child items: key, title, goal, constraints, refs, role, template, form, "
                         "next (default done), after, ...")
    sp.add_argument("--summary", metavar="TITLE", help="why it yields, one line (text, -, or @file)")
    sp.add_argument("--point", action="append", metavar="TEXT", help="a point of the summary (repeatable)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")
    sp.set_defaults(fn=cmd_yield)

    sp = bb.add_parser("ask", parents=[common],
                       help="yield one question card for a person; you resume in this session with their answer")
    sp.add_argument("question", nargs="*", help="the card's title and context (or -, @file)")
    sp.add_argument("--questions", metavar="JSON|@FILE|-",
                    help="structured questions: [{id, text, background, options: [{value, note}], recommended, "
                         "allow_other}]; each is a card with its background, clickable options and Other")
    sp.add_argument("--task", help="default: $BLAST_TASK")
    sp.add_argument("--item", help="the item key (default $BLAST_ITEM)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")
    sp.set_defaults(fn=cmd_ask)

    item_cmds = argparse.RawDescriptionHelpFormatter

    def person_opts(sp, words_help, nargs="*", via=False):
        sp.add_argument("words", nargs=nargs, metavar="TASK|KEY", help=words_help)
        sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
        if via:
            sp.add_argument("--via", help="who typed it for the author (default: 'claude' inside a Claude Code session; '' for nobody)")

    sp = bb.add_parser("reply", parents=[common], formatter_class=item_cmds,
                       usage="blast bb reply [TASK] [KEY] --summary TITLE [--point TEXT] [--fresh] [--answer]",
                       help="reply to an item: discuss one that waits for you, clear a block, follow up",
                       description="Reply to an item in any open state. On an item that waits for you (it asked "
                                   "a question, reported and waits for approval, or is a human item) the reply "
                                   "discusses: the agent answers with one comment and nothing changes; resolve "
                                   "it with blast bb report --item KEY --summary. Otherwise it clears a block, reopens a done item, is "
                                   "queued on a running one and adds to the brief of one that has not run. "
                                   "Refused on dropped items, on planner items that do not wait for you and on a "
                                   "closed task. [[REF]] in the text is recorded as a typed ref. Without KEY, "
                                   "the task's only item waiting on a person.\n\n" + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] [KEY], or TASK/KEY", via=True)
    sp.add_argument("--summary", required=True, metavar="TITLE",
                    help="the reply: a one-line title (text, -, or @file; other lines become points)")
    sp.add_argument("--point", action="append", metavar="TEXT", help="a point of the reply (repeatable)")
    sp.add_argument("--fresh", action="store_true", help="start a new session instead of resuming the item's")
    sp.add_argument("--mode", choices=["comment", "reject"],
                    help="comment: discuss, change nothing; reject: refuse (blocks a human item or an item awaiting approval)")
    sp.add_argument("--answer", action="store_true",
                    help="answer a human item without discussing (prefer blast bb report --item KEY --summary)")
    sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
    sp.set_defaults(fn=cmd_reply)

    sp = bb.add_parser("msg", parents=[common],
                       help="message a task's planner (it plans, adds items or answers; works on any running task)")
    sp.add_argument("task", help="t12, 12, #12, or title words")
    sp.add_argument("text", help="the message (text, -, or @file)")
    sp.add_argument("--point", action="append", help="a detail under the message (repeatable)")
    sp.add_argument("--fresh", action="store_true", help="start the planner on a fresh session (drop its context)")
    sp.add_argument("--ref", action="append", help="a ref the message cites (repeatable)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.add_argument("--via", help="who typed it for the author (default: 'claude' inside a Claude Code session)")
    sp.set_defaults(fn=cmd_msg)

    sp = bb.add_parser("approve", parents=[common], formatter_class=item_cmds,
                       usage="blast bb approve [TASK] [KEY]", help="approve an item waiting for approval",
                       description="Answer `yes` on an approval card (a REPORT of the human item); without KEY, the task's only item "
                                   "waiting on a person.\n\n" + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] [KEY], or TASK/KEY")
    sp.set_defaults(fn=cmd_approve)

    sp = bb.add_parser("settle", parents=[common], formatter_class=item_cmds,
                       usage="blast bb settle [TASK] [KEY] [--decline] [--note TEXT]",
                       help="resolve or decline an item that waits for you",
                       description="Resolve an item that waits for you, with --note as your conclusion (or --decline "
                                   "to refuse answering all questions on a human card and resume the asking agent): "
                                   "a human item is closed by a REPORT; "
                                   "Replies only discuss; without KEY, the task's only item waiting on a person."
                                   "\n\n" + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] [KEY], or TASK/KEY")
    sp.add_argument("--decline", action="store_true", help="decline to answer all questions on the card and resume the asking agent")
    sp.add_argument("--note", help="your conclusion or decline note (text, -, or @file)")
    sp.add_argument("--via", help="who typed it for the author (default: 'claude' inside a Claude Code session; '' for nobody)")
    sp.set_defaults(fn=cmd_settle)

    sp = bb.add_parser("reject", parents=[common], formatter_class=item_cmds,
                       usage="blast bb reject [TASK] [KEY] --reason TEXT",
                       help="refuse a human item or an item waiting for approval (it becomes blocked)",
                       description="HUMAN_REPLY with reject: the item is blocked with the reason; the task "
                                   "goes stuck when idle. Without KEY, the task's only item waiting on a "
                                   "person.\n\n" + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] [KEY], or TASK/KEY", via=True)
    sp.add_argument("--reason", help="why (text, -, or @file)")
    sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
    sp.set_defaults(fn=cmd_reject)

    sp = bb.add_parser("add", parents=[common], formatter_class=item_cmds,
                       usage="blast bb add [TASK] TITLE --role R [--key K] [--goal TEXT] [--constraint TEXT] [--ref REF] [--template T] "
                             "[--field K=V] [--form-json JSON] [--after K,..] [--next NEXT] [--staged]\n"
                             "       blast bb add --new TITLE --role R [--running] [--no-worktree]",
                       help="add a form work item (a person's; not gated by the task's approve setting)",
                       description="Add a form work item; the scheduler starts it through the gates like any item. "
                                   "The role's default template is bound automatically unless --template or "
                                   "--form-json sets one. Director roles (planner) are refused. Without --key, "
                                   "a key is made from the title.\n\nThe first word is the TASK when "
                                   "it is written as one (t14, 14 or #14) and a TITLE follows; "
                                   "without a TASK: $BLAST_TASK, else the only open task.")
    person_opts(sp, "[TASK] TITLE (title words may be unquoted)", nargs="*", via=True)
    sp.add_argument("--role", required=True, help="explorer, implementer, reviewer, chair, discussant, human, ...")
    sp.add_argument("--key", help="item key (default: from the title, made unique on the task)")
    sp.add_argument("--goal", help="what the item is for: the body under the title (text, -, or @file)")
    sp.add_argument("--constraint", action="append", help="a constraint or acceptance criterion (repeatable)")
    sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
    sp.add_argument("--template", help="form template id (default: the role's built-in template, e.g. reviewer@1)")
    sp.add_argument("--form-json", metavar="JSON|@FILE|-",
                    help="creator-prefilled form values ({field: value}) or a custom schema ({fields: [...]})")
    sp.add_argument("--field", action="append", metavar="NAME=VALUE|@FILE",
                    help="prefill a creator field of the item's form (repeatable, e.g. files='[\"a.py\"]')")
    sp.add_argument("--next", help="default next sibling: a key, comma-separated keys, `done`, or a JSON choice mapping")
    sp.add_argument("--staged", action="store_true",
                    help="stage this item until an upstream item's `next` activates it")
    sp.add_argument("--parent", help="parent container item key")
    sp.add_argument("--after", action="append", metavar="K[,K]", help="keys it waits for (repeat or comma-separate)")
    sp.add_argument("--group", help="display-only group label")
    sp.add_argument("--under", metavar="MSG", help="the message (t14.6) this item is a subthread of: a question "
                    "for a person hangs under the proposal that raised it")
    sp.add_argument("--new", action="store_true",
                    help="create a new task holding just this item; all words are the title")
    sp.add_argument("--auto", action="store_true", help="with --new: alias of --running")
    sp.add_argument("--running", action="store_true", help="with --new: start the new task so agents run it")
    sp.add_argument("--task-goal", help="with --new: the new task's goal (default: none, the title says it)")
    sp.add_argument("--max-cost", type=float, metavar="USD", help="with --new: what its runs may spend")
    sp.add_argument("--approve", default="none", choices=list(TASK_APPROVE_MODES),
                    help="with --new: the task's approve setting")
    sp.add_argument("--tag", action="append", help="with --new: task tag (repeatable or comma-separated)")
    sp.add_argument("--tier", choices=list(TIERS), help="with --new: cost tier: expands into director and models (trivial: no planner, implementer on sonnet; standard: today's defaults; complex: explorer on opus)")
    sp.add_argument("--worktree", action="store_const", const=True, dest="worktree", default=None,
                    help="with --new: run it in its own git worktree (.worktrees/<task>, branch blast/<task>); "
                         "the default for a git project")
    sp.add_argument("--no-worktree", action="store_const", const=False, dest="worktree",
                    help="with --new: opt out of the worktree; run in the project checkout")
    sp.set_defaults(fn=cmd_add)

    sp = bb.add_parser("drop", parents=[common], formatter_class=item_cmds,
                       usage="blast bb drop [TASK] KEY... --summary TITLE [--point TEXT]...",
                       help="cancel items and their dependants; a running item is stopped",
                       description="DROP the items and every item that depends on them; the scheduler stops "
                                   "a running one.\n\n" + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] KEY..., or TASK/KEY ...", nargs="+")
    sp.add_argument("--summary", "--reason", dest="reason", metavar="TITLE",
                    help="why, the summary's title (text, -, or @file; --reason is the same flag)")
    sp.add_argument("--point", action="append", metavar="TEXT", help="a point of the summary (repeatable)")
    sp.set_defaults(fn=cmd_drop)

    sp = bb.add_parser("retry", parents=[common], formatter_class=item_cmds,
                       usage="blast bb retry [TASK] KEY [--prompt TEXT]",
                       help="run a blocked item again (its attempt count restarts)",
                       description="RETRY a blocked item: the block is cleared and the attempt count "
                                   "restarts. --prompt stores a note on the RETRY; it is appended to the "
                                   "first prompt of the item's next attempt as guidance from a person.\n\n"
                                   + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] KEY, or TASK/KEY", nargs="+")
    sp.add_argument("--prompt", help="a note for the next attempt (text, -, or @file)")
    sp.set_defaults(fn=cmd_retry)

    sp = bb.add_parser("checkpoint", parents=[common], help="replace prior turn context with a cumulative summary")
    write_opts(sp)
    sp.set_defaults(fn=cmd_checkpoint)

    sp = bb.add_parser("merged", parents=[common], help="record the merge of a task's branch (people; after a hand merge)")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--commit", help="the merge commit (default: found in the checkout by ancestry)")
    sp.add_argument("--author", help="default 'human'")
    sp.set_defaults(fn=cmd_merged)

    sp = bb.add_parser("commit", parents=[common], help="commit uncommitted changes in a task's checkout or worktree")
    sp.add_argument("task", nargs="?", help="task id (default: $BLAST_TASK or the only open task)")
    sp.add_argument("-m", "--message", help="commit message (default: '<task>: <title>')")
    sp.add_argument("--author", help="default 'human'")
    sp.set_defaults(fn=cmd_commit)

    sp = bb.add_parser("merge", parents=[common], help="commit (if dirty) and merge a worktree task's branch into main")
    sp.add_argument("task", nargs="?", help="task id (default: $BLAST_TASK or the only open task)")
    sp.add_argument("-m", "--message", help="commit message if worktree has uncommitted changes")
    sp.add_argument("--keep-worktree", action="store_true", help="keep the .worktrees/<task> directory after merging")
    sp.add_argument("--author", help="default 'human'")
    sp.set_defaults(fn=cmd_merge)

    sp = bb.add_parser("link", parents=[common], help="typed links to other tasks: blocks (holds the other back), part-of, relates")
    sp.add_argument("task", nargs="?", help="the task the link starts from (default: $BLAST_TASK or the only open task); no option: show its links")
    sp.add_argument("--blocks", action="append", metavar="TASK", help="this task blocks TASK: TASK does not start until this one is RESOLVED")
    sp.add_argument("--part-of", action="append", metavar="TASK", dest="part_of", help="this task is part of TASK (display only)")
    sp.add_argument("--relates", action="append", metavar="TASK", help="this task relates to TASK (display only)")
    sp.add_argument("--unlink", action="append", metavar="TYPE=TASK", help="remove a link, e.g. blocks=t5")
    sp.add_argument("--reason", help="why (text, -, or @file)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_link)

    def add_set(parent, *, project_settings=False):
        sp = parent.add_parser("set", parents=[] if project_settings else [common],
                               help="show or update project and task settings" if project_settings
                               else "show or update task settings")
        sp.add_argument("task", nargs="?", help="t12, 12, #12, or title words (default: $BLAST_TASK or the only open task)")
        if project_settings:
            sp.add_argument("--json", action="store_true", help="machine-readable output")
            sp.add_argument("--project", dest="project_sub", nargs="?", const="", metavar="ID",
                            help="with no ID, select project settings; with an ID, select that project")
            sp.add_argument("--task", dest="task_scope", nargs="?", const="", metavar="TASK",
                            help="select task settings, optionally naming the task")
            limit = sp.add_mutually_exclusive_group()
            limit.add_argument("--max-running", type=int, metavar="N", help="maximum simultaneous agent runs in this project")
            limit.add_argument("--unset-max-running", action="store_true", help="clear the project total limit")
            sp.add_argument("--lang", help="set the project's default language for agent output")
            sp.add_argument("--unset-lang", action="store_true", help="clear the project's default language")
            sp.add_argument("--test-cmd", help="set the project's test command (run by blast bb test run)")
            sp.add_argument("--unset-test-cmd", action="store_true", help="clear the project's test command")
            sp.add_argument("--fleet", help="set the project's active fleet plugin")
            sp.add_argument("--unset-fleet", action="store_true", help="reset the project's fleet to default (coding)")
            sp.add_argument("--env", action="append", metavar="NAME=VALUE",
                            help="set an environment variable inherited by project agents (repeatable)")
            sp.add_argument("--unset-env", action="append", metavar="NAME",
                            help="remove a project environment variable (repeatable)")
            sp.add_argument("--show-env", action="store_true", help="show project environment variable values")
        sp.add_argument("--run", choices=sorted(_RUN_WORDS), metavar="{running,paused,draft}",
                        help="running: the scheduler runs it (a draft with no items wakes its director once); "
                             "paused: nothing new starts, running items finish; draft: not started")
        sp.add_argument("--director",
                        help="the role that directs the task when it idles (e.g. planner, chair, custom director, or none)")
        sp.add_argument("--tier", choices=list(TIERS),
                        help="cost tier, sugar for --director and role models: trivial (no planner, implementer on sonnet), "
                             "standard (planner, default models), complex (planner, explorer on opus)")
        sp.add_argument("--max-cost", type=float, metavar="USD", help="cap on what its runs may spend")
        sp.add_argument("--max-attempts", metavar="N", help="runs per item, over each item's own limit ('each': back to theirs)")
        if project_settings:
            sp.add_argument("--effort", action="append", metavar="ROLE=LEVEL",
                            help="project role effort: low, medium or high (ROLE= inherits global)")
            sp.add_argument("--model", action="append", metavar="ROLE=MODEL", help="project role model (ROLE= inherits global)")
        sp.add_argument("--tag", action="append", help="tag to add (repeatable or comma-separated)")
        sp.add_argument("--untag", action="append", help="tag to remove (repeatable or comma-separated)")
        sp.add_argument("--reason", help="why (text, -, or @file); the thread shows it")
        sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
        sp.set_defaults(fn=cmd_set if project_settings else cmd_task_set)

    add_set(bb)
    add_set(sub, project_settings=True)

    sp = bb.add_parser("test", parents=[common], help="run the project's tests once per content; keep a structured ref")
    sp.add_argument("action", choices=["run"])
    sp.add_argument("--cmd", help="test command (default: the project's test_cmd, blast set --test-cmd)")
    sp.add_argument("--force", action="store_true", help="run again even when this tree and command have a result")
    sp.add_argument("--timeout", type=float, default=1800.0, help="seconds before the run is killed")
    sp.set_defaults(fn=cmd_test_run)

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

    sp = mem.add_parser("stale", parents=[common], help="list active memories whose referenced files changed")
    sp.add_argument("--scope", choices=["project", "all"], default="project")
    sp.add_argument("--repo")
    sp.set_defaults(fn=cmd_mem_stale, project_mode="optional")
    sp = mem.add_parser("retire", parents=[common], help="deprecate a memory")
    sp.add_argument("id")
    sp.add_argument("--reason", help="why this memory is no longer useful or true")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_mem_retire, project_mode="optional")
    sp = mem.add_parser("replace", parents=[common], help="replace a memory with corrected text")
    sp.add_argument("id")
    sp.add_argument("summary", help="replacement memory text")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_mem_replace, project_mode="optional")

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
    sp.add_argument("--fleet", help="fleet plugin name for this project (default: coding)")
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

    hook = sub.add_parser("hook", help="agent hook handlers").add_subparsers(dest="cmd", required=True)
    hook.add_parser("session-start", parents=[common]).set_defaults(fn=hook_session_start, is_hook=True)
    hook.add_parser("copilot-session-start", parents=[common]).set_defaults(
        fn=hook_copilot_session_start, is_hook=True)

    setup = sub.add_parser("setup", help="configure agent environment").add_subparsers(dest="cmd", required=True)
    sp = setup.add_parser("claude", help="configure /blast skill, permissions, and BLAST environment for Claude Code")
    sp.add_argument("--dir", help="project directory (default: $CLAUDE_PROJECT_DIR, else the git root, else cwd)")
    sp.add_argument("--user", action="store_true", help="configure ~/.claude instead")
    sp.add_argument("--blast-home", help="set env.BLAST_HOME in settings.local.json")
    sp.add_argument("--project", dest="pin_project", metavar="ID",
                    help="pin BLAST_PROJECT (settings.local.json); otherwise pinned if dir belongs to a project")
    sp.add_argument("--skill", action=argparse.BooleanOptionalAction, default=True,
                    help="install the /blast skill and permissions (default on; --no-skill for env only)")
    sp.add_argument("--off", action="store_true",
                    help="remove the /blast skill, permissions, legacy hooks, and BLAST_* env from .claude (or ~/.claude)")
    sp.add_argument("--status", action="store_true",
                    help="show whether /blast, env, and LTM capture are enabled")
    sp.set_defaults(fn=cmd_setup_claude, no_engine=True)

    sp_status = setup.add_parser("status", help="show whether /blast, env, and LTM capture are enabled")
    sp_status.add_argument("--dir", help="project directory (default: $CLAUDE_PROJECT_DIR, else the git root, else cwd)")
    sp_status.add_argument("--user", action="store_true", help="check ~/.claude instead")
    sp_status.add_argument("--blast-home", help="BLAST_HOME to check against")
    sp_status.set_defaults(fn=cmd_setup_claude, no_engine=True, status=True, off=False, skill=False, pin_project=None)

    sub.add_parser("code", help="read-only git: log|show|blame|diff|grep (arguments checked one by one)")

    from .learn import add_parsers as add_learn_parsers
    add_learn_parsers(sub, common)
    from .wrap import add_parsers as add_wrap_parsers
    add_wrap_parsers(sub, common)
    return p


def cmd_setup_claude(args, eng=None) -> None:
    from .setup_claude import project_root, setup_claude, status_claude, uninstall_claude
    home = default_home(args.blast_home or args.home)
    pin = getattr(args, "pin_project", None)
    root = None if args.user else (Path(args.dir).expanduser().resolve() if args.dir else project_root())
    if pin:
        load_project(home, pin)  # refuse to pin a project that doesn't exist
    elif root is not None:
        matched = project_for_path(home, root)
        if matched is not None:
            pin = matched.id
    if getattr(args, "status", False):
        for line in status_claude(args.dir, user=args.user, blast_home=str(home), project=pin):
            print(line)
        return
    if getattr(args, "off", False):
        for line in uninstall_claude(args.dir, user=args.user):
            print(line)
        print("restart Claude Code to apply changes")
        return
    for line in setup_claude(args.dir, user=args.user, blast_home=str(home), project=pin, skill=args.skill):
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


# Commands a person (or their interactive session) uses to change a task's plan or close it.
# An agent the scheduler runs ($BLAST_ITEM set) changes the plan only through its REPORT, so only
# a director decides what runs next and when the task ends.
PEOPLE_COMMANDS = ("add", "approve", "settle", "reject", "reply", "drop", "retry",
                   "resolve", "merged")


def _refuse_in_item_run(args) -> None:
    fn = getattr(args, "fn", None)
    if in_comment_turn() and getattr(fn, "__name__", "") in {f"cmd_{c}" for c in PEOPLE_COMMANDS}:
        raise CliError(f"blast bb {args.cmd} is for people: a comment turn ($BLAST_TURN=comment) answers in its "
                       f"final message and changes nothing on the board", code=3)
    if os.environ.get("BLAST_ITEM") and getattr(fn, "__name__", "") in {f"cmd_{c}" for c in PEOPLE_COMMANDS}:
        raise CliError(f"blast bb {args.cmd} is for people: an item run ($BLAST_ITEM={os.environ['BLAST_ITEM']}) "
                       f"changes the task only through blast bb report (a director's --items, --drop, --retry "
                       f"or --close)", code=3)


def main(argv: Optional[List[str]] = None, engine: Optional[BlastEngine] = None) -> int:
    global _stdin_used
    _stdin_used = False
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["code"]:  # its own allow list reads every argument; argparse would eat some
        return code.main(argv[1:])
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
        _refuse_in_item_run(args)
        if getattr(args, "no_engine", False):
            args.fn(args)
            return 0
        eng = engine or _engine(args)
        global _HOME
        _HOME = Path(eng.root)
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
