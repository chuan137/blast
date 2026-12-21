"""Blackboard subsystem for blast.

Handles working memory: tasks, work items, checkpoints, and agent runs.
"""
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import socket
import time
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import (IO, Any, Callable, ContextManager, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple,
                    TypedDict, Union)

from . import delegation, flow_ir, gittree, report_commit, run_context, telemetry, transfer
from .projects import Project, project_form_defaults
from .runs import OUTCOMES, claim_digest, item_base_tree, pair_runs
from .common import (
    AGENT_FINISHED,
    AGENT_STARTED,
    EVENT,
    ITEM_UPDATED,
    MSG,
    batch_lines,
    TASK_APPROVE_MODES,
    TASK_CREATED,
    TASK_CREATED_OPTIONAL,
    TASK_PREFIX,
    TASK_UPDATED,
    LINK_TYPES,
    REPORT_SUMMARY_MAX_CHARS,
    SUMMARY_MAX_CHARS,
    apply_task_changes,
    file_ref,
    merge_refs,
    parse_ref,
    summary_of,
    summary_text,
    summary_title,
    validate_constraints,
    validate_goal,
    validate_refs,
    validate_summary,
    validate_title,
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
)
from .config import new_task_max_cost
from .settings import RUN_CLOSED, RUN_DRAFT, RUN_PAUSED, RUN_RUNNING, apply_settings, check_changes, merge_settings, read_settings, write_settings
from .items import (
    AUTO_TAG,
    BLOCKED,
    CLOSED,
    DELEGATE,
    bind_form,
    halts,
    is_guide_item,
    is_planned_item,
    open_reply,
    DEFAULT_HARNESS_AUTHOR,
    DROP,
    HUMAN_REPLY,
    HUMAN_ROLE,
    ITEM,
    REPORT,
    RETRY,
    YIELD,
    Item,
    ItemLimits,
    ItemRejected,
    RoleTraits,
    comment_due,
    is_comment_run,
    waits_how,
    dependants,
    unreachable_staged,
    fold,
    folded,
    DIRECTOR_ROLES,
    directors_of,
    director_trigger,
    consecutive_auto_wakes,
    WAKE,
    item_schema,
    report_schema,
    next_targets,
    depth_of,
    item_changes,
    item_state,
    items_of,
    is_director_item,
    is_container,
    report_origin,
    is_directed_task,
    stored_state,
    unpatched,
    validate_add,
    GATE_ENDED,
    flow_bindings,
    flow_controlled,
    flow_gates,
    retry_set,
    diff_patches,
    diff_versions,
    patch_path,
    step_gits,
    turns_after,
    withdrawn_paths,
    flow_next,
    gate_drop,
    gate_of,
)
from .items import board as items_board
from .items import DEFAULT_LIMITS as DEFAULT_ITEM_LIMITS
from .items import BLOCKED_STATE, DONE as DONE_KEY, DROPPED, OPEN, RUNNING, STAGED
from .ref_header import SUMMARY_CHARS, ref_header
from .forms import (LONG_TEXT_CHARS, ROLE, Field, FormRejected, FormSpec, checklist_complete, checklist_summary,
                    core_values, file_value, resolve_next_value, text_too_long, todo_fields, validate_form)

log = logging.getLogger(__name__)

# A message that says something carries a structured ``summary``: ``{"title": one line, "points": [...]}``
# (docs/design/work-item-forms.md §4). Anything longer than the cap belongs in an attached refs/ file.
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
Summary = Union[str, Mapping[str, Any]]


_ITEM_TOKEN = re.compile(r"(?<![\w@])@([A-Za-z0-9][\w.@-]*)")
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


def _require_summary(summary: Optional[Summary]) -> Dict[str, Any]:
    """A summary to write: a ``{"title", "points"}`` object validated as it is, or the code's own text
    split into one (``summary_of``: line 1 the title, the other lines points)."""
    if isinstance(summary, Mapping):
        return validate_summary(summary)
    text = (summary or "").strip()
    if not text:
        raise ValueError("summary is required: a one-line title, and points for the details")
    return validate_summary(summary_of(text))


def _require_reason(reason: Optional[str]) -> str:
    """An event's ``reason``: plain text, at most SUMMARY_MAX_CHARS."""
    text = (reason or "").strip()
    if len(text) > SUMMARY_MAX_CHARS:
        raise ValueError(f"reason is {len(text)} chars (max {SUMMARY_MAX_CHARS})")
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
        return text
    if act == TASK_UPDATED:
        changes = rec.get("changes") or {}
        text = "updated: " + ", ".join(_fmt_change(k, v) for k, v in changes.items())
        return text + (f" ({rec['reason']})" if rec.get("reason") else "")
    if act == AGENT_STARTED:
        if rec.get("external"):
            return f"{rec['author']} claimed item {rec['item']} as {rec['role']}"
        text = f"{rec.get('role')} run started (pid {rec.get('pid')}"
        text += f", item {rec['item']}" if rec.get("item") else ""
        return text + (f", {rec['model']}" if rec.get("model") else "") + ")"
    if act == "CLAIM_RENEWED":
        return f"renewed claim {rec['started']} until {rec['expires_at']}"
    if act == AGENT_FINISHED:
        text = f"{rec.get('role')} run {rec.get('started')} finished: {rec.get('outcome')}"
        cost = rec.get("cost_usd")
        return text + (f" (${cost:.4f})" if isinstance(cost, (int, float)) and not isinstance(cost, bool) else "")
    if act == ITEM_UPDATED:
        return f"item {rec.get('item')}: " + ", ".join(_fmt_change(k, v) for k, v in (rec.get("changes") or {}).items())
    return str(act or "")


def entry_text(rec: Dict[str, Any]) -> str:
    """The record's full text: a message's ``summary`` (its title, then its points as a list), an ITEM's
    headline, or an event's one-line description."""
    if rec.get("kind") == EVENT:
        return event_text(rec)
    if rec.get("action") == "ITEM":
        return Item.from_record(rec).title
    return summary_text(rec.get("summary"))


def headline(text: Any) -> str:
    """A summary's title; for text, its first line, or its first sentence when it is a single line."""
    if isinstance(text, Mapping):
        return summary_title(text)
    text = (text or "").strip()
    first = text.split("\n", 1)[0].strip().lstrip("#").strip()
    m = _SENTENCE_END.search(first)
    return first[: m.end()] if m and "\n" not in text else first


class Task(TypedDict):
    """A task as _load_blackboard derives it from the task's board.jsonl.

    ``entries`` is the task's record stream in board order, messages and events alike:
    every other field is derived from it. ``messages`` and ``events`` split it by kind.
    Turn accounting and agent prompts read ``messages`` only; run and step bookkeeping
    read ``entries`` (see items.item_state, runs.pair_runs). Metadata (title, goal,
    constraints, refs, tags, max_cost_usd) is replayed from TASK_CREATED and
    TASK_UPDATED events; ``run`` and ``outcome`` come from the task's settings file only."""
    task: str  # the task id
    number: Optional[int]
    created_id: Optional[str]  # its TASK_CREATED event
    title: str
    goal: str
    constraints: List[str]
    refs: List[Dict[str, str]]  # typed source refs of TASK_CREATED (projects.md §4.8)
    summary: Optional[Dict[str, Any]]  # TASK_CREATED's optional {"title", "points"}
    tags: List[str]
    run: str  # draft | running | paused | closed: the settings file's state (core/settings.py)
    outcome: Optional[str]  # RESOLVED | ABANDONED | BUDGET_LIMITED while ``run`` is closed, else None
    approve: str  # none | writes | all: which director items wait for a person
    flow: Optional[str]  # the registered flow the task runs; None for a task whose items are added by a planner or a person
    worktree: bool  # its items run in <root>/.worktrees/<task> (blast.harness.worktree)
    max_cost_usd: Optional[float]  # tasks that run items (see declare_task)
    conclusion: Optional[str]  # from the latest RESOLVE_TASK: its summary as text (entry_text)
    learning_ids: List[str]
    resolve_count: int
    entries: List[Dict[str, Any]]
    messages: List[Dict[str, Any]]
    events: List[Dict[str, Any]]
    # Item state (ITEM_UPDATED events, docs/design/item-state.md), in board order. Kept out of
    # ``entries`` and ``events``: they say where an item is, not what happened, and no reader of the
    # record stream looks at them. ``items.fold(entries + patches)`` gives the items they add up to.
    patches: List[Dict[str, Any]]
    latest_checkpoint: Optional[Dict[str, Any]]
    chosen_idea_id: Optional[str]


def mount_approval(it: Item) -> List[Item]:
    """``it`` held back for a person (the task's ``approve`` setting; docs/design/work-item-forms.md §3.4):
    the item itself, staged, and the ``human`` approval item ``approve-<key>`` beside it, which waits for
    what ``it`` waits for and whose ``next`` is ``{yes: <it>, no: empty}``. Answering ``yes`` activates
    ``it``; ``no`` leaves the route without a successor, which wakes the planner."""
    ask = Item(key=f"approve-{it.key}", input_prompt=f"Approve {it.key}: {it.title}", role=HUMAN_ROLE,
               after=it.after, parent=it.parent, by=it.by, under=it.under, group=it.group,
               next={"yes": it.key, "no": None},
               output_form=flow_ir.approval_form(it.key))
    return [replace(it, staged=True), ask]


