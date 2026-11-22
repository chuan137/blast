"""Blackboard subsystem for blast.

Handles working memory: tasks, turns, proposals, empirical spikes, critiques,
mechanical stop rules, decider checks, checkpoints, and agent runs.
"""
import fcntl
import json
import logging
import os
import re
import socket
import time
from dataclasses import replace
from pathlib import Path
from typing import (IO, Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple,
                    TypedDict, Union)

from .projects import Project
from .runs import OUTCOMES, pair_runs
from .common import (
    AGENT_FINISHED,
    AGENT_STARTED,
    EVENT,
    ITEM_UPDATED,
    MSG,
    TASK_APPROVE_MODES,
    TASK_CREATED,
    TASK_CREATED_OPTIONAL,
    TASK_PREFIX,
    TASK_UPDATED,
    LINK_TYPES,
    apply_task_changes,
    deterministic_learning_id,
    TASK_ID_RE,
    claim_task_dir,
    iter_board_records,
    iter_records,
    compact_record,
    match_task,
    new_record,
    new_task_id,
    next_record_id,
    task_label,
    task_number,
    validate_task_id,
    write_locked,
    write_locked_many,
)
from .errors import (
    TaskClosedError,
    TaskExistsError,
    TurnOrderError,
)
from .config import new_task_max_cost
from .settings import RUN_IDLE, RUN_PAUSED, RUN_RUNNING, apply_settings, check_changes, describe, merge_settings, read_settings, write_settings
from .items import (
    AUTO_TAG,
    BLOCKED,
    CLOSED,
    REVIEW_VERDICTS,
    DEFAULT_HARNESS_AUTHOR,
    DROP,
    HOLD,
    HUMAN_REPLY,
    HUMAN_ROLE,
    ITEM,
    RELEASE,
    REPORT,
    RETRY,
    YIELD,
    Item,
    ItemLimits,
    ItemRejected,
    RoleTraits,
    comment_due,
    is_comment_run,
    root_kind,
    dependants,
    fold,
    folded,
    held,
    is_auto_task,
    item_schema,
    next_targets,
    depth_of,
    item_changes,
    item_state,
    items_of,
    replay,
    stored_state,
    unmigrated,
    unpatched,
    whole_state,
    validate_add,
)
from .items import DEFAULT_LIMITS as DEFAULT_ITEM_LIMITS
from .items import DONE as DONE_KEY, OPEN, RUNNING, STAGED
from .forms import FormRejected, default_template_for, resolve_next_value, validate_form

log = logging.getLogger(__name__)

# A blackboard entry carries one text field, `summary` (Markdown): its first line
# (or first sentence) is the headline shown in bounded reads, the rest elaborates.
# Anything longer than the cap belongs in an attached refs/ file.
SUMMARY_MAX_CHARS = 1500
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")


_ITEM_TOKEN = re.compile(r"(?<![\w@])@([A-Za-z0-9][\w.-]*)")
_REF_TOKEN = re.compile(r"\[\[([^\[\]\n]+?)\]\]")


def _reply_refs(text: str, items: Mapping[str, Item]) -> List[str]:
    """The tokens of a reply's text, in order of appearance, without repeats: ``@KEY`` for each
    item of the task named (trailing ``.`` / ``-`` of the token dropped), ``REF`` for each ``[[REF]]``."""
    found: List[Tuple[int, str]] = []
    for m in _ITEM_TOKEN.finditer(text):
        key = m.group(1).rstrip(".-")
        if key in items:
            found.append((m.start(), "@" + key))
    for m in _REF_TOKEN.finditer(text):
        if m.group(1).strip():
            found.append((m.start(), m.group(1).strip()))
    out: List[str] = []
    for _, r in sorted(found):
        if r not in out:
            out.append(r)
    return out


def _require_summary(summary: Optional[str]) -> str:
    text = (summary or "").strip()
    if not text:
        raise ValueError("summary is required: its first line is the headline, the rest elaborates")
    if len(text) > SUMMARY_MAX_CHARS:
        raise ValueError(
            f"summary is {len(text)} chars (max {SUMMARY_MAX_CHARS}); "
            f"keep the gist here and put the details in an attached refs/ file"
        )
    return text


def normalize_tags(tags: Optional[List[str]]) -> List[str]:
    """Lowercase, strip and de-duplicate tags, keeping their order. Rejects empty
    tags and tags containing commas (comma-separated input is split by the CLI)."""
    out: List[str] = []
    for raw in tags or []:
        if not isinstance(raw, str):
            raise ValueError(f"tag must be a string, got {raw!r}")
        tag = raw.strip().lower()
        if not tag:
            raise ValueError("tag must be non-empty")
        if "," in tag:
            raise ValueError(f"tag {raw!r} must not contain a comma")
        if tag not in out:
            out.append(tag)
    return out


def apply_tag_change(tags: List[str], add: Optional[List[str]] = None,
                     remove: Optional[List[str]] = None) -> List[str]:
    """Tags after adding and removing some: removals first, then additions, both idempotent.
    ``blast set --tag`` records the result as a TASK_UPDATED event's new ``tags``."""
    gone = set(remove or [])
    out = [t for t in tags if t not in gone]
    return out + [t for t in (add or []) if t not in out]


def _fmt_change(field: str, value: Any) -> str:
    if isinstance(value, list):
        return f"{field}=[{', '.join(str(v) for v in value)}]"
    return f"{field}={value}"


def event_text(rec: Dict[str, Any]) -> str:
    """One line describing an event (events carry fields, not a summary)."""
    act = rec.get("action")
    if act == TASK_CREATED:
        text = f"created: {rec.get('title') or rec.get('task')}"
        if rec.get("tags"):
            text += f" [{', '.join(rec['tags'])}]"
        return text + f" (budget {rec.get('budget_max_turns')} turns)"
    if act == TASK_UPDATED:
        changes = rec.get("changes") or {}
        text = "updated: " + ", ".join(_fmt_change(k, v) for k, v in changes.items())
        return text + (f" ({rec['reason']})" if rec.get("reason") else "")
    if act == "TASK_SETTINGS":  # read only: boards from before settings changes were TASK_UPDATED
        text = "settings: " + (describe(rec.get("changes") or {}) or "changed")
        return text + (f" ({rec['reason']})" if rec.get("reason") else "")
    if act == AGENT_STARTED:
        text = f"{rec.get('role')} run started (pid {rec.get('pid')}"
        text += f", item {rec['item']}" if rec.get("item") else ""
        return text + (f", {rec['model']}" if rec.get("model") else "") + ")"
    if act == AGENT_FINISHED:
        text = f"{rec.get('role')} run {rec.get('started')} finished: {rec.get('outcome')}"
        cost = rec.get("cost_usd")
        return text + (f" (${cost:.4f})" if isinstance(cost, (int, float)) and not isinstance(cost, bool) else "")
    if act == "HARNESS_STEP":  # read only: nothing writes it any more
        return f"harness step {rec.get('name')}: {rec.get('outcome')}" + (
            f" ({rec['detail']})" if rec.get("detail") else "")
    if act == ITEM_UPDATED:
        return f"item {rec.get('item')}: " + ", ".join(_fmt_change(k, v) for k, v in (rec.get("changes") or {}).items())
    return str(rec.get("summary") or act or "")


def entry_text(rec: Dict[str, Any]) -> str:
    """The record's full text: a message's ``summary``, or an event's one-line description."""
    if rec.get("kind") == EVENT:
        return event_text(rec)
    return (rec.get("summary") or "").strip()


def headline(text: str) -> str:
    """First line of a summary, or its first sentence when it is a single line."""
    text = (text or "").strip()
    first = text.split("\n", 1)[0].strip().lstrip("#").strip()
    m = _SENTENCE_END.search(first)
    return first[: m.end()] if m and "\n" not in text else first


class Task(TypedDict):
    """A task as _load_blackboard derives it from the task's board.jsonl.

    ``entries`` is the task's record stream in board order, messages and events alike:
    every other field is derived from it. ``messages`` and ``events`` split it by kind.
    Turn accounting and agent prompts read ``messages`` only; run and step bookkeeping
    read ``entries`` (see items.item_state, runs.pair_runs). Metadata (title, target,
    constraints, tags, budget, max_cost_usd, status) is replayed from TASK_CREATED and
    TASK_UPDATED events, plus the status changes messages imply (RESOLVE_TASK)."""
    task: str  # the task id
    number: Optional[int]
    created_id: Optional[str]  # its TASK_CREATED event
    title: str
    target: str
    constraints: List[str]
    tags: List[str]
    auto: bool  # AUTO_TAG is in tags: the planner runs it
    approve: str  # none | writes | all: which director items wait for a person
    flow: Optional[str]  # the registered flow the task runs; None for a task whose items are added by a planner or a person
    worktree: bool  # its items run in <root>/.worktrees/<task> (blast.harness.worktree)
    status: str  # EXPLORING, or one of CLOSED
    max_cost_usd: Optional[float]  # tasks that run items (see declare_task)
    conclusion: Optional[str]  # from the latest RESOLVE_TASK
    learning_ids: List[str]
    resolve_count: int
    entries: List[Dict[str, Any]]
    messages: List[Dict[str, Any]]
    events: List[Dict[str, Any]]
    # Item state (ITEM_UPDATED events, docs/design/item-state.md), in board order. Kept out of
    # ``entries`` and ``events``: they say where an item is, not what happened, and no reader of the
    # record stream looks at them. ``items.fold(entries + patches)`` gives the items they add up to.
    patches: List[Dict[str, Any]]
    # Turn-based discussion (PROPOSE / SPIKE_RESULT / CRITIQUE, judged by the decider).
    budget_max_turns: int
    budget_remaining: int
    current_turn: int
    turns_used: int
    turns_map: Dict[int, List[Dict[str, Any]]]
    awaiting_decider: bool
    halted_by_decider: bool
    last_decider_check: Optional[Dict[str, Any]]
    latest_checkpoint: Optional[Dict[str, Any]]
    chosen_idea_id: Optional[str]


