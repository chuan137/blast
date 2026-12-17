"""Buddy: a task's adviser (docs/design/buddy-ui.md §3.2-3.3, buddy-pipeline.md §3).

One thread per task in ``tasks/<T>/buddy.jsonl``, apart from ``board.jsonl``: a Buddy turn reads the board
and the repository and never writes the board, so it never wakes the scheduler. A ``chat`` turn answers a
person; the background turns (``digest``, ``inspect``, ``doc_sync``) are run by the pipeline
(``agents.buddy_pipeline``). Explicit topics have separate sessions. Other turns resume the task session and are told only what the board gained since the
last turn (``board_seq``: records of the board seen). A background turn on signals may answer
``<buddy_silent/>``: only a ``cursor`` record is written. Findings that share an ``issue_key`` are one problem
(``open_findings``). ``next_hint`` projects the one next-step hint of a task from the latest background turn,
else from the board alone.

A turn is read-only unless it may maintain documents (``BuddyRunner.doc_writes``): then it may edit
``docs/**/*.md`` of the task's own worktree, holding that tree alone (``cwd_tree_lock``).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from ..core.sandbox import claude_skill_lists
from .buddy_guard import BOARD_READS
from ..core import BlastEngine
from ..core.common import ITEM_UPDATED, apply_task_changes, iter_board_records, summary_points, summary_title, xml_section
from ..core.delegation import run_start
from ..core.items import (DIRECTOR_ROLES, HUMAN_ROLE, Item, drained_waiting, folded, is_runnable_task,
                          item_schema, items_of, ready, stored_state)
from ..core.projects import Project, list_projects, load_project
from ..core.runs import item_gits
from ..core.settings import RUN_CLOSED, RUN_RUNNING, apply_settings, read_settings
from ..core.worktree_lock import CwdLocked, cwd_tree_lock, write_holds
from . import gitsnap
from .roles import role_env
from .runner import RunContext, kill_group
from .runs import active_runs, running_keys
from .runtimes import CLAUDE, is_codex, is_copilot
from .skills import role_skills

log = logging.getLogger("blast.buddy")

TARGET_KINDS = ("task", "item", "diff")
TURN_KINDS = ("chat", "digest", "inspect", "doc_sync")  # the others are control records: cursor, dismiss
HINT_KINDS = TURN_KINDS[1:]  # the background turns: the latest one is the task's next-step hint
SEVERITIES = ("info", "warn", "problem", "resolved")
OPEN_SEVERITIES = ("warn", "problem")  # in rising order; a finding of these stays open until settled
SILENT_RE = re.compile(r"^[ \t]*<buddy_silent\s*/>[ \t]*$|<buddy_silent\s*/>\s*\Z", re.M)
FINDING_TITLE_CHARS = 60
PULSE_MAX_TASKS = 20
DEFAULT_MODEL = "sonnet"
TURN_TIMEOUT = 300.0
PROMPT_MAX_CHARS = 60_000
HISTORY_MAX_CHARS = 6_000
GUARD = Path(__file__).with_name("buddy_guard.py")

TOOLS = "Read,Grep,Glob,Bash"
ALLOWED = ["Read", "Grep", "Glob", *(f"Bash(blast bb {op}:*)" for op in BOARD_READS),
           "Bash(blast mem query:*)", "Bash(blast mem stale:*)", "Bash(blast code:*)",
           *(f"Bash(git {pre}{sub}:*)" for pre in ("", "-C * ")
             for sub in ("status", "log", "show", "diff", "worktree", "branch"))]
WRITE_TOOLS = TOOLS + ",Edit,Write"
WRITE_ALLOWED = [*ALLOWED, "Edit", "Write"]
HOOK_MATCHER = "Bash|Write|Edit|MultiEdit|NotebookEdit"

_SYSTEM_READS = f"""You can read files and run only: blast bb {'|'.join(BOARD_READS)}, blast mem query|stale, blast code, and git \
[-C dir] status|log|show|diff|worktree list|branch. One command at a time, no pipes."""

_SYSTEM_BOARD = """The board is given to you as <board_snapshot>, later turns as <board_delta> (what is new since \
your last turn). Use <task_index> to locate evidence and blast bb refs <path> to read it on demand. \
<project_pulse> lists the other open tasks of the project. Check the repository when the board \
does not answer. Be brief and concrete.
For dashboard instructions, check the item's role and review state. For a blocked review, open the item, \
expand the review card at the end of the thread, click 重置并重试, enter the note (required for human review), \
then click 确认重试. Manual retry resets the attempt count and restarts the configured review rounds. \
A blocked planner has Retry. Ordinary blocked workers use Reply to clear the block. Do not invent controls.
When you found something the person should look at, end your reply with
<buddy_finding>{"severity": "info"|"warn"|"problem"|"resolved", "title": str, "issue_key"?: str,
"supersedes"?: [str]}</buddy_finding>  (title under 60 characters; issue_key: a kebab-case slug that names the
problem, the same one each time you speak of it; "resolved": the problem of that key is gone; supersedes:
issue_keys or turn ids this finding replaces).
When there is something the person could do with one click, end your reply with
<buddy_actions>[...]</buddy_actions>: a JSON array of
{"type": "dispatch", "label": str, "message": str, "refs"?: [str]}  (an instruction for this task's planner), or
{"type": "todos", "title": str, "items": [{"id": str, "text": str, "cmd"?: str, "required"?: bool}]}  (steps the
person does by hand), or
{"type": "task", "label": str, "title": str, "goal": str, "constraints"?: [str], "refs"?: [str]}  (a new task of
its own; the only kind for a closed task).
Leave a block out when you have nothing for it."""

SYSTEM = ("You are Buddy, the adviser of one task on a blast board. You answer the person and sum up what "
          "happened. In this turn you are read-only. " + _SYSTEM_READS + " You change nothing: no files, no board. "
          + _SYSTEM_BOARD)
WRITE_SYSTEM = ("You are Buddy, the adviser of one task on a blast board. You answer the person, sum up what "
                "happened and keep the project's documents true. " + _SYSTEM_READS + " In this turn you may also "
                "create and edit the project documents docs/**/*.md of your working directory, with Edit and Write; "
                "leave the changes uncommitted. Never touch prompt files (CLAUDE.md, AGENTS.md, SKILL.md and the "
                "like), code or tests, and never write the board. " + _SYSTEM_BOARD)

# over the repository's config, for every git a turn runs
GIT_CONFIG = (("core.fsmonitor", "false"), ("core.hooksPath", os.devnull), ("log.showSignature", "false"),
              ("diff.ignoreSubmodules", "all"),
              ("diff.autoRefreshIndex", "false"))  # git diff writes the index despite GIT_OPTIONAL_LOCKS

DIGEST_REQUEST = ("The board reached a milestone. Sum it up in 2-4 plain sentences: what was just finished, the "
                  "conclusion or blocker, and what happens next or which to-do waits for the person.")


SILENT_NOTE = ("When there is nothing worth telling the person, end your reply with <buddy_silent/> and leave "
               "out the finding and the actions: nothing is shown.")
MODE_KINDS = {"digest": "digest", "inspect": "inspect", "maintain_docs": "doc_sync"}  # a patrol's turn kind
NEXT_STEP_NOTE = ("The task is at a turning point (its work is drained, merged or closed). Read the implementation "
                  "plan its refs name, if any, and look for stages still marked [TODO] (such as a Phase B). Then "
                  "tell the person the next step in 1-2 sentences (merge, close, the next stage), with one matching "
                  "proposal in <buddy_actions> (task, dispatch or todos; only a task when the task is closed).")
PATROL_REQUESTS = {
    "inspect": "The pipeline asks you to inspect this task. Check the points of the focus against the board and the "
               "repository. Say in a few sentences what you found; report a real problem as a <buddy_finding>.",
    "maintain_docs": "The pipeline asks you to bring the project documents of this task up to date with what was "
                     "done: edit the documents of the focus under docs/, then say in a few sentences what changed.",
}


class BuddyError(RuntimeError):
    """The model run of a turn failed; nothing was written."""


class TreeBusy(RuntimeError):
    """A turn that has to write documents cannot hold its tree now."""


# -- storage ----------------------------------------------------------------------------

def buddy_file(project: Project, task: str) -> Path:
    return project.task_dir(task) / "buddy.jsonl"


def _legacy_file(project: Project, task: str) -> Path:
    return project.task_dir(task) / "sidetasks.jsonl"


def buddy_task_id(project: Project, task: str) -> str:
    """``task`` (t12 / 12 / #12) as an existing task id, from the directory alone. KeyError when there is none."""
    tid = "t" + task.lstrip("t#") if task.lstrip("t#").isdigit() else task
    try:
        if project.task_dir(tid).is_dir():
            return tid
    except ValueError:
        pass
    raise KeyError(f"unknown task {task!r}")


def _read_turns(path: Path) -> List[Dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            turn = json.loads(line)
        except ValueError:
            continue  # a line torn by a crash
        if isinstance(turn, dict):
            out.append({"kind": "chat", **turn})  # a sidetasks.jsonl line has no kind: it is a chat
    return out


def _thread(project: Project, task: str) -> List[Dict[str, Any]]:
    """Every record of the thread: its turns and its ``cursor`` lines (a ``board_seq`` without a turn)."""
    f = buddy_file(project, task)
    return _read_turns(f if f.exists() else _legacy_file(project, task))


def _closed(project: Project, task: str) -> bool:
    return read_settings(project.dir, task).get("run") == RUN_CLOSED


def visible_proposals(proposals: List[Dict[str, Any]], closed: bool) -> List[Dict[str, Any]]:
    """A closed task takes no instruction or to-do any more: only a new task can be proposed."""
    return [p for p in proposals if p.get("type") == "task"] if closed else proposals


def buddy_turns(project: Project, task: str) -> List[Dict[str, Any]]:
    """The thread's turns (``TURN_KINDS``); the old ``sidetasks.jsonl`` while there is no ``buddy.jsonl`` yet."""
    turns = [t for t in _thread(project, task) if t["kind"] in TURN_KINDS]
    if turns and _closed(project, task):
        turns = [{**t, "proposals": visible_proposals(t["proposals"], True)} if t.get("proposals") else t
                 for t in turns]
    return turns


def board_cursor(project: Project, task: str) -> Optional[int]:
    """The ``board_seq`` the thread has reached; None before it has one."""
    return _last(_thread(project, task), "board_seq")


def _last_num(records: List[Dict[str, Any]]) -> int:
    """The highest turn number the thread has used, counting what ``clear`` forgot (``last_num``)."""
    nums = [len([r for r in records if "last_num" not in r])]
    for r in records:
        m = re.fullmatch(r"b(\d+)", str(r.get("id")))
        nums += [int(m.group(1)) if m else 0, int(r.get("last_num") or 0)]
    return max(nums)


@contextmanager
def _locked_thread(project: Project, task: str) -> Iterator[Any]:
    """``buddy.jsonl`` open for appending, under its exclusive lock."""
    with open(buddy_file(project, task), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield fh


def _lines(records: List[Dict[str, Any]]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def append_buddy_turn(project: Project, task: str, turn: Mapping[str, Any]) -> Dict[str, Any]:
    """Append one record (given an ``id`` and ``ts``). The first one carries the old side thread over."""
    f = buddy_file(project, task)
    with _locked_thread(project, task) as fh:
        old = [] if os.fstat(fh.fileno()).st_size else _read_turns(_legacy_file(project, task))
        records = old or _read_turns(f)
        rec = {"id": f"b{_last_num(records) + 1}", "ts": time.time(), **turn}
        fh.write(_lines([*old, rec]))
    return rec


def buddy_clear(project: Project, task: str, board_seq: int) -> None:
    """Forget the conversation, keeping where the board was read to and the turn numbers."""
    f = buddy_file(project, task)
    with _locked_thread(project, task) as fh:
        num = _last_num(_read_turns(f) or _read_turns(_legacy_file(project, task)))
        fh.truncate(0)
        # its id takes no turn number: the next turn is the one after ``num``
        fh.write(_lines([{"id": f"c{num}", "ts": time.time(), "kind": "cursor", "board_seq": board_seq,
                          "last_num": num}]))
        _legacy_file(project, task).unlink(missing_ok=True)


# -- findings ---------------------------------------------------------------------------

def open_findings(project: Project, task: str) -> List[Dict[str, Any]]:
    """The open ``warn`` / ``problem`` findings of the thread, one per problem: its ``issue_key``, else its turn.
    The records are folded in order: a finding first drops what it ``supersedes``, then replaces the one of its
    key, which ``info`` and ``resolved`` only remove. A dismissed key reopens only on a higher severity; the
    dismissed level is kept until the problem is resolved (by a finding, or by a ``resolve`` record)."""
    out: Dict[str, Dict[str, Any]] = {}  # by key
    dismissed: Dict[str, int] = {}  # key -> the highest level a person has dismissed
    of_turn: Dict[Any, Tuple[str, str]] = {}  # turn id -> (key, severity) of its finding
    level = OPEN_SEVERITIES.index
    for r in _thread(project, task):
        if r["kind"] == "dismiss" and r.get("turn_id") in of_turn:
            key, severity = of_turn[r["turn_id"]]
            if severity in OPEN_SEVERITIES:
                dismissed[key] = max(level(severity), dismissed.get(key, 0))
                if key in out and level(out[key]["severity"]) <= dismissed[key]:
                    del out[key]
        elif r["kind"] == "resolve":
            for key in r.get("issue_keys") or ():
                out.pop(key, None)
                dismissed.pop(key, None)
        finding = r.get("finding") if r["kind"] in TURN_KINDS else None
        if not finding:
            continue
        for name in finding.get("supersedes") or ():
            for key in [k for k, f in out.items() if name in (k, f["turn_id"])]:
                del out[key]
        key, severity = finding.get("issue_key") or r.get("id"), finding.get("severity")
        of_turn[r.get("id")] = (key, severity)
        if severity == "resolved":
            dismissed.pop(key, None)
        if severity not in OPEN_SEVERITIES:
            out.pop(key, None)
        elif key in out or level(severity) > dismissed.get(key, -1):  # reopening keeps what was dismissed
            out.pop(key, None)  # the latest word goes last
            out[key] = {"turn_id": r.get("id"), "ts": r.get("ts"), "kind": r["kind"],
                        **{k: v for k, v in finding.items() if k != "supersedes"}}
    return list(out.values())


def dismiss_finding(project: Project, task: str, turn_id: str) -> Optional[Dict[str, Any]]:
    """Settle the finding and the hint of turn ``turn_id``: the record written, None when it was dismissed
    before. ValueError for a turn that is neither a background one nor has a finding."""
    if not any(r.get("id") == turn_id and (r.get("finding") or r["kind"] in HINT_KINDS)
               for r in _thread(project, task)):
        raise ValueError(f"no finding or background turn {turn_id!r}")
    if any(r["kind"] == "dismiss" and r.get("turn_id") == turn_id for r in _thread(project, task)):
        return None
    return append_buddy_turn(project, task, {"kind": "dismiss", "turn_id": turn_id})


# -- the next-step hint -----------------------------------------------------------------

def _outdates_hint(r: Mapping[str, Any]) -> bool:
    """Whether the board record changes what a person should do next. Closing the task does not: what a
    patrol said of the next stage still holds."""
    action = r.get("action")
    if action == "TASK_UPDATED":
        return bool((r.get("changes") or {}).get("merge"))
    if action == "REPORT":
        return not r.get("close")
    return action in ("ITEM", "BLOCKED", "RETRY", "DROP")


def _patrol_hint(project: Project, task: str, task_state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The hint of the latest background turn; None when there is none, a person dismissed it, or the board
    has moved past it. An older turn never comes back."""
    records = _thread(project, task)
    turn = next((r for r in reversed(records) if r["kind"] in HINT_KINDS), None)
    if turn is None or any(r["kind"] == "dismiss" and r.get("turn_id") == turn.get("id") for r in records):
        return None
    seen = turn.get("board_seq")
    # the fold's records carry their board position (``seq``, from 0)
    later = [*(task_state.get("events") or ()), *(e for t in task_state.get("turns") or () for e in t["entries"])]
    if seen is not None and any(r.get("seq", -1) >= seen and _outdates_hint(r) for r in later):
        return None
    proposals = visible_proposals(turn.get("proposals") or [], task_state.get("run") == RUN_CLOSED)
    edits = turn.get("doc_edits") or []
    text = (str(turn.get("answer") or "").strip() or (turn.get("finding") or {}).get("title")
            or next((p.get("label") or p.get("title") for p in proposals), ""))
    if not (text or proposals or edits):
        return None
    return {"source": "patrol", "id": turn.get("id"), "turn_id": turn.get("id"), "text": text,
            "proposals": proposals, "doc_edits": edits}


def _fallback_hint(project: Project, task: str, task_state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The hint the board alone gives, with no model: a blocked item, a question for the person, a drained
    branch to merge. ``id`` stays the same while the same thing is open."""
    if task_state.get("run") == RUN_CLOSED:
        return None
    zh = str(project.lang or "").lower().startswith("zh")
    titles = {i["key"]: i.get("headline") or i.get("title") for i in task_state.get("items") or ()}

    def hint(kind: str, anchor: str, text: str, items: List[str]) -> Dict[str, Any]:
        return {"source": "fallback", "id": f"fallback:{kind}:{task}:{anchor}", "kind": kind, "text": text,
                "items": items, "proposals": [], "doc_edits": []}

    for kind, field, zh_text, en_text in (
            ("blocked", "blocked", "请打开受阻工作项查看可用操作：", "Open blocked items to see available actions: "),
            ("waiting", "waiting_on_person", "有问题等你回答：", "Waiting for your answer: ")):
        keys = list(task_state.get(field) or ())
        if keys:
            names = ("、" if zh else ", ").join(f"{titles.get(k) or k} ({k})" for k in keys)
            return hint(kind, ",".join(keys), (zh_text if zh else en_text) + names, keys)
    if task_state.get("drained_waiting") and task_state.get("worktree") and not task_state.get("merge"):
        last = next((e.get("id") for t in reversed(task_state.get("turns") or []) for e in reversed(t["entries"])
                     if e.get("action") == "REPORT"), "")
        return hint("merge", str(last), f"工作已完成，分支 blast/{task} 尚未合并：查看改动后合并。" if zh else
                    f"The work is done and branch blast/{task} is not merged: review the changes and merge.", [])
    return None


def next_hint(project: Project, task: str, task_state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The one next step to show for ``task`` (``task_state``: its fold, ``dashboard.fold_blackboard``):
    the latest background judgement (``source`` "patrol"), else what the board says ("fallback"), else None."""
    return _patrol_hint(project, task, task_state) or _fallback_hint(project, task, task_state)


def _last(turns: List[Dict[str, Any]], key: str) -> Any:
    return next((t[key] for t in reversed(turns) if t.get(key) is not None), None)


def signature(project: Project) -> Tuple[Any, ...]:
    """Changes when any task's Buddy thread does (the dashboard's live stream)."""
    out = []
    for f in sorted(project.tasks_dir.glob("t*/buddy.jsonl")):
        try:
            st = f.stat()
        except OSError:
            continue
        out.append((f.parent.name, st.st_mtime_ns, st.st_size))
    return tuple(out)


# -- the board as context ---------------------------------------------------------------

def _records(project: Project, task: str) -> List[Dict[str, Any]]:
    board = project.board_file(task)
    if not board.exists():
        return []
    with open(board, "r", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        try:
            return [r for r in iter_board_records(f, board) if isinstance(r, dict)]
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _task_of(project: Project, task: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The task's metadata and board, as ``core.items`` reads them."""
    created = next((r for r in records if r.get("action") == "TASK_CREATED"), {})
    meta: Dict[str, Any] = {k: created.get(k) for k in ("title", "goal", "constraints", "refs", "worktree", "flow")}
    for r in records:
        if r.get("action") == "TASK_UPDATED":
            apply_task_changes(meta, r.get("changes") or {})
    apply_settings(meta, read_settings(project.dir, task))
    meta["id"] = task
    meta["entries"] = [r for r in records if r.get("action") != ITEM_UPDATED]
    meta["patches"] = [r for r in records if r.get("action") == ITEM_UPDATED]
    return meta


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _summary_lines(summary: Any) -> List[str]:
    return [summary_title(summary), *(f"  - {p}" for p in summary_points(summary))]


def _snapshot(t: Mapping[str, Any]) -> str:
    entries = t["entries"]
    out = [f"Task {t['id']}: {t.get('title')}", f"Goal:\n{t.get('goal') or ''}"]
    if t.get("constraints"):
        out.append("Constraints:\n" + "\n".join(f"- {c}" for c in t["constraints"]))
    if t.get("refs"):
        out.append("Refs: " + _json(t["refs"]))
    for r in entries:
        if r.get("action") == "CHECKPOINT":
            out.append("\n".join([f"CHECKPOINT {r.get('id')}:", *_summary_lines(r.get("summary"))]))
    reports = {r.get("item"): r for r in entries if r.get("action") in ("REPORT", "BLOCKED")}
    stored, gits = folded(t), item_gits(entries)
    todos = []
    for key, it in items_of(entries).items():
        fit = stored.get(key, {})
        state = stored_state(fit)
        lines = [f"Item {key} [{state}] role={it.role}: {it.title}"]
        if fit.get("review_state"):
            lines.append(f"review_state={fit['review_state']}")
        rec = reports.get(key)
        if rec is not None:
            lines.append(f"{rec['action']}:")
            lines += _summary_lines(rec.get("summary"))
        if fit.get("form_values"):
            lines.append("form_values: " + _json(fit["form_values"]))
        git = gits.get(key)
        if git:
            lines.append("diff: " + _json({k: git[k] for k in ("diff_ref", "turn_files", "files") if git.get(k)}))
        out.append("\n".join(lines))
        if it.role == HUMAN_ROLE and state == "open":
            todos.append(f"- {key}: {it.title}")
    if todos:
        out.append("Open to-dos of the person:\n" + "\n".join(todos))
    # too long: every part gets an equal share, so none is left out
    share = PROMPT_MAX_CHARS // len(out) if sum(map(len, out)) > PROMPT_MAX_CHARS else PROMPT_MAX_CHARS
    return "\n\n".join(_clip(part, share) for part in out)


def _delta_line(r: Mapping[str, Any]) -> Optional[str]:
    action, item = r.get("action"), r.get("item") or r.get("key")
    changes = r.get("changes") or {}
    if action == ITEM_UPDATED:
        updates = []
        if "review_state" in changes:
            updates.append(f"Item {item} review_state={changes['review_state'] or 'cleared'}")
        if "form_values" in changes:
            updates.append(f"to-do values of {item}: {_json(changes['form_values'])}")
        return "\n".join(updates) or None
    if action == "TASK_UPDATED":
        if changes.get("merge"):
            return "MERGED " + _json(changes["merge"])
        told = {k: changes[k] for k in ("title", "goal", "constraints", "run") if k in changes}
        return f"TASK_UPDATED {_json(told)}" if told else None
    if action in ("PROGRESS", "AGENT_STARTED", "AGENT_FINISHED", "TASK_CREATED"):
        return None
    head = " ".join(str(x) for x in (action, r.get("id"), item, f"by {r.get('author')}") if x)
    if action == "ITEM":
        return f"{head} role={r.get('role')}: {Item.from_record(r).input_prompt}"
    lines = [head, *_summary_lines(r.get("summary"))]
    if r.get("form_values") or r.get("form"):
        lines.append("form: " + _json(r.get("form_values") or r.get("form")))
    return "\n".join(x for x in lines if x)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _delta(records: List[Dict[str, Any]], since_seq: int, reach: int = 0) -> Tuple[str, int]:
    """(the lines of the records after ``since_seq`` that fit, whole record by record, oldest first; the seq
    of the last record covered). What does not fit is for the next turn, but the record ``reach`` is always
    covered: when the records up to it are too long together, each gets an equal share."""
    lines: List[str] = []
    size, covered = 0, since_seq
    for seq, r in enumerate(records[since_seq:], since_seq + 1):
        line = _delta_line(r)
        if line:
            line = _clip(line, PROMPT_MAX_CHARS)  # one record that is too long by itself
            if lines and seq > reach and size + len(line) > PROMPT_MAX_CHARS:
                break
            lines.append(line)
            size += len(line) + 2
        covered = seq
    if size > PROMPT_MAX_CHARS:
        share = max(1, PROMPT_MAX_CHARS // len(lines))
        lines = [_clip(line, share) for line in lines]
    return "\n\n".join(lines), covered


def _pulse(project: Project, task: str) -> str:
    """One line for each other open task of the project; '' when there is none."""
    lines = []
    for d in sorted(project.tasks_dir.glob("t*"), key=lambda p: (len(p.name), p.name), reverse=True):
        if d.name == task or len(lines) >= PULSE_MAX_TASKS:
            continue
        try:
            records = _records(project, d.name)
            t = _task_of(project, d.name, records)
            if not records or t.get("run") == RUN_CLOSED:
                continue
            fit = folded(t)
            states = [stored_state(fit.get(k, {})) for k in items_of(t["entries"])]
        except (OSError, ValueError) as e:  # one broken board must not stop the turn
            log.warning("pulse %s:%s: %s", project.id, d.name, e)
            continue
        counts = ", ".join(f"{states.count(s)} {s}" for s in sorted(set(states)))
        lines.append(_clip(f"{d.name} [{t['run']}] {t.get('title')}" + (f" ({counts})" if counts else ""), 200))
    return "\n".join(lines)


def _topic_items(records: List[Dict[str, Any]]) -> Dict[str, str]:
    """Recover the same legacy reply chains and worker issues as app/lib/topics.js."""
    topics: Dict[str, str] = {}
    owners: Dict[str, str] = {}
    issues: Dict[str, str] = {}
    for r in records:
        action = r.get("action")
        item = r.get("item")
        if action == "REPORT":
            issues.pop(item, None)
        elif action == "DROP":
            for key in r.get("keys") or [item]:
                issues.pop(key, None)
        if action == "ITEM":
            item = r["key"]
            why = r.get("why") or {}
            workers = {w["key"] for group in ("blocked", "stops") for w in why.get(group) or [] if w.get("key")}
            workers.update(g.get("parent") or g["key"] for g in why.get("guides") or [])
            worker = next(iter(workers)) if len(workers) == 1 and why.get("kind") != "message" else None
            explicit = why.get("conversation_id")
            topics[item] = (owners.get(explicit) or explicit or owners.get(why.get("reply_to"))
                            or issues.get(worker) or r["id"])
            if worker:
                issues[worker] = topics[item]
        if item in topics and r.get("id"):
            owners[r["id"]] = topics[item]
    return topics


def topic_history(project: Project, task: str, conversation_id: Optional[str], anchor_item: Optional[str],
                  *, records: List[Dict[str, Any]], before: Optional[str] = None) -> str:
    """Bounded, chronological context across both logs. Only the current message authorizes work."""
    if not conversation_id and not anchor_item:
        return ""
    rows = []
    cutoff = float("inf")
    topics = _topic_items(records)
    keys = {key for key, topic in topics.items() if topic == conversation_id}
    if anchor_item:
        keys.add(anchor_item)
    for r in records:
        when = r.get("timestamp") or 0
        if r.get("action") == "ITEM":
            key = r.get("key")
            if before and key == before:
                cutoff = when
                break
            if key in keys:
                rows.append((when, f"{r.get('author')} → {key}: {r.get('input_prompt')}"))
        elif r.get("item") in keys and r.get("action") in ("REPORT", "BLOCKED", "HUMAN_REPLY"):
            rows.append((when, f"{r.get('author')} ({r['item']}): {r.get('summary')}"))
    for turn in buddy_turns(project, task):
        when = turn.get("ts") or 0
        if turn.get("kind") != "chat":
            continue
        if conversation_id and (turn.get("conversation_id") or turn.get("id")) == conversation_id and when <= cutoff:
            target = turn.get("target") or {}
            focus = target.get("path") or target.get("item")
            question = f"Human: {turn.get('question')}" if turn.get("question") else ""
            rows.append((when, f"{focus or ''} {question}\nBuddy: {turn.get('answer')}"))
    lines = [text for _, text in sorted(rows, key=lambda row: row[0])]
    focus = f"Work item: {anchor_item}\n" if anchor_item else ""
    return focus + "\n".join(lines)[-HISTORY_MAX_CHARS:]


def build_buddy_prompt(project: Project, task: str, since_seq: Optional[int], *, target: Optional[Mapping[str, Any]] = None,
                       conversation_id: Optional[str] = None, anchor_item: Optional[str] = None,
                       question: Optional[str] = None, refs_since: Optional[float] = None,
                       digest_of: Optional[List[Tuple[int, str]]] = None,
                       patrol: Optional[Mapping[str, Any]] = None) -> Tuple[str, int, Optional[str]]:
    """(the prompt of one turn, the board_seq it covers, the milestone a digest is of: the latest of
    ``digest_of`` within that board_seq). ``since_seq`` None: a first turn, which gets the
    whole ``<board_snapshot>`` (and the thread so far); else only ``<board_delta>`` of the records after it,
    as many of them as fit (``_delta``).
    ValueError for a target that names no item or path."""
    records = _records(project, task)
    t = _task_of(project, task, records)
    seq = len(records)
    parts: List[str] = []
    if since_seq is None:
        parts.append(f'<board_snapshot seq="{seq}">\n{_snapshot(t)}\n</board_snapshot>')
        prior = "\n\n".join(
            (f"Q: {h.get('question')}\n" if h.get("kind") == "chat" else "Digest:\n") + f"A: {h.get('answer')}"
            for h in buddy_turns(project, task) if not conversation_id and not h.get("conversation_id"))
        if prior:
            parts.append(f"<previous_conversation>\n{prior[-HISTORY_MAX_CHARS:]}\n</previous_conversation>")
    else:
        body, covered = _delta(records, since_seq, digest_of[0][0] if digest_of else 0)
        if covered < seq:
            body += (f"\n\n({seq - covered} newer records are not shown yet; they come with a later turn. "
                     f"blast bb show {task} has the current state.)")
        parts.append(f'<board_delta from_seq="{since_seq}" to_seq="{covered}">\n{body}\n</board_delta>')
        seq = covered
    from .context import format_context, task_context
    # The snapshot already includes current reports and checkpoints. Delta turns
    # cover a bounded prefix, so never expose cards beyond that cursor.
    covered_ids = {r.get("id") for r in records[since_seq:seq]} if since_seq is not None else set()
    if since_seq is None:
        latest = {r.get("item"): r.get("id") for r in records if r.get("action") in ("REPORT", "BLOCKED")}
        covered_ids.update(latest.values())
        covered_ids.update(r.get("id") for r in records if r.get("action") == "CHECKPOINT")
        covered_ids.update(r.get("id") for r in records if r.get("action") == "ITEM")
    data = task_context(project, task, state=t, records=records[:seq], since_seq=since_seq,
                        refs_since=refs_since, exclude_ids=covered_ids)
    index = format_context(data, include_goal=False)
    if index:
        parts.append(xml_section("task_index", index, untrusted=True))
    basis = next((rid for n, rid in reversed(digest_of or []) if n <= seq), None)
    pulse = _pulse(project, task)
    if pulse:
        parts.append(f"<project_pulse>\n{pulse}\n</project_pulse>")
    if digest_of:
        parts.append(f'<digest_request basis="{basis}">\n{DIGEST_REQUEST}\n</digest_request>')
    elif patrol:
        facts = _json(patrol["signal"]) + "\n" if patrol.get("signal") else ""
        if facts:
            known = [_json({"issue_key": f.get("issue_key") or f["turn_id"], "severity": f["severity"],
                            "title": f["title"]}) for f in open_findings(project, task)]
            if known:
                parts.append("<open_findings>\n" + "\n".join(known) + "\n</open_findings>")
            facts += SILENT_NOTE + "\n"
        turning = t.get("merge") or t.get("run") == RUN_CLOSED or any(
            f.get("subkind") == "drained_waiting" or f.get("phase") in ("pre_merge", "post_merge")
            for f in (s.get("facts") or {} for s in (patrol.get("signal") or {}).get("signals") or ()))
        if turning:
            facts += NEXT_STEP_NOTE + "\n"
        parts.append(f'<patrol_request mode="{patrol["mode"]}">\n{PATROL_REQUESTS[patrol["mode"]]}\n'
                     f'Focus: {patrol.get("focus") or "the state of the task"}\n{facts}</patrol_request>')
    else:
        if anchor_item and anchor_item not in items_of(t["entries"]):
            raise ValueError(f"unknown item {anchor_item!r}")
        history = topic_history(project, task, conversation_id, anchor_item, records=records[:seq])
        if history:
            parts.append(xml_section("topic_history", history, untrusted=True))
        kind = (target or {}).get("kind")
        if kind == "item":
            it = items_of(t["entries"]).get(target.get("item"))
            if it is None:
                raise ValueError(f"unknown item {target.get('item')!r}")
            report = next((r for r in reversed(t["entries"])
                           if r.get("action") in ("REPORT", "BLOCKED") and r.get("item") == it.key), None)
            lines = [f"The question is about item {it.key}: {it.input_prompt}"]
            review = folded(t).get(it.key, {}).get("review_state")
            if review:
                lines.append(f"review_state={review}")
            if report:
                lines += ["Report:", *_summary_lines(report.get("summary"))]
            parts.append("\n".join(lines))
        elif kind == "diff":
            if not str(target.get("path") or "").strip():
                raise ValueError("a diff target needs a path")
            parts.append(f"The question is about the changes of the file {target['path']}: read its diff.")
        parts.append(f"<question>\n{question}\n</question>")
    return "\n\n".join(parts), seq, basis


# -- actions ----------------------------------------------------------------------------

def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _texts(v: Any) -> bool:
    return isinstance(v, list) and all(_text(x) for x in v)


def _proposal(p: Any) -> bool:
    if not isinstance(p, dict) or any(k in p and not _texts(p[k]) for k in ("refs", "constraints")):
        return False
    if p.get("type") == "dispatch":
        return _text(p.get("label")) and _text(p.get("message"))
    if p.get("type") == "task":
        return all(_text(p.get(k)) for k in ("label", "title", "goal"))
    items = p.get("items")
    return (p.get("type") == "todos" and _text(p.get("title")) and isinstance(items, list) and bool(items)
            and all(isinstance(i, dict) and _text(i.get("id")) and _text(i.get("text")) for i in items))


def _trailing_block(text: str, tag: str) -> Optional[Tuple[str, Any]]:
    """(``text`` before the ``<tag>`` block it ends with, the block's JSON or None); None without one."""
    opening, closing = f"<{tag}>", f"</{tag}>"
    if not text.endswith(closing):
        return None
    starts = [m.start() for m in re.finditer(re.escape(opening), text)]
    if not starts:
        return None
    for start in starts:  # the answer, or the JSON, may mention the tag itself
        try:
            return text[:start].rstrip(), json.loads(text[start + len(opening):-len(closing)])
        except ValueError:
            continue
    return text[:starts[-1]].rstrip(), None


def parse_buddy_output(reply: str) -> Tuple[str, Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """(the reply without its trailing ``<buddy_finding>`` and ``<buddy_actions>`` blocks, in either order;
    the finding or None; the well-formed proposals)."""
    text, finding, proposals = reply.strip(), None, []
    left = ["buddy_finding", "buddy_actions"]
    while left:
        found = next(((tag, hit) for tag in left for hit in [_trailing_block(text, tag)] if hit), None)
        if found is None:
            break
        tag, (text, value) = found
        left.remove(tag)
        if tag == "buddy_actions":
            proposals = [p for p in value if _proposal(p)] if isinstance(value, list) else []
        elif isinstance(value, dict) and value.get("severity") in SEVERITIES and _text(value.get("title")):
            finding = {"severity": value["severity"], "title": _clip(value["title"].strip(), FINDING_TITLE_CHARS)}
            if _text(value.get("issue_key")):
                finding["issue_key"] = value["issue_key"].strip()
            names = value.get("supersedes")
            names = [n.strip() for n in names if _text(n)] if isinstance(names, list) else []
            if names:
                finding["supersedes"] = names
    return text, finding, proposals


def _strip_silent(text: str) -> Tuple[str, bool]:
    """(``text`` without its ``<buddy_silent/>`` markers, whether it had one). A marker is on a line of its own
    or ends the text; one mentioned inside a sentence stays."""
    out, n = SILENT_RE.subn("", text.strip())
    return out.strip(), bool(n)


# -- the runner -------------------------------------------------------------------------

def _doc_edits(cwd: str, before: str) -> List[Dict[str, Any]]:
    """The documents of ``cwd`` that changed since tree ``before``."""
    snap = gitsnap.snapshot(cwd, before)
    return [f for f in (snap[0]["files"] if snap else [])
            if f["path"].startswith("docs/") and f["path"].endswith(".md")]

def buddy_cwd(project: Project, task: str, worktree: bool) -> str:
    """The task's worktree when it is there, else the project's first root."""
    roots = [Path(r).expanduser().resolve() for r in project.roots]
    if not roots:
        raise BuddyError(f"project {project.id!r} has no root")
    if worktree:
        for root in roots:
            if (root / ".worktrees" / task).is_dir():
                return str(root / ".worktrees" / task)
    return str(roots[0])


def git_env(env: Mapping[str, str]) -> Dict[str, str]:
    """``env`` with Git kept from writing: no index refresh, no fsmonitor, no hooks, no external diff."""
    out = {k: v for k, v in env.items() if k != "GIT_EXTERNAL_DIFF"}
    out["GIT_OPTIONAL_LOCKS"] = "0"
    first = int(out.get("GIT_CONFIG_COUNT") or 0)
    for n, (key, value) in enumerate(GIT_CONFIG, first):
        out[f"GIT_CONFIG_KEY_{n}"], out[f"GIT_CONFIG_VALUE_{n}"] = key, value
    out["GIT_CONFIG_COUNT"] = str(first + len(GIT_CONFIG))
    return out


def run_process(cmd: List[str], cwd: str, env: Mapping[str, str], timeout: float,
                cancel: threading.Event) -> Optional[Tuple[str, str, int]]:
    """(stdout, stderr, returncode) of ``cmd``; None when ``cancel`` was set and the process killed."""
    proc = subprocess.Popen(cmd, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=0.2)
            return out, err, proc.returncode
        except subprocess.TimeoutExpired:
            if cancel.is_set() or time.monotonic() >= deadline:
                kill_group(proc)
                out, err = proc.communicate()
                return None if cancel.is_set() else (out, f"timed out after {timeout:.0f}s", 124)


class _TaskState:
    def __init__(self) -> None:
        self.lock = threading.Lock()  # one turn per task at a time
        self.mutex = threading.Lock()  # guards the fields below
        self.running: Optional[str] = None  # "chat" | "digest" (any background turn)
        self.chats = 0  # chats waiting for the lock
        self.cancel = threading.Event()


class BuddyRunner:
    def __init__(self, home: Path, *, run: Optional[Callable[..., Optional[Tuple[str, str, int]]]] = None,
                 claude_bin: str = "claude", timeout: float = TURN_TIMEOUT) -> None:
        self.home = Path(home)
        self.run = run or run_process
        self.claude_bin = claude_bin
        self.timeout = timeout
        self._states: Dict[Tuple[str, str], _TaskState] = {}
        self._guard = threading.Lock()

    def _state(self, project: Project, task: str) -> _TaskState:
        with self._guard:
            return self._states.setdefault((project.id, task), _TaskState())

    def shutdown(self) -> None:
        """Kill the turns in flight: their processes are in their own groups and would outlive the server."""
        with self._guard:
            states = list(self._states.values())
        for st in states:
            st.cancel.set()
        for st in states:
            if st.lock.acquire(timeout=2):
                st.lock.release()

    def running(self, project: Project, task: str) -> Optional[str]:
        return self._state(project, task).running

    def model(self, project: Project) -> str:
        m = project.models.get("buddy")
        return m if m and not is_codex(m) and not is_copilot(m) else DEFAULT_MODEL

    @contextmanager
    def _task_lock(self, project: Project, task: str, *, wait: bool) -> Iterator[bool]:
        """One turn per task between processes (``tasks/<T>/buddy.lock``); False when it is taken and
        ``wait`` is off."""
        with open(project.task_dir(task) / "buddy.lock", "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True

    @contextmanager
    def doc_writes(self, project: Project, task: str, cwd: str, *, maintain: bool = False) -> Iterator[bool]:
        """True while this turn may edit the documents of ``cwd``, which it then holds alone.

        Only the own worktree of a task that is neither closed nor merged, so the main checkout is never
        written. ``maintain``: a document turn; else a chat, which also stays read-only while the task has
        work ready or running, so that it never holds that work back."""
        lock = None
        if self._may_maintain(project, task, cwd):
            lock = cwd_tree_lock(self.home, cwd, exclusive=True)
            try:
                lock.__enter__()
            except CwdLocked:
                lock = None
        if lock is None:
            yield False
            return
        try:
            # asked again under the lock: the task may have been closed or merged meanwhile
            if self._may_maintain(project, task, cwd) and self._tree_free(project, task, cwd, maintain):
                yield True
                return
        finally:
            lock.__exit__(None, None, None)
        yield False

    def _may_maintain(self, project: Project, task: str, cwd: str) -> bool:
        t = _task_of(project, task, _records(project, task))
        if t.get("run") == RUN_CLOSED or t.get("merge") or not t.get("worktree"):
            return False
        roots = [Path(r).expanduser().resolve() for r in project.roots]
        own = Path(cwd)
        docs = own / "docs"
        # no link on the way: a linked .worktrees or task directory may lead to any other checkout
        return (any(own == r / ".worktrees" / task for r in roots) and os.path.realpath(own) == str(own)
                and docs.is_dir() and not docs.is_symlink())

    def _tree_free(self, project: Project, task: str, cwd: str, maintain: bool) -> bool:
        """Under the exclusive lock: no live writing run of any task on ``cwd``, and no waiting writer
        that keeps it (``write_holds``). False when a board cannot be read."""
        real = os.path.realpath(cwd)

        def here(path: Any) -> bool:
            return bool(path) and os.path.realpath(path) == real

        try:
            for other in list_projects(self.home):
                eng = BlastEngine(str(self.home), project=other.id)
                for tid, state in eng.get_blackboard_state()["tasks"].items():
                    own = (other.id, tid) == (project.id, task)
                    entries = state["entries"]
                    runs = active_runs(entries)
                    snapshot = eng.task_fleet_snapshot(tid)
                    fleet = snapshot[0] if snapshot else eng.fleet()
                    # a role the fleet does not know may write
                    writes = lambda role: bool(getattr(fleet.roles.get(role), "writes", True))
                    if any(here(r["started"].get("cwd")) and writes(r["started"].get("role")) for r in runs):
                        return False
                    if own and not maintain and (runs or (is_runnable_task(state) and ready(
                            state, director_roles=fleet.director_roles(), halt_rules=fleet.halt_rules()))):
                        return False
                    if not (own or is_runnable_task(state)):
                        continue
                    holds = write_holds(folded(state), lambda r: r is not None and r != HUMAN_ROLE and writes(r),
                                        fleet.halt_rules())
                    if any(here((run_start(entries, holder)[1] or {}).get("cwd")) for holder, _ in holds):
                        return False
        except Exception:  # noqa: BLE001 - when in doubt, read-only
            log.exception("buddy %s:%s: cannot tell whether %s is free", project.id, task, cwd)
            return False
        return True

    def command(self, project: Project, task: str, *, prompt: str, cwd: str, session_id: str,
                resume: bool, allow_doc_writes: bool = False) -> Tuple[List[str], Dict[str, str]]:
        """The claude command and environment of one turn. ``kind: comment`` also makes the ``blast`` CLI
        refuse board writes; the PreToolUse hook is what holds Bash to read-only commands and writes to
        the documents."""
        ctx = RunContext(home=self.home, project=project.id, task=task, role="buddy", author="claude-buddy",
                         cwd=cwd, work={"kind": "comment"}, session_id=session_id, resume=resume,
                         model=self.model(project))
        guard = f"{shlex.quote(sys.executable)} {shlex.quote(str(GUARD))}"
        hook = {"hooks": {"PreToolUse": [{"matcher": HOOK_MATCHER, "hooks": [{"type": "command", "command": guard}]}]}}
        system = WRITE_SYSTEM if allow_doc_writes else SYSTEM
        system += f"\nAnswer in the language {project.lang!r}." if project.lang else ""
        tools, allowed = claude_skill_lists((WRITE_TOOLS if allow_doc_writes else TOOLS).split(","),
                                            WRITE_ALLOWED if allow_doc_writes else ALLOWED,
                                            bool(role_skills(self.home, project.id, "buddy")))
        cmd = CLAUDE.build_command(ctx, prompt=prompt, system=system, hook=hook, model=ctx.model, bin=self.claude_bin,
                                   tools=",".join(tools), allowed=allowed)
        env = git_env(role_env(ctx))
        for name in ("BLAST_BUDDY_CWD", "BLAST_BUDDY_DOC_ROOT"):
            env.pop(name, None)
        if allow_doc_writes:
            env.update(BLAST_BUDDY_CWD=cwd, BLAST_BUDDY_DOC_ROOT=str(Path(cwd) / "docs"))
        return cmd, env

    def _turn(self, project: Project, task: str, cancel: threading.Event, *, writes: Optional[bool] = None,
              must_write: bool = False, main_checkout: bool = False, **ask: Any) -> Optional[Dict[str, Any]]:
        """Run one turn, resuming the thread's session when it was started in this cwd; a failed resume
        starts over with the whole snapshot. The turn's fields (not yet written), None when cancelled.
        ``writes``: None for a read-only turn, else ``doc_writes``' ``maintain``. ``must_write``: raise
        ``TreeBusy`` instead of running read-only. ``main_checkout``: run in the project's first root even
        when the task's worktree is still there."""
        worktree = not main_checkout and bool(_task_of(project, task, _records(project, task)).get("worktree"))
        cwd = buddy_cwd(project, task, worktree)
        if writes is None:
            return self._run_turn(project, task, cancel, cwd, False, **ask)
        with self.doc_writes(project, task, cwd, maintain=writes) as allowed:
            if must_write and not allowed:
                raise TreeBusy(cwd)
            before = gitsnap.tree(cwd) if allowed else None
            turn = self._run_turn(project, task, cancel, cwd, allowed, **ask)
            if turn is not None and before:
                edits = _doc_edits(cwd, before)
                if edits:
                    turn["doc_edits"] = edits
            return turn

    def _run_turn(self, project: Project, task: str, cancel: threading.Event, cwd: str, allow_doc_writes: bool,
                  **ask: Any) -> Optional[Dict[str, Any]]:
        turns = [t for t in _thread(project, task) if t.get("conversation_id") == ask.get("conversation_id")]
        fresh = ask.pop("fresh", False)
        sid, since = _last(turns, "session_id"), _last(turns, "board_seq")
        resume = not fresh and bool(sid) and since is not None and _last(turns, "cwd") == cwd
        while True:
            # Files can change without advancing the board cursor.
            scanned_at = time.time()
            prompt, seq, basis = build_buddy_prompt(project, task, since if resume else None,
                                                   refs_since=_last(turns, "refs_since") if resume else None, **ask)
            session = sid if resume else str(uuid.uuid4())
            cmd, env = self.command(project, task, prompt=prompt, cwd=cwd, session_id=session, resume=resume,
                                    allow_doc_writes=allow_doc_writes)
            try:
                done = self.run(cmd, cwd, env, self.timeout, cancel)
            except OSError as e:
                raise BuddyError(f"cannot start claude: {e}") from e
            if done is None:
                return None
            res = CLAUDE.parse_result(*done)
            if not res.get("is_error"):
                break
            if not resume:
                raise BuddyError(f"claude failed ({res.get('subtype')}): {str(res.get('result'))[-500:]}")
            resume = False
        reply, signal = str(res.get("result") or ""), (ask.get("patrol") or {}).get("signal")
        silent = False
        if signal:  # only such a turn was told about the marker: before and after the trailing blocks
            reply, silent = _strip_silent(reply)
        answer, finding, proposals = parse_buddy_output(reply)
        if signal:
            answer, again = _strip_silent(answer)
            silent = silent or again
            lane = str(signal.get("lane") or "")
            if finding and lane.startswith("retry:"):
                finding["issue_key"] = lane  # the scanner settles it by this key
        proposals = visible_proposals(proposals, _closed(project, task))
        total = res.get("total_cost_usd")  # the session's total so far
        total = float(total) if isinstance(total, (int, float)) else 0.0
        before = float(_last(turns, "session_cost_usd") or 0.0) if resume else 0.0
        return {**({"basis_id": basis} if basis else {}), **({"finding": finding} if finding else {}),
                **({"silent": True} if silent else {}),
                "answer": answer, "proposals": proposals, "board_seq": seq, "refs_since": scanned_at,
                "session_id": res.get("session_id") or session, "cwd": cwd, "model": self.model(project),
                "cost_usd": max(0.0, total - before), "session_cost_usd": total}

    def chat(self, project: Project, task: str, question: Any, target: Any = None, *,
             conversation_id: Optional[str] = None, anchor_item: Optional[str] = None,
             fresh: bool = False) -> Dict[str, Any]:
        """Answer a person. A running digest is stopped (this turn covers its records). ValueError for a bad
        request, BuddyError for a failed run; either way nothing is written."""
        question = str(question or "").strip()
        target = {"kind": "task"} if target is None else target
        if not question or not isinstance(target, dict) or target.get("kind") not in TARGET_KINDS:
            raise ValueError("need a question and a target of kind task|item|diff")
        topic = {k: v for k, v in (("conversation_id", conversation_id), ("anchor_item", anchor_item)) if v}
        build_buddy_prompt(project, task, None, target=target, question=question, **topic)  # refuse before waiting
        st = self._state(project, task)
        with st.mutex:
            st.chats += 1
            if st.running not in (None, "chat"):  # a background turn
                st.cancel.set()
        with st.lock:
            with st.mutex:
                st.chats -= 1
                st.running, st.cancel = "chat", threading.Event()
            try:
                with self._task_lock(project, task, wait=True):  # another process's turn ends first
                    turn = self._turn(project, task, st.cancel, writes=False, target=target, question=question,
                                      fresh=fresh, **topic)
                    if turn is None:
                        raise BuddyError("the turn was cancelled")
                    return append_buddy_turn(project, task,
                                             {"kind": "chat", "target": target, "question": question, **topic, **turn})
            finally:
                st.running = None

    def may_maintain(self, project: Project, task: str) -> bool:
        """Whether a document turn of ``task`` is possible at all (its tree may still be busy)."""
        worktree = bool(_task_of(project, task, _records(project, task)).get("worktree"))
        return self._may_maintain(project, task, buddy_cwd(project, task, worktree))

    def digest(self, project: Project, task: str, floor: int = 0) -> str:
        """Sum up the milestones newer than the thread's ``board_seq`` (and ``floor``). See ``patrol``."""
        return self.patrol(project, task, "digest", floor=floor)

    def patrol(self, project: Project, task: str, mode: str, *, floor: int = 0, focus: str = "",
               signal: Optional[Mapping[str, Any]] = None) -> str:
        """One background turn of ``mode`` (``MODE_KINDS``). "busy" (try again later: a turn is running, a
        chat is waiting, or the tree of a document turn is taken), "none" (nothing to sum up), "done",
        "silent" (a turn on signals with nothing to show: only a ``cursor`` record) or "failed". A document turn of a task that can never write runs as an inspection. A turn on a
        ``post_merge`` batch looks at the main checkout, where the merged work is. ``signal``: the batch the
        pipeline runs (``lane``, ``signal_keys``, ``signals``)."""
        if mode not in MODE_KINDS:
            raise ValueError(f"unknown mode {mode!r}: one of {', '.join(MODE_KINDS)}")
        st = self._state(project, task)
        if not st.lock.acquire(blocking=False):
            return "busy"
        try:
            with st.mutex:
                if st.chats:
                    return "busy"
                st.running, st.cancel = "digest", threading.Event()
            with self._task_lock(project, task, wait=False) as mine:
                if not mine:
                    return "busy"
                if mode == "maintain_docs" and not self.may_maintain(project, task):
                    mode = "inspect"
                since = board_cursor(project, task)
                if mode == "digest":
                    since = max(floor, since or 0)
                    found = milestones(project, task, since)
                    if not found:
                        return "none"
                    ask: Dict[str, Any] = {"digest_of": found}
                else:
                    ask = {"patrol": {"mode": mode, "focus": focus, "signal": signal}}
                    if mode == "maintain_docs":
                        ask.update(writes=True, must_write=True)
                if (signal or {}).get("lane") == "post_merge":
                    ask["main_checkout"] = True
                try:
                    turn = self._turn(project, task, st.cancel, **ask)
                except TreeBusy:
                    return "busy"
                except BuddyError as e:
                    log.warning("%s %s:%s: %s", mode, project.id, task, e)
                    return "failed"
                if turn is None:
                    return "busy"
                extra = {**({"from_seq": since} if since is not None else {}), **({"focus": focus} if focus else {}),
                         **({"signal_keys": signal["signal_keys"]} if signal else {})}
                outcome = "done"
                if turn.pop("silent", False) and not (turn.get("finding") or turn["proposals"]
                                                      or turn.get("doc_edits")):
                    outcome = "silent"
                    kept = ("board_seq", "refs_since", "session_id", "cwd", "cost_usd", "session_cost_usd")
                    append_buddy_turn(project, task, {"kind": "cursor", **{k: turn[k] for k in kept},
                                                      "signal_keys": signal["signal_keys"]})
                else:
                    append_buddy_turn(project, task, {"kind": MODE_KINDS[mode], **extra, **turn})
                log.info("%s %s:%s %s cost=$%.5f", mode, project.id, task, outcome, turn["cost_usd"])
                return outcome
        finally:
            st.running = None
            st.lock.release()

    def clear(self, project: Project, task: str) -> None:
        st = self._state(project, task)
        with st.mutex:
            st.cancel.set()
        with st.lock, self._task_lock(project, task, wait=True):
            # what was on the board stays summed up: only the conversation is forgotten
            buddy_clear(project, task, len(_records(project, task)))


# -- milestones -------------------------------------------------------------------------

def _is_checklist(it: Any) -> bool:
    try:
        return any(f.type == "boolean" and f.fill == "output" for f in item_schema(it) or ())
    except ValueError:
        return False


def milestones(project: Project, task: str, since_seq: int, *, include_close: bool = True) -> List[Tuple[int, str]]:
    """(seq, record id) of the milestones after ``since_seq``: a REPORT or BLOCKED of an agent's or a
    container item (or the REPORT that settled a to-do list), a YIELD of a director, a CHECKPOINT, a merge,
    a DROP that left the task waiting for a person, and the end of the task (RESOLVE_TASK, or a director's
    REPORT with ``close``) when include_close is set."""
    records = _records(project, task)
    if len(records) <= since_seq:
        return []
    t = _task_of(project, task, records)
    items = items_of(t["entries"])
    drained = None
    out = []
    for seq, r in enumerate(records[since_seq:], since_seq + 1):
        action, it = r.get("action"), items.get(r.get("item"))
        if action == "RESOLVE_TASK" or (action == "REPORT" and r.get("close")):
            hit = include_close
        elif action in ("REPORT", "BLOCKED"):
            hit = it is None or it.role != HUMAN_ROLE or (action == "REPORT" and _is_checklist(it))
        elif action == "YIELD":
            hit = it is not None and it.role in DIRECTOR_ROLES
        elif action == "CHECKPOINT":
            hit = True
        elif action == "TASK_UPDATED":
            hit = bool((r.get("changes") or {}).get("merge"))
        elif action == "DROP":
            if drained is None:
                drained = drained_waiting(t, running_keys(t["entries"]), director_roles=DIRECTOR_ROLES)
            hit = drained
        else:
            hit = False
        if hit:
            out.append((seq, str(r.get("id"))))
    return out