def _as_next(chosen: Any) -> Optional[List[str]]:
    """A stored ``next_chosen`` as a REPORT writes it."""
    if not chosen:
        return None
    return [chosen] if isinstance(chosen, str) else list(chosen)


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

    def task_fleet_snapshot(self, task: str) -> Optional[Tuple[Any, str]]:
        """The immutable resolved fleet for ``task``, or None before its first agent run."""
        from .fleet import fleet_from_snapshot

        path = self.task_dir(task) / "fleet.json"
        if not path.exists():
            return None
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"{path}: cannot read task fleet snapshot: {exc}") from exc
        try:
            return fleet_from_snapshot(snapshot)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{path}: invalid task fleet snapshot: {exc}") from exc

    def pin_task_fleet(self, task: str, fleet: Any) -> Tuple[Any, str]:
        """Persist the task's resolved fleet once, returning the pinned fleet and digest."""
        from .fleet import fleet_from_snapshot, make_fleet_snapshot

        task_dir = self.task_dir(task)
        path = task_dir / "fleet.json"
        lock_path = task_dir / "fleet.lock"
        task_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                existing = self.task_fleet_snapshot(task)
                if existing is not None:
                    return existing
                snapshot = make_fleet_snapshot(fleet)
                temporary = task_dir / "fleet.json.tmp"
                temporary.write_text(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                                     encoding="utf-8")
                temporary.rename(path)
                return fleet_from_snapshot(snapshot)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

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
    def _commit_many(cls, f: IO[str], state: Dict[str, Any], entries: List[Dict[str, Any]],
                     batch: Optional[str] = None) -> None:
        """Append several records in one locked write; with ``batch`` (its id), as one atomic batch."""
        lines = [cls._compact(state, e) for e in entries]
        write_locked_many(f, batch_lines(batch, lines) if batch else lines)

    @staticmethod
    def _new_task_state(rec: Dict[str, Any]) -> Dict[str, Any]:
        tid = rec["task"]
        return {
            "task": tid,
            "created_id": rec.get("id"),
            "title": rec.get("title", tid),
            "goal": rec.get("goal") or "",
            "constraints": list(rec.get("constraints") or []),
            "refs": list(rec.get("refs") or []),
            "summary": rec.get("summary"),  # what a carried task says is done and pending, or None
            "tags": list(rec.get("tags") or []),
            "links": [],
            "approve": rec.get("approve") or TASK_CREATED_OPTIONAL[TASK_CREATED]["approve"],
            "flow": rec.get("flow") or TASK_CREATED_OPTIONAL[TASK_CREATED]["flow"],
            "worktree": bool(rec.get("worktree", TASK_CREATED_OPTIONAL[TASK_CREATED]["worktree"])),
            "run": RUN_DRAFT,  # the settings file decides (apply_settings)
            "outcome": None,
            "max_cost_usd": None,  # the settings file's (apply_settings)
            "max_attempts": None,  # the file's: runs per item, over each item's own
            "director": None,  # set by the settings file: "planner" | "chair" directs the task
            "models": {},  # the file's: role -> model, under an item's own
            "merge": None,  # set by TASK_UPDATED: {"commit", "from", "base", "branch"} once the branch is merged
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
        values replace the old ones."""
        if rec.get("action") != TASK_UPDATED:
            return
        apply_task_changes(t, rec.get("changes") or {})

    @staticmethod
    def _fold_message(t: Dict[str, Any], rec: Dict[str, Any]) -> None:
        """Apply a message to task state ``t``: the latest checkpoint and the conclusion (the state
        itself, ``run`` and ``outcome``, is the settings file's)."""
        action = rec.get("action")
        if action == "CHECKPOINT":
            t["latest_checkpoint"] = rec
        elif action == "RESOLVE_TASK":
            t["conclusion"] = entry_text(rec)
            t["chosen_idea_id"] = rec.get("chosen_idea_id")
            t["learning_ids"] = list(rec.get("learning_ids") or [])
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
                self._fold_message(t, rec)

        for tid, records in stream.items():  # a batch a crash tore: the message is there, its patch is not
            for rec, key, _ in unpatched(records):
                log.warning("%s: %s %s changed item %r but its %s is missing", f.name,
                            rec.get("action"), rec.get("id"), key, ITEM_UPDATED)
        for tid, t in tasks.items():
            apply_settings(t, read_settings(self.project_dir, tid, director_roles=self._director_roles()))  # the file wins over the board
            t["number"] = task_number(tid)
        return {
            "tasks": tasks,
            "entries": by_id,  # record id -> record, messages and events
        }

    def declare_task(
        self,
        task: Optional[str],
        title: str,
        goal: str = "",
        constraints: Optional[List[str]] = None,
        author: str = "agent",
        summary: Optional[Summary] = None,
        refs: Optional[List[Mapping[str, str]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        exist_ok: bool = False,
        tags: Optional[List[str]] = None,
        auto: bool = False,
        director: Optional[str] = None,
        max_cost_usd: Optional[float] = None,
        approve: str = "none",
        flow: Optional[str] = None,
        worktree: bool = False,
        via: Optional[str] = None,
        run: Optional[str] = None,
        items: Iterable[Union[Item, Mapping[str, Any]]] = (),
        roles: Optional[Mapping[str, RoleTraits]] = None,
    ) -> str:
        """Initialize an exploration task. Task declaration is a bookend and does
        not consume a numbered turn. Rejects duplicates unless exist_ok=True (R4).

        ``task=None`` takes the project's next task number (t1, t2, ...) under the lock.
        Writes a TASK_CREATED event and returns its id (``tN#1`` for a new task).

        A task starts ``run: draft`` (its settings file): nothing runs until it is started
        (docs/design/interactive-planner.md §3.1). ``run="running"`` starts it at once: the scheduler
        runs the items added to it. ``auto=True`` is the legacy spelling of ``run="running"``: there is no
        ``auto`` setting, a running task with a director (``director`` other than "none") has its planner
        on duty (``is_directed_task``). ``director="none"`` records a person-directed task (``bb add --new``).
        A running or flow task gets ``max_cost_usd`` (default ``new_task_max_cost``) as its spend cap,
        and so does a draft that names a cap; ``max_cost_usd`` may be given for any task.

        ``approve`` (none | writes | all) says which items a
        director emits wait for a person's approval (docs/design/work-items.md). A flow task
        names the registered flow it runs in ``flow``; there is no task kind. Whether
        the flow is registered is checked by the caller that can see the registry (the CLI), and
        again by the task handler.

        ``worktree=True`` runs every item of the task in its own git worktree,
        ``<root>/.worktrees/<task>`` on branch ``blast/<task>`` (``blast.harness.worktree``); the
        board stores only the flag.

        ``via`` names who typed the task for ``author`` (an agent session writing a person's words);
        it is stored only when given.

        ``items`` (with ``roles``) are the task's first items, published whole with it. They are
        validated once, before a task number is claimed: ItemRejected leaves no task."""
        if run is None:
            run = RUN_RUNNING if auto else RUN_DRAFT
        if run not in (RUN_DRAFT, RUN_RUNNING):
            raise ValueError(f"a task is declared draft or running, got run={run!r}")
        if auto and run != RUN_RUNNING:
            raise ValueError("an auto task is declared running")
        allowed_directors = (*self._director_roles(), "none")
        if director is not None and director not in allowed_directors:
            raise ValueError(f"director must be one of {', '.join(allowed_directors)}, got {director!r}")
        if flow is not None and (not isinstance(flow, str) or not flow.strip() or any(c.isspace() for c in flow)):
            raise ValueError(f"flow must be a flow name without spaces, got {flow!r}")
        if approve not in TASK_APPROVE_MODES:
            raise ValueError(f"approve must be one of {TASK_APPROVE_MODES}, got {approve!r}")
        if max_cost_usd is not None and (isinstance(max_cost_usd, bool) or not isinstance(max_cost_usd, (int, float))
                                         or max_cost_usd <= 0):
            raise ValueError("max_cost_usd must be a positive number")
        title = validate_title(title, "the task title")
        goal = validate_goal(goal)
        constraints = validate_constraints(constraints)
        checked_summary = _require_summary(summary) if summary else None
        checked_refs = validate_refs(refs) if refs else None
        tags = [g for g in normalize_tags(tags) if g != AUTO_TAG]  # running is a setting, not a tag
        batch = self._as_items(items)
        first = validate_add({}, batch, roles=roles or {}, templates=self.task_templates(None),
                             form_defaults=self.form_defaults()) if batch else []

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

        # With first items the board is written aside and linked into place whole: a torn append would
        # leave a task without them. A link only creates a board, it never replaces one.
        board = self.board_file(task)
        staged = board.with_name(board.name + ".tmp")
        with (open(staged, "w+", encoding="utf-8") if first else self._open_board(task)) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                eid = next_record_id(task_label(task), [], EVENT)
                if eid in state["entries"]:
                    raise ValueError(f"record id {eid!r} already exists")
                fields: Dict[str, Any] = {
                    "author": author,
                    "title": title,
                    "goal": goal or "",
                    "constraints": list(constraints or []),
                    "tags": tags,
                    "approve": approve,
                }
                if flow is not None:
                    fields["flow"] = flow
                if worktree:
                    fields["worktree"] = True
                if via:
                    fields["via"] = via
                if checked_summary:
                    fields["summary"] = checked_summary
                if checked_refs:
                    fields["refs"] = checked_refs
                if metadata:
                    fields["metadata"] = metadata
                # A task that runs items is capped: running tasks and flow tasks (a draft runs later).
                if run != RUN_DRAFT or max_cost_usd is not None or flow is not None:
                    fields["max_cost_usd"] = float(max_cost_usd if max_cost_usd is not None
                                                  else new_task_max_cost(self.root))
                # The starting settings are copied onto the record, written first; then the file.
                start: Dict[str, Any] = {"run": run}
                if director is not None:
                    start["director"] = director
                if "max_cost_usd" in fields:
                    start["max_cost_usd"] = fields["max_cost_usd"]
                fields["run"] = start["run"]
                if director is not None:
                    fields["director"] = director
                entry = new_record(EVENT, TASK_CREATED, eid, task, **fields)
                d_roles = self._director_roles()
                settings = merge_settings(read_settings(self.project_dir, task, director_roles=d_roles), start)
                if first:
                    t = state["tasks"][task] = self._new_task_state(entry)
                    apply_settings(t, settings)
                    self._apply(state, entry)
                    writes = [self._put_item(state, task, it, author) for it in first]
                    self._commit_many(f, state, [entry] + self._item_effects(state, task, writes))
                else:
                    self._commit(f, state, entry)
                write_settings(self.project_dir, task, settings, director_roles=d_roles)
                if first:
                    os.link(staged, board)  # published after its settings
                    staged.unlink()
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def record_merge(self, task: str, commit: str, *, base: str = "", branch: str = "",
                     from_sha: str = "", author: str = "harness") -> Optional[str]:
        """Record the commit that merged ``task``'s branch (a TASK_UPDATED event with ``merge``),
        so its diff stays readable from git after the worktree is gone. A merge with a new commit
        replaces the recorded one; the same commit again writes nothing (None). Takes no turn, never reopens the task."""
        if not isinstance(commit, str) or not commit.strip():
            raise ValueError("commit must be a non-empty string")
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                prev = state["tasks"][task].get("merge")
                if prev and prev.get("commit") == commit.strip():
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
        on closed tasks. ``a`` links ``blocks`` ``b``: b does not start until a is RESOLVED, so a new
        ``blocks`` link that closes a cycle is a ValueError. None when nothing changes."""
        add, remove = list(add or []), list(remove or [])
        if not add and not remove:
            raise ValueError("pass at least one link to add or remove")
        for ln in add + remove:
            if ln.get("type") not in LINK_TYPES:
                raise ValueError(f"link type must be one of {', '.join(LINK_TYPES)}, got {ln.get('type')!r}")
            validate_task_id(ln.get("task"))
        if not any(ln["type"] == "blocks" for ln in add):
            return self._write_links(task, add, remove, summary, author)
        # The cycle check reads other boards: before this task's board is locked (a writer never waits on
        # a second board), under a project lock so two new blocks links cannot close a cycle between them.
        with open(self._bound().dir / "links.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self._refuse_blocks_cycle(task, [ln["task"] for ln in add if ln["type"] == "blocks"])
                return self._write_links(task, add, remove, summary, author)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _refuse_blocks_cycle(self, task: str, targets: List[str]) -> None:
        """ValueError when ``task`` blocking one of ``targets`` would close a cycle of ``blocks`` links.
        A link ``task`` already has, and a link to itself, are left to the write."""
        tasks = self.get_blackboard_state()["tasks"]
        blocks = {k: [x["task"] for x in t.get("links") or [] if x["type"] == "blocks"] for k, t in tasks.items()}
        for target in targets:
            if target == task or target in blocks.get(task, []):
                continue
            paths, seen = [[target]], {target}
            for path in paths:  # breadth first: grows while it is walked
                for nxt in blocks.get(path[-1], []):
                    if nxt == task:
                        chain = " blocks ".join(path + [task])
                        raise ValueError(f"{task} blocks {target} would make a cycle: {chain}")
                    if nxt not in seen:
                        seen.add(nxt)
                        paths.append(path + [nxt])

    def _write_links(self, task: str, add: List[Dict[str, str]], remove: List[Dict[str, str]],
                     summary: str, author: str) -> Optional[str]:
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
                    fields["reason"] = _require_reason(summary)
                entry = self._event(state, task, TASK_UPDATED, **fields)
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def extend_task_brief(self, task: str, *, goal: str = "", constraints: Optional[List[str]] = None,
                          author: str = "human", reason: str = "") -> Optional[str]:
        """Append to an open task's brief without starting a turn or losing concurrent edits."""
        goal = validate_goal(goal)
        additions = validate_constraints(constraints)
        if not goal and not additions:
            raise ValueError("provide a non-empty goal or constraint")
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if t["run"] == RUN_CLOSED:
                    raise TaskClosedError(f"task {task!r} is closed ({t['outcome']})")
                changes: Dict[str, Any] = {}
                if goal and f"\n\n{goal}\n\n" not in f"\n\n{t['goal']}\n\n":
                    changes["goal"] = validate_goal(t["goal"] + "\n\n" + goal)
                extra = [c for c in dict.fromkeys(additions) if c not in t["constraints"]]
                if extra:
                    changes["constraints"] = validate_constraints(t["constraints"] + extra)
                if not changes:
                    return None
                fields = {"reason": _require_reason(reason)} if reason.strip() else {}
                entry = self._event(state, task, TASK_UPDATED, author=author, changes=changes, **fields)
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
                    fields["reason"] = _require_reason(summary)
                entry = self._event(state, task, TASK_UPDATED, **fields)
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def checkpoint_task(
        self,
        task: str,
        summary: Summary,
        author: str = "agent",
        refs: Optional[List[Mapping[str, str]]] = None,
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
                if t["run"] == RUN_CLOSED:
                    raise TaskClosedError(f"task {task!r} is closed ({t['outcome']})")
                entry = self._msg(state, task, "CHECKPOINT", author=author, summary=summary,
                                  refs=validate_refs(refs))
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def progress_run(
        self,
        task: str,
        started: str,
        summary: Summary,
        author: str = "agent",
        item: Optional[str] = None,
        lock_timeout: float = 2.0,
    ) -> Optional[str]:
        """Append a PROGRESS note of the run ``started`` while it is still running; None (nothing written)
        when the run has finished or is unknown. A PROGRESS is not an ITEM action and not a CHECKPOINT: it
        changes no item state and no attempts or turns, and drops nothing from a turn's context. The
        run check and the write share one LOCK_EX, so none lands after AGENT_FINISHED."""
        summary = _require_summary(summary)
        with self._open_board(task) as f:
            deadline = time.monotonic() + lock_timeout
            while True:  # bounded wait: a busy board skips this note rather than stalling the sidecar
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        return None
                    time.sleep(0.05)
            try:
                state = self._load_for_write(f, task)
                t = state["tasks"].get(task)
                if t is None:
                    return None
                run = next((r for r in pair_runs(t["entries"]) if r["started"].get("id") == started), None)
                if run is None or run["finished"] is not None:
                    return None
                fields: Dict[str, Any] = {"author": author, "summary": summary, "started": started}
                if item:
                    fields["item"] = item
                entry = self._msg(state, task, "PROGRESS", **fields)
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def resolve_task(
        self,
        task: str,
        summary: Summary,
        chosen_idea_id: Optional[str] = None,
        outcome: str = "RESOLVED",  # 'RESOLVED' | 'ABANDONED' | 'BUDGET_LIMITED'
        learnings: Optional[List[Dict[str, Any]]] = None,
        refs: Optional[List[Mapping[str, str]]] = None,
        author: str = "agent",
        before_write: Optional[Callable[[str], List[Mapping[str, str]]]] = None,
        notes: Optional[str] = None,
    ) -> str:
        """Resolve a task, complete-first: RESOLVE_TASK is committed under the board's
        LOCK_EX with the learnings embedded and their ids keyed on its message id, then the
        learnings are pushed idempotently. A losing resolver raises TaskClosedError having
        written nothing; a crash after the commit is repaired by recover_learnings().

        ``before_write(id)`` works as in record_turn (attachments). ``notes`` is optional long-form
        text: kept on the record, or over LONG_TEXT_CHARS saved as ``refs/<task>/<id>-notes.md``
        and cited in its refs."""
        st = outcome.upper()
        if st not in CLOSED:
            raise ValueError(f"outcome must be one of {CLOSED}, got {outcome!r}")
        summary = _require_summary(summary)

        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if t["run"] == RUN_CLOSED:
                    raise TaskClosedError(f"task {task!r} is already closed ({t['outcome']})")

                eid = self._next_id(state, task, MSG)
                extra_refs = before_write(eid) if before_write else []
                plan = self._plan_learnings(f"{task}:{eid}", learnings, author=author)
                learning_ids = [p["id"] for p in plan]
                all_refs = merge_refs(validate_refs(refs), extra_refs or [],
                                      [{"type": "memory", "value": lid} for lid in learning_ids])

                fields: Dict[str, Any] = {
                    "author": author,
                    "outcome": st,
                    "run": RUN_CLOSED,
                    "chosen_idea_id": chosen_idea_id,
                    "summary": summary,
                    "refs": all_refs,
                    "learning_ids": learning_ids,
                }
                if plan:
                    fields["learnings"] = plan
                spilled: List[str] = []
                try:
                    if notes and len(notes) > LONG_TEXT_CHARS:
                        from .ref_header import ref_header
                        ref_header(notes, strict=True)
                        saved = self._save_text(f"refs/{task}/{eid}-notes", notes, spilled)
                        fields["refs"] = merge_refs(all_refs, [file_ref(saved)])
                    elif notes:
                        fields["notes"] = notes
                    res = new_record(MSG, "RESOLVE_TASK", eid, task, **fields)
                    self._apply(state, res)
                    self._commit_many(f, state, [res] + self._drop_empty_containers(state, task))
                except BaseException:
                    self._remove_refs(spilled)
                    raise
                self._close_file(task, st)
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
                    t["run"], t["outcome"] = RUN_CLOSED, entry["outcome"]
        state["entries"][entry["id"]] = entry

    def reply_task(self, task: str, summary: Summary, *, item: str, author: str = "human",
                   refs: Optional[List[Mapping[str, str]]] = None, reject: bool = False, fresh: bool = False,
                   roles: Optional[Mapping[str, RoleTraits]] = None, via: Optional[str] = None,
                   open: Optional[bool] = None, mode: Optional[str] = None, reply_to: Optional[str] = None,
                   may_start: bool = True, conversation_id: Optional[str] = None,
                   anchor_item: Optional[str] = None) -> str:
        """A person's HUMAN_REPLY on item ``item`` of ``task`` (docs/design/item-threads.md, Reply semantics).

        ``open``: the reply only discusses (docs/design/question-thread-plan.md): it is a comment in
        the item's thread, gets one comment turn when the item waits for a person, and changes no
        state: it does not answer a question, clear a block or make the item runnable; only
        ``resolve_item`` does. None (the default) means open when the item waits for a person (it is
        asked, it reported and awaits approval, or it is a ``human`` item) and not otherwise, where the
        reply keeps the meaning below. A rejecting reply is never open.

        An accepting reply is taken on any item that is not dropped (a director item's reply is a
        message to the task's director, see ``message_planner``): it goes on the conversation of a ``human`` item (which stays open until
        ``resolve_item``), answers an asked item, clears a block,
        reopens a done item, is queued on a running item and adds to the brief of a waiting or
        ready one. A closed task refuses it. ``fresh`` is recorded on the record: the next run starts
        a new session. The record's ``refs`` are ``refs`` plus the text's ``[[REF]]`` tokens, typed
        (``parse_ref``); ``@KEY`` mentions stay in the text, where readers find them (``_reply_refs``).
        ``reject=True`` (on a ``human`` item or an item waiting for approval) also writes
        BLOCKED with the reply as its reason, in the same append. ``via`` (stored only when given) names
        who typed the reply for ``author``, e.g. an agent session writing a person's words. ``mode`` is
        the one way to say what the reply does (docs/design/work-item-forms.md §3.4): ``"comment"``
        (``open=True``: discuss, change nothing) or ``"reject"`` (``reject=True``); it is recorded as
        ``mode`` on the record. ``reply_to`` (stored only when given): the id of the record the person replies
        to. Returns the new director ITEM id for instructions or the HUMAN_REPLY id for discussion."""
        if mode is not None:
            if mode not in ("comment", "reject"):
                raise ItemRejected(f"reply mode must be 'comment' or 'reject', got {mode!r}")
            if (mode == "reject" and open) or (mode == "comment" and reject):
                raise ItemRejected(f"reply mode {mode!r} contradicts reject={reject!r}, open={open!r}")
            reject, open = mode == "reject", (True if mode == "comment" else open)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            roles = self._director_roles()
            existing = items_of(t["entries"]).get(item)
            if not reject and not open and (is_director_item(existing, roles) or (not existing and item in roles)):
                if existing and not conversation_id:
                    root = next(r for r in t["entries"] if r.get("action") == ITEM and r.get("key") == item)
                    topic = (existing.why or {}).get("conversation_id") or root["id"]
                else:
                    topic = conversation_id
                return self._message_turn(state, task, t, summary, author, fresh, refs,
                                          existing.role if existing else item, via, None, may_start, reply_to,
                                          topic, anchor_item or (existing and (existing.why or {}).get("anchor_item")))
            target = self._item_of(t, item)
            body = _require_summary(summary)
            thread = target.role is None and not reject  # a role-less thread root: nobody runs it
            root = waits_how(folded(t).get(item) or {}) is not None
            discuss = thread or ((not reject) and (root if open is None else bool(open)))
            found = [parse_ref(r) for r in _reply_refs(summary_text(body), items_of(t["entries"]))
                     if not r.startswith("@")]
            extra = {**({"via": via} if via else {}), **({"reply_to": reply_to} if reply_to else {})}
            if author == "human" or via:
                extra["card"] = True
            if mode:
                extra["mode"] = mode
            if discuss:
                extra["open"] = True  # the thread goes on: only Resolve changes the item
            writes = [self._put(state, task, HUMAN_REPLY, author=author, item=item,
                                reject=bool(reject), fresh=bool(fresh), summary=body,
                                refs=merge_refs(validate_refs(refs), found), **extra)]
            if reject:
                writes.append(self._put(state, task, BLOCKED, author=author, item=item,
                                        summary=body))
            if thread:
                writes += self._wake_for_thread(state, task, t, item, writes[0], author)
            return writes

        return next(w["id"] for w in self._write_items(task, build) if w["action"] in (ITEM, HUMAN_REPLY))

    def fleet(self) -> Any:
        """The active ``FleetDef`` for this engine's project (built-in ``coding`` when unbound)."""
        from .fleet import load_project_fleet
        # The roots are read afresh: a root added after this engine was bound brings its overlay.
        return load_project_fleet(getattr(self, "root", None), getattr(self, "project_id", None),
                                  project=getattr(self, "project", None))

    def _director_roles(self) -> Tuple[str, ...]:
        return self.fleet().director_roles()

    def _default_director(self) -> str:
        f = self.fleet()
        if f.director and f.director != "none":
            return f.director
        dirs = f.director_roles()
        return dirs[0] if dirs else "planner"

    def _ref_file_exists(self, path: str) -> bool:
        """Whether ``refs/<task>/<file>`` names a file of this project (a form's ``exists_in: refs``)."""
        try:
            return self.resolve_ref_path(path).is_file()
        except ValueError:
            return False

    def _read_ref(self, path: Optional[str]) -> Optional[str]:
        """The text of a ref file; None when there is none or it cannot be read."""
        try:
            return self.resolve_ref_path(path).read_text(encoding="utf-8") if path else None
        except (OSError, ValueError):
            return None

    def task_fleet(self, task: Optional[str]) -> Any:
        """Use the same pinned roles and forms as the scheduler, including before the first delegation."""
        snapshot = self.task_fleet_snapshot(task) if task else None
        return snapshot[0] if snapshot else self.fleet()

    def task_templates(self, task: Optional[str], templates: Optional[Mapping[str, Any]] = None) -> Mapping[str, Any]:
        return templates if templates is not None else self.task_fleet(task).templates()

    def form_defaults(self) -> Dict[str, Any]:
        return project_form_defaults(self.root, self.project_id)

    def _wake_for_thread(self, state: Dict[str, Any], task: str, t: Dict[str, Any], root: str,
                         reply: Dict[str, Any], author: str) -> List[Dict[str, Any]]:
        """A person spoke inside thread root ``root`` (docs/design/branch-routing-and-waterfall.md §3.3C):
        a director turn scoped to it (``why.scope``), so its answer and the steps it adds
        with ``parent: root`` stay in that thread. Nothing when a person directs the task (``director:
        none``) or the director is busy (running or blocked): then the reply is only the thread's comment."""
        if t.get("director") == "none" or self.run_state(t) == RUN_CLOSED:
            return []
        d_roles = self._director_roles()
        role = t.get("director") if t.get("director") in d_roles else self._default_director()
        if (not items_board(t, director_roles=d_roles).can_wake(role)
                or consecutive_auto_wakes(t["entries"], role) >= DEFAULT_ITEM_LIMITS.directors):
            return []
        why = {"kind": "thread_reply", "scope": root, "basis_id": reply["id"],
               "reply": summary_text(reply.get("summary")), "by": author}
        return [self._director_turn(state, task, t, role, DEFAULT_HARNESS_AUTHOR,
                                    f"Answer the reply in thread {root}", why)]

    def _director_turn(self, state: Dict[str, Any], task: str, t: Dict[str, Any], role: str, author: str,
                       prompt: str, why: Dict[str, Any], *, final: bool = False,
                       refs: Sequence[Dict[str, str]] = ()) -> Dict[str, Any]:
        """Allocate under the task write lock. Dropped keys remain reserved."""
        roles = self._director_roles()
        if role not in roles:
            raise ItemRejected(f"director must be one of {', '.join(roles)}, got {role!r}")
        prefix = role + "@"
        numbers = (k[len(prefix):] for k in items_of(t["entries"]) if k.startswith(prefix))
        number = 1 + max((int(n) for n in numbers if n.isdecimal()), default=0)
        turn = Item(key=f"{prefix}{number}", role=role, input_prompt=prompt,
                    why=why, final=final, refs=tuple(refs))
        [bound] = validate_add(t, [turn], roles={r: RoleTraits(directs="planned") for r in roles},
                               from_handler=True, templates=self.task_templates(task),
                               form_defaults=self.form_defaults())
        return self._put_item(state, task, bound, author)

    def message_planner(self, task: str, summary: Summary, *, author: str = "human", fresh: bool = False,
                        refs: Optional[List[Mapping[str, str]]] = None, role: Optional[str] = None,
                        via: Optional[str] = None, side: Optional[str] = None, may_start: bool = True,
                        reply_to: Optional[str] = None, conversation_id: Optional[str] = None,
                        anchor_item: Optional[str] = None, decision: bool = False) -> str:
        """Append one message turn and return its ITEM id, starting a draft atomically."""
        def build(state, t):
            return self._message_turn(state, task, t, summary, author, fresh, refs, role, via,
                                      side, may_start, reply_to, conversation_id, anchor_item, decision)
        return next(w["id"] for w in self._write_items(task, build) if w["action"] == ITEM)

    def _message_turn(self, state: Dict[str, Any], task: str, t: Dict[str, Any], summary: Summary,
                      author: str, fresh: bool, refs: Optional[List[Mapping[str, str]]], role: Optional[str],
                      via: Optional[str], side: Optional[str], may_start: bool,
                      reply_to: Optional[str], conversation_id: Optional[str],
                      anchor_item: Optional[str], decision: bool = False) -> List[Dict[str, Any]]:
        if side not in (None, "close"):
            raise ItemRejected(f"side must be 'close', got {side!r}")
        prompt = summary if isinstance(summary, str) else summary_text(_require_summary(summary))
        if t.get("run") == RUN_PAUSED:
            raise ItemRejected(f"task {task!r} is paused: resume it before messaging its director")
        if not may_start and self.run_state(t) != RUN_RUNNING:
            raise ValueError(f"an item run cannot start task {task}: a person starts it")
        writes: List[Dict[str, Any]] = []
        changes: Dict[str, Any] = {}
        if self.run_state(t) == RUN_DRAFT:  # a message starts a draft (docs/design/interactive-planner.md §3.1)
            changes["run"] = RUN_RUNNING
            if t.get("max_cost_usd") is None:
                changes["max_cost_usd"] = new_task_max_cost(self.root)
        if t.get("director") == "none":
            changes["director"] = None  # a message puts the planner on duty, draft or running
        if changes:
            started = self._event(state, task, TASK_UPDATED, author=author, changes=changes,
                                  reason="Started by a message" if "run" in changes
                                  else "Planner put on duty by a message")
            self._apply(state, started)
            writes.append(started)
        d_roles = self._director_roles()
        who = role or (t.get("director") if t.get("director") in d_roles else None) or self._default_director()
        found = [parse_ref(r) for r in _reply_refs(prompt, items_of(t["entries"])) if not r.startswith("@")]
        if anchor_item is not None:
            self._item_of(t, anchor_item)
        why = {"kind": "message", "fresh": bool(fresh)}
        if conversation_id:
            why["conversation_id"] = conversation_id
        if anchor_item:
            why["anchor_item"] = anchor_item
        why.update({k: v for k, v in (("via", via), ("side", side), ("reply_to", reply_to)) if v})
        if decision:
            why["decision"] = True
        writes.append(self._director_turn(state, task, t, who, author, prompt, why,
                                          refs=merge_refs(validate_refs(refs), found)))
        return writes

    def wake_director(self, task: str, role: str, why: Mapping[str, Any], *, final: bool = False,
                      summary: Optional[Summary] = None, author: str = DEFAULT_HARNESS_AUTHOR,
                      validate: Optional[Callable[[Dict[str, Any]], bool]] = None) -> Optional[str]:
        """Recheck a proposed automatic turn under LOCK_EX. Stale proposals are harmless."""
        why = dict(why or {})
        if role not in self._director_roles() or why.get("kind") == "message":
            raise ItemRejected(f"invalid director wake for {role!r}")
        text = summary_text(_require_summary(summary or f"Wake the {role}: {why.get('kind') or 'start'}"))

        def build(state, t):
            board = items_board(t, director_roles=self._director_roles())
            if not board.can_wake(role) or consecutive_auto_wakes(t["entries"], role) >= DEFAULT_ITEM_LIMITS.directors:
                return []
            last = next((r for r in reversed(t["entries"]) if director_trigger(r, role)
                         and (r.get("why") or {}).get("kind") != "message"), None)
            basis = why.get("basis_id")
            if basis and last and (last.get("why") or {}).get("basis_id") == basis:
                return []
            return [self._director_turn(state, task, t, role, author, text, why, final=bool(final))]

        writes = self._write_items(task, build, validate=lambda t: is_directed_task(t) and
                                   (validate is None or validate(t)))
        return writes[0]["id"] if writes else None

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
        committed: Optional[Callable[[], None]] = None,
        checkpoint: Optional[Callable[[], ContextManager[None]]] = None,
        terminal: Optional[Tuple[str, Optional[Mapping[str, Any]]]] = None,
    ) -> List[Dict[str, Any]]:
        """Load under LOCK_EX, check the task is open, append what ``build(state, task_state)``
        returns (records made with ``_put``) in one write, each followed by the ITEM_UPDATED it
        causes (``_set_item``). Nothing is written when ``build`` raises, returns nothing, or
        ``validate(task_state)`` is False. ``committed`` is called once the records are on the board.
        A terminal report or block validates the run before building and closes an external
        claim in the same write. Returns the records ``build`` made."""
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if validate is not None and not validate(t):
                    return []
                if t["run"] == RUN_CLOSED:
                    raise TaskClosedError(f"task {task!r} is closed ({t['outcome']})")
                claim = self._check_run(t, *terminal) if terminal else None
                writes = build(state, t)
                if writes:  # each message, then the item state it changes
                    def settle() -> List[Dict[str, Any]]:  # closes the external claim of a terminal write
                        evidence = terminal[1].get("git")
                        git = evidence(self, t, claim) if evidence else None
                        return self._claim_finish(state, claim, "ok", {"git": git} if git else {})

                    effects = self._item_effects(
                        state, task, writes, settle if claim and terminal and terminal[1] else None)
                    with checkpoint() if checkpoint else nullcontext():
                        self._commit_many(f, state, effects, self._batch_of(t, effects))
                    if claim:
                        run_context.discard(Path(f.name), claim["id"])
                    if committed is not None:
                        committed()
                    for w in writes:  # a closing's copy is on the board; now the file says closed
                        if w.get("action") == "RESOLVE_TASK":
                            self._close_file(task, w["outcome"])
                        elif w.get("action") == TASK_UPDATED and ({"run", "director"} & set(w.get("changes") or {})):
                            self._settings_file(task, w["changes"])
                return writes
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @staticmethod
    def _batch_of(t: Mapping[str, Any], records: Sequence[Mapping[str, Any]]) -> Optional[str]:
        """The batch id of a write that changes flow state, so every reader sees it whole or not at
        all (declarative-flows.md §3.1); None for any other write."""
        if len(records) < 2:
            return None
        members = {r.get("key") for r in t["entries"] if r.get("action") == ITEM and r.get("flow_id")}
        touched = any(r.get("action") in ("FLOW", "FLOW_LOOP") or r.get("item") in members
                      or members.intersection(r.get("keys") or ()) for r in records)
        return records[0]["id"] if touched else None

    def _item_effects(self, state: Dict[str, Any], task: str, writes: List[Dict[str, Any]],
                      settle: Optional[Callable[[], List[Dict[str, Any]]]] = None) -> List[Dict[str, Any]]:
        """``writes`` with everything each causes, in the order to append. ``settle`` finishes the
        writer's external claim: before the flow advances, which waits for no run or diff of it."""
        d_roles = self._director_roles()
        out = [e for w in writes for e in [w] + self._set_item(state, task, w, director_roles=d_roles)]
        out += self._drop_unreachable(state, task, writes)
        if any(w.get("action") == "RESOLVE_TASK" for w in writes):
            out += self._drop_empty_containers(state, task)
        if settle and any(r.get("action") == "FLOW" for r in state["tasks"][task]["entries"]):
            out += settle()
            settle = None
        out += self._flow(state, task)
        out += self._delegate(state, task, writes)
        return out + (settle() if settle else [])

    def _flow(self, state: Dict[str, Any], task: str) -> List[Dict[str, Any]]:
        """Advance the task's declarative flows to their fixed point after a write: the FLOW_LOOP and
        DROP records ``items.flow_next`` asks for, each with its patches."""
        t = state["tasks"][task]
        if t["run"] == RUN_CLOSED or not any(r.get("action") == "FLOW" for r in t["entries"]):
            return []
        d_roles = self._director_roles()
        out: List[Dict[str, Any]] = []
        for _ in range(1000):
            actions = flow_next(t, lambda ref: self._read_ref(ref) is not None)
            if not actions:
                return out
            for kind, payload in actions:
                if kind == "loop":
                    entry = self._put(state, task, "FLOW_LOOP", author=DEFAULT_HARNESS_AUTHOR,
                                      **self._review_diffs(task, t, payload))
                else:
                    keys, reason = payload
                    entry = self._put(state, task, DROP, author=DEFAULT_HARNESS_AUTHOR, keys=list(keys),
                                      summary=summary_of(reason))
                out += [entry] + self._set_item(state, task, entry, director_roles=d_roles)
        raise RuntimeError(f"task {task!r}: its flow does not settle")

    def _review_diffs(self, task: str, t: Mapping[str, Any], loop: Dict[str, Any]) -> Dict[str, Any]:
        """A re-review (``stage`` reviewing) gets the ``increment`` of every target changed since the last
        verdict: that item's own per-turn patches in turn order. Cumulative snapshots and tree pairs are
        never compared: they lose a withdrawn change and hold other items' edits."""
        gate = next((g for g in flow_gates(t["entries"]) if g["gate_key"] == loop.get("gate_key")
                     and g["flow_id"] == loop.get("flow_id")), None)
        if loop.get("stage") != "reviewing" or not gate or not gate["baseline"]:
            return loop
        gits = step_gits(t["entries"])
        versions = diff_versions(t["entries"])

        out: Dict[str, Any] = {}
        for key, seen in gate["baseline"].items():
            turns = turns_after(t["entries"], key, seen["run"])
            if not turns:
                continue
            total = gits.get(key) or {}
            cumulative = self._read_ref(total.get("diff_ref")) or ""
            patches = [self._read_ref(g.get("turn_diff_ref")) or "" for g in turns]
            parts = [
                patch.rstrip("\n") + "\n" if patch else
                f"# MISSING EVIDENCE: {key} changing turn {i} since the last review has no readable patch.\n"
                for i, patch in enumerate(patches, 1)
            ]
            text = "".join(parts)
            lines = text.splitlines()
            files = list(dict.fromkeys(patch_path(p) for p in diff_patches(text)))
            added = sum(x.startswith("+") and not x.startswith("+++ ") for x in lines)
            deleted = sum(x.startswith("-") and not x.startswith("--- ") for x in lines)
            if not all(patches):
                text += "# Cumulative diff for reference only (may include reviewed changes):\n" + cumulative
                if not any(patches):
                    files, added, deleted = total.get("files") or [], total.get("added", 0), total.get("deleted", 0)
            elif not total.get("files") or diff_patches(cumulative):
                gone = withdrawn_paths(cumulative, text)
                if gone:
                    text = f"# Withdrawn since the last review (no longer changed by {key}): {', '.join(gone)}\n{text}"
            ref = f"refs/{task}/{key.replace('/', '_')}.since-{versions[key]}.diff"
            path = self.resolve_ref_path(ref)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            out[key] = {"files": files, "added": added, "deleted": deleted, "diff_ref": ref}
        return {**loop, "increment": out}

    @classmethod
    def _drop_empty_containers(cls, state: Dict[str, Any], task: str) -> List[Dict[str, Any]]:
        """After a closing write (the caller holds the board lock, the closing record and the same
        write's DROPs are folded): one DROP of the role-less containers left with nothing to do, leaf
        first, then root. A container stays while a step under it is open, running, blocked or staged,
        or while a review of one of its steps is pending. History is never rewritten."""
        t = state["tasks"][task]
        items = fold(t["entries"] + t["patches"])
        projected = transfer.project(t)
        kids: Dict[str, List[str]] = {}
        for k, it in items.items():
            if it.get("parent"):
                kids.setdefault(it["parent"], []).append(k)
        gone = {k for k, it in items.items() if stored_state(it) == DROPPED}
        shells: List[str] = []
        changed = True
        while changed:
            changed = False
            for k, it in items.items():
                if (k in gone or it.get("role") or k not in kids or stored_state(it) != OPEN
                        or any(c not in gone and stored_state(items[c]) != DONE_KEY for c in kids[k])
                        or any((projected.get(c) or {}).get("open") for c in kids[k])):
                    continue
                gone.add(k)
                shells.append(k)
                changed = True
        if not shells:
            return []
        drop = cls._put(state, task, DROP, author=DEFAULT_HARNESS_AUTHOR, keys=shells,
                        summary=summary_of("empty container: the task closed"))
        return [drop] + cls._set_item(state, task, drop)

    @classmethod
    def _drop_unreachable(cls, state: Dict[str, Any], task: str,
                          writes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """A DROP (and its patches) of the staged items the write just made unreachable
        (``items.unreachable_staged`` on the post-write fold: every ``next`` that could activate them
        settled without choosing them, or an upstream was dropped), so no staged card lingers
        (docs/design/work-item-forms.md §3.2). Nothing for a write that closes the task: its own
        cleanup drops every staged item."""
        t = state["tasks"][task]
        if t["run"] == RUN_CLOSED or any(w.get("action") == "RESOLVE_TASK" for w in writes):
            return []
        left = unreachable_staged(fold(t["entries"] + t["patches"]), flow_controlled(t["entries"]))
        if not left:
            return []
        drop = cls._put(state, task, DROP, author=DEFAULT_HARNESS_AUTHOR, keys=left,
                        summary=summary_of("never activated: no route reaches it"))
        return [drop] + cls._set_item(state, task, drop)

    def _delegate(self, state: Dict[str, Any], task: str,
                  writes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """After a REPORT or DROP: create or reopen the delegates now due (``delegation.due``), each an
        ITEM (new ones) and a DELEGATE with their patches, and settle the items a dropped delegate
        served."""
        t = state["tasks"][task]
        if t["run"] == RUN_CLOSED or not writes:
            return []
        d_roles = self._director_roles()
        out: List[Dict[str, Any]] = []

        def put(entry: Dict[str, Any]) -> None:
            out.extend([entry] + self._set_item(state, task, entry, director_roles=d_roles))

        self._delegate_before(state, task, put, d_roles)
        if not any(w.get("action") in (REPORT, DROP) for w in writes) and not out:
            return []

        for w in [w for w in writes if w.get("action") == DROP]:
            for helper, settle in delegation.waived(folded(t), w.get("keys") or ()):
                for s in settle:
                    if not delegation.pending_fields(s["form"]):
                        s.update(self._completion(t, s["item"]))
                put(self._put(state, task, DELEGATE, author=DEFAULT_HARNESS_AUTHOR, item=helper, settle=settle,
                              summary=summary_of(f"{helper} dropped: its field is waived")))
        for key, served, name in delegation.due(folded(t), t["entries"]):
            items = folded(t)
            helper = items.get(key)
            report = items[served]["delegating"]
            if helper is None:
                source = items_of(t["entries"])[served]
                templates, defaults = self.task_templates(task), self.form_defaults()
                schema = report_schema(source, templates, defaults) or ()
                f = next(x for x in schema if x.name == name)
                before = f.phase == "before"
                prompt = source.input_prompt if before else f"{name}: {source.title}\n\n{f.description or f.label}".rstrip()
                new = bind_form(Item(key=key, input_prompt=prompt, role=items[served]["form_values"][name]["role"],
                                     parent=key[: -len(name) - 1], by=served, refs=source.refs if before else ()),
                                templates, defaults)
                put(self._put_item(state, task, new, DEFAULT_HARNESS_AUTHOR))
                rounds, handoff = 1, None
            else:
                rounds = int(helper.get("rounds") or 0)
                rounds = rounds or 1 if stored_state(helper) == "blocked" else rounds + 1
                # Legacy role fields count rounds on the helper. Apply a manual reset only
                # on the first delegation after the retry, without changing past verdicts.
                if rounds > 1:
                    for event in reversed(t["entries"]):
                        if event.get("action") == DELEGATE and event.get("item") == key:
                            break
                        if event.get("action") == RETRY and event.get("item") == served and event.get("reset_review"):
                            rounds = 1
                            break
                handoff = report
            put(self._put(state, task, DELEGATE, author=DEFAULT_HARNESS_AUTHOR, item=key,
                          delegated_for={"item": served, "field": name}, rounds=rounds, handoff=handoff,
                          summary=summary_of(f"delegate {name} of {served} to {key}")))
        return out

    def _after_run(self, state: Dict[str, Any], task: str) -> List[Dict[str, Any]]:
        """What a finished run unblocks in the flows: a gate waits until its targets stop running."""
        out = self._flow(state, task)
        if out:
            # A skipped gate can activate a step with a before field. Open its helper in this batch.
            out += self._delegate(state, task, out)
        return out

    def _delegate_before(self, state: Dict[str, Any], task: str, put: Callable[[Dict[str, Any]], None],
                         d_roles: Iterable[str]) -> None:
        """Items that are ready to open their first run while a ``phase: before`` role field waits
        for its delegate: each gets a DELEGATE (``before``) that parks it (``delegating``, the pending
        fields as its form values), so no run starts; ``due`` then opens the delegate. A field the
        creator switched off (null) is stored as such and delegates nothing."""
        t = state["tasks"][task]
        items = folded(t)
        cand = [k for k, it in items.items()
                if it.get("role") and it.get("role") not in d_roles and it.get("role") != HUMAN_ROLE
                and stored_state(it) == OPEN and not it.get("run") and not it.get("delegating")
                and not it.get("turns") and not it.get("yielding") and not it.get("handoff")]
        if not cand:
            return
        board = items_board(t, (), director_roles=d_roles)
        templates, defaults = self.task_templates(task), self.form_defaults()
        source = items_of(t["entries"])
        for k in cand:
            if not (board._deps_done(items[k]) and board._children_settled(items[k]) and not board.held):
                continue
            try:
                schema = report_schema(source[k], templates, defaults) or ()
            except ItemRejected:
                continue
            if not any(f.type == ROLE and f.phase == "before" for f in schema):
                continue
            values = delegation.before_pending(schema, items[k].get("form_values"))
            if not delegation.pending_fields(values):
                continue
            put(self._put(state, task, DELEGATE, author=DEFAULT_HARNESS_AUTHOR, item=k, before=True,
                          form={**(items[k].get("form_values") or {}), **values},
                          summary=summary_of(f"{k}: wait for {', '.join(delegation.pending_fields(values))} before its first run")))

    @staticmethod
    def _completion(t: Mapping[str, Any], key: str) -> Dict[str, Any]:
        """How item ``key``, waiting on a delegate with nothing pending left, completes: the settle
        entry's ``result`` / ``next`` / ``activates`` from the REPORT it waits with; ``release`` when
        a person's message it has not read is to be answered first."""
        items = folded(t)
        cur = items[key]
        if open_reply(t, key, pending_only=True) is not None:
            return {"release": True}
        rec = next(r for r in t["entries"] if r.get("id") == cur["delegating"])
        if rec.get("action") != REPORT:
            return {"release": True}  # a phase: before delegate settled: the item's first run goes on
        nxt = rec.get("next")
        activates = [] if rec.get("followup") else [
            k for k in nxt or () if k in items and stored_state(items[k]) == STAGED]
        return {"result": cur["delegating"], "next": nxt, **({"activates": activates} if activates else {})}

    def _settlement(self, t: Dict[str, Any], key: str, report_id: str, form: Mapping[str, Any],
                    templates: Mapping[str, Any], defaults: Mapping[str, Any]
                    ) -> Tuple[Optional[str], List[Dict[str, Any]], Optional[Tuple[str, str]]]:
        """What the REPORT of delegate ``key`` settles: ``(verdict, settle entries, (item, reason) to
        block)``; ``(None, [], None)`` when it serves nobody who still waits. Only the delegate's
        ``halt_on`` decides: a halting verdict goes back to the item it serves (at the field's
        ``max_rounds`` it blocks); any other backfills the field of every item the run covered."""
        items = folded(t)
        want = (items.get(key) or {}).get("delegated_for")
        if not want:
            return None, [], None
        served, name = want["item"], want["field"]
        covered = delegation.covered(items, t["entries"], key, name)
        schema = report_schema(items_of(t["entries"])[key], templates, defaults) or ()
        halted = [str(form[f.name]) for f in schema if f.halt_on and halts(form, {f.name: f.halt_on})]
        if halted:
            if served not in covered:
                return "fail", [], None
            source = report_schema(items_of(t["entries"])[served], templates, defaults) or ()
            field = next((f for f in source if f.name == name), None)
            if field is not None and field.stops_on(halted):
                core = ", ".join(f"{k}={v}" for k, v in core_values(schema, form).items())
                return "stop", [], (served, f"{name}: {key} halted the branch ({core})"[:SUMMARY_MAX_CHARS])
            limit = field.max_rounds if field is not None else 1
            rounds = int(items[key].get("rounds") or 1)
            if rounds >= limit or items[served].get("review_state") == "finish":
                core = ", ".join(f"{k}={v}" for k, v in core_values(schema, form).items())
                return "max", [], (served, f"{name}: still halted after {rounds} rounds; {key} reported {core}"[:SUMMARY_MAX_CHARS])
            return "fail", [{"item": served, "handoff": report_id}], None
        _, started = delegation.run_start(t["entries"], key)
        tree = (started or {}).get("base_tree") or self._tree_of(t, served)
        phase = {"phase": "before"} if isinstance(items[served].get("form_values", {}).get(name), Mapping) \
            and items[served]["form_values"][name].get("phase") == "before" else {}
        value = {**core_values(schema, form), "role": items[key].get("role"), "item": key, "report": report_id,
                 "tree": tree, **phase}
        settle = []
        for k in covered:
            filled = {**(items[k].get("form_values") or {}), name: value}
            entry: Dict[str, Any] = {"item": k, "form": filled}
            if not delegation.pending_fields(filled):
                entry.update(self._completion(t, k))
            settle.append(entry)
        return "pass", settle, None

    @staticmethod
    def _tree_of(t: Mapping[str, Any], key: str) -> Optional[str]:
        """The working tree item ``key`` runs in now, read by the engine (lock 3), or None."""
        _, started = delegation.run_start(t["entries"], key)
        cwd = (started or {}).get("cwd")
        return gittree.tree(cwd) if cwd and os.path.isdir(cwd) else None

    @classmethod
    def _put(cls, state: Dict[str, Any], task: str, action: str, **fields: Any) -> Dict[str, Any]:
        """A new message of ``task``, folded into ``state`` so later checks and ids in the same
        write see it."""
        entry = cls._msg(state, task, action, **fields)
        cls._apply(state, entry)
        return entry

    @classmethod
    def _set_item(cls, state: Dict[str, Any], task: str, entry: Dict[str, Any],
                  started: Optional[Dict[str, Any]] = None, *, guard: bool = True,
                  director_roles: Iterable[str] = DIRECTOR_ROLES) -> List[Dict[str, Any]]:
        """The item state record ``entry`` changes (docs/design/item-state.md): one ITEM_UPDATED
        per item the transition table (``items.next_state``) moves, with ``entry`` as its ``cause``,
        to append right after ``entry`` in the same write. ``entry`` is already folded into
        ``state`` and each patch is too, so later records of the write see it. ``started`` is an
        AGENT_FINISHED's AGENT_STARTED. ``guard`` on (message writes): the table refuses an illegal
        move with ``ItemRejected``, replacing the write paths' own derivation-based guards. ``guard``
        off (run events: ``start_run`` / ``finish_run`` check nothing, docs/design/item-state.md)."""
        t = state["tasks"][task]
        patches = []
        for key, changes in item_changes(fold(t["entries"] + t["patches"]), entry, started, guard=guard,
                                         director_roles=director_roles).items():
            patch = cls._event(state, task, ITEM_UPDATED, item=key, changes=changes, cause=entry["id"],
                               author=entry.get("author") or DEFAULT_HARNESS_AUTHOR,
                               timestamp=entry.get("timestamp"))
            cls._apply(state, patch)
            patches.append(patch)
        return patches

    @classmethod
    def _commit_run(cls, f: IO[str], state: Dict[str, Any], task: str, entry: Dict[str, Any],
                    started: Optional[Dict[str, Any]] = None,
                    director_roles: Iterable[str] = DIRECTOR_ROLES,
                    after: Optional[Callable[[], List[Dict[str, Any]]]] = None) -> None:
        """Append a run event and, for a run of an item, the item state it changes, in one write.
        A run event is applied from any state (``guard=False``): ``start_run`` and ``finish_run``
        check nothing (docs/design/item-state.md, Transitions)."""
        cls._apply(state, entry)
        patches = cls._set_item(state, task, entry, started, guard=False, director_roles=director_roles)
        more = after() if after else []
        if patches or more:
            records = [entry] + patches + more
            cls._commit_many(f, state, records, cls._batch_of(state["tasks"][task], records))
        else:
            cls._commit(f, state, entry)
        if entry["action"] == AGENT_STARTED:
            run_context.start(Path(f.name), entry["id"])
        else:
            run_context.discard(Path(f.name), entry["started"])

    @staticmethod
    def _item_of(t: Dict[str, Any], key: str) -> Item:
        it = items_of(t["entries"]).get(key) if isinstance(key, str) else None
        if it is None:
            raise ItemRejected(f"task {t['task']!r} has no item {key!r}")
        return it

    @classmethod
    def _put_item(cls, state: Dict[str, Any], task: str, it: Item, author: str) -> Dict[str, Any]:
        try:
            return cls._put(state, task, ITEM, author=author, **it.to_fields())
        except ValueError as e:
            raise ItemRejected(f"item {it.key!r}: {e}") from None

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
                raise ItemRejected(f"an item must be an object with key, input_prompt and role, got {it!r}")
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
        resolved_templates = self.task_templates(task, templates)
        defaults = self.form_defaults()

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            new = validate_add(t, batch, roles=roles, from_handler=from_handler, limits=limits,
                               templates=resolved_templates, form_defaults=defaults)
            return [self._put_item(state, task, it, author) for it in new]

        return [e["key"] for e in self._write_items(task, build)]

    def drop_items(self, task: str, keys: Iterable[str], reason: Summary, *,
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
            names = self._drop_set(t, gate_drop(t, keys))
            if not names:
                return []
            return [self._put(state, task, DROP, author=author, keys=names, summary=reason)]

        writes = self._write_items(task, build)
        return writes[0]["id"] if writes else None

    @staticmethod
    def _drop_set(t: Dict[str, Any], keys: Iterable[str]) -> List[str]:
        """``keys`` and their dependants that are neither done nor dropped yet, in board order."""
        named = set(keys)
        if not named:
            return []
        named |= dependants(t, named)
        every = folded(t)  # the guide requests of a dropped item go with it (nobody is left to answer for)
        named |= {k for k, it in every.items() if it.get("parent") in named and is_guide_item(every, it)}
        named |= {k for k, it in folded(t).items() if (it.get("delegated_for") or {}).get("item") in named}
        return [k for k in items_of(t["entries"])
                if k in named and item_state(t, k) not in ("done", "dropped")]

    def _pins(self, task: str, pins: Optional[Sequence[str]]) -> List[str]:
        if not pins:
            return []
        if not isinstance(pins, (list, tuple)) or any(
                not isinstance(ref, str) or not ref.startswith(f"refs/{task}/") or
                ".." in ref.split("/") or not self._ref_file_exists(ref) for ref in pins):
            raise ItemRejected(f"pin must name an existing file in refs/{task}/")
        return list(dict.fromkeys(pins))

    def retry_item(self, task: str, key: str, *, author: str = "agent", prompt: Optional[str] = None,
                   pins: Optional[Sequence[str]] = None, human: bool = False) -> str:
        """RETRY a blocked item: the block is cleared and its attempt count restarts. ``prompt``:
        a note from a person, stored as ``prompt`` on the RETRY and appended to the first prompt
        of the item's next attempt; a blank note writes the plain RETRY."""
        note = prompt.strip() if isinstance(prompt, str) else ""

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            self._item_of(t, key)  # ItemRejected for an unknown key; the table refuses a non-blocked one
            items = folded(t)
            self._check_review_retry(items, key, human=human, note=note)
            self._check_frozen_retry(t, key)
            extra: Dict[str, Any] = {"prompt": note} if note else {}
            if human and items[key].get("review_state"):
                extra["reset_review"] = True
            if pins:
                extra["pins"] = self._pins(task, pins)
            gate = next((g for g in flow_gates(t["entries"]) if g["card"] == key and g["stage"] == "stopped"), None)
            if gate:
                extra["targets"] = retry_set(t, gate, [key] if key in gate["targets"] else [])
            return [self._put(state, task, RETRY, author=author, item=key, summary=summary_of(f"retry {key}"),
                              **extra)]

        return self._write_items(task, build)[0]["id"]

    def agent_comment(self, task: str, item: str, text: Summary, *, author: str, started: Optional[str] = None,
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
        person (``core.items.root_kind``): a ``human`` item.

        Refused for an item that waits for no person (done, dropped, blocked, or not a root), one with
        no comment turn yet, one whose turn is running (its last comment turn has no AGENT_FINISHED),
        and one whose turn is already due. Returns the RETRY id."""
        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            self._item_of(t, key)
            st = item_state(t, key)
            if st in ("done", "dropped", "blocked"):
                raise ItemRejected(f"item {key!r} is {st}: there is no comment turn to retry")
            if waits_how(folded(t).get(key) or {}) is None:
                raise ItemRejected(f"item {key!r} does not wait for a person: it has no comment turns")
            runs = [r for r in pair_runs(t["entries"], item=key) if is_comment_run(r["started"])]
            if runs and runs[-1]["finished"] is None:
                raise ItemRejected(f"item {key!r}: a comment turn is running")
            if comment_due(t, key, default_role="*"):  # some role answers: which is the scheduler's concern
                raise ItemRejected(f"item {key!r}: a comment turn is already due")
            if not runs:
                raise ItemRejected(f"item {key!r} has no reply for a comment turn to answer")
            return [self._put(state, task, RETRY, author=author, item=key, comment=True,
                              summary=summary_of(f"retry comment on {key}"))]

        return self._write_items(task, build)[0]["id"]

    def set_task_settings(self, task: str, changes: Dict[str, Any], *, author: str = "human",
                          note: str = "", event: bool = True) -> Optional[str]:
        """Change ``task``'s settings file (core/settings.py) and tell the thread with one
        TASK_UPDATED event. ``changes`` maps a field to its new value; ``None`` removes it. Only
        what differs from the task as it runs now is written: when nothing does, nothing is
        written and None comes back. The board's lock covers both, so a replay never sees one
        without the other. ``event=False`` writes the file only (declaring a task already says it
        starts). Returns the event's id (None: nothing changed, or no event asked for).

        Starting a draft (docs/design/interactive-planner.md §3.1): ``run: running`` puts the task's
        director on duty (``reconcile_idle`` wakes it); a ``director: none`` task is run by a person. A draft
        started without a spend cap gets ``new_task_max_cost``."""
        d_roles = self._director_roles()
        changes = check_changes(changes, director_roles=d_roles, fleet=self.fleet())
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f, task)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                current = read_settings(self.project_dir, task, director_roles=d_roles)
                now = {"run": self.run_state(t), "max_cost_usd": t.get("max_cost_usd"),
                       "max_attempts": t.get("max_attempts"), "models": t.get("models") or {},
                       "director": t.get("director")}
                diff = {k: v for k, v in changes.items() if now.get(k) != v and not (v is None and now.get(k) in (None, {}))}
                if not diff:
                    return None
                if (now["run"], diff.get("run")) == (RUN_DRAFT, RUN_RUNNING) and diff.get("max_cost_usd", now["max_cost_usd"]) is None:
                    diff["max_cost_usd"] = new_task_max_cost(self.root)
                entry = None
                if event:  # the copy first, then the file: a crash between leaves the task as before
                    fields: Dict[str, Any] = {"author": author, "changes": diff}
                    if note:
                        fields["reason"] = note
                    entry = self._event(state, task, TASK_UPDATED, **fields)
                    self._commit(f, state, entry)
                write_settings(self.project_dir, task, merge_settings(current, diff), director_roles=d_roles)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return entry["id"] if entry else None

    def _settings_file(self, task: str, changes: Mapping[str, Any]) -> None:
        """Write the ``run`` / ``director`` / ``max_cost_usd`` of ``changes`` to the settings file (the caller holds the board's LOCK_EX)."""
        d_roles = self._director_roles()
        diff = {k: v for k, v in changes.items() if k in ("run", "director", "max_cost_usd")}
        write_settings(self.project_dir, task, merge_settings(read_settings(self.project_dir, task, director_roles=d_roles), diff), director_roles=d_roles)

    def _close_file(self, task: str, outcome: str) -> None:
        """Write ``run: closed`` and ``outcome`` to the settings file (the caller holds the board's LOCK_EX)."""
        d_roles = self._director_roles()
        write_settings(self.project_dir, task, merge_settings(read_settings(self.project_dir, task, director_roles=d_roles),
                                                              {"run": RUN_CLOSED, "outcome": outcome}), director_roles=d_roles)

    @staticmethod
    def run_state(t: Dict[str, Any]) -> str:
        """Whether the task runs now: the settings file's ``run``; a task without one is a draft."""
        return t.get("run") or RUN_DRAFT

    @staticmethod
    def _superseded(state: Mapping[str, Any], task: Mapping[str, Any], item: Mapping[str, Any]):
        """A delegated result can only settle work under the decision it started with."""
        if item.get("delegated_for") and item.get("run"):
            start = state["entries"].get(item["run"]) or {}
            if "ruling_id" in start and start["ruling_id"] != transfer.project(task)[item["key"]]["ruling_id"]:
                return {"started": start["id"], "ruling_id": start["ruling_id"]}
        gate = next((g for g in flow_gates(task["entries"]) if g["reviewer"] == item.get("key")), None)
        if gate and item.get("run"):
            start = state["entries"].get(item["run"]) or {}
            ruling = transfer.project(task)[item["key"]]["ruling_id"]
            if "gate_rounds" in start and (start["gate_rounds"], start.get("ruling_id")) != (gate["rounds"], ruling):
                return {"started": start["id"], "ruling_id": start.get("ruling_id")}
        return None

    def block_item(
        self,
        task: str,
        key: str,
        reason: Summary,
        *,
        author: str = "agent",
        validate: Optional[Callable[[Dict[str, Any]], bool]] = None,
        agent_run: Optional[Mapping[str, Any]] = None,
    ) -> Optional[str]:
        """BLOCKED for item ``key``: a denying gate, or a run ending with ``report --blocked``.

        ``validate(task_state)`` runs first under the lock; False writes nothing and returns
        None. ItemRejected for an item that is done, dropped or already blocked. Returns the
        BLOCKED id."""
        reason = _require_summary(reason)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            self._item_of(t, key)  # ItemRejected for an unknown key; the table refuses an already-ended one
            items = folded(t)
            stale = self._superseded(state, t, items[key])
            if stale:
                return [self._put(state, task, "STALE_REPORT", author=author, item=key, summary=reason,
                                  blocked=True, **stale)]
            served = (items[key].get("delegated_for") or {}).get("item")
            writes = [self._put(state, task, BLOCKED, author=author, item=key, summary=reason)]
            # A final review which cannot run must not bounce back to the writer
            # as a fresh automatic fix. Keep the report and ask a person.
            if served and items[served].get("review_state") == "finish" and items[served].get("delegating"):
                writes.append(self._put(state, task, BLOCKED, author=DEFAULT_HARNESS_AUTHOR,
                                        item=served, summary=reason, review_state="human"))
            return writes

        writes = self._write_items(task, build, validate=validate, terminal=(key, agent_run))
        return writes[0]["id"] if writes else None

    @staticmethod
    def _check_run(t: Mapping[str, Any], key: str, agent_run: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
        """An agent's write (``agent_run``: its ``run_id`` and ``item`` from the environment; None
        for a person or the harness) may only touch the item of its own unfinished run
        (docs/design/form-role-fields.md §3.2, lock 2). Without a ``run_id``, ``item`` must be
        ``key`` and ``key`` must have an unfinished run. An external claim always requires
        its run id and credential, even for an otherwise unbound write. Return that claim
        to the caller for terminal processing."""
        live = [r["started"] for r in pair_runs(t["entries"], item=key) if r["finished"] is None]
        run_id = (agent_run or {}).get("run_id")
        token = (agent_run or {}).get("claim_token")
        claim = next((s for s in live if s.get("external")), None)
        if claim or token:
            if not claim or run_id != claim["id"] or not token or not hmac.compare_digest(
                    claim_digest(token), claim["claim_digest"]):
                raise ItemRejected(f"item {key!r} requires its active claim credential")
            if time.time() >= claim["expires_at"]:
                raise ItemRejected(f"claim for item {key!r} expired")
            return claim
        if agent_run is None:
            return None
        if run_id:
            ok = any(s.get("id") == run_id for s in live)
        else:
            ok = agent_run.get("item") == key and bool(live)
        if not ok:
            raise ItemRejected(f"item {key!r} is not the item of your active run: an agent run writes "
                               f"only for its own item ($BLAST_ITEM)")
        return None

    @staticmethod
    def _close_spec(close: Union[None, str, Mapping[str, Any]],
                    summary: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any], Any]]:
        """(outcome, summary, learnings) of a director's ``close``: an outcome, or an object with
        ``outcome`` and optional ``summary`` (default: the report's) and ``learnings``."""
        if close is None:
            return None
        spec: Mapping[str, Any] = {"outcome": close} if isinstance(close, str) else close
        if not isinstance(spec, Mapping):
            raise ItemRejected(f"close must be an outcome or an object with an outcome, got {close!r}")
        st = str(spec.get("outcome") or "").upper()
        if st not in CLOSED:
            raise ItemRejected(f"close outcome must be one of {CLOSED}, got {spec.get('outcome')!r}")
        text = spec.get("summary")
        return st, (_require_summary(text) if text else summary), spec.get("learnings")

    def _check_answers(self, t: Mapping[str, Any], key: str, directs: bool,
                       answer: Optional[Sequence[str]]) -> List[str]:
        """The guide requests a director's REPORT answers (``--answer``): each key must be an open guide item
        (``is_guide_item``) of this task."""
        names = [n for n in dict.fromkeys(answer or ()) if n]
        if not names:
            return []
        if not directs:
            raise ItemRejected(f"item {key!r}: --answer is for a director's REPORT (the planner answering guide requests)")
        items = folded(t)
        d_roles = self._director_roles()
        for n in names:
            if n not in items:
                raise ItemRejected(f"answer: this task has no item {n!r}")
            if not is_guide_item(items, items[n], d_roles):
                raise ItemRejected(f"answer: item {n!r} is not a guide request (a worker's yield to the planner)")
            if item_state(t, n) in ("done", "dropped"):
                raise ItemRejected(f"answer: guide request {n!r} is already {item_state(t, n)}")
        return names

    @staticmethod
    def _check_retest(t: Mapping[str, Any], key: str, answers: Sequence[str], retest: Optional[Sequence[str]],
                      roles: Mapping[str, RoleTraits]) -> List[Tuple[str, str, Optional[str]]]:
        """Return the test step, requesting writer and optional legacy delegation field."""
        names = [n for n in dict.fromkeys(retest or ()) if n]
        if not names:
            return []
        items = folded(t)
        if not answers:
            raise ItemRejected(f"item {key!r}: --retest goes with --answer (the answer to a guide request)")
        bindings = flow_bindings(t["entries"])
        out: List[Tuple[str, str, Optional[str]]] = []
        for g in answers:
            parent = items[g].get("parent")
            frozen = bindings.get(parent, {}).get("frozen_by", ())
            for name in names:
                if name in frozen:
                    if stored_state(items[name]) != DONE_KEY or items[name].get("run"):
                        raise ItemRejected(f"item {key!r}: test step {name!r} is not settled")
                    if not any(helper == name for helper, _, _ in out):
                        out.append((name, parent, None))
                    continue
                helper = f"{delegation.container_of(items, parent) or parent}/{name}"
                value = (items[parent].get("form_values") or {}).get(name)
                h = items.get(helper)
                ok = (isinstance(value, Mapping) and value.get("phase") == "before" and h is not None
                      and getattr(roles.get(h.get("role") or ""), "freeze_diff", False)
                      and stored_state(h) in (DONE_KEY, BLOCKED_STATE))
                if not ok:
                    raise ItemRejected(f"item {key!r}: nothing to retest as {name!r}: {parent!r} has no settled "
                                       f"upstream test step or frozen delegate for {name!r}")
                if (helper, parent, name) not in out:
                    out.append((helper, parent, name))
        return out

    def _check_unfreeze(self, t: Mapping[str, Any], key: str, directs: bool, unfreeze: Optional[Sequence[str]],
                        retries: Sequence[str], answers: Sequence[str],
                        roles: Mapping[str, RoleTraits]) -> Optional[Tuple[str, str, List[Dict[str, Any]]]]:
        """``(cwd, tree, refreeze)`` for a director's ``--unfreeze``. The writers are the retried items and the
        items whose guide requests it answers; each path must already be frozen for one of them."""
        paths = [p for p in dict.fromkeys(unfreeze or ()) if p]
        if not paths:
            return None
        if not directs:
            raise ItemRejected(f"item {key!r}: --unfreeze is for a director's REPORT")
        if not (retries or answers):
            raise ItemRejected(f"item {key!r}: --unfreeze goes with --retry or --answer")
        items = folded(t)
        named = [*retries, *((items.get(g) or {}).get("parent") for g in answers)]
        writers: List[str] = []
        frozen: Dict[str, List[str]] = {}  # freeze item -> approved paths
        found: set = set()
        for writer in dict.fromkeys(k for k in named if k):
            for fk, _, held in delegation.frozen_for(items, t["entries"], writer, roles):
                hit = [p for p in paths if p in held]
                if hit:
                    writers.append(writer)
                    found.update(hit)
                    frozen[fk] = list(dict.fromkeys([*frozen.get(fk, []), *hit]))
        missing = [p for p in paths if p not in found]
        if missing:
            raise ItemRejected(f"unfreeze: not frozen for the retried or answered writer: {', '.join(missing)}")
        cwds = set()
        for writer in dict.fromkeys(writers):
            if any(r["finished"] is None and not is_comment_run(r["started"])
                   for r in pair_runs(t["entries"], item=writer)):
                raise ItemRejected(f"unfreeze: item {writer!r} is still running")
            cwds.add((delegation.run_start(t["entries"], writer)[1] or {}).get("cwd"))
        cwd = cwds.pop() if len(cwds) == 1 else None
        tree = gittree.tree(cwd) if cwd and os.path.isdir(cwd) else None
        if not tree:
            raise ItemRejected("unfreeze: cannot snapshot one worktree of the writer")
        return cwd, tree, [{"item": fk, "tree": tree, "paths": held} for fk, held in frozen.items()]

    def _check_frozen(self, t: Mapping[str, Any], key: str, roles: Mapping[str, RoleTraits],
                      tree: Optional[str] = None) -> None:
        """A writer's REPORT may not change a file a ``freeze_diff`` item (the tester) froze: refused when any of
        those paths differs between that item's final tree and the working tree now (lock 3 reads the tree)."""
        if not delegation.frozen_for(folded(t), t["entries"], key, roles):
            return
        _, started = delegation.run_start(t["entries"], key)
        cwd = (started or {}).get("cwd")
        changes = delegation.frozen_changes(folded(t), t["entries"], key, roles, tree or self._tree_of(t, key), cwd)
        if changes:
            raise ItemRejected(delegation.frozen_message(key, changes))

    def _check_frozen_retry(self, t: Mapping[str, Any], key: str) -> None:
        """A plain retry (no --unfreeze) of a writer that is still blocked by frozen-path changes is
        doomed: refuse it immediately so the same wall is not hit again.  Uses the fleet's roles so
        no caller needs to supply them.  A retry accompanied by --unfreeze goes through
        report_item/_check_unfreeze instead and never reaches retry_item, so this guard cannot
        block a legitimate unfreeze-retry.  A non-frozen BLOCKED retry is unaffected (frozen_for
        returns [] when no freeze_diff item is done or the item has no changes)."""
        try:
            roles = self.fleet().role_traits()
        except Exception:  # noqa: BLE001
            return  # unbound engine: no fleet, no freeze concept
        if not delegation.frozen_for(folded(t), t["entries"], key, roles):
            return
        _, started = delegation.run_start(t["entries"], key)
        cwd = (started or {}).get("cwd")
        changes = delegation.frozen_changes(folded(t), t["entries"], key, roles, self._tree_of(t, key), cwd)
        if changes:
            lines = "; ".join(f"{fk}: {', '.join(paths[:8])}" for fk, paths in changes)
            raise ItemRejected(
                f"item {key!r}: retry refused — it still has frozen paths changed ({lines}). "
                f"A director must approve the changes with --unfreeze (on a REPORT with --retry {key!r}), "
                f"or the writer must restore the frozen files before retrying.")

    def _check_test_evidence(self, key: str, form: Mapping[str, Any], tree: Optional[str],
                             *, require_red: bool) -> None:
        """Check cited evidence against the report snapshot and the tester's red requirement."""
        tests = form.get("tests")
        match = re.search(r"tests: (refs/\S+\.tests\.json)", tests if isinstance(tests, str) else "")
        if not match:
            return
        try:
            result = json.loads(self.resolve_ref_path(match[1]).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if tree:
                raise ItemRejected(f"report commit: unreadable test evidence {match[1]}") from exc
            return
        if tree and (not isinstance(result, dict) or result.get("tree") != tree):
            raise ItemRejected("report commit: test evidence does not match the current tree; re-run tests")
        if require_red and form.get("criteria") != "unclear" and result.get("exit_code") == 0:
            raise ItemRejected(
                f"item {key!r}: the tests all pass, so nothing is red: write tests for the behavior that is "
                f"still missing, or set criteria to unclear when the acceptance criteria cannot be tested")

    def report_item(
        self,
        task: str,
        key: str,
        summary: Summary,
        *,
        roles: Mapping[str, RoleTraits],
        items: Optional[Iterable[Union[Item, Mapping[str, Any]]]] = None,
        drop: Optional[Sequence[str]] = None,
        retry: Optional[Sequence[str]] = None,
        pins: Optional[Sequence[str]] = None,
        deferred: Optional[Sequence[str]] = None,
        verified: Optional[Sequence[str]] = None,
        close: Union[None, str, Mapping[str, Any]] = None,
        refs: Optional[List[Mapping[str, str]]] = None,
        author: str = "agent",
        before_write: Optional[Callable[[str], List[Mapping[str, str]]]] = None,
        form: Optional[Mapping[str, Any]] = None,
        next_: Any = None,
        templates: Optional[Mapping[str, Any]] = None,
        limits: ItemLimits = DEFAULT_ITEM_LIMITS,
        returns: Optional[Mapping[str, Any]] = None,
        declined: bool = False,
        agent_run: Optional[Mapping[str, Any]] = None,
        retest: Optional[Sequence[str]] = None,
        answer: Optional[Sequence[str]] = None,
        check: Optional[Mapping[str, Any]] = None,
        flow: Optional[Mapping[str, Any]] = None,
        unfreeze: Optional[Sequence[str]] = None,
    ) -> str:
        """End item ``key`` with a REPORT: its form is complete.

        ``answer`` (keys) is for the director: each must be an open guide request of this task
        (an implementer's yield to the planner); the REPORT's summary is written as the planner's REPORT on each
        (next ``done``), and the waiting implementer resumes with it in its own session. Answering never drops it.

        ``retest`` names upstream frozen test steps or legacy before fields to reopen
        with the guide answer. The writer waits while the tester resumes its session.

        ``unfreeze`` (director only, with ``retry`` or ``answer``) approves the writer's working-tree version of
        frozen test paths: the REPORT keeps ``refreeze``, their new baseline (``delegation.approvals``).

        ``returns`` is for the harness closing a role-less container (docs/design/work-item-forms.md
        §3.3): the ``{child_key: form}`` its branch returned, kept as the container's output.

        Every item with a role carries a form (docs/design/work-item-forms.md §3, §4): ``form``
        (field -> value) is validated against the item's schema (every required field missing is
        refused) and the REPORT keeps the completed form. The route is the creator's prefilled
        ``next``, which may be a {choice: next} mapping read against the form; only a director (or a
        person on a ``human`` item) may override it with ``next_`` (a key, a list or ``done``; empty
        on purpose is ``""``), and only a director may pass ``items``. The resolved ``next`` may name
        only siblings that were not run yet (or new ones, from ``items``), and ``done`` only when the
        creator's ``next`` has it. In the same append every ``staged`` sibling it names becomes
        ``open`` (write-time activation).

        A worker's REPORT while a person's message is queued behind the run routes nothing: the next
        turn does. A follow-up turn (the item was done before, a person's reply reopened it) keeps
        the ``next`` it chose then and activates nothing; its REPORT names that first one
        (``followup``).

        A director's REPORT (its role has ``directs`` set) must carry ``items``, ``retry`` or
        ``close``, and in the same append the engine writes: a DROP of ``drop`` and of every blocked
        item not in ``retry``, each with its dependants; a RETRY per key in ``retry``; the new
        ITEMs, with ``approve`` set from the task's ``approve`` setting; and RESOLVE_TASK for
        ``close`` (an outcome, or ``{"outcome", "summary", "learnings"}``). Learnings are pushed to
        memory after the append, as resolve_task does. ItemRejected, writing nothing, when any rule
        is broken. ``before_write(id)`` may attach files: it gets the REPORT id and returns refs.
        A ``summary`` the rules refuse is reported together with the form's problems. A text value of
        ``form`` over LONG_TEXT_CHARS is saved as ``refs/<task>/<key>-<n>-<NAME>.md`` (removed again when
        the write fails) and the REPORT keeps its file value.
        A ``human`` item's report is read over the values already ticked on it (``check_human_item``).
        ``check`` is that method's patch: while it leaves the checklist unsettled the one record written is
        an ITEM_UPDATED, whose id is returned ("" when nothing changed); once settled, ``summary`` is
        replaced by the checklist's.

        ``flow`` (director only, never with ``items`` or ``close``) is a declarative flow
        (docs/design/declarative-flows.md §2): it is compiled under the board lock and the REPORT, its
        FLOW record and the ITEMs are one atomic batch. Sending the request of a committed flow REPORT
        again returns that REPORT's id and writes nothing.

        Returns the REPORT id."""
        if flow is not None and (items is not None or close is not None):
            raise ItemRejected("flow cannot be combined with items or close")
        # the request's identity, taken before anything rewrites its parts
        given = list(items) if items is not None else None
        items = given
        request = hashlib.sha256(json.dumps(
            [flow, summary, form, next_, given, drop, retry, pins, deferred, verified, close, refs, answer,
             retest, check, returns, declined, *([unfreeze] if unfreeze else [])],
            sort_keys=True, default=lambda v: v.to_fields() if isinstance(v, Item) else str(v)).encode()).hexdigest()
        replayed: List[str] = []
        bad_summary: Optional[str] = None
        try:
            summary = _require_summary(summary)
        except ValueError as e:  # nothing is written: build() raises it with the form's problems
            bad_summary, summary = str(e), {"title": "", "points": []}
        batch = self._as_items(items)
        drop_keys = self._keys(drop, "drop")
        retry_keys = self._keys(retry, "retry")
        if pins and len(retry_keys) != 1:
            raise ItemRejected("pin needs exactly one retry target")
        if deferred and not retry_keys:
            raise ItemRejected("defer needs a retry target")
        closing = self._close_spec(close, summary)
        resolved_templates = self.task_templates(task, templates)
        defaults = self.form_defaults()
        pushed: List[Dict[str, Any]] = []
        spilled: List[str] = []

        checkpoint: ContextManager[None] = nullcontext()

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            nonlocal summary, bad_summary, form, checkpoint
            item = self._item_of(t, key)
            st = item_state(t, key)
            if check is not None:
                if item.role != HUMAN_ROLE:
                    raise ItemRejected(f"item {key!r} has role {item.role!r}: only a {HUMAN_ROLE!r} item can be checked")
                stored = stored_state(folded(t)[key])
                if stored != OPEN:
                    raise ItemRejected(f"item {key!r} is {stored}: only an open item can be checked")
                schema = report_schema(item, resolved_templates, defaults) or ()
                merged = self._merge_checks(key, schema, folded(t)[key].get("form_values") or {}, check)
                if not checklist_complete(schema, merged):
                    if merged == (folded(t)[key].get("form_values") or {}):
                        return []
                    patch = self._event(state, task, ITEM_UPDATED, item=key,
                                        changes={"form_values": merged or None}, author=author)
                    self._apply(state, patch)
                    return [patch]
                summary, bad_summary, form = checklist_summary(schema, merged), None, merged
            if st in ("done", "dropped"):
                raise ItemRejected(f"item {key!r} is already {st}")
            if st == "staged":
                raise ItemRejected(f"item {key!r} is staged: no next has activated it yet")
            traits = roles.get(item.role) if item.role else RoleTraits()
            if traits is None:
                raise ItemRejected(f"item {key!r} has unknown role {item.role!r}")
            summary_errors: List[str] = [f"summary: {bad_summary}"] if bad_summary else []
            if not bad_summary and item.role not in (None, HUMAN_ROLE):
                try:  # an agent's REPORT: a short summary, never cut for it
                    validate_summary(summary, max_total=REPORT_SUMMARY_MAX_CHARS)
                except ValueError as e:
                    summary_errors.append(f"summary: an agent REPORT's title and points together are at most "
                                          f"{REPORT_SUMMARY_MAX_CHARS} chars: {e}. Move long content to a form field "
                                          f"(a <NAME> section of --form -)")
            directs = bool(traits.directs)
            # A flow-synthesized group container (director role + flow_id + children) is closed
            # by the harness, not by an agent run; treat it as a non-director for report purposes
            # so it does not go through _check_director_report's "must carry items or close" gate.
            if directs and item.flow_id:
                _fld = folded(t)
                _d_roles = directors_of(t, *(r for r, tr in roles.items() if tr.directs))
                if is_container(item, _fld, _d_roles):
                    directs = False
            if flow is not None and not directs:
                raise ItemRejected(f"item {key!r} has role {item.role!r}: only a director may send a flow")
            compiled = None
            report_batch = batch
            if flow is not None:
                taken = items_of(t["entries"])
                flow_id = f"f{1 + sum(r.get('action') == 'FLOW' for r in t['entries'])}"
                # (Y) Always pass creator for director turns (directs=True) so that compiled
                # children get parent=creator.key.  The old guard (item.next is not None)
                # was for the "must prefill done" restriction, which is lifted under the new
                # container model: a director turn dispatching children is always a container.
                compiled = flow_ir.compile_flow(
                    flow, roles=roles, task=t, limits=limits, approve=t.get("approve") or "none",
                    templates=resolved_templates, form_defaults=defaults, flow_id=flow_id,
                    creator=item if directs else None)
                clash = [it.key for it in compiled.items if it.key in taken]
                if clash:
                    raise ItemRejected(f"flow item(s) {', '.join(clash)} are already on the board")
                report_batch = list(compiled.items)
            taken_items = items_of(t["entries"])
            gate = next((g for g in flow_gates(t["entries"]) if g["reviewer"] == key), None)
            listed = (form or {}).get("fix_targets")
            if gate and listed is not None:
                allowed = [k for k in gate["targets"] if stored_state(folded(t)[k]) != DROPPED]
                if (not isinstance(listed, list) or not listed or len(set(map(str, listed))) != len(listed)
                        or not all(k in allowed for k in listed)):
                    raise ItemRejected(f"item {key!r}: fix_targets must be a non-empty list, without duplicates, "
                                       f"of {', '.join(allowed)}; got {listed!r}")
            answers = self._check_answers(t, key, directs, answer)
            retests = self._check_retest(t, key, answers, retest, roles)
            has_next = next_ is not None or item.next is not None
            enveloped = (item.role is not None or has_next or form is not None
                         or bool(item.template) or bool(item.form))
            drop_names: List[str] = []
            if not directs:
                if next_ is not None and item.role != HUMAN_ROLE:
                    raise ItemRejected(
                        f"item {key!r} has role {item.role!r}, which does not direct: its report may not "
                        f"choose next; the route is the creator's prefilled next")
                if drop_keys or retry_keys or closing or report_batch:
                    raise ItemRejected(
                        f"item {key!r} has role {item.role!r}, which does not direct: its report may not "
                        f"carry items, drop, retry or close")
            else:
                drop_names = self._check_director_report(t, item, report_batch, drop_keys, retry_keys, closing, roles,
                                                         answering_guides=bool(answers))

            refrozen = self._check_unfreeze(t, key, directs, unfreeze, retry_keys, answers, roles)

            if declined and item.role != HUMAN_ROLE:
                raise ItemRejected(f"item {key!r} has role {item.role!r}: only a {HUMAN_ROLE!r} item may be declined")
            if declined and form:
                raise ItemRejected(f"item {key!r}: a declined report takes no form values")

            cur = folded(t).get(key) or {}
            # a settling check's form is already the merge: merging again would restore what it cleared
            if item.role == HUMAN_ROLE and check is None and not declined and cur.get("form_values"):
                form = {**cur["form_values"], **(form or {})}
            worker = not directs and item.role != HUMAN_ROLE
            queued = worker and bool(cur.get("queued"))
            followup = None
            if worker and not queued:  # the REPORT that last completed it: this is a follow-up turn
                first = next((p["changes"]["result"] for p in reversed(t.get("patches") or ())
                              if p.get("item") == key and (p.get("changes") or {}).get("result")), None)
                followup = report_origin(t["entries"], first)

            formd: Optional[Dict[str, Any]] = None
            nxt: Optional[List[str]] = None
            activates: List[str] = []
            route_problems: List[str] = []
            passed = worker and not queued and not followup and cur.get("next_chosen")  # routed already
            if enveloped:
                formd, nxt, activates, route_problems = self._check_envelope(
                    t, item, report_batch, form, next_, summary, resolved_templates, declined=declined,
                    route=not (queued or followup or passed),
                    file_exists=self._ref_file_exists,
                    form_defaults=defaults, summary_errors=summary_errors)
            elif summary_errors:
                raise ItemRejected(f"item {key!r}: {'; '.join(summary_errors)}")
            writer = (report_commit.writer_run(
                          t, key, item.role, self._bound().roots, agent_run,
                          delegation.approved_paths(folded(t), t["entries"], key, roles))
                      if worker and traits.writes and item.role else None)
            tree = gittree.tree(writer["cwd"]) if writer else None
            if writer and not tree:
                raise ItemRejected("report commit: cannot snapshot the worktree")
            require_red = worker and (not queued or bool(writer)) and not followup and getattr(
                roles.get(item.role), "freeze_diff", False)
            if formd and (tree or require_red):
                self._check_test_evidence(key, formd, tree, require_red=require_red)
            if worker and (not queued or writer) and not declined:
                self._check_frozen(t, key, roles, tree)
            if formd and form:  # before role_values / _settlement, which copy values off the form
                self._spill_long_values(t, task, key, report_schema(item, resolved_templates, defaults) or (),
                                        formd, list(form), spilled, author)

            # A halting test report must not release a plain seq edge or count as completed work.
            halted = bool(item.flow_id and require_red and formd and any(
                f.halt_on and halts(formd, {f.name: f.halt_on})
                for f in report_schema(item, resolved_templates, defaults) or ()))
            if halted:
                nxt, activates = None, []
            elif passed:
                nxt = _as_next(cur.get("next_chosen"))
            pending: List[str] = []
            if worker and not queued and not declined and formd is not None:
                schema = report_schema(item, resolved_templates, defaults) or ()
                if any(f.type == ROLE for f in schema):
                    base = item_base_tree(t["entries"], key)
                    values = delegation.role_values(schema, cur.get("form_values") or {}, folded(t), key,
                                                    tree or self._tree_of(t, key), base)
                    formd = {**formd, **values}
                    pending = delegation.pending_fields(values)
                    self._check_delegates(t, key, pending, values, roles)

            eid = self._next_id(state, task, MSG)
            extra = before_write(eid) if before_write else []
            fields: Dict[str, Any] = {
                "author": author, "item": key, "summary": summary,
                "refs": merge_refs(validate_refs(refs), extra or []),
            }
            stale = self._superseded(state, t, cur)
            if stale:
                return [self._put(state, task, "STALE_REPORT", **fields, form=formd, **stale)]
            if declined:
                fields["declined"] = True
            if followup:
                fields["followup"] = followup
                nxt = _as_next(cur.get("next_chosen"))
            if returns is not None:
                fields["returns"] = dict(returns)
            if report_batch:
                fields["items"] = [it.key for it in report_batch]
            if compiled:
                fields["flow_id"] = compiled.flow_id
            # a REPORT that moves a flow keeps who sent it and what, to answer a re-send (``fresh``)
            if compiled or any((it := taken_items.get(k)) and it.flow_id for k in (key, *retry_keys, *drop_keys)):
                fields["request"] = request
                run = (agent_run or {}).get("run_id") or cur.get("run")
                if run:
                    fields["source_run"] = run
            stopped = [g for g in flow_gates(t["entries"])
                       if g["stage"] == "stopped" and g["review_state"] == "planner"]
            retries: Dict[str, List[str]] = {}
            for k in retry_keys:  # several targets of one stopped gate are one RETRY of its card
                g = gate_of(stopped, k)
                targets = retries.setdefault(g["card"] if g else k, [])
                if g and k in g["targets"]:
                    targets.append(k)
            for card_key, targets in retries.items():  # defer, pin and the rework share this set
                g = next((g for g in stopped if g["card"] == card_key), None)
                if g:
                    targets[:] = retry_set(t, g, targets)
            if drop_keys:
                fields["drop"] = drop_keys
            if retry_keys:
                fields["retry"] = retry_keys
                cards = transfer.project(t)
                defer = set(deferred or ())
                remaining = set(defer)
                dispositions = {}
                for dest in [d for k, targets in retries.items() for d in (targets or [k])]:
                    states = {r["id"]: "deferred" if r["id"] in defer else "still_open"
                              for r in cards[dest]["open"]}
                    if states:
                        dispositions[dest] = states
                        remaining.difference_update(states)
                if remaining:
                    raise ItemRejected("defer must reference an open finding of a retry target")
                if dispositions:
                    fields["dispositions"] = dispositions
            if closing:
                fields["close"] = closing[0]
            if enveloped:
                if not directs or has_next or nxt is not None:
                    fields["next"] = nxt
                if route_problems:
                    fields["route_error"] = "; ".join(route_problems)[:SUMMARY_MAX_CHARS]
                if formd is not None:
                    fields["form"] = formd
                if activates:
                    fields["activates"] = activates
            if halted:
                fields["halted"] = True
            if pending:
                fields["delegating"] = True
                if delegation.container_of(folded(t), key) and not any(values[n].get("individual") for n in pending):
                    fields["passes"] = True
                else:  # activated when the fields resolve
                    fields.pop("activates", None)
            blocked = None
            if worker and not queued:
                verdict, settle, blocked = self._settlement(t, key, eid, formd or {}, resolved_templates, defaults)
                if verdict:
                    fields["verdict"] = verdict
                if settle:
                    fields["settle"] = settle
            if gate and formd:
                verdict = str(formd.get("verdict") or "").lower()
                fields["verdict"] = verdict
                fields["findings_for"] = list(formd.get("fix_targets") or gate["targets"]) \
                    if verdict == "fail" else list(gate["targets"])
            if verified and gate:
                opened = {d: {r["id"] for r in transfer.project(t)[d]["open"] if r["item"] == key}
                          for d in gate["targets"]}
                if not set(verified) <= set().union(*opened.values()):
                    raise ItemRejected("verified must reference open findings of this gate")
                fields["dispositions"] = {d: dict.fromkeys([v for v in verified if v in ids], "verified")
                                          for d, ids in opened.items() if ids.intersection(verified)}
            elif verified:
                prior = {r["id"] for r in transfer.project(t)[key]["open"] if r["item"] == key}
                if not fields.get("verdict") or not set(verified) <= prior:
                    raise ItemRejected("verified must reference open findings of this delegate")
                target = cur["delegated_for"]["item"]
                fields["dispositions"] = {target: dict.fromkeys(verified, "verified")}
            if refrozen:
                cwd, snapshot, fields["refreeze"] = refrozen
                if gittree._git(cwd, "update-ref", f"refs/blast/{task}/unfreeze/{eid}", snapshot) is None:
                    raise ItemRejected("unfreeze: cannot pin the approved tree")
            report = self._put(state, task, REPORT, **fields)
            if writer and tree:
                checkpoint = report_commit.publish(writer, report, tree)
            writes = [report]
            if compiled:
                writes.append(self._put(
                    state, task, "FLOW", author=author, source=key, flow_id=compiled.flow_id,
                    version=flow_ir.FLOW_VERSION, spec=flow, root_keys=list(compiled.root_keys),
                    bindings=compiled.bindings, review_gates=compiled.review_gates))
                # already validated and approval-mounted by the compiler
                writes += [self._put_item(state, task, replace(it, by=key, under=report["id"]), author)
                           for it in compiled.items]
            for helper, parent, name in retests:
                if name is None:
                    changes = {helper: {"result": None, "attempts": 0, "handoff": report["id"]}}
                    entry = self._put(state, task, "FLOW_LOOP", author=DEFAULT_HARNESS_AUTHOR,
                                      flow_id=folded(t)[helper]["flow_id"], gate_key="@bindings",
                                      source=report["id"], changes=changes)
                    writes += [entry] + self._set_item(state, task, entry, director_roles=self._director_roles())
                    continue
                rounds = int(folded(t)[helper].get("rounds") or 1) + 1  # a settled delegate has run once
                entry = self._put(state, task, DELEGATE, author=DEFAULT_HARNESS_AUTHOR, item=helper,
                                  delegated_for={"item": parent, "field": name}, rounds=rounds, handoff=report["id"],
                                  summary=summary_of(f"retest {name} of {parent}: {helper} rewrites its tests"))
                writes += [entry] + self._set_item(state, task, entry, director_roles=self._director_roles())
            for g in answers:  # the planner's answer: its REPORT on each guide request, which wakes the waiting worker
                writes.append(self._put(state, task, REPORT, author=author, item=g, refs=[], summary=summary, next=["done"]))
            if blocked:
                # The served item owns the allowance, even when siblings share a delegate.
                served = folded(t)[blocked[0]]
                field_name = cur["delegated_for"]["field"]
                pending_field = (served.get("form_values") or {}).get(field_name) or {}
                review = {}
                if pending_field.get("phase") != "before":
                    review["review_state"] = "human" if served.get("review_state") == "finish" else "planner"
                writes.append(self._put(state, task, BLOCKED, author=DEFAULT_HARNESS_AUTHOR, item=blocked[0],
                                        summary=summary_of(blocked[1]), **review))
            if drop_names:
                reason = summary_of(f"dropped by the report of {key}")
                writes.append(self._put(state, task, DROP, author=author, keys=drop_names,
                                        summary=reason))
            for k, targets in retries.items():
                writes.append(self._put(state, task, RETRY, author=author, item=k, summary=summary_of(f"retry {k}"),
                                        **({"targets": targets} if targets else {}),
                                        **({"pins": self._pins(task, pins)} if pins else {})))
            if batch:
                mode = t.get("approve") or "none"
                gated = []
                for it in batch:
                    it = replace(it, by=key, under=report["id"])
                    if it.role != HUMAN_ROLE and (mode == "all" or (
                            mode == "writes" and roles.get(it.role, RoleTraits()).writes)):
                        gated += mount_approval(it)
                    else:
                        gated.append(it)
                # Against the board as it is after the DROP: an item may not wait on a key dropped here.
                for it in validate_add(t, gated, roles=roles, from_handler=False, limits=limits,
                                        templates=resolved_templates, form_defaults=defaults):
                    writes.append(self._put_item(state, task, it, author))
            if closing:
                if item.final or cur.get("final"):
                    turns = items_board(t, director_roles=self._director_roles()).directors
                    cancelled = [k for k, it in turns.items() if k != key and k not in drop_names
                                 and stored_state(it) == OPEN]
                    if cancelled:
                        writes.append(self._put(state, task, DROP, author=author, keys=cancelled,
                                                summary=summary_of("Cancelled by mandatory budget closure")))
                # a task that closes drops the staged branch items nothing activated (work-item-forms.md §3.2)
                left = [k for k, v in folded(t).items() if stored_state(v) == STAGED and k not in activates]
                left += [w["key"] for w in writes if w.get("action") == ITEM and w.get("staged")
                         and w["key"] not in (nxt or ())]
                left = [k for k in dict.fromkeys(left) if k not in drop_names]
                if left:
                    writes.append(self._put(state, task, DROP, author=author, keys=left,
                                            summary=summary_of("never activated: the task closes")))
                outcome, text, learnings = closing
                rid = self._next_id(state, task, MSG)
                pushed[:] = self._plan_learnings(f"{task}:{rid}", learnings, author=author)
                lids = [p["id"] for p in pushed]
                res = new_record(MSG, "RESOLVE_TASK", rid, task, author=author, outcome=outcome, run=RUN_CLOSED,
                                 chosen_idea_id=None, summary=text,
                                 refs=[{"type": "record", "value": report["id"]}] + [{"type": "memory", "value": x} for x in lids],
                                 learning_ids=lids, **({"learnings": pushed} if pushed else {}))
                self._apply(state, res)
                writes.append(res)
            return writes

        def fresh(t: Dict[str, Any]) -> bool:
            """False when this request is already committed: its response was lost. A torn batch leaves
            no REPORT, so it is written again. An agent is recognised by the run it was sent from (its
            own, with that run's claim credential); a caller with no run only while the item has not
            been activated again. Anything else goes on to the usual checks."""
            run_id, token = (agent_run or {}).get("run_id"), (agent_run or {}).get("claim_token")
            if agent_run is not None and not run_id:
                return True  # no source round to tell by
            last = next((r for r in reversed(t["entries"]) if r.get("action") == REPORT and r.get("item") == key
                         and (not run_id or r.get("source_run") == run_id)), None)
            if not last or "request" not in last:
                return True
            if run_id:
                start = next((r for r in t["entries"] if r.get("id") == run_id), {})
                if start.get("item") != key or bool(start.get("external")) != bool(token) or (
                        token and not hmac.compare_digest(claim_digest(token), start["claim_digest"])):
                    return True  # not the run that reported: _check_run judges it
            state = item_state(t, key)
            if last["request"] == request and (run_id or state in ("done", "staged", "dropped")):
                replayed.append(last["id"])
                return False
            if state == "done":
                raise ItemRejected(f"item {key!r} is already done: its committed report "
                                   f"{last['id']} has different content")
            return True

        try:
            written = self._write_items(task, build, committed=spilled.clear, checkpoint=lambda: checkpoint,
                                        validate=fresh,
                                        terminal=(key, agent_run))
            eid = written[0]["id"] if written else next(iter(replayed), "")
        except BaseException:
            self._remove_refs(spilled)
            raise
        self._push_planned_learnings(pushed, task_id=task)
        return eid

    @staticmethod
    def _merge_checks(key: str, schema: Sequence[Field], current: Mapping[str, Any],
                      patch: Mapping[str, Any]) -> Dict[str, Any]:
        """``current`` with ``patch`` written over it; an empty value takes a field back. ItemRejected for
        an unknown, locked or wrongly typed field."""
        if not patch:
            raise ItemRejected(f"item {key!r}: nothing to check")
        by_name = {f.name: f for f in schema}
        errors = [f"{n}: expected a boolean" for n, v in patch.items()
                  if n in by_name and by_name[n].type == "boolean" and not isinstance(v, bool)]
        try:
            validate_form(schema, patch, filler="output", complete=False, spill=True)
        except FormRejected as e:
            errors += [x for x in e.errors if x not in errors]
        if errors:
            raise ItemRejected(f"item {key!r}: form refused: {'; '.join(errors)}")
        merged = {**current, **patch}
        return {n: v for n, v in merged.items() if v not in (None, "", [])}

    def check_human_item(self, task: str, key: str, patch: Mapping[str, Any], *,
                         roles: Mapping[str, RoleTraits], author: str = "human",
                         templates: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Tick (or fill) fields of the open ``human`` item ``key``, under the task lock. While a required
        field is still unmet the values are only stored (ITEM_UPDATED ``form_values``); the patch that
        meets the last one writes the item's REPORT with a summary of its own, which ends the item and
        routes it like any report. Returns ``{"settled", "form_values"}`` and, when settled,
        ``report_id``. ItemRejected, writing nothing, for any other item or a value the form refuses."""
        eid = self.report_item(task, key, "checklist", roles=roles, author=author, templates=templates,
                               check=dict(patch))
        t = self.get_blackboard_state()["tasks"][task]
        values = dict(folded(t)[key].get("form_values") or {})
        settled = any(e.get("id") == eid and e.get("action") == REPORT for e in t["entries"])
        return {"settled": settled, "form_values": values, **({"report_id": eid} if settled else {})}

    def upsert_human_todos(self, task: str, title: str, todos: Sequence[Mapping[str, Any]], *,
                           roles: Mapping[str, RoleTraits], author: str = "human") -> Dict[str, Any]:
        """Add ``todos`` (``forms.todo_fields``; a missing ``id`` is numbered) to the task's own open to-do
        list, else start one: a top-level ``human`` item ``human-todos[-n]``. A to-do of an id already on
        the list replaces its definition and keeps its tick. Returns ``{"key", "fields", "created"}``,
        ``fields`` the ids given."""
        if not isinstance(todos, list) or not todos or not all(isinstance(x, Mapping) for x in todos):
            raise ValueError("todos must be a non-empty JSON array of objects")
        templates = self.task_templates(task)
        defaults = self.form_defaults()
        if any(x.get("id") is not None and not isinstance(x["id"], str) for x in todos):
            raise ValueError("todos: id must be a string")
        out: Dict[str, Any] = {}

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            items, stored = items_of(t["entries"]), folded(t)
            own = re.compile(r"^human-todos(-\d+)?$")
            cur = next((it for k, it in reversed(list(items.items()))
                        if own.match(k) and it.role == HUMAN_ROLE and not it.parent and not it.by
                        and stored_state(stored[k]) == OPEN), None)
            old = {f["name"]: f for f in (cur.form or {}).get("fields") or ()} if cur else {}
            taken, n, named = set(old) | {x.get("id") for x in todos}, 0, []
            for todo in todos:
                if not todo.get("id"):
                    n += 1
                    while f"todo_{n}" in taken:
                        n += 1
                    todo = {**todo, "id": f"todo_{n}"}
                named.append(todo)
            new = todo_fields(named)
            fields = list({**old, **{f["name"]: f for f in new}}.values())
            out.update(fields=[f["name"] for f in new], created=cur is None)
            if cur is not None:
                out["key"] = cur.key
                if fields == list(old.values()):
                    return []
                item = cur.with_form(FormSpec.custom_wire(fields))
                item_schema(item, templates)
                return [self._put(state, task, ITEM, author=author, revises=True, **item.to_fields())]
            i = 1
            while (key := "human-todos" if i == 1 else f"human-todos-{i}") in items:
                i += 1
            out["key"] = key
            item = Item(key=key, input_prompt=title, role=HUMAN_ROLE, next=DONE_KEY, output_form=FormSpec.custom_wire(fields))
            return [self._put_item(state, task, it, author) for it in validate_add(
                t, [item], roles=roles, from_handler=False, templates=templates, form_defaults=defaults)]

        self._write_items(task, build)
        return out

    def _save_text(self, stem: str, text: str, created: List[str]) -> str:
        """``text`` as ``<stem>.md`` under refs/; a different file already there is kept and the copy
        numbered. ``created`` gets the path when it is new. Returns the path."""
        rel, i = f"{stem}.md", 1
        data = text.encode("utf-8")
        while True:
            path = self.resolve_ref_path(rel)
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                created.append(rel)
                path.write_bytes(data)
                return rel
            if path.read_bytes() == data:
                return rel
            i += 1
            rel = f"{stem}-{i}.md"

    def _remove_refs(self, rels: Sequence[str]) -> None:
        for rel in rels:
            self.resolve_ref_path(rel).unlink(missing_ok=True)

    def _spill_long_values(self, t: Dict[str, Any], task: str, key: str, schema: Sequence[Field],
                           formd: Dict[str, Any], written: Sequence[str], created: List[str],
                           author: str = "agent") -> None:
        """Replace each ``text_too_long`` value this report ``written`` into ``formd`` by the file value
        of a copy ``refs/<task>/<key>-<n>-<NAME>.md`` (n = the item's run number, as in
        ``-<n>-prompt.md``). A creator's prefill stays as it is."""
        n = max(1, sum(1 for e in t["entries"] if e.get("action") == "AGENT_STARTED" and e.get("item") == key))
        stem = f"refs/{task}/{key.replace('/', '_')}-{n}-"

        def keep(f: Field, v: Any, name: str) -> Any:
            if not isinstance(v, str) or not text_too_long(f, v):
                return v
            if author != "human":
                try:
                    ok = ref_header(v, strict=True) is not None
                except ValueError as exc:
                    raise ItemRejected(f"item {key!r}: field {f.name!r}: {exc}") from exc
                if not ok:
                    raise ItemRejected(
                        f"item {key!r}: field {f.name!r} is over {LONG_TEXT_CHARS} characters and is saved as a "
                        "refs file, so it must start with a header like a skill: "
                        "`---\\ntitle: ...\\ndescription: ...\\n---` (title — description within "
                        f"{SUMMARY_CHARS} chars), then the body")
            return file_value(self._save_text(stem + name, v, created), v)

        for f in schema:
            v = formd.get(f.name)
            if f.name not in written or v is None or v == f.value:
                continue
            if f.multi:
                formd[f.name] = [keep(f, x, f"{f.name}-{i}") for i, x in enumerate(v, 1)]
            else:
                formd[f.name] = keep(f, v, f.name)

    @staticmethod
    def _check_delegates(t: Mapping[str, Any], key: str, pending: Sequence[str], values: Mapping[str, Any],
                         roles: Mapping[str, RoleTraits]) -> None:
        """ItemRejected when a pending role field cannot be delegated: its role is unknown or directs,
        or the delegate's key is already another item."""
        items = folded(t)
        for name in pending:
            role = values[name]["role"]
            traits = roles.get(role)
            if traits is None or traits.directs or role == HUMAN_ROLE:
                raise ItemRejected(f"item {key!r}: field {name!r} cannot be delegated to role {role!r}")
            helper = delegation.delegate_key(items, key, name, values[name])
            have = items.get(helper)
            if have is not None and (have.get("role") != role or is_planned_item(items, have)):
                raise ItemRejected(f"item {key!r}: field {name!r} needs item {helper!r}, which is taken")

    @staticmethod
    def _check_envelope(t: Dict[str, Any], item: Item, batch: List[Item], form: Optional[Mapping[str, Any]],
                        explicit_next: Any, summary: Dict[str, Any], templates: Optional[Mapping[str, Any]],
                        *, declined: bool = False, route: bool = True, file_exists: Optional[Callable[[str], bool]] = None,
                        form_defaults: Optional[Mapping[str, Any]] = None, summary_errors: Sequence[str] = ()
                        ) -> Tuple[Optional[Dict[str, Any]], Optional[List[str]], List[str]]:
        """The form and ``next`` of a report (see ``report_item``): ``(completed form or None, resolved
        next or None, staged siblings to activate)``. ``route`` off: only the form is checked, no
        ``next`` is read. ItemRejected when the form breaks its schema or ``next`` is not allowed;
        ``summary_errors`` are refused in the same list as the form's."""
        key = item.key
        schema = report_schema(item, templates, form_defaults)
        formd: Optional[Dict[str, Any]] = None
        if schema is not None:
            if declined:
                formd = {}
            else:
                values = dict(form or {})
                try:
                    formd, _warnings = validate_form(schema, values, filler="output", file_exists=file_exists,
                                                     spill=True)
                except FormRejected as e:
                    raise ItemRejected(f"item {key!r}: form refused: {FormRejected([*summary_errors, *e.errors])}")
        elif item.role is not None or form:
            raise ItemRejected(f"item {key!r} has no form to fill")
        if summary_errors:
            raise ItemRejected(f"item {key!r}: form refused: {FormRejected(summary_errors)}")
        if not route:
            return formd, None, [], []
        try:
            resolved = resolve_next_value(item.next, formd or dict(form or {}), explicit_next)
        except ValueError as e:
            raise ItemRejected(f"item {key!r}: {e}")
        nxt = list(resolved) if resolved else None
        board = items_of(t["entries"])
        states = {k: stored_state(v) for k, v in folded(t).items()}
        batch_keys = {it.key for it in batch}
        activates: List[str] = []
        may_done = DONE_KEY in next_targets(item.next)
        problems: List[str] = []
        live: List[str] = []
        for tgt in nxt or ():
            if tgt == DONE_KEY:
                if not may_done:
                    problems.append(f"item {key!r}: next done is the creator's to prefill; "
                                       f"this item's next does not have it")
                    continue
                live.append(tgt)
                continue
            if tgt == key:
                problems.append(f"item {key!r} cannot have itself as next")
                continue
            if tgt in batch_keys:
                live.append(tgt)
                continue
            other = board.get(tgt)
            if other is None:
                problems.append(f"item {key!r}: next {tgt!r} is no item of the task")
                continue
            if other.parent != item.parent:
                problems.append(f"item {key!r}: next {tgt!r} is not a sibling "
                                   f"(parent {other.parent!r}, not {item.parent!r})")
                continue
            if states.get(tgt) == STAGED:
                activates.append(tgt)
            elif states.get(tgt) != OPEN:
                problems.append(f"item {key!r}: next {tgt!r} is already {states.get(tgt)}: next only points forward")
                continue
            live.append(tgt)
        if problems:
            if explicit_next is not None:  # the reporter routed this itself: its own mistake
                raise ItemRejected(problems[0])
            # the route is the creator's: a stale target never refuses the worker's result. The report
            # is written with the targets still valid; with none left its next is empty, the branch
            # stops and the director re-routes it (``route_error`` says why)
            return formd, live or None, activates if live else [], problems
        return formd, nxt, activates, []

    def yield_items(
        self,
        task: str,
        key: str,
        children: Iterable[Union[Item, Mapping[str, Any]]],
        *,
        roles: Mapping[str, RoleTraits],
        summary: Optional[Summary] = None,
        author: str = "agent",
        limits: ItemLimits = DEFAULT_ITEM_LIMITS,
        templates: Optional[Mapping[str, Any]] = None,
        agent_run: Optional[Mapping[str, Any]] = None,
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
        resolved_templates = self.task_templates(task, templates)
        defaults = self.form_defaults()

        checkpoint: ContextManager[None] = nullcontext()

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            nonlocal checkpoint
            if self._check_run(t, key, agent_run):
                raise ItemRejected("an external claim ends with report or report --blocked")
            item = self._item_of(t, key)
            cur = folded(t)[key]
            st = stored_state(cur)
            if st not in (OPEN, RUNNING):
                raise ItemRejected(f"item {key!r} is {st}: only an open or running item may yield")
            if int(cur.get("yields") or 0) >= limits.yields:
                raise ItemRejected(f"item {key!r} already yielded {limits.yields} times (max_yields)")
            if len(batch) > limits.yield_children:
                raise ItemRejected(f"one yield creates at most {limits.yield_children} items")
            traits = roles.get(item.role) if item.role else None
            allowed = traits.yields_to if traits is not None else None
            kids: List[Item] = []
            for it in batch:
                if allowed is not None and it.role is not None and it.role not in allowed:
                    raise ItemRejected(f"item {it.key!r}: a {item.role} may yield only to "
                                       f"{', '.join(allowed) or 'nobody'} (yields_to), not {it.role!r}")
                if it.parent not in (None, key):
                    raise ItemRejected(f"item {it.key!r}: the children of a yield are under {key!r}, not {it.parent!r}")
                kids.append(replace(it, parent=key, next=DONE_KEY if it.next is None else it.next,
                                    by=key))
            new = validate_add(t, kids, roles=roles, from_handler=False, limits=limits, creator=item,
                               yielding=True, templates=resolved_templates, form_defaults=defaults)
            if not new:
                raise ItemRejected(f"the children of {key!r} are all on the board already")
            # Commit any uncommitted worktree changes as a WIP checkpoint, atomically with the
            # board append. This ensures the tree is clean before the next writer starts.
            # writer_run raises ItemRejected when ownership cannot be established (e.g. the run
            # has no recorded baseline); treat that as "no writer to commit for" and skip.
            try:
                writer = (report_commit.writer_run(t, key, item.role, self._bound().roots, agent_run)
                          if traits is not None and traits.writes and item.role else None)
            except ItemRejected:
                writer = None
            if writer:
                tree = gittree.tree(writer["cwd"])
                if not tree:
                    raise ItemRejected("report commit: cannot snapshot the worktree")
                wip_msg = (f"WIP (yield): {key}\n\nBlast-Task: {task}\nBlast-Item: {key}\n")
                checkpoint = report_commit.publish_wip(writer, task, key, tree, message=wip_msg)
            writes = [self._put(state, task, YIELD, author=author, item=key,
                                children=[it.key for it in new],
                                summary=_require_summary(summary or f"{key} yields {', '.join(it.key for it in new)}"))]
            for it in new:
                writes.append(self._put_item(state, task, it, author))
            return writes

        return [e["key"] for e in self._write_items(task, build, checkpoint=lambda: checkpoint)
                if e.get("action") == ITEM]

    @staticmethod
    def _asked_since_wake(t: Dict[str, Any], key: str) -> bool:
        """Director item ``key`` yielded a ``human`` ask card since its last WAKE and the person settled
        it (done): what lets a woken turn close the task RESOLVED (interactive-planner.md §3.2)."""
        entries = t["entries"]
        since = next((i for i in range(len(entries) - 1, -1, -1)
                      if entries[i].get("action") == WAKE and entries[i].get("item") == key), -1)
        items = folded(t)
        for r in entries[since + 1:]:
            if r.get("action") != YIELD or r.get("item") != key:
                continue
            for child in r.get("children") or ():
                it = items.get(child) or {}
                if it.get("role") == HUMAN_ROLE and stored_state(it) == DONE_KEY and not it.get("declined"):
                    return True
        return False

    @staticmethod
    def _siblings_active(t: Dict[str, Any], key: str, role: str = "") -> bool:
        """Some worker item other than director ``key`` is still running, ready or waiting (a person's
        card included): the task goes on without the director's next step."""
        b = items_board(t, ())  # an item with an open run reads running from its stored state
        return any(b.state(k) in ("running", "ready", "waiting") for k, it in b.items.items()
                   if k != key and it.get("role") and not is_director_item(it, directors_of(t, role)))

    @staticmethod
    def _check_review_retry(items: Mapping[str, Any], key: str, *, human: bool = False, note: str = "") -> None:
        item = items[key]
        served = (item.get("delegated_for") or {}).get("item")
        if served and (items.get(served) or {}).get("review_state") == "human":
            raise ItemRejected(f"item {key!r}: retry the blocked parent {served!r} with --note")
        if item.get("review_state") == "human" and not (human and note.strip()):
            raise ItemRejected(f"item {item['key']!r}: final review allowance spent, "
                               "only a person can retry with a non-empty --note")

    @staticmethod
    def _check_director_report(t: Dict[str, Any], item: Item, batch: List[Item], drop: List[str],
                               retry: List[str], closing: Optional[Tuple[str, str, Any]],
                               roles: Mapping[str, RoleTraits], answering_guides: bool = False) -> List[str]:
        """The rules of a director's REPORT (docs/design/work-items.md, Director output).
        Returns the keys its DROP names: ``drop`` and ordinary blocked items not in
        ``retry``, with their dependants. Review decisions wait for explicit action."""
        key = item.key
        cur = folded(t).get(key) or {}
        # a reply turn (a person's message the run answers, not one queued behind it) may only
        # discuss; a turn the harness woke must move the task (interactive-planner.md §3.2)
        wake = cur.get("wake") or item.why or {}
        answering = wake.get("kind") == "message" or (bool(cur.get("reply")) and not cur.get("queued"))
        final = item.final or cur.get("final")
        if closing and not final:
            view = items_board(t, director_roles=directors_of(t, *(r for r, tr in roles.items() if tr.directs)))
            pending = [k for k in view.director_queue if k != key]
            if cur.get("queued"):
                pending.append(key)
            if pending:
                raise ItemRejected(f"cannot close with queued instructions: {', '.join(pending)}. "
                                   "Report without closing and let the queue continue.")
        # a woken turn may hold (a summary-only REPORT) while other work still runs, or answer a
        # person's reply in a thread (docs/design/branch-routing-and-waterfall.md §3.3B, §3.3C)
        # a drained / stuck wake may also end waiting: a text-only REPORT with nothing new to add; the task
        # stays running and the planner is not woken again until new input arrives (t94)
        holding = bool(wake) and (wake.get("kind") in ("thread_reply", "drained", "stuck")
                                  or BlackboardMixin._siblings_active(t, key, item.role))
        if not (batch or retry or closing or answering or holding or answering_guides):
            raise ItemRejected(f"the report of director item {key!r} must carry items, retry or close "
                               f"(a text-only report answers a person's message only, or holds while "
                               f"other items still run, or waits after a drained / stuck wake)")
        if (closing and closing[0] == "RESOLVED" and wake and not answering
                and not BlackboardMixin._asked_since_wake(t, key)):
            raise ItemRejected(
                f"director item {key!r} was woken by the harness, not asked by a person: it may not close "
                f"the task RESOLVED on its own. Yield a `blast bb ask` card so the person confirms closing "
                f"(then close once it is answered), or add the next step; a task whose routes all reach "
                f"done waits for the person by itself")
        if (item.final or cur.get("final")) and not closing:
            raise ItemRejected(f"item {key!r} is final: its report must close the task")
        if closing and (batch or retry):
            raise ItemRejected("a report that closes the task may not add or retry items")
        # Flow-synthesized group containers (inner review groups) carry the creator's director
        # role (flow_id set + children in batch); they are compiled by flow_ir and allowed.
        flow_container_keys_in_batch = {
            it.key for it in batch
            if it.flow_id and (roles.get(it.role) or RoleTraits()).directs
            and any(c.parent == it.key for c in batch)
        }
        for it in batch:
            traits = roles.get(it.role)
            if traits is not None and traits.directs and it.key not in flow_container_keys_in_batch:
                raise ItemRejected(f"item {it.key!r}: a director may not emit an item with director role "
                                   f"{it.role!r}; the task handler adds the next director when the task is idle")
        status = items_board(t, director_roles=directors_of(t, item.role))
        states = {k: status.state(k) for k in status.items}
        gates = [g for g in flow_gates(t["entries"]) if g["stage"] not in GATE_ENDED]
        for k in retry:
            if k not in states:
                raise ItemRejected(f"retry: task has no item {k!r}")
            gate = gate_of([g for g in gates if g["review_state"] == "planner" and g["stage"] == "stopped"], k)
            if gate and k in gate["targets"] and states[k] != "blocked":
                BlackboardMixin._check_review_retry(status.items, gate["card"])
                continue
            if states[k] != "blocked":
                raise ItemRejected(f"retry: item {k!r} is {states[k]}, not blocked")
            BlackboardMixin._check_review_retry(status.items, k)
        for k in drop:
            if k not in states:
                raise ItemRejected(f"drop: task has no item {k!r}")
            if states[k] == "done":
                raise ItemRejected(f"drop: item {k!r} is done and cannot be dropped")
            if k == key:
                raise ItemRejected(f"drop: item {k!r} is the item reporting")
        drop = gate_drop(t, drop) if drop else drop
        both = [k for k in retry if k in drop]
        if both:
            raise ItemRejected(f"item(s) {', '.join(both)} both retried and dropped")
        # A director answering another branch cannot implicitly discard a pending review.
        awaiting = [k for k, s in states.items() if s == "blocked" and status.items[k].get("review_state")]
        protected = {k for k, it in status.items.items() if
                     (it.get("delegated_for") or {}).get("item") in awaiting}
        members = {k for g in gates for k in (g["card"], *g["targets"], g["reviewer"])}
        blocked = [k for k, s in states.items() if s == "blocked" and k != key and k not in retry
                   and k not in awaiting and k not in protected and (k not in members or k in drop)]
        names = BlackboardMixin._drop_set(t, blocked + drop)
        if protected.intersection(names):
            raise ItemRejected("cannot waive a blocked final review")
        if closing and closing[0] == "RESOLVED" and awaiting:
            raise ItemRejected(f"cannot resolve with blocked reviews: {', '.join(awaiting)}")
        for k in awaiting:
            if k in names and status.items[k]["review_state"] == "human":
                raise ItemRejected(f"item {k!r}: a person must decide after the final review")
        clash = [k for k in names if k in retry or k == key]
        if clash:
            raise ItemRejected(f"item(s) {', '.join(clash)} depend on an item this report drops; retry "
                               f"that item too, or drop them as well")
        return names

    # -- agent runs (AGENT_STARTED / AGENT_FINISHED events, see blast/core/runs.py) ------

    def renew_claim(self, task: str, started: str, token: str) -> float:
        """Extend a live external run from now, never reviving an expired lease."""
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            state = self._load_for_write(f, task)
            t = state["tasks"][task]
            key = state["entries"].get(started, {}).get("item")
            if not key or t["run"] == RUN_CLOSED or item_state(t, key) != "running":
                raise ItemRejected("no active claim to renew")
            claim = self._check_run(t, key, {"run_id": started, "claim_token": token})
            if not claim:
                raise ItemRejected("no active claim to renew")
            expires = time.time() + claim["timeout"]
            renewal = self._event(state, task, "CLAIM_RENEWED", started=started, expires_at=expires,
                                  author=claim["author"], item=key)
            self._commit(f, state, renewal)
            return expires

    def _claim_finish(self, state: Dict[str, Any], claim: Dict[str, Any], outcome: str,
                      data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Build the run effects for the same locked append as the terminal item write."""
        task = claim["task"]
        context = run_context.summary(self.board_file(task), claim["id"])
        if context is not None:
            data["context"] = context
        entry = self._event(state, task, AGENT_FINISHED, started=claim["id"], role=claim["role"],
                            author=claim["author"], session_id=claim["session_id"], outcome=outcome, data=data)
        self._apply(state, entry)
        return [entry] + self._set_item(state, task, entry, claim, guard=False, director_roles=self._director_roles())

    def expire_claim(self, task: str, started: str, *, now: Optional[float] = None) -> bool:
        """Recheck under lock: a poll or report may have won the race with reconciliation."""
        with self._open_board(task) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            state = self._load_for_write(f, task)
            t = state["tasks"][task]
            claim = next((r["started"] for r in pair_runs(t["entries"])
                          if not r["finished"] and r["started"]["id"] == started and r["started"].get("external")), None)
            if not claim or (time.time() if now is None else now) < claim["expires_at"]:
                return False
            key = claim["item"]
            block = t["run"] != RUN_CLOSED and item_state(t, key) == "running"
            # Finish first so even an item with a queued reply is held for inspection.
            effects = self._claim_finish(state, claim, "timeout", {"subtype": "claim_expired"})
            if block:
                reason = summary_of("External claim expired. Inspect the worktree before retrying.")
                msg = self._put(state, task, BLOCKED, author=DEFAULT_HARNESS_AUTHOR, item=key, summary=reason)
                effects += self._item_effects(state, task, [msg])
            self._commit_many(f, state, effects, self._batch_of(t, effects))
            run_context.discard(Path(f.name), started)
            return True

    @staticmethod
    def _claimed(t: Dict[str, Any], item: str) -> bool:
        return any(r["started"].get("external") and not r["finished"]
                   for r in pair_runs(t["entries"], item=item))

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
                    if t["run"] == RUN_CLOSED:
                        raise TaskClosedError(f"task {task!r} is closed ({t['outcome']})")
                    assigned = self._item_of(t, item)
                    view = items_board(t, director_roles=self._director_roles())
                    st = view.state(assigned.key)
                    if st == "running" and self._claimed(t, item):
                        return None
                    if st in ("done", "dropped", "blocked"):
                        raise ItemRejected(f"item {item!r} is {st}")
                    if item in view.directors and (st != "ready" or (view.over_budget and not view.items[item].get("final"))):
                        return None
                # the id the AGENT_STARTED below will get (the lock is held): the process is told it
                fields = launch({**t, "run_id": self._next_id(state, task, EVENT)}, {task: t})
                if fields is None:
                    return None
                run_fields: Dict[str, Any] = {"role": role, "author": author, "cwd": cwd,
                                              "timeout": float(timeout), "host": socket.gethostname(), **fields}
                if item is not None:
                    run_fields["item"] = item
                    if (card := transfer.project(t).get(item)) is not None:
                        run_fields["ruling_id"] = card["ruling_id"]
                    for gate in flow_gates(t["entries"]):
                        if gate["reviewer"] == item:
                            run_fields["gate_rounds"] = gate["rounds"]
                    cur = folded(t).get(item) or {}
                    resumes = {f: cur[f] for f in ("yielding", "delegating", "handoff") if cur.get(f)}
                    if resumes and "resumes" not in run_fields:
                        run_fields["resumes"] = resumes  # what this start consumes; an infra failure restores it
                run_fields["timestamp"] = time.time()
                if fields.get("external"):
                    if not item or st != "ready" or item in view.directors or assigned.role != role or view.over_budget:
                        raise ItemRejected("only a ready worker item can be claimed")
                    if not fields.get("session_id") or not fields.get("claim_digest"):
                        raise ItemRejected("external claim needs a session and credential")
                    run_fields["expires_at"] = run_fields["timestamp"] + timeout
                entry = self._event(state, task, AGENT_STARTED, **run_fields)
                self._commit_run(f, state, task, entry, director_roles=self._director_roles())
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
                if item and self._claimed(t, item):
                    return None
                now = time.time() if now is None else now

                # the id the AGENT_STARTED below will get (the lock is held): the process is told it
                fields = launch({**t, "run_id": self._next_id(state, task, EVENT)}, {task: t})
                if fields is None:
                    return None
                run_fields: Dict[str, Any] = {"role": role, "author": author, "cwd": cwd,
                                              "timeout": float(timeout), "host": socket.gethostname(), **fields}
                if item is not None:
                    run_fields["item"] = item
                    if (card := transfer.project(t).get(item)) is not None:
                        run_fields["ruling_id"] = card["ruling_id"]
                    for gate in flow_gates(t["entries"]):
                        if gate["reviewer"] == item:
                            run_fields["gate_rounds"] = gate["rounds"]
                run_fields["timestamp"] = now
                entry = self._event(state, task, AGENT_STARTED, **run_fields)
                self._commit_run(f, state, task, entry, director_roles=self._director_roles())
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
                context = run_context.summary(Path(f.name), started)
                if context is not None:
                    data = {**(data or {}), "context": context}
                gap = telemetry.gap_seconds(t["entries"], s, fields["session_id"])
                if gap is not None:
                    data = {**(data or {}), "gap_s": gap}
                warnings = telemetry.run_warnings(data or {}, s, telemetry.handoff_rounds(t["entries"], s))
                if warnings:
                    data = {**data, "warnings": warnings} if data else {"warnings": warnings}
                if data:
                    fields["data"] = data
                entry = self._event(state, task, AGENT_FINISHED, **fields)
                self._commit_run(f, state, task, entry, s, director_roles=self._director_roles(),
                                 after=lambda: self._after_run(state, task))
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
        ``tasks/*/board.jsonl`` of the project folded into one {"tasks", "entries"}.
        Each board is read under its own shared lock, one at a time."""
        if task is not None:
            state = self._replay(task)
            if state is None or task not in state["tasks"]:
                raise KeyError(f"unknown task {task!r}")
            return state["tasks"][task]
        out: Dict[str, Any] = {"tasks": {}, "entries": {}}
        for tid in self.task_ids():
            state = self._replay(tid)
            if state is not None:
                for k in out:
                    out[k].update(state[k])
        return out