def mount_approval(it: Item) -> List[Item]:
    """``it`` held back for a person (the task's ``approve`` setting; docs/design/work-item-forms.md §3.4):
    the item itself, staged, and the ``human`` approval item ``approve-<key>`` beside it, which waits for
    what ``it`` waits for and whose ``next`` is ``{yes: <it>, no: empty}``. Answering ``yes`` activates
    ``it``; ``no`` leaves the route without a successor, which wakes the planner."""
    ask = Item(key=f"approve-{it.key}", title=f"Approve {it.key}: {it.title}", role=HUMAN_ROLE,
               after=it.after, parent=it.parent, by=it.by, under=it.under, group=it.group,
               next={"yes": it.key, "no": None},
               form={"fields": [
                   {"name": "approved", "type": "choice", "label": f"Run {it.key}?", "options": ["yes", "no"],
                    "required": True, "fill": "person", "core": True}]})
    return [replace(it, staged=True), ask]


class BlackboardMixin:
    """Mixin implementing Blackboard methods on BlastEngine."""

    project: Any
    _bound: Callable[[], Project]

    def task_dir(self, task: str) -> Path:
        """``tasks/<task>/`` of the bound project: board.jsonl, settings.json, refs/."""
        return self._bound().task_dir(task)

    def board_file(self, task: str) -> Path:
        return self._bound().board_file(task)

    def refs_dir(self, task: str) -> Path:
        return self._bound().refs_dir(task)

    def _open_board(self, task: str) -> IO[str]:
        """``task``'s board opened for appending (the caller locks it). A writer opens exactly one
        task's board, so writes on two tasks never wait on each other. ValueError for a task whose
        directory does not exist."""
        try:
            path = self.board_file(task)
        except ValueError:
            raise ValueError(f"unknown task {task!r}") from None
        if not path.parent.is_dir():
            raise ValueError(f"unknown task {task!r}")
        return open(path, "a+", encoding="utf-8", errors="replace")

    def task_ids(self) -> List[str]:
        """The tasks of the bound project: every ``tasks/t<n>`` directory, in number order."""
        tasks_dir = self._bound().tasks_dir
        try:
            names = [p.name for p in tasks_dir.iterdir() if p.is_dir() and TASK_ID_RE.match(p.name)]
        except OSError:
            return []
        return sorted(names, key=lambda n: int(n[len(TASK_PREFIX):]))

    @staticmethod
    def _next_id(state: Dict[str, Any], task: str, kind: str) -> str:
        """The id for the next ``kind`` record of ``task``: tN.<k> for a message, tN#<k> for
        an event. Callers hold the board's LOCK_EX, so two writers never take the same id."""
        t = state["tasks"][task]
        taken = t["entries"] + t["patches"] if kind == EVENT else t["entries"]  # patches are events too
        rid = next_record_id(task_label(task), taken, kind)
        if rid in state["entries"]:
            raise ValueError(f"record id {rid!r} already exists")
        return rid

    @classmethod
    def _msg(cls, state: Dict[str, Any], task: str, action: str, **fields: Any) -> Dict[str, Any]:
        """A new message record of ``task`` with its id assigned (not yet written)."""
        return new_record(MSG, action, cls._next_id(state, task, MSG), task, **fields)

    @classmethod
    def _event(cls, state: Dict[str, Any], task: str, action: str, **fields: Any) -> Dict[str, Any]:
        """A new event record of ``task`` with its id assigned (not yet written)."""
        return new_record(EVENT, action, cls._next_id(state, task, EVENT), task, **fields)

    def find_task(self, query: str) -> str:
        """Resolve what a person or agent typed to a task id: an exact id (t12), a number
        (t12, 12 or #12), else words of the title. Raises LookupError listing every match when the
        title matches several tasks, UnknownTaskError (a LookupError) when none."""
        return match_task(query, self.get_blackboard_state()["tasks"])

    def _load_for_write(self, f: IO[str], task: str) -> Dict[str, Any]:
        """Replay ``task``'s board for a writer holding LOCK_EX on it."""
        return self._load_blackboard(f, task)

    @staticmethod
    def _compact(state: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
        """``entry`` as the board stores it (compact_record): ``state`` keeps the whole record."""
        return compact_record(entry, state["entries"].get(entry.get("started")) if entry.get("started") else None)

    @classmethod
    def _commit(cls, f: IO[str], state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """Append ``entry`` (the caller holds LOCK_EX)."""
        write_locked(f, cls._compact(state, entry))

    @classmethod
    def _commit_many(cls, f: IO[str], state: Dict[str, Any], entries: List[Dict[str, Any]]) -> None:
        """Append several records in one locked write."""
        write_locked_many(f, [cls._compact(state, e) for e in entries])

    @staticmethod
    def _new_task_state(rec: Dict[str, Any]) -> Dict[str, Any]:
        tid = rec["task"]
        return {
            "task": tid,
            "created_id": rec.get("id"),
            "title": rec.get("title", tid),
            "target": rec.get("target", ""),
            "constraints": list(rec.get("constraints") or []),
            "description": (rec.get("summary") or "").strip(),
            "tags": list(rec.get("tags") or []),
            "links": [],
            "approve": rec.get("approve") or TASK_CREATED_OPTIONAL[TASK_CREATED]["approve"],
            "flow": rec.get("flow") or TASK_CREATED_OPTIONAL[TASK_CREATED]["flow"],
            "worktree": bool(rec.get("worktree", TASK_CREATED_OPTIONAL[TASK_CREATED]["worktree"])),
            "status": "EXPLORING",
            "budget_max_turns": rec.get("budget_max_turns", 3),
            "max_cost_usd": rec.get("max_cost_usd"),
            "max_attempts": rec.get("max_attempts"),  # set by TASK_UPDATED: runs per item, over each item's own
            "director": None,  # set by the settings file: "planner" | "chair" directs the task
            "models": dict(rec.get("models") or {}),  # set by TASK_UPDATED: role -> model, under an item's own
            "merge": None,  # set by TASK_UPDATED: {"commit", "from", "base", "branch"} once the branch is merged
            "current_turn": 0,
            "turns_used": 0,
            "turns_map": {},
            "awaiting_decider": False,
            "halted_by_decider": False,
            "last_decider_check": None,
            "latest_checkpoint": None,
            "chosen_idea_id": None,
            "conclusion": None,
            "learning_ids": [],
            "entries": [],
            "messages": [],
            "events": [],
            "patches": [],
            "resolve_count": 0,
        }

    @staticmethod
    def _fold_event(t: Dict[str, Any], rec: Dict[str, Any]) -> None:
        """Apply an event to task state ``t``. Only TASK_UPDATED changes it: its new field
        values replace the old ones, and ``status: EXPLORING`` reopens the task (clearing a
        decider's STOP and the last resolution)."""
        if rec.get("action") != TASK_UPDATED:
            return
        changes = rec.get("changes") or {}
        apply_task_changes(t, changes)
        if changes.get("status") == "EXPLORING":
            t["halted_by_decider"] = False
            t["conclusion"] = None
            t["chosen_idea_id"] = None
            t["learning_ids"] = []

    @staticmethod
    def _fold_message(t: Dict[str, Any], rec: Dict[str, Any], ideas: Dict[str, Dict[str, Any]]) -> None:
        """Apply a message to task state ``t``: turns, decider state, resolution."""
        action, rid = rec.get("action"), rec.get("id")
        raw_turn = rec.get("turn")
        if isinstance(raw_turn, int) and raw_turn > 0:
            t["turns_map"].setdefault(raw_turn, []).append(rec)
        if action in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
            act_turn = raw_turn if isinstance(raw_turn, int) and raw_turn > 0 else (t["current_turn"] + 1)
            t["current_turn"] = max(t["current_turn"], act_turn)
            t["awaiting_decider"] = True
            if action == "PROPOSE" and rid:
                ideas[rid] = {**rec, "status": rec.get("status", "PROPOSED"), "task": t["task"]}
        elif action == "DECIDER_CHECK":
            t["last_decider_check"] = rec
            t["awaiting_decider"] = False
            t["halted_by_decider"] = str(rec.get("verdict", "CONTINUE")).upper() == "STOP"
        elif action in ("CHECKPOINT", "COMPACT_SUMMARY"):
            t["latest_checkpoint"] = rec
        elif action == "RESOLVE_TASK":
            t["status"] = str(rec.get("status", "RESOLVED")).upper()
            t["conclusion"] = entry_text(rec)
            t["chosen_idea_id"] = rec.get("chosen_idea_id")
            t["learning_ids"] = list(rec.get("learning_ids") or [])
            t["awaiting_decider"] = False
            t["halted_by_decider"] = True
            t["resolve_count"] = t.get("resolve_count", 0) + 1

    def _load_blackboard(self, f: IO[str], task: str) -> Dict[str, Any]:
        """Replay ``task``'s board.jsonl into derived task, idea, and record states.
        Caller holds the lock on f. Records of another task in this file are ignored.

        A task starts at its TASK_CREATED event; records of a task before it, records
        without a task and records of an unknown kind are ignored. ITEM_UPDATED events (item
        state) go to the task's ``patches``, not its ``entries``; a record whose patch is missing
        is logged (``items.unpatched``)."""
        f.seek(0)
        tasks: Dict[str, Dict[str, Any]] = {}
        by_id: Dict[str, Dict[str, Any]] = {}
        ideas: Dict[str, Dict[str, Any]] = {}
        stream: Dict[str, List[Dict[str, Any]]] = {}  # tasks with item state: every record, in board order

        for rec in iter_board_records(f, Path(f.name)):
            if not isinstance(rec, dict):
                continue
            kind, tid = rec.get("kind"), rec.get("task")
            if kind not in (MSG, EVENT) or tid != task:
                continue
            if rec.get("action") == TASK_CREATED and tid not in tasks:
                tasks[tid] = self._new_task_state(rec)
            t = tasks.get(tid)
            if t is None:
                continue
            if isinstance(rec.get("id"), str):
                by_id[rec["id"]] = rec
            if rec.get("action") == ITEM_UPDATED:  # item state, not part of the record stream
                if tid not in stream:
                    stream[tid] = list(t["entries"])
                stream[tid].append(rec)
                t["patches"].append(rec)
                continue
            if tid in stream:
                stream[tid].append(rec)
            t["entries"].append(rec)
            if kind == EVENT:
                t["events"].append(rec)
                self._fold_event(t, rec)
            else:
                t["messages"].append(rec)
                self._fold_message(t, rec, ideas)

        for tid, records in stream.items():  # a batch a crash tore: the message is there, its patch is not
            for rec, key, _ in unpatched(records):
                log.warning("%s: %s %s changed item %r but its %s is missing", f.name,
                            rec.get("action"), rec.get("id"), key, ITEM_UPDATED)
        for tid, t in tasks.items():
            self._derive_turns(t)
            apply_settings(t, read_settings(self.project_dir, tid))  # the file wins over the board
            t["number"] = task_number(tid)
        return {
            "tasks": tasks,
            "entries": by_id,  # record id -> record, messages and events
            "ideas": ideas,
        }

    @staticmethod
    def _derive_turns(t: Dict[str, Any]) -> None:
        action_turns = set()
        for rec in t["messages"]:
            rn = rec.get("turn")
            if isinstance(rn, int) and rn > 0 and rec.get("action") in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
                action_turns.add(rn)
        t["turns_used"] = len(action_turns)
        t["budget_remaining"] = max(0, t["budget_max_turns"] - t["turns_used"])
        t["auto"] = AUTO_TAG in t["tags"]

    def declare_task(
        self,
        task: Optional[str],
        title: str,
        target: str = "",
        constraints: Optional[List[str]] = None,
        budget_max_turns: int = 3,
        author: str = "agent",
        summary: Optional[str] = None,
        refs: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        exist_ok: bool = False,
        tags: Optional[List[str]] = None,
        auto: bool = False,
        max_cost_usd: Optional[float] = None,
        approve: str = "none",
        flow: Optional[str] = None,
        worktree: bool = False,
        via: Optional[str] = None,
    ) -> str:
        """Initialize an exploration task. Task declaration is a bookend and does
        not consume a numbered turn. Rejects duplicates unless exist_ok=True (R4).

        ``task=None`` takes the project's next task number (t1, t2, ...) under the lock.
        Writes a TASK_CREATED event and returns its id (``tN#1`` for a new task).

        ``auto=True`` starts it (``run: running`` in its settings), which hands it to the planner and the scheduler
        (docs/design/work-items.md): its work is done by work items (entries on this task),
        with ``max_cost_usd`` (default DEFAULT_MAX_COST_USD) capping total spend. A task with a ``flow`` gets the same cap without ``auto``, so starting it
        later still runs it under a budget; ``max_cost_usd`` may be given for any task.

        ``approve`` (none | writes | all) says which items a
        director emits wait for a person's approval (docs/design/work-items.md). A flow task
        names the registered flow it runs in ``flow``; there is no task kind. Whether
        the flow is registered is checked by the caller that can see the registry (the CLI), and
        again by the task handler.

        ``worktree=True`` runs every item of the task in its own git worktree,
        ``<root>/.worktrees/<task>`` on branch ``blast/<task>`` (``blast.harness.worktree``); the
        board stores only the flag.

        ``via`` names who typed the task for ``author`` (an agent session writing a person's words);
        it is stored only when given."""
        if flow is not None and (not isinstance(flow, str) or not flow.strip() or any(c.isspace() for c in flow)):
            raise ValueError(f"flow must be a flow name without spaces, got {flow!r}")
        if approve not in TASK_APPROVE_MODES:
            raise ValueError(f"approve must be one of {TASK_APPROVE_MODES}, got {approve!r}")
        if max_cost_usd is not None and (isinstance(max_cost_usd, bool) or not isinstance(max_cost_usd, (int, float))
                                         or max_cost_usd <= 0):
            raise ValueError("max_cost_usd must be a positive number")
        if isinstance(budget_max_turns, bool) or not isinstance(budget_max_turns, int) or budget_max_turns < 1:
            raise ValueError("budget_max_turns must be an integer >= 1")
        tags = [g for g in normalize_tags(tags) if g != AUTO_TAG]  # running is a setting, not a tag

        # The number is claimed with mkdir before anything is written: of two declares that want the
        # same number exactly one creates the directory (projects.md §4.2).
        tasks_dir = self._bound().tasks_dir
        if task is None:
            task = new_task_id(tasks_dir)
        else:
            validate_task_id(task)
            try:
                claim_task_dir(tasks_dir, task)
            except FileExistsError:
                if exist_ok and self.board_file(task).is_file():
                    created = self.get_blackboard_state().get("tasks", {}).get(task)
                    if created:
                        return created["created_id"] or ""
                raise TaskExistsError(f"task {task!r} is already declared") from None

        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                eid = next_record_id(task_label(task), [], EVENT)
                if eid in state["entries"]:
                    raise ValueError(f"record id {eid!r} already exists")
                fields: Dict[str, Any] = {
                    "author": author,
                    "title": title,
                    "target": target,
                    "constraints": list(constraints or []),
                    "tags": tags,
                    "budget_max_turns": budget_max_turns,
                    "approve": approve,
                }
                if flow is not None:
                    fields["flow"] = flow
                if worktree:
                    fields["worktree"] = True
                if via:
                    fields["via"] = via
                if summary:
                    fields["summary"] = summary
                if refs:
                    fields["refs"] = list(refs)
                if metadata:
                    fields["metadata"] = metadata
                # A task that runs items is capped even when it is tagged auto later (a person adds
                # the items first): auto tasks and flow tasks.
                if auto or max_cost_usd is not None or flow is not None:
                    fields["max_cost_usd"] = float(max_cost_usd if max_cost_usd is not None
                                                  else new_task_max_cost(self.root))
                entry = new_record(EVENT, TASK_CREATED, eid, task, **fields)
                if auto:  # the planner runs it: its settings start it (the file first: the record makes the task visible)
                    write_settings(self.project_dir, task, merge_settings(read_settings(self.project_dir, task),
                                                                              {"run": RUN_RUNNING}))
                self._commit(f, state, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def record_merge(self, task: str, commit: str, *, base: str = "", branch: str = "",
                     from_sha: str = "", author: str = "harness") -> Optional[str]:
        """Record the commit that merged ``task``'s branch (a TASK_UPDATED event with ``merge``),
        so its diff stays readable from git after the worktree is gone. Written once: None, and
        nothing written, when a merge is already recorded. Takes no turn, never reopens the task."""
        if not isinstance(commit, str) or not commit.strip():
            raise ValueError("commit must be a non-empty string")
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                if state["tasks"][task].get("merge"):
                    return None
                merge = {"commit": commit.strip(), "from": from_sha or None, "base": base or None,
                         "branch": branch or None}
                entry = self._event(state, task, TASK_UPDATED, author=author, changes={"merge": merge},
                                    reason=f"merged as {commit.strip()[:10]}")
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def link_task(self, task: str, add: Optional[List[Dict[str, str]]] = None,
                  remove: Optional[List[Dict[str, str]]] = None, summary: str = "",
                  author: str = "agent") -> Optional[str]:
        """Add and remove typed links from ``task`` to other tasks: a TASK_UPDATED event with the new
        ``links`` ({type, task}; type blocks, part-of or relates). Metadata like tags: no turn, works
        on closed tasks. ``a`` links ``blocks`` ``b``: b does not start until a is RESOLVED. None when
        nothing changes."""
        add, remove = list(add or []), list(remove or [])
        if not add and not remove:
            raise ValueError("pass at least one link to add or remove")
        for ln in add + remove:
            if ln.get("type") not in LINK_TYPES:
                raise ValueError(f"link type must be one of {', '.join(LINK_TYPES)}, got {ln.get('type')!r}")
            validate_task_id(ln.get("task"))
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                for ln in add:
                    if ln["task"] == task:
                        raise ValueError("a task cannot link to itself")
                    if not self.task_dir(ln["task"]).is_dir():  # only the directory: the other board is not opened
                        raise ValueError(f"unknown task {ln['task']!r}")
                current = [dict(x) for x in state["tasks"][task].get("links") or []]
                key = lambda x: (x["type"], x["task"])  # noqa: E731
                gone = {key(x) for x in remove}
                new = [x for x in current if key(x) not in gone]
                have = {key(x) for x in new}
                for ln in add:
                    if key(ln) not in have:
                        new.append({"type": ln["type"], "task": ln["task"]})
                        have.add(key(ln))
                if new == current:
                    return None
                fields: Dict[str, Any] = {"author": author, "changes": {"links": new}}
                if (summary or "").strip():
                    fields["reason"] = _require_summary(summary)
                entry = self._event(state, task, TASK_UPDATED, **fields)
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def tag_task(
        self,
        task: str,
        add: Optional[List[str]] = None,
        remove: Optional[List[str]] = None,
        summary: str = "",
        author: str = "agent",
    ) -> Optional[str]:
        """Add and remove tags: a TASK_UPDATED event with the new ``tags``. Tags are metadata:
        the event takes no turn, works while a decision is pending and on closed tasks, and
        never reopens one. Returns None, writing nothing, when the task already has exactly
        the requested tags; ``summary`` is kept as the event's ``reason``."""
        add, remove = normalize_tags(add), normalize_tags(remove)
        both = sorted(set(add) & set(remove))
        if both:
            raise ValueError(f"tag(s) both added and removed: {', '.join(both)}")
        if not add and not remove:
            raise ValueError("pass at least one tag to add or remove")
        if AUTO_TAG in add or AUTO_TAG in remove:
            raise ValueError(f"{AUTO_TAG!r} is not a tag: running a task is a setting (blast set TASK --run running)")

        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                current = state["tasks"][task]["tags"]
                add = [t for t in add if t not in current]
                remove = [t for t in remove if t in current]
                if not add and not remove:
                    return None  # nothing written

                fields: Dict[str, Any] = {"author": author,
                                          "changes": {"tags": apply_tag_change(current, add, remove)}}
                if (summary or "").strip():
                    fields["reason"] = _require_summary(summary)
                entry = self._event(state, task, TASK_UPDATED, **fields)
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def checkpoint_task(
        self,
        task: str,
        summary: str,
        author: str = "agent",
        refs: Optional[List[str]] = None,
    ) -> str:
        """Append a checkpoint with the cumulative context needed for future turns."""
        summary = _require_summary(summary)
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if t["awaiting_decider"]:
                    raise TurnOrderError("cannot checkpoint while an action is awaiting a decision")
                entry = self._msg(state, task, "CHECKPOINT", author=author, summary=summary,
                                  turn=t["current_turn"], refs=list(refs or []))
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def resolve_task(
        self,
        task: str,
        summary: str,
        chosen_idea_id: Optional[str] = None,
        status: str = "RESOLVED",  # 'RESOLVED' | 'ABANDONED' | 'BUDGET_LIMITED'
        turn: Optional[int] = None,
        learnings: Optional[List[Dict[str, Any]]] = None,
        refs: Optional[List[str]] = None,
        author: str = "agent",
        before_write: Optional[Callable[[str], List[str]]] = None,
    ) -> str:
        """Resolve a task, complete-first: RESOLVE_TASK is committed under the board's
        LOCK_EX with the learnings embedded and their ids keyed on its message id, then the
        learnings are pushed idempotently. A losing resolver raises TaskClosedError having
        written nothing; a crash after the commit is repaired by recover_learnings().

        ``before_write(id)`` works as in record_turn (attachments)."""
        st = status.upper()
        if st not in ("RESOLVED", "ABANDONED", "BUDGET_LIMITED"):
            raise ValueError(f"status must be one of ('RESOLVED', 'ABANDONED', 'BUDGET_LIMITED'), got {status!r}")
        summary = _require_summary(summary)

        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if t["status"] in ("RESOLVED", "ABANDONED", "BUDGET_LIMITED"):
                    raise TaskClosedError(f"task {task!r} is already {t['status']}")

                eid = self._next_id(state, task, MSG)
                extra_refs = before_write(eid) if before_write else []
                plan = self._plan_learnings(f"{task}:{eid}", learnings, author=author)
                learning_ids = [p["id"] for p in plan]
                all_refs = list(refs or []) + [r for r in (extra_refs or []) if r not in (refs or [])]
                for lid in learning_ids:
                    if lid not in all_refs:
                        all_refs.append(lid)

                fields: Dict[str, Any] = {
                    "author": author,
                    "status": st,
                    "chosen_idea_id": chosen_idea_id,
                    "summary": summary,
                    "refs": all_refs,
                    "learning_ids": learning_ids,
                }
                if plan:
                    fields["learnings"] = plan
                if turn is not None:
                    fields["turn"] = turn
                self._commit(f, state, new_record(MSG, "RESOLVE_TASK", eid, task, **fields))
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        self._push_planned_learnings(plan, task_id=task)
        return eid

    @staticmethod
    def _apply(state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """Fold a record about to be written into ``state``, so later checks (and ids) in
        the same locked write see it."""
        t = state["tasks"].get(entry.get("task"))
        if t is not None and entry.get("action") == ITEM_UPDATED:
            t["patches"].append(entry)
        elif t is not None:
            t["entries"].append(entry)
            if entry.get("kind") == EVENT:
                t["events"].append(entry)
            else:
                t["messages"].append(entry)
                if entry.get("action") == "RESOLVE_TASK":
                    t["status"] = entry["status"]
        state["entries"][entry["id"]] = entry

    def reply_task(self, task: str, summary: str, *, item: str, author: str = "human",
                   refs: Optional[List[str]] = None, reject: bool = False, fresh: bool = False,
                   roles: Optional[Mapping[str, RoleTraits]] = None, via: Optional[str] = None,
                   open: Optional[bool] = None, mode: Optional[str] = None) -> str:
        """A person's HUMAN_REPLY on item ``item`` of ``task`` (docs/design/item-threads.md, Reply semantics).

        ``open``: the reply only discusses (docs/design/question-thread-plan.md): it is a comment in
        the item's thread, gets one comment turn when the item waits for a person, and changes no
        state: it does not answer a question, clear a block or make the item runnable; only
        ``resolve_item`` does. None (the default) means open when the item waits for a person (it is
        asked, it reported and awaits approval, or it is a ``human`` item) and not otherwise, where the
        reply keeps the meaning below. A rejecting reply is never open.

        An accepting reply is taken on any item that is not dropped and not a director's (``roles``
        says which roles direct): it goes on the conversation of a ``human`` item (which stays open until
        ``resolve_item``), answers an asked item, clears a block,
        reopens a done item, is queued on a running item and adds to the brief of a waiting or
        ready one. A closed task refuses it. ``fresh`` is recorded on the record: the next run starts
        a new session. The record's ``refs`` are ``refs`` plus the text's tokens: ``@KEY`` for an
        item of the task (kept as ``@KEY``) and ``[[REF]]`` (kept as ``REF``); tokens naming no item
        are ignored. ``reject=True`` (on a ``human`` item or an item waiting for approval) also writes
        BLOCKED with the reply as its reason, in the same append. ``via`` (stored only when given) names
        who typed the reply for ``author``, e.g. an agent session writing a person's words. ``mode`` is
        the one way to say what the reply does (docs/design/work-item-forms.md §3.4): ``"comment"``
        (``open=True``: discuss, change nothing) or ``"reject"`` (``reject=True``); it is recorded as
        ``mode`` on the record. Returns the HUMAN_REPLY id."""
        summary = _require_summary(summary)
        if mode is not None:
            if mode not in ("comment", "reject"):
                raise ItemRejected(f"reply mode must be 'comment' or 'reject', got {mode!r}")
            if (mode == "reject" and open) or (mode == "comment" and reject):
                raise ItemRejected(f"reply mode {mode!r} contradicts reject={reject!r}, open={open!r}")
            reject, open = mode == "reject", (True if mode == "comment" else open)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            it = self._item_of(t, item)
            root = root_kind(t, item) is not None
            discuss = (not reject) and (root if open is None else bool(open))
            if not reject:
                if roles and it.role in roles and roles[it.role].directs and not (root and discuss):
                    raise ItemRejected(f"item {item!r} is the planner's: send a task-level message instead "
                                       f"of replying to it")
            found = _reply_refs(summary, items_of(t["entries"]))
            extra = {"via": via} if via else {}
            if mode:
                extra["mode"] = mode
            if discuss:
                extra["open"] = True  # the thread goes on: only Resolve changes the item
            writes = [self._put(state, task, HUMAN_REPLY, author=author, item=item,
                                reject=bool(reject), fresh=bool(fresh), summary=summary,
                                refs=list(refs or []) + [r for r in found if r not in (refs or [])], **extra)]
            if reject:
                writes.append(self._put(state, task, BLOCKED, author=author, item=item,
                                        summary=summary))
            return writes

        return self._write_items(task, build)[0]["id"]

    # -- work items (ITEM / REPORT / BLOCKED / DROP / RETRY / APPROVE / HOLD / RELEASE) --------
    # docs/design/work-items.md. Validation is in blast.core.items; these methods apply it to
    # the board as it is under the lock and append in one write. Which roles direct or write
    # is not known to core: the caller passes ``roles``.

    def _write_items(
        self,
        task: str,
        build: Callable[[Dict[str, Any], Dict[str, Any]], List[Dict[str, Any]]],
        *,
        validate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> List[Dict[str, Any]]:
        """Load under LOCK_EX, check the task is open, append what ``build(state, task_state)``
        returns (records made with ``_put``) in one write, each followed by the ITEM_UPDATED it
        causes (``_set_item``). Nothing is written when ``build`` raises, returns nothing, or
        ``validate(task_state)`` is False. Returns the records ``build`` made."""
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if validate is not None and not validate(t):
                    return []
                if t["status"] != "EXPLORING":
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                writes = build(state, t)
                if writes:  # each message, then the item state it changes
                    self._commit_many(f, state, [e for w in writes for e in [w] + self._set_item(state, task, w)])
                return writes
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @classmethod
    def _put(cls, state: Dict[str, Any], task: str, action: str, **fields: Any) -> Dict[str, Any]:
        """A new message of ``task``, folded into ``state`` so later checks and ids in the same
        write see it."""
        entry = cls._msg(state, task, action, **fields)
        cls._apply(state, entry)
        return entry

    @classmethod
    def _set_item(cls, state: Dict[str, Any], task: str, entry: Dict[str, Any],
                  started: Optional[Dict[str, Any]] = None, *, guard: bool = True) -> List[Dict[str, Any]]:
        """The item state record ``entry`` changes (docs/design/item-state.md): one ITEM_UPDATED
        per item the transition table (``items.next_state``) moves, with ``entry`` as its ``cause``,
        to append right after ``entry`` in the same write. ``entry`` is already folded into
        ``state`` and each patch is too, so later records of the write see it. ``started`` is an
        AGENT_FINISHED's AGENT_STARTED. ``guard`` on (message writes): the table refuses an illegal
        move with ``ItemRejected``, replacing the write paths' own derivation-based guards. ``guard``
        off (run events: ``start_run`` / ``finish_run`` check nothing, docs/design/item-state.md)."""
        t = state["tasks"][task]
        patches = []
        for key, changes in item_changes(fold(t["entries"] + t["patches"]), entry, started, guard=guard).items():
            patch = cls._event(state, task, ITEM_UPDATED, item=key, changes=changes, cause=entry["id"],
                               author=entry.get("author") or DEFAULT_HARNESS_AUTHOR,
                               timestamp=entry.get("timestamp"))
            cls._apply(state, patch)
            patches.append(patch)
        return patches

    @classmethod
    def _commit_run(cls, f: IO[str], state: Dict[str, Any], task: str, entry: Dict[str, Any],
                    started: Optional[Dict[str, Any]] = None) -> None:
        """Append a run event and, for a run of an item, the item state it changes, in one write.
        A run event is applied from any state (``guard=False``): ``start_run`` and ``finish_run``
        check nothing (docs/design/item-state.md, Transitions)."""
        cls._apply(state, entry)
        patches = cls._set_item(state, task, entry, started, guard=False)
        if patches:
            cls._commit_many(f, state, [entry] + patches)
        else:
            cls._commit(f, state, entry)

    @staticmethod
    def _item_of(t: Dict[str, Any], key: str) -> Item:
        it = items_of(t["entries"]).get(key) if isinstance(key, str) else None
        if it is None:
            raise ItemRejected(f"task {t['task']!r} has no item {key!r}")
        return it

    @classmethod
    def _put_item(cls, state: Dict[str, Any], task: str, it: Item, author: str) -> Dict[str, Any]:
        if not isinstance(it.title, str) or not it.title.strip():
            raise ItemRejected(f"item {it.key!r} needs a title: one line for people")
        if len(it.title.strip()) > SUMMARY_MAX_CHARS:
            raise ItemRejected(f"item {it.key!r}: title is longer than {SUMMARY_MAX_CHARS} chars; "
                               f"keep it to one line and put the details in the payload")
        return cls._put(state, task, ITEM, author=author, summary=it.title.strip(), **it.to_fields())

    @staticmethod
    def _keys(keys: Optional[Iterable[str]], what: str) -> List[str]:
        """Item keys as a de-duplicated list, in the order given."""
        if isinstance(keys, str):
            keys = [keys]
        out: List[str] = []
        for k in keys or ():
            if not isinstance(k, str) or not k:
                raise ItemRejected(f"{what}: item keys must be non-empty strings, got {k!r}")
            if k not in out:
                out.append(k)
        return out

    @staticmethod
    def _as_items(items: Optional[Iterable[Union[Item, Mapping[str, Any]]]]) -> List[Item]:
        out: List[Item] = []
        for it in items or ():
            if isinstance(it, Item):
                out.append(it)
            elif isinstance(it, Mapping):
                out.append(Item.from_record(it))
            else:
                raise ItemRejected(f"an item must be an object with key, title and role, got {it!r}")
        return out

    def add_items(self, task: str, items: Iterable[Union[Item, Mapping[str, Any]]], *,
                  roles: Mapping[str, RoleTraits], author: str = "agent", from_handler: bool = False,
                  limits: ItemLimits = DEFAULT_ITEM_LIMITS,
                  templates: Optional[Mapping[str, Any]] = None) -> List[str]:
        """Add ``items`` to ``task``: ``validate_add`` on the board under the lock, then one ITEM
        per new item in one append. Returns the keys written; an item identical to one on the
        board is skipped, so adding twice writes nothing. ItemRejected, writing nothing, when
        the batch breaks a rule."""
        batch = self._as_items(items)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            new = validate_add(t, batch, roles=roles, from_handler=from_handler, limits=limits,
                               templates=templates)
            return [self._put_item(state, task, it, author) for it in new]

        return [e["key"] for e in self._write_items(task, build)]

    def drop_items(self, task: str, keys: Iterable[str], reason: str, *,
                   author: str = "agent") -> Optional[str]:
        """One DROP naming ``keys`` and every item that depends on them. ItemRejected for an
        unknown or done key. Items already dropped, and done dependants, are left out; returns
        None, writing nothing, when no item is left to drop. Returns the DROP id."""
        reason = _require_summary(reason)
        keys = self._keys(keys, "drop")
        if not keys:
            raise ItemRejected("drop needs at least one item key")

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            for k in keys:
                # the table refuses a DROP record, but ``_drop_set`` skips a done key, so one named
                # on its own would write nothing silently: refuse it here (a reader, not a guard)
                if item_state(t, self._item_of(t, k).key) == "done":
                    raise ItemRejected(f"item {k!r} is done and cannot be dropped")
            names = self._drop_set(t, keys)
            if not names:
                return []
            return [self._put(state, task, DROP, author=author, keys=names, summary=reason)]

        writes = self._write_items(task, build)
        return writes[0]["id"] if writes else None

    @staticmethod
    def _drop_set(t: Dict[str, Any], keys: Iterable[str]) -> List[str]:
        """``keys`` and their dependants that are neither done nor dropped yet, in board order."""
        named = set(keys)
        named |= dependants(t, named)
        return [k for k in items_of(t["entries"])
                if k in named and item_state(t, k) not in ("done", "dropped")]

    def retry_item(self, task: str, key: str, *, author: str = "agent", prompt: Optional[str] = None) -> str:
        """RETRY a blocked item: the block is cleared and its attempt count restarts. ``prompt``:
        a note from a person, stored as ``prompt`` on the RETRY and appended to the first prompt
        of the item's next attempt; a blank note writes the plain RETRY."""
        note = prompt.strip() if isinstance(prompt, str) else ""

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            self._item_of(t, key)  # ItemRejected for an unknown key; the table refuses a non-blocked one
            extra = {"prompt": note} if note else {}
            return [self._put(state, task, RETRY, author=author, item=key, summary=f"retry {key}", **extra)]

        return self._write_items(task, build)[0]["id"]

    def agent_comment(self, task: str, item: str, text: str, *, author: str, started: Optional[str] = None,
                      resolution: Optional[str] = None, via: Optional[str] = None) -> str:
        """An agent's REPLY (``mode: comment``) in the thread of ``item``: the answer of a comment turn,
        written by the runner (docs/design/work-item-forms.md §3.4). It changes no state and is never
        a comment that makes another turn due. ``resolution`` is the agent's suggestion for the
        person's form, kept on the record for the card to prefill: it never submits anything.
        ItemRejected when the item cannot take a reply (done or dropped). Returns the record id."""
        text = _require_summary(text)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            self._item_of(t, item)
            extra: Dict[str, Any] = {}
            if started:
                extra["started"] = started
            if resolution:
                extra["resolution"] = resolution
            if via:
                extra["via"] = via
            return [self._put(state, task, HUMAN_REPLY, author=author, item=item, reject=False, fresh=False,
                              summary=text, refs=[], open=True, mode="comment", agent=True, **extra)]

        return self._write_items(task, build)[0]["id"]

    def retry_comment_turn(self, task: str, key: str, *, author: str = "human") -> str:
        """Run the last comment turn of item ``key`` again, after it failed: a RETRY with
        ``comment: true`` on the item's key. A RETRY after the item's last comment turn makes the
        turn due again (``core.items.comment_due``); with ``comment`` set it touches nothing else (no
        block cleared, no attempt count restarted). Works on any item that waits for a
        person (``core.items.root_kind``), a legacy ``human`` item included.

        Refused for an item that waits for no person (done, dropped, blocked, or not a root), one with
        no comment turn yet, one whose turn is running (its last comment turn has no AGENT_FINISHED),
        and one whose turn is already due. Returns the RETRY id."""
        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            self._item_of(t, key)
            st = item_state(t, key)
            if st in ("done", "dropped", "blocked"):
                raise ItemRejected(f"item {key!r} is {st}: there is no comment turn to retry")
            if root_kind(t, key) is None:
                raise ItemRejected(f"item {key!r} does not wait for a person: it has no comment turns")
            runs = [r for r in pair_runs(t["entries"], item=key) if is_comment_run(r["started"])]
            if runs and runs[-1]["finished"] is None:
                raise ItemRejected(f"item {key!r}: a comment turn is running")
            if comment_due(t, key, default_role="*"):  # some role answers: which is the scheduler's concern
                raise ItemRejected(f"item {key!r}: a comment turn is already due")
            if not runs:
                raise ItemRejected(f"item {key!r} has no reply for a comment turn to answer")
            return [self._put(state, task, RETRY, author=author, item=key, comment=True,
                              summary=f"retry comment on {key}")]

        return self._write_items(task, build)[0]["id"]

    def set_task_settings(self, task: str, changes: Dict[str, Any], *, author: str = "human",
                          note: str = "", event: bool = True) -> Optional[str]:
        """Change ``task``'s settings file (core/settings.py) and tell the thread with one
        TASK_UPDATED event. ``changes`` maps a field to its new value; ``None`` removes it. Only
        what differs from the task as it runs now is written: when nothing does, nothing is
        written and None comes back. The board's lock covers both, so a replay never sees one
        without the other. ``event=False`` writes the file only (declaring a task already says it
        starts). Returns the event's id (None: nothing changed, or no event asked for)."""
        changes = check_changes(changes)
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                current = read_settings(self.project_dir, task)
                now = {"run": self.run_state(t), "max_cost_usd": t.get("max_cost_usd"),
                       "max_attempts": t.get("max_attempts"), "models": t.get("models") or {},
                       "director": t.get("director")}
                diff = {k: v for k, v in changes.items() if now.get(k) != v and not (v is None and now.get(k) in (None, {}))}
                if not diff:
                    return None
                write_settings(self.project_dir, task, merge_settings(current, diff))
                if not event:
                    return None
                fields: Dict[str, Any] = {"author": author, "changes": diff}
                if note:
                    fields["reason"] = note
                entry = self._event(state, task, TASK_UPDATED, **fields)
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @staticmethod
    def run_state(t: Dict[str, Any]) -> str:
        """Whether the task runs now: the settings file's ``run``, else the old mechanism (the
        ``auto`` tag runs it, an unreleased HOLD pauses it)."""
        if t.get("run"):
            return t["run"]
        if AUTO_TAG not in t.get("tags", ()):
            return RUN_IDLE
        return RUN_PAUSED if held(t) else RUN_RUNNING

    def block_item(
        self,
        task: str,
        key: str,
        reason: str,
        *,
        author: str = "agent",
        validate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> Optional[str]:
        """BLOCKED for item ``key``: a denying gate, or a run ending with ``report --blocked``.

        ``validate(task_state)`` runs first under the lock; False writes nothing and returns
        None. ItemRejected for an item that is done, dropped or already blocked. Returns the
        BLOCKED id."""
        reason = _require_summary(reason)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            self._item_of(t, key)  # ItemRejected for an unknown key; the table refuses an already-ended one
            return [self._put(state, task, BLOCKED, author=author, item=key, summary=reason)]

        writes = self._write_items(task, build, validate=validate)
        return writes[0]["id"] if writes else None

    @staticmethod
    def _close_spec(close: Union[None, str, Mapping[str, Any]],
                    summary: str) -> Optional[Tuple[str, str, Any]]:
        """(status, summary, learnings) of a director's ``close``: a status, or an object with
        ``status`` and optional ``summary`` (default: the report's) and ``learnings``."""
        if close is None:
            return None
        spec: Mapping[str, Any] = {"status": close} if isinstance(close, str) else close
        if not isinstance(spec, Mapping):
            raise ItemRejected(f"close must be a status or an object with a status, got {close!r}")
        st = str(spec.get("status") or "").upper()
        if st not in CLOSED:
            raise ItemRejected(f"close status must be one of {CLOSED}, got {spec.get('status')!r}")
        text = spec.get("summary")
        return st, (_require_summary(text) if text else summary), spec.get("learnings")

    def report_item(
        self,
        task: str,
        key: str,
        summary: str,
        *,
        roles: Mapping[str, RoleTraits],
        items: Optional[Iterable[Union[Item, Mapping[str, Any]]]] = None,
        drop: Optional[Sequence[str]] = None,
        retry: Optional[Sequence[str]] = None,
        close: Union[None, str, Mapping[str, Any]] = None,
        refs: Optional[List[str]] = None,
        author: str = "agent",
        before_write: Optional[Callable[[str], List[str]]] = None,
        form: Optional[Mapping[str, Any]] = None,
        next_: Any = None,
        templates: Optional[Mapping[str, Any]] = None,
        limits: ItemLimits = DEFAULT_ITEM_LIMITS,
        returns: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """End item ``key`` with a REPORT: its form is complete.

        ``returns`` is for the harness closing a role-less container (docs/design/work-item-forms.md
        §3.3): the ``{child_key: form}`` its branch returned, kept as the container's output.

        Every item with a role carries a form (docs/design/work-item-forms.md §3, §4): ``form``
        (field -> value) is validated against the item's schema (every required field missing is
        refused) and the REPORT keeps the completed form; ``next_`` (a key, a list or ``done``;
        empty on purpose is ``""``) overrides the creator's prefilled ``next``, which may be a
        {choice: next} mapping read against the form. The resolved ``next`` may name only siblings
        that were not run yet (or new ones, from ``items``), and ``done`` only when the creator's
        ``next`` has it. In the same append every ``staged`` sibling it names becomes ``open``
        (write-time activation) and ``items`` may be new siblings of any role, staged until some
        ``next`` names them.

        A director's REPORT (its role has ``directs`` set) must carry ``items``, ``retry`` or
        ``close``, and in the same append the engine writes: a DROP of ``drop`` and of every blocked
        item not in ``retry``, each with its dependants; a RETRY per key in ``retry``; the new
        ITEMs, with ``approve`` set from the task's ``approve`` setting; and RESOLVE_TASK for
        ``close`` (a status, or ``{"status", "summary", "learnings"}``). Learnings are pushed to
        memory after the append, as resolve_task does. ItemRejected, writing nothing, when any rule
        is broken. ``before_write(id)`` may attach files: it gets the REPORT id and returns refs.
        Returns the REPORT id."""
        summary = _require_summary(summary)
        batch = self._as_items(items)
        drop_keys = self._keys(drop, "drop")
        retry_keys = self._keys(retry, "retry")
        closing = self._close_spec(close, summary)
        pushed: List[Dict[str, Any]] = []

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            item = self._item_of(t, key)
            st = item_state(t, key)
            if st in ("done", "dropped"):
                raise ItemRejected(f"item {key!r} is already {st}")
            if st == "staged":
                raise ItemRejected(f"item {key!r} is staged: no next has activated it yet")
            traits = roles.get(item.role) if item.role else RoleTraits()
            if traits is None:
                raise ItemRejected(f"item {key!r} has unknown role {item.role!r}")
            directs = bool(traits.directs)
            has_next = next_ is not None or item.next is not None
            enveloped = (item.role is not None or has_next or form is not None
                         or bool(item.template) or bool(item.form))
            drop_names: List[str] = []
            if not directs:
                if drop_keys or retry_keys or closing or (batch and not has_next):
                    raise ItemRejected(
                        f"item {key!r} has role {item.role!r}, which does not direct: its report may not "
                        f"carry items, drop, retry or close")
            else:
                drop_names = self._check_director_report(t, item, batch, drop_keys, retry_keys, closing, roles)

            formd: Optional[Dict[str, Any]] = None
            nxt: Optional[List[str]] = None
            activates: List[str] = []
            batch_ = list(batch)
            if enveloped:
                formd, nxt, activates, batch_ = self._check_envelope(
                    t, item, batch, form, next_, summary, templates, directs)

            eid = self._next_id(state, task, MSG)
            extra = before_write(eid) if before_write else []
            fields: Dict[str, Any] = {
                "author": author, "item": key, "summary": summary,
                "refs": list(refs or []) + [r for r in (extra or []) if r not in (refs or [])],
            }
            if returns is not None:
                fields["returns"] = dict(returns)
            if batch:
                fields["items"] = [it.key for it in batch]
            if drop_keys:
                fields["drop"] = drop_keys
            if retry_keys:
                fields["retry"] = retry_keys
            if closing:
                fields["close"] = closing[0]
            if enveloped:
                if not directs or has_next or nxt is not None:
                    fields["next"] = nxt
                if formd is not None:
                    fields["form"] = formd
                if activates:
                    fields["activates"] = activates
            report = self._put(state, task, REPORT, **fields)
            writes = [report]
            if drop_names:
                reason = f"dropped by the report of {key}"
                writes.append(self._put(state, task, DROP, author=author, keys=drop_names,
                                        summary=reason))
            for k in retry_keys:
                writes.append(self._put(state, task, RETRY, author=author, item=k, summary=f"retry {k}"))
            if batch:
                mode = t.get("approve") or "none"
                gated = []
                for it in batch_:
                    it = replace(it, by=key, under=report["id"])
                    if it.role != HUMAN_ROLE and (mode == "all" or (
                            mode == "writes" and roles.get(it.role, RoleTraits()).writes)):
                        gated += mount_approval(it)
                    else:
                        gated.append(it)
                # Against the board as it is after the DROP: an item may not wait on a key dropped here.
                creator = item if enveloped and not directs else None
                for it in validate_add(t, gated, roles=roles, from_handler=False, limits=limits,
                                       creator=creator, templates=templates):
                    writes.append(self._put_item(state, task, it, author))
            if closing:
                # a task that closes drops the staged branch items nothing activated (work-item-forms.md §3.2)
                left = [k for k, v in folded(t).items() if stored_state(v) == STAGED and k not in activates]
                left += [w["key"] for w in writes if w.get("action") == ITEM and w.get("staged")
                         and w["key"] not in (nxt or ())]
                left = [k for k in dict.fromkeys(left) if k not in drop_names]
                if left:
                    writes.append(self._put(state, task, DROP, author=author, keys=left,
                                            summary="never activated: the task closes"))
                status, text, learnings = closing
                rid = self._next_id(state, task, MSG)
                pushed[:] = self._plan_learnings(f"{task}:{rid}", learnings, author=author)
                lids = [p["id"] for p in pushed]
                res = new_record(MSG, "RESOLVE_TASK", rid, task, author=author, status=status,
                                 chosen_idea_id=None, summary=text, refs=[report["id"]] + lids,
                                 learning_ids=lids, **({"learnings": pushed} if pushed else {}))
                self._apply(state, res)
                writes.append(res)
            return writes

        eid = self._write_items(task, build)[0]["id"]
        self._push_planned_learnings(pushed, task_id=task)
        return eid

    @staticmethod
    def _check_envelope(t: Dict[str, Any], item: Item, batch: List[Item], form: Optional[Mapping[str, Any]],
                        explicit_next: Any, summary: str, templates: Optional[Mapping[str, Any]],
                        directs: bool) -> Tuple[Optional[Dict[str, Any]], Optional[List[str]], List[str], List[Item]]:
        """The form and ``next`` of a report (see ``report_item``): ``(completed form or None, resolved
        next or None, staged siblings to activate, the batch with its parent and staging set)``.
        ItemRejected when the form breaks its schema or ``next`` is not allowed."""
        key = item.key
        schema = item_schema(item, templates)
        if schema is None and item.role is not None:
            base = default_template_for(item.role, templates)
            if base is not None:
                schema = base.fields
        formd: Optional[Dict[str, Any]] = None
        if schema is not None:
            filler = "person" if item.role == HUMAN_ROLE else "agent"
            values = dict(form or {})
            try:
                formd, _warnings = validate_form(schema, values, filler=filler)
            except FormRejected as e:
                raise ItemRejected(f"item {key!r}: form refused: {e}")
        elif item.role is not None or form:
            raise ItemRejected(f"item {key!r} has no form to fill")
        try:
            resolved = resolve_next_value(item.next, formd or dict(form or {}), explicit_next)
        except ValueError as e:
            raise ItemRejected(f"item {key!r}: {e}")
        nxt = list(resolved) if resolved else None
        board = items_of(t["entries"])
        states = {k: stored_state(v) for k, v in folded(t).items()}
        if directs:
            out = list(batch)
        else:
            # new siblings of the report: they live in the reporter's container
            out = []
            for it in batch:
                if it.parent not in (None, item.parent):
                    raise ItemRejected(f"item {it.key!r} must be a sibling of {key!r} (parent {item.parent!r}), "
                                       f"not under {it.parent!r}")
                out.append(replace(it, parent=item.parent))
        batch_keys = {it.key for it in out}
        activates: List[str] = []
        may_done = DONE_KEY in next_targets(item.next)
        for tgt in nxt or ():
            if tgt == DONE_KEY:
                if not may_done:
                    raise ItemRejected(f"item {key!r}: next done is the creator's to prefill; "
                                       f"this item's next does not have it")
                continue
            if tgt == key:
                raise ItemRejected(f"item {key!r} cannot have itself as next")
            if tgt in batch_keys:
                continue
            other = board.get(tgt)
            if other is None:
                raise ItemRejected(f"item {key!r}: next {tgt!r} is no item of the task")
            if other.parent != item.parent:
                raise ItemRejected(f"item {key!r}: next {tgt!r} is not a sibling "
                                   f"(parent {other.parent!r}, not {item.parent!r})")
            if states.get(tgt) == STAGED:
                activates.append(tgt)
            elif states.get(tgt) != OPEN:
                raise ItemRejected(f"item {key!r}: next {tgt!r} is already {states.get(tgt)}: next only points forward")
        if not directs:  # new siblings wait staged until some next names them
            out = [replace(it, staged=it.key not in (nxt or ())) for it in out]
        return formd, nxt, activates, out

    def yield_items(
        self,
        task: str,
        key: str,
        children: Iterable[Union[Item, Mapping[str, Any]]],
        *,
        roles: Mapping[str, RoleTraits],
        summary: Optional[str] = None,
        author: str = "agent",
        limits: ItemLimits = DEFAULT_ITEM_LIMITS,
        templates: Optional[Mapping[str, Any]] = None,
    ) -> List[str]:
        """Item ``key`` hands ``children`` to the harness and waits for them (docs/design/work-item-forms.md
        §3.3). One append: a YIELD of ``key`` (``yields`` + 1), then the children as ITEMs under ``key``,
        ``open`` at once with ``next`` ``done`` unless the child says otherwise. ``key`` stays where it is
        (it is not ready, with no state change, while an activated child is not done or dropped, and ready
        again, with the same session, when the last one settles). ItemRejected, writing nothing, when ``key``
        is not open or running, has yielded ``limits.yields`` times, or the children break
        ``validate_add`` (siblings of one another only, depth, ``limits.yield_children``, ...).
        Returns the child keys."""
        batch = self._as_items(children)
        if not batch:
            raise ItemRejected("a yield needs at least one child item")

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            item = self._item_of(t, key)
            cur = folded(t)[key]
            st = stored_state(cur)
            if st not in (OPEN, RUNNING):
                raise ItemRejected(f"item {key!r} is {st}: only an open or running item may yield")
            if int(cur.get("yields") or 0) >= limits.yields:
                raise ItemRejected(f"item {key!r} already yielded {limits.yields} times (max_yields)")
            if len(batch) > limits.yield_children:
                raise ItemRejected(f"one yield creates at most {limits.yield_children} items")
            kids: List[Item] = []
            for it in batch:
                if it.parent not in (None, key):
                    raise ItemRejected(f"item {it.key!r}: the children of a yield are under {key!r}, not {it.parent!r}")
                kids.append(replace(it, parent=key, next=DONE_KEY if it.next is None else it.next,
                                    by=key))
            new = validate_add(t, kids, roles=roles, from_handler=False, limits=limits, creator=item,
                               yielding=True, templates=templates)
            if not new:
                raise ItemRejected(f"the children of {key!r} are all on the board already")
            writes = [self._put(state, task, YIELD, author=author, item=key,
                                children=[it.key for it in new],
                                summary=summary or f"{key} yields {', '.join(it.key for it in new)}")]
            for it in new:
                writes.append(self._put_item(state, task, it, author))
            return writes

        return [e["key"] for e in self._write_items(task, build) if e.get("action") == ITEM]

    @staticmethod
    def _check_director_report(t: Dict[str, Any], item: Item, batch: List[Item], drop: List[str],
                               retry: List[str], closing: Optional[Tuple[str, str, Any]],
                               roles: Mapping[str, RoleTraits]) -> List[str]:
        """The rules of a director's REPORT (docs/design/work-items.md, Director output).
        Returns the keys its DROP names: ``drop`` and every blocked item not in ``retry``,
        with their dependants."""
        key = item.key
        if not (batch or retry or closing):
            raise ItemRejected(f"the report of director item {key!r} must carry items, retry or close")
        if item.final and not closing:
            raise ItemRejected(f"item {key!r} is final: its report must close the task")
        if closing and (batch or retry):
            raise ItemRejected("a report that closes the task may not add or retry items")
        for it in batch:
            traits = roles.get(it.role)
            if traits is not None and traits.directs:
                raise ItemRejected(f"item {it.key!r}: a director may not emit an item with director role "
                                   f"{it.role!r}; the task handler adds the next director when the task is idle")
        states = {k: item_state(t, k) for k in items_of(t["entries"])}
        for k in retry:
            if k not in states:
                raise ItemRejected(f"retry: task has no item {k!r}")
            if states[k] != "blocked":
                raise ItemRejected(f"retry: item {k!r} is {states[k]}, not blocked")
        for k in drop:
            if k not in states:
                raise ItemRejected(f"drop: task has no item {k!r}")
            if states[k] == "done":
                raise ItemRejected(f"drop: item {k!r} is done and cannot be dropped")
            if k == key:
                raise ItemRejected(f"drop: item {k!r} is the item reporting")
        both = [k for k in retry if k in drop]
        if both:
            raise ItemRejected(f"item(s) {', '.join(both)} both retried and dropped")
        blocked = [k for k, s in states.items() if s == "blocked" and k != key and k not in retry]
        names = BlackboardMixin._drop_set(t, blocked + drop)
        clash = [k for k in names if k in retry or k == key]
        if clash:
            raise ItemRejected(f"item(s) {', '.join(clash)} depend on an item this report drops; retry "
                               f"that item too, or drop them as well")
        return names

    # -- agent runs (AGENT_STARTED / AGENT_FINISHED events, see blast/core/runs.py) ------

    def claim_run(
        self,
        task: str,
        role: str,
        launch: Callable[[Dict[str, Any], Dict[str, Dict[str, Any]]], Optional[Dict[str, Any]]],
        *,
        timeout: float,
        author: str = "agent",
        cwd: Optional[str] = None,
        validate: Callable[[Dict[str, Any]], bool],
        model: Optional[str] = None,
        item: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Validate and claim a scheduled run in one board transaction.

        For a work item (``item``), AGENT_STARTED carries the item key; the item must exist
        on the open task and not be done, dropped or blocked.
        The launcher runs under the board lock after validation; a process it creates
        cannot write to the board until its records are durable.
        """
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                t = state["tasks"].get(task)
                if t is None:
                    raise ValueError(f"unknown task {task!r}")
                if not validate(t):
                    return None

                if item is not None:
                    if t["status"] != "EXPLORING":
                        raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                    st = item_state(t, self._item_of(t, item).key)
                    if st in ("done", "dropped", "blocked"):
                        raise ItemRejected(f"item {item!r} is {st}")
                fields = launch(t, {task: t})
                if fields is None:
                    return None
                run_fields: Dict[str, Any] = {"role": role, "author": author, "cwd": cwd,
                                              "timeout": float(timeout), "host": socket.gethostname(), **fields}
                if item is not None:
                    run_fields["item"] = item
                run_fields["timestamp"] = time.time()
                entry = self._event(state, task, AGENT_STARTED, **run_fields)
                self._commit_run(f, state, task, entry)
                return entry
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def start_run(
        self,
        task: str,
        role: str,
        launch: Callable[[Dict[str, Any], Dict[str, Dict[str, Any]]], Optional[Dict[str, Any]]],
        *,
        timeout: float,
        author: str = "agent",
        cwd: Optional[str] = None,
        now: Optional[float] = None,
        item: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Start the externally assigned process and record its AGENT_STARTED event.

        Scheduling and concurrency limits belong to the caller, not the board. The
        caller may inspect ``task_state`` in ``launch`` (it gets ``{task: state}`` only)
        to revalidate its assignment. Under the board's LOCK_EX this method invokes the
        launcher, then appends AGENT_STARTED. The lock serializes the start record with
        all other board writes; writes from the new process wait until that record is
        on disk. A None result from the launcher means no process was started and no
        entry is written. ``item`` is written on AGENT_STARTED as the run's work item key
        (not validated here).
        """
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                t = state["tasks"].get(task)
                if t is None:
                    raise ValueError(f"unknown task {task!r}")
                now = time.time() if now is None else now

                fields = launch(t, {task: t})
                if fields is None:
                    return None
                run_fields: Dict[str, Any] = {"role": role, "author": author, "cwd": cwd,
                                              "timeout": float(timeout), "host": socket.gethostname(), **fields}
                if item is not None:
                    run_fields["item"] = item
                run_fields["timestamp"] = now
                entry = self._event(state, task, AGENT_STARTED, **run_fields)
                self._commit_run(f, state, task, entry)
                return entry
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def finish_run(
        self,
        task: str,
        started: str,
        outcome: str,
        *,
        session_id: Optional[str] = None,
        cost_usd: Optional[float] = None,
        data: Optional[Dict[str, Any]] = None,
        author: Optional[str] = None,
    ) -> str:
        """Append AGENT_FINISHED for the run whose AGENT_STARTED event id is ``started``.

        Idempotent: if the run already has a finish, its event id is returned and nothing
        is written. Works on closed tasks too, since a run may resolve its own task.
        """
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}, got {outcome!r}")
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                t = state["tasks"].get(task)
                if t is None:
                    raise ValueError(f"unknown task {task!r}")
                run = next((r for r in pair_runs(t["entries"]) if r["started"].get("id") == started), None)
                if run is None:
                    raise ValueError(f"no {AGENT_STARTED} {started!r} on task {task!r}")
                if run["finished"] is not None:
                    return run["finished"]["id"]
                s = run["started"]
                fields: Dict[str, Any] = {
                    "started": started,
                    "role": s.get("role"),
                    "author": author or s.get("author"),
                    "session_id": session_id or s.get("session_id"),
                    "outcome": outcome,
                }
                if cost_usd is not None:
                    fields["cost_usd"] = cost_usd
                if data:
                    fields["data"] = data
                entry = self._event(state, task, AGENT_FINISHED, **fields)
                self._commit_run(f, state, task, entry, s)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def _replay(self, task: str) -> Optional[Dict[str, Any]]:
        """One task's board replayed under LOCK_SH; None when it has no board file."""
        try:
            f = open(self.board_file(task), "r", encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return None
        with f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                return self._load_blackboard(f, task)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def get_blackboard_state(self, task: Optional[str] = None) -> Dict[str, Any]:
        """Replay one task's board and return that task's state, or, with no task, every
        ``tasks/*/board.jsonl`` of the project folded into one {"tasks", "entries", "ideas"}.
        Each board is read under its own shared lock, one at a time."""
        if task is not None:
            state = self._replay(task)
            if state is None or task not in state["tasks"]:
                raise KeyError(f"unknown task {task!r}")
            return state["tasks"][task]
        out: Dict[str, Any] = {"tasks": {}, "entries": {}, "ideas": {}}
        for tid in self.task_ids():
            state = self._replay(tid)
            if state is not None:
                for k in out:
                    out[k].update(state[k])
        return out
