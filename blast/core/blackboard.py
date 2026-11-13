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
    HARNESS_STEP,
    MSG,
    STEP_START,
    TASK_APPROVE_MODES,
    TASK_CREATED,
    TASK_CREATED_OPTIONAL,
    TASK_PREFIX,
    TASK_UPDATED,
    apply_task_changes,
    deterministic_learning_id,
    fold_task_numbers,
    iter_records,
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
    PlanRejected,
    TaskClosedError,
    TaskExistsError,
    TurnOrderError,
)
from .items import (
    APPROVE,
    DROP,
    HOLD,
    HUMAN_ROLE,
    ITEM,
    RELEASE,
    RETRY,
    Item,
    ItemLimits,
    ItemRejected,
    RoleTraits,
    dependants,
    held,
    item_state,
    items_of,
    validate_add,
)
from .items import DEFAULT_LIMITS as DEFAULT_ITEM_LIMITS
from .plans import (
    AUTO_TAG,
    BLOCKED,
    CLOSED,
    DECISIONS,
    DECISIONS_BY_AUTHOR,
    DEFAULT_LIMITS,
    DEFAULT_MANAGER_AUTHOR,
    DEFAULT_MAX_COST_USD,
    DEFAULT_PLANNER_AUTHOR,
    HUMAN_REPLY,
    MOVES_ON,
    PLAN,
    REPORT,
    PlanLimits,
    is_auto_task,
    normalize_stages,
    plan_state,
    plan_status,
    step_report_entry,
)

log = logging.getLogger(__name__)

# A blackboard entry carries one text field, `summary` (Markdown): its first line
# (or first sentence) is the headline shown in bounded reads, the rest elaborates.
# Anything longer than the cap belongs in an attached refs/ file.
SUMMARY_MAX_CHARS = 1500
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")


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
    ``blast bb tag`` records the result as a TASK_UPDATED event's new ``tags``."""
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
    if act == STEP_START:
        text = f"step {rec.get('step')} started (stage {rec.get('stage')}, {rec.get('role')}"
        return text + (f" on {rec['model']}" if rec.get("model") else "") + f", plan {rec.get('plan')})"
    if act == AGENT_STARTED:
        text = f"{rec.get('role')} run started (pid {rec.get('pid')}"
        text += f", step {rec['step']}" if rec.get("step") else ""
        text += f", item {rec['item']}" if rec.get("item") else ""
        return text + (f", {rec['model']}" if rec.get("model") else "") + ")"
    if act == AGENT_FINISHED:
        text = f"{rec.get('role')} run {rec.get('started')} finished: {rec.get('outcome')}"
        cost = rec.get("cost_usd")
        return text + (f" (${cost:.4f})" if isinstance(cost, (int, float)) and not isinstance(cost, bool) else "")
    if act == HARNESS_STEP:
        return f"harness step {rec.get('name')}: {rec.get('outcome')}" + (
            f" ({rec['detail']})" if rec.get("detail") else "")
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


def _is_ref_file(ref: Any) -> bool:
    return isinstance(ref, str) and ref.startswith("refs/") and len(ref) > len("refs/")


def _has_ref_file(refs: Optional[List[str]]) -> bool:
    return any(_is_ref_file(r) for r in refs or [])


class Task(TypedDict):
    """A task as _load_blackboard derives it from blackboard.jsonl.

    ``entries`` is the task's record stream in board order, messages and events alike:
    every other field is derived from it. ``messages`` and ``events`` split it by kind.
    Turn accounting and agent prompts read ``messages`` only; run and step bookkeeping
    read ``entries`` (see plans.plan_state, runs.pair_runs). Metadata (title, target,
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
    kind: str  # selects the task handler (docs/design/work-items.md); default planned
    approve: str  # none | writes | all: which director items wait for a person
    status: str  # EXPLORING, or one of CLOSED
    max_cost_usd: Optional[float]  # auto tasks only
    conclusion: Optional[str]  # from the latest RESOLVE_TASK
    learning_ids: List[str]
    resolve_count: int
    entries: List[Dict[str, Any]]
    messages: List[Dict[str, Any]]
    events: List[Dict[str, Any]]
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


class BlackboardMixin:
    """Mixin implementing Blackboard methods on BlastEngine."""

    project: Any
    _bound: Callable[[], Project]

    @property
    def blackboard_file(self) -> Path:
        return self._bound().blackboard_file

    @property
    def refs_dir(self) -> Path:
        return self._bound().refs_dir

    @staticmethod
    def _new_task_id(used: Any = ()) -> str:
        return new_task_id(used)

    @staticmethod
    def _next_id(state: Dict[str, Any], task: str, kind: str) -> str:
        """The id for the next ``kind`` record of ``task``: tN.<k> for a message, tN#<k> for
        an event. Callers hold the board's LOCK_EX, so two writers never take the same id."""
        t = state["tasks"][task]
        rid = next_record_id(task_label(task, t.get("number")), t["entries"], kind)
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
        """Resolve what a person or agent typed to a task id: an exact id (t12 or
        hand-written), a number (t12, 12 or #12), else words of the title. Raises LookupError listing every match when the
        title matches several tasks, UnknownTaskError (a LookupError) when none."""
        return match_task(query, self.get_blackboard_state()["tasks"])

    def _load_for_write(self, f: IO[str]) -> Dict[str, Any]:
        """Replay for a writer holding LOCK_EX."""
        return self._load_blackboard(f)

    @staticmethod
    def _commit(f: IO[str], state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """Append ``entry`` (the caller holds LOCK_EX)."""
        write_locked(f, entry)

    @staticmethod
    def _commit_many(f: IO[str], state: Dict[str, Any], entries: List[Dict[str, Any]]) -> None:
        """Append several records in one locked write."""
        write_locked_many(f, entries)

    def number_tasks(self) -> Dict[str, int]:
        """Every task is numbered when it is created, so there is nothing to number: always {}.
        Kept for ``blast bb number``."""
        return {}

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
            "kind": rec.get("task_kind") or TASK_CREATED_OPTIONAL[TASK_CREATED]["task_kind"],
            "approve": rec.get("approve") or TASK_CREATED_OPTIONAL[TASK_CREATED]["approve"],
            "status": "EXPLORING",
            "budget_max_turns": rec.get("budget_max_turns", 3),
            "max_cost_usd": rec.get("max_cost_usd"),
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

    def _load_blackboard(self, f: IO[str]) -> Dict[str, Any]:
        """Replay blackboard.jsonl into derived task, idea, and record states.
        Caller holds the lock on f.

        A task starts at its TASK_CREATED event; records of a task before it, records
        without a task and records of an unknown kind are ignored."""
        f.seek(0)
        tasks: Dict[str, Dict[str, Any]] = {}
        by_id: Dict[str, Dict[str, Any]] = {}
        ideas: Dict[str, Dict[str, Any]] = {}
        created: List[Dict[str, Any]] = []

        for rec in iter_records(f, self.blackboard_file):
            if not isinstance(rec, dict):
                continue
            kind, tid = rec.get("kind"), rec.get("task")
            if kind not in (MSG, EVENT) or not tid:
                continue
            if rec.get("action") == TASK_CREATED and tid not in tasks:
                tasks[tid] = self._new_task_state(rec)
                created.append(rec)
            t = tasks.get(tid)
            if t is None:
                continue
            if isinstance(rec.get("id"), str):
                by_id[rec["id"]] = rec
            t["entries"].append(rec)
            if kind == EVENT:
                t["events"].append(rec)
                self._fold_event(t, rec)
            else:
                t["messages"].append(rec)
                self._fold_message(t, rec, ideas)

        numbers = fold_task_numbers(created)
        for tid, t in tasks.items():
            self._derive_turns(t)
            t["number"] = numbers.get(tid)
        return {
            "tasks": tasks,
            "entries": by_id,  # record id -> record, messages and events
            "ideas": ideas,
            "numbers": {n: tid for tid, n in numbers.items()},  # number -> task id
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

    @staticmethod
    def _compute_stagnant_turns(entries: List[Dict[str, Any]]) -> int:
        """Count trailing consecutive turns that produced neither fresh spike findings/data
        nor distinct proposals (G1 stagnation rule)."""
        turn_actions: Dict[int, List[Dict[str, Any]]] = {}
        for r in entries:
            t_num = r.get("turn")
            act = r.get("action")
            if t_num and isinstance(t_num, int) and act in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
                turn_actions.setdefault(t_num, []).append(r)

        if not turn_actions:
            return 0

        sorted_turns = sorted(turn_actions.keys())
        seen_proposals: Set[str] = set()
        seen_spikes: Set[str] = set()
        turn_productive: Dict[int, bool] = {}

        for tn in sorted_turns:
            is_prod = False
            for r in turn_actions[tn]:
                act = r.get("action")
                if act == "PROPOSE":
                    txt = " ".join(entry_text(r).lower().split())
                    if txt and txt not in seen_proposals:
                        seen_proposals.add(txt)
                        is_prod = True
                elif act == "SPIKE_RESULT":
                    txt = " ".join(entry_text(r).lower().split())
                    if txt and txt not in seen_spikes:
                        seen_spikes.add(txt)
                        is_prod = True
            turn_productive[tn] = is_prod

        stagnant_count = 0
        for tn in reversed(sorted_turns):
            if not turn_productive[tn]:
                stagnant_count += 1
            else:
                break
        return stagnant_count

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
        kind: str = "planned",
        approve: str = "none",
    ) -> str:
        """Initialize an exploration task. Task declaration is a bookend and does
        not consume a numbered turn. Rejects duplicates unless exist_ok=True (R4).

        ``task=None`` takes the project's next task number (t1, t2, ...) under the lock.
        Writes a TASK_CREATED event and returns its id (``tN#1`` for a new task).

        ``auto=True`` tags it ``auto``, which hands it to the planner (docs/design/planner.md):
        its work is done by the planner via plan steps (entries on this task),
        with ``max_cost_usd`` (default DEFAULT_MAX_COST_USD) capping total spend.

        ``kind`` selects the task handler and ``approve`` (none | writes | all) which items a
        director emits wait for a person's approval (docs/design/work-items.md)."""
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("kind must be a non-empty string")
        if approve not in TASK_APPROVE_MODES:
            raise ValueError(f"approve must be one of {TASK_APPROVE_MODES}, got {approve!r}")
        if max_cost_usd is not None and not auto:
            raise ValueError("max_cost_usd only applies to auto tasks")
        if max_cost_usd is not None and (isinstance(max_cost_usd, bool) or not isinstance(max_cost_usd, (int, float))
                                         or max_cost_usd <= 0):
            raise ValueError("max_cost_usd must be a positive number")
        if task is not None and (not isinstance(task, str) or not task):
            raise ValueError("task must be a non-empty string")
        if isinstance(budget_max_turns, bool) or not isinstance(budget_max_turns, int) or budget_max_turns < 1:
            raise ValueError("budget_max_turns must be an integer >= 1")
        tags = normalize_tags(tags)
        if auto and AUTO_TAG not in tags:
            tags.append(AUTO_TAG)

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task is None:
                    task = new_task_id(state["numbers"])
                if task in state["tasks"]:
                    if exist_ok:
                        return state["tasks"][task]["created_id"] or ""
                    raise TaskExistsError(f"task {task!r} is already declared")
                validate_task_id(task)
                number = task_number(task)
                if number is None:  # a hand-written id: its number goes in the declaration
                    number = int(new_task_id(state["numbers"])[len(TASK_PREFIX):])
                elif number in state["numbers"]:
                    raise TaskExistsError(
                        f"task number {number} is already taken by {state['numbers'][number]!r}")

                eid = next_record_id(task_label(task, number), [], EVENT)
                if eid in state["entries"]:
                    raise ValueError(f"record id {eid!r} already exists")
                fields: Dict[str, Any] = {
                    "author": author,
                    "title": title,
                    "target": target,
                    "constraints": list(constraints or []),
                    "tags": tags,
                    "budget_max_turns": budget_max_turns,
                    "task_kind": kind.strip(),
                    "approve": approve,
                }
                if summary:
                    fields["summary"] = summary
                if refs:
                    fields["refs"] = list(refs)
                if task_number(task) is None:
                    fields["number"] = number
                if metadata:
                    fields["metadata"] = metadata
                if auto:
                    fields["max_cost_usd"] = float(max_cost_usd if max_cost_usd is not None else DEFAULT_MAX_COST_USD)
                entry = new_record(EVENT, TASK_CREATED, eid, task, **fields)
                self._commit(f, state, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def record_turn(
        self,
        task: str,
        action: str,  # 'PROPOSE' | 'SPIKE_RESULT' | 'CRITIQUE'
        summary: str = "",
        *,
        links: Optional[List[Dict[str, str]]] = None,
        critique_type: Optional[str] = None,
        confidence: Optional[float] = None,
        turn: Optional[int] = None,
        refs: Optional[List[str]] = None,
        author: str = "agent",
        before_write: Optional[Callable[[str], List[str]]] = None,
    ) -> str:
        """Append exactly one agent contribution for the current turn (PROPOSE,
        SPIKE_RESULT, or CRITIQUE). Enforces 1-action per turn gating (TurnOrderError).

        ``before_write(id)`` runs under the lock once the turn rules pass and the message id
        is assigned, and returns extra refs (the CLI copies attachments named after the id)."""
        act = action.upper()
        if act not in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
            raise ValueError(f"action must be one of ('PROPOSE', 'SPIKE_RESULT', 'CRITIQUE'), got {action!r}")
        summary = _require_summary(summary)
        expected_relation = {"PROPOSE": "refines", "SPIKE_RESULT": "tests", "CRITIQUE": "reviews"}[act]
        normalized_links = list(links or [])
        for link in normalized_links:
            if (not isinstance(link, dict) or link.get("relation") != expected_relation
                    or not isinstance(link.get("id"), str) or not link["id"]):
                raise ValueError(f"{act} links must use relation {expected_relation!r} and a non-empty message id")

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]

                if is_auto_task(t):
                    raise TurnOrderError(
                        f"task {task!r} is an auto task managed by the planner: "
                        f"only blast bb plan / start_step / report writes to it")
                if t["status"] != "EXPLORING" or t["halted_by_decider"]:
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")

                if t["awaiting_decider"]:
                    raise TurnOrderError(
                        f"turn {t['current_turn']} on task {task!r} has already recorded an action "
                        f"and is awaiting decide_turn()"
                    )

                next_turn = t["current_turn"] + 1
                if next_turn > t["budget_max_turns"]:
                    raise TaskClosedError(
                        f"turn budget exhausted for task {task!r} ({t['turns_used']}/{t['budget_max_turns']} turns used)"
                    )
                if turn is not None and turn != next_turn:
                    raise TurnOrderError(f"expected turn {next_turn}, got {turn}")

                eid = self._next_id(state, task, MSG)
                extra_refs = before_write(eid) if before_write else []
                entry: Dict[str, Any] = {
                    "author": author,
                    "turn": next_turn,
                    "summary": summary,
                    "links": normalized_links,
                    "refs": list(refs or []) + list(extra_refs or []),
                }

                if act == "PROPOSE":
                    entry["status"] = "PROPOSED"
                    if confidence is not None:
                        entry["confidence"] = confidence
                elif act == "SPIKE_RESULT":
                    if confidence is not None:
                        entry["confidence"] = confidence
                elif act == "CRITIQUE":
                    entry["critique_type"] = critique_type or "CRITIQUE"
                self._commit(f, state, new_record(MSG, act, eid, task, **entry))
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @classmethod
    def _evaluate_stop_rules(
        cls,
        task_state: Dict[str, Any],
        max_stagnant_turns: Optional[int] = 2,
        target_answered: bool = False,
    ) -> Dict[str, Any]:
        """Evaluate the mechanical hard stops shared by preview and decision paths."""
        current_turn = task_state["current_turn"]
        turns_used = task_state["turns_used"]
        budget_max = task_state["budget_max_turns"]
        rem = task_state["budget_remaining"]
        if target_answered:
            return {
                "should_stop": True,
                "verdict": "STOP",
                "rule": "TARGET_ANSWERED",
                "reason": "Target problem answered and all constraints satisfied.",
                "recommended_status": "RESOLVED",
                "turn": current_turn,
                "turns_used": turns_used,
                "budget_remaining": rem,
            }
        if turns_used >= budget_max:
            return {
                "should_stop": True,
                "verdict": "STOP",
                "rule": "BUDGET_EXHAUSTED",
                "reason": f"Turn budget exhausted ({turns_used}/{budget_max} turns used).",
                "recommended_status": "BUDGET_LIMITED",
                "turn": current_turn,
                "turns_used": turns_used,
                "budget_remaining": 0,
            }
        stagnant_turns = cls._compute_stagnant_turns(task_state["messages"])
        if (
            max_stagnant_turns is not None
            and max_stagnant_turns > 0
            and stagnant_turns >= max_stagnant_turns
        ):
            return {
                "should_stop": True,
                "verdict": "STOP",
                "rule": "STAGNATION",
                "reason": f"Stagnation guard: no new findings or distinct proposals in the last {stagnant_turns} turns.",
                "recommended_status": "BUDGET_LIMITED",
                "turn": current_turn,
                "turns_used": turns_used,
                "stagnant_turns": stagnant_turns,
                "budget_remaining": rem,
            }

        return {
            "should_stop": False,
            "verdict": "CONTINUE",
            "rule": None,
            "reason": f"Budget allows exploration ({rem} turn(s) remaining).",
            "recommended_status": "EXPLORING",
            "turn": current_turn,
            "turns_used": turns_used,
            "stagnant_turns": stagnant_turns,
            "budget_remaining": rem,
            "decider_prompt_hint": (
                f"Default to STOP unless there is a specific, high-uncertainty empirical "
                f"unknown that can be resolved within the remaining {rem} turns."
            ),
        }

    def check_turn_stop_rules(
        self,
        task: str,
        max_stagnant_turns: int = 2,
        target_answered: bool = False,
    ) -> Dict[str, Any]:
        """Preview the mechanical hard stops used when deciding a turn."""
        with open(self.blackboard_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                state = self._load_blackboard(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

        if task not in state["tasks"]:
            raise ValueError(f"unknown task {task!r}")
        return self._evaluate_stop_rules(
            state["tasks"][task],
            max_stagnant_turns=max_stagnant_turns,
            target_answered=target_answered,
        )

    def decide_turn(
        self,
        task: str,
        verdict: str,  # 'CONTINUE' | 'STOP'
        summary: str,
        turn: Optional[int] = None,
        budget_remaining: Optional[int] = None,
        refs: Optional[List[str]] = None,
        author: str = "agent",
        target_answered: bool = False,
        max_stagnant_turns: int = 2,
    ) -> str:
        """Append DECIDER_CHECK entry concluding turn t. Mechanical hard stops run
        before judgment; forces STOP if budget is exhausted, stagnation triggered, or
        target answered (G1)."""
        ver = verdict.upper()
        if ver not in ("CONTINUE", "STOP"):
            raise ValueError(f"verdict must be 'CONTINUE' or 'STOP', got {verdict!r}")
        summary = _require_summary(summary)
        self._recover_once()

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]

                if is_auto_task(t):
                    raise TurnOrderError(
                        f"task {task!r} is an auto task managed by the planner: "
                        f"only blast bb plan writes to it")
                if t["status"] != "EXPLORING" or t["halted_by_decider"]:
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")

                if not t["awaiting_decider"]:
                    raise TurnOrderError(
                        f"no pending action awaiting decision on turn {t['current_turn']} for task {task!r}"
                    )
                if turn is not None and turn != t["current_turn"]:
                    raise TurnOrderError(f"expected decision for turn {t['current_turn']}, got {turn}")

                cur_turn = t["current_turn"]
                effective_verdict = ver
                effective_summary = summary

                stop_rules = self._evaluate_stop_rules(
                    t,
                    max_stagnant_turns=max_stagnant_turns,
                    target_answered=target_answered,
                )
                if stop_rules["should_stop"]:
                    effective_verdict = "STOP"
                    effective_summary = f"[Mechanical Stop: {stop_rules['rule']}] {summary}"

                rem = (
                    budget_remaining
                    if budget_remaining is not None
                    else max(0, t["budget_max_turns"] - t["turns_used"])
                )
                rem = max(0, min(rem, t["budget_max_turns"] - t["turns_used"]))
                if effective_verdict == "STOP":
                    rem = min(rem, t["budget_max_turns"] - t["turns_used"])

                entry = self._msg(state, task, "DECIDER_CHECK", author=author, verdict=effective_verdict,
                                  turn=cur_turn, budget_remaining=rem, summary=effective_summary,
                                  refs=list(refs or []))
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def extend_task_budget(
        self,
        task: str,
        additional_turns: int = 1,
        summary: str = "",
        author: str = "human",
        refs: Optional[List[str]] = None,
    ) -> str:
        """Add turns and reopen deliberation (R4 governance): a TASK_UPDATED event with the new
        ``budget_max_turns`` and ``status: EXPLORING``; ``summary`` is kept as its ``reason``.
        Only a person ('human') can extend a budget: agents ask for one instead."""
        if author != "human":
            raise PermissionError(f"only a person ('human') may extend a task budget, got {author!r}")
        if isinstance(additional_turns, bool) or not isinstance(additional_turns, int) or additional_turns < 1:
            raise ValueError("additional_turns must be an integer >= 1")

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")

                t = state["tasks"][task]
                changes = {"budget_max_turns": t["budget_max_turns"] + additional_turns, "status": "EXPLORING"}
                fields: Dict[str, Any] = {"author": author, "changes": changes,
                                          "reason": (summary or "").strip()
                                          or f"Budget extended by {additional_turns} turn(s)"}
                if refs:
                    fields["refs"] = list(refs)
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

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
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
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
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

        Only the planner, a legacy manager author or a person closes a plan step (STEP_CLOSERS); the
        step's own worker ends it with a REPORT instead. ``before_write(id)`` works
        as in record_turn (attachments)."""
        st = status.upper()
        if st not in ("RESOLVED", "ABANDONED", "BUDGET_LIMITED"):
            raise ValueError(f"status must be one of ('RESOLVED', 'ABANDONED', 'BUDGET_LIMITED'), got {status!r}")
        summary = _require_summary(summary)

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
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

    # -- planner (PLAN / REPORT / HUMAN_REPLY, see blast/core/plans.py) ----------

    def _resolve_input(self, state: Dict[str, Any], inp: str, parent_task: str, plan_eid: str) -> List[str]:
        """The refs an input of a plan step stands for.

        - A step id of the same plan: the REPORT entry on the parent with that step id.
        - A task id: that task's last RESOLVE_TASK (or REPORT entry if it is a step), plus
          its refs/ files.
        - A message id or refs/ path: itself.
        Raises PlanRejected when nothing matches.
        """
        # Same-plan step id: look for a REPORT with step == inp on the parent
        p = state["tasks"].get(parent_task)
        if p is not None:
            rep = step_report_entry(p["entries"], inp)
            if rep is not None:
                return [rep["id"]] + [r for r in rep.get("refs") or [] if _is_ref_file(r)]
            # The step exists in the plan but hasn't reported yet — allowed at plan-write time
            # for earlier-stage steps; the engine validates ordering.

        # Task id (resolved to task object)
        tid = inp if inp in state["tasks"] else None
        if tid is None and re.fullmatch(rf"{TASK_PREFIX}\d+", inp):
            tid = state["numbers"].get(int(inp[len(TASK_PREFIX):]))
        if tid is not None:
            t = state["tasks"][tid]
            res = next((r for r in reversed(t["messages"]) if r.get("action") == "RESOLVE_TASK"), None)
            if t["status"] not in CLOSED or res is None:
                raise PlanRejected(f"input {inp!r}: task {tid} is still open, so it has nothing to hand over yet")
            return [res["id"]] + [r for r in res.get("refs") or [] if _is_ref_file(r)]

        if inp in state["entries"] and state["entries"][inp].get("kind") == MSG:
            return [inp]
        if _is_ref_file(inp):
            if (self._bound().dir / inp).is_file():
                return [inp]
            raise PlanRejected(f"input {inp!r}: no such file in this project")
        raise PlanRejected(f"input {inp!r} is not a step id of this plan, a task id, a message id or a refs/ file")

    @staticmethod
    def _apply(state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """Fold a record about to be written into ``state``, so later checks (and ids) in
        the same locked write see it."""
        t = state["tasks"].get(entry.get("task"))
        if t is not None:
            t["entries"].append(entry)
            if entry.get("kind") == EVENT:
                t["events"].append(entry)
            else:
                t["messages"].append(entry)
                if entry.get("action") == "RESOLVE_TASK":
                    t["status"] = entry["status"]
        state["entries"][entry["id"]] = entry

    def plan_status(self, task: str) -> Dict[str, Any]:
        """Where parent ``task`` stands: see blast.core.plans.plan_status."""
        state = self.get_blackboard_state()
        if task not in state["tasks"]:
            raise KeyError(f"unknown task {task!r}")
        return plan_status(state["tasks"][task])

    def start_step(self, task: str, step_id: str, *, plan_id: str, stage_id: str,
                   stage_index: int, role: str, model: Optional[str], author: str = "agent") -> str:
        """Record a STEP_START event on ``task`` for ``step_id`` of plan message ``plan_id``.

        Written by the dispatcher just before it launches the step's run, so the board
        shows the step as active. Returns the STEP_START event id."""
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if not is_auto_task(t):
                    raise PlanRejected(f"task {task!r} is not an auto task")
                if t["status"] != "EXPLORING":
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                entries = t["entries"]
                ps = plan_state(entries)
                if ps is None or ps.plan["id"] != plan_id:
                    raise PlanRejected(f"plan {plan_id!r} is not the current plan on task {task!r}")
                step_state = ps.steps.get(step_id)
                if step_state is None:
                    raise PlanRejected(f"step {step_id!r} is not in the current plan")
                stages = ps.plan.get("stages") or []
                if (stage_index != ps.stage_index or stage_index < 0 or stage_index >= len(stages)
                        or stages[stage_index].get("id") != stage_id
                        or not any(step.get("id") == step_id
                                   for step in (stages[stage_index].get("steps") or []))):
                    raise PlanRejected(f"step {step_id!r} is not in the current stage of plan {plan_id!r}")
                if step_state.step.get("role") != role or step_state.step.get("model") != model:
                    raise PlanRejected(f"assignment for step {step_id!r} does not match the current plan")
                if step_state.status in ("reported", "blocked"):
                    raise PlanRejected(f"step {step_id!r} on task {task!r} is already done or blocked")
                entry = self._event(state, task, STEP_START, author=author, step=step_id, plan=plan_id,
                                    stage=stage_id, stage_index=stage_index, role=role,
                                    **({"model": model} if model else {}))
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def report_step(self, task: str, step_id: str, summary: str, *, refs: Optional[List[str]] = None,
                    author: str = "agent", before_write: Optional[Callable[[str], List[str]]] = None) -> str:
        """End plan step ``step_id`` on ``task``: what was done and found (``summary``) and
        a handoff doc (a refs/ file in ``refs`` or attached by ``before_write``).
        A step reports once; the planner then decides what follows."""
        summary = _require_summary(summary)
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if not is_auto_task(t):
                    raise PlanRejected(f"task {task!r} is not an auto task; use blast bb report on a parent task")
                if t["status"] != "EXPLORING":
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                ps = plan_state(t["entries"])
                if ps is None:
                    raise PlanRejected(f"task {task!r} has no plan")
                step_state = ps.steps.get(step_id)
                if step_state is None:
                    raise PlanRejected(f"step {step_id!r} is not in the current plan")
                if step_state.status == "reported":
                    raise PlanRejected(f"step {step_id!r} on {task!r} has already reported")
                if step_state.status != "running":
                    raise PlanRejected(f"step {step_id!r} on {task!r} is not running")
                eid = self._next_id(state, task, MSG)
                extra = before_write(eid) if before_write else []
                all_refs = list(refs or []) + [r for r in (extra or []) if r not in (refs or [])]
                if not _has_ref_file(all_refs):
                    raise PlanRejected("a report needs a handoff doc (blast bb report --handoff TEXT or --attach "
                                       "FILE): what you found, the evidence, decisions, files involved, what is open")
                entry = new_record(MSG, REPORT, eid, task, author=author, plan=ps.plan["id"], step=step_id,
                                   summary=summary, refs=all_refs)
                self._commit(f, state, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def block_step(
        self,
        task: str,
        step_id: str,
        reason: str,
        *,
        author: str = "agent",
        validate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> Optional[str]:
        """Record BLOCKED on ``task`` for ``step_id`` after retries are exhausted.

        Written by the dispatcher when a step's run exits without a REPORT and retries
        are used up. Returns the BLOCKED message id."""
        reason = _require_summary(reason)
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if validate is not None and not validate(t):
                    return None
                if not is_auto_task(t):
                    raise PlanRejected(f"task {task!r} is not an auto task")
                if t["status"] != "EXPLORING":
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                ps = plan_state(t["entries"])
                if ps is None:
                    raise PlanRejected(f"task {task!r} has no plan")
                step_state = ps.steps.get(step_id)
                if step_state is None:
                    raise PlanRejected(f"step {step_id!r} is not in the current plan")
                if step_state.status == "reported":
                    raise PlanRejected(f"step {step_id!r} on {task!r} has already reported")
                entry = self._msg(state, task, BLOCKED, author=author, plan=ps.plan["id"], step=step_id,
                                  summary=reason)
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def record_plan(
        self,
        task: str,
        decision: str,
        summary: str,
        *,
        stages: Optional[List[Dict[str, Any]]] = None,
        question: Optional[str] = None,
        outlook: Optional[List[str]] = None,
        refs: Optional[List[str]] = None,
        learnings: Optional[List[Dict[str, Any]]] = None,
        author: str = DEFAULT_PLANNER_AUTHOR,
        limits: PlanLimits = DEFAULT_LIMITS,
        before_write: Optional[Callable[[str], List[str]]] = None,
    ) -> str:
        """Append a decision on auto task ``task`` as a PLAN entry.

        The planner writes ``plan`` (with ``stages``), ``next``, ``done``, ``give_up`` or
        ``ask`` (with ``question``). Legacy manager-authored decisions remain readable
        for existing boards. Steps are tracked as STEP_START events and REPORT/BLOCKED
        messages on this task; no child tasks are created.  ``done`` and ``give_up`` close the task in
        the same write (a RESOLVE_TASK with the same summary and ``learnings``).
        Refused with PlanRejected (nothing written) when it breaks a rule in ``limits`` or
        docs/design/planner.md."""
        dec = (decision or "").lower()
        if dec not in DECISIONS:
            raise PlanRejected(f"decision must be one of {DECISIONS}, got {decision!r}")
        allowed = DECISIONS_BY_AUTHOR.get(author)
        if allowed is None:
            raise PlanRejected(f"{author!r} cannot write a PLAN (writers: {', '.join(DECISIONS_BY_AUTHOR)})")
        if dec not in allowed:
            raise PlanRejected(f"{author} cannot decide {dec!r} (may decide: {', '.join(allowed)})")
        summary = _require_summary(summary)
        norm = normalize_stages(stages, limits) if dec == "plan" else None
        if dec != "plan" and stages:
            raise PlanRejected(f"a {dec!r} decision takes no stages")
        if dec == "ask" and not (isinstance(question, str) and question.strip()):
            raise PlanRejected("an 'ask' decision needs a question")
        if outlook is not None and (not isinstance(outlook, list) or not all(isinstance(o, str) for o in outlook)):
            raise PlanRejected("outlook must be a list of strings")
        if learnings and dec not in ("done", "give_up"):
            raise PlanRejected("learnings go with done or give_up, which close the task")
        planned: List[Dict[str, Any]] = []

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if not t.get("auto"):
                    raise PlanRejected(f"task {task!r} is not an auto task (declare it with --auto, "
                                       f"or tag it: blast bb tag {task} --add auto)")
                if t["status"] != "EXPLORING":
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                ps = plan_status(t)
                if dec == "plan" and ps["plans"] >= limits.max_plans:
                    raise PlanRejected(f"task {task!r} already has {ps['plans']} plans (max {limits.max_plans}); "
                                       f"write done or give_up and resolve it")
                if ps["over_budget"] and dec not in ("done", "give_up", "escalate"):
                    raise PlanRejected(f"task {task!r} has spent ${ps['cost_usd']:.2f} of ${ps['max_cost_usd']:.2f}: "
                                       f"only done or give_up are allowed")
                if author == DEFAULT_MANAGER_AUTHOR:
                    if dec == "done" and ps["has_next_stage"]:
                        raise PlanRejected("legacy manager writes done only on the plan's last stage: write next, "
                                           "or escalate to the planner")
                    if dec == "give_up" and not ps["over_budget"]:
                        raise PlanRejected("legacy manager gives up only when the cost cap is spent: escalate to "
                                           "the planner instead")
                if dec == "next":
                    if ps["plan"] is None or ps["stage_index"] is None:
                        raise PlanRejected(f"task {task!r} has no plan running: write one with --decision plan")
                    if not ps["has_next_stage"]:
                        raise PlanRejected(f"plan {ps['plan']['id']} has no stage after "
                                           f"{ps['plan']['stages'][ps['stage_index']]['id']}: write done, or a new plan")
                eid = self._next_id(state, task, MSG)
                extra = before_write(eid) if before_write else []
                all_refs = list(refs or []) + [r for r in (extra or []) if r not in (refs or [])]
                fields: Dict[str, Any] = {
                    "author": author,
                    "seq": sum(1 for r in t["messages"] if r.get("action") == PLAN) + 1,
                    "decision": dec, "summary": summary, "refs": all_refs,
                }
                if norm:
                    fields["stages"] = norm
                if dec == "ask":
                    fields["question"] = question.strip()
                if outlook:
                    fields["outlook"] = [o.strip() for o in outlook if o.strip()]
                if dec == "next":
                    fields["plan"] = ps["plan"]["id"]
                    fields["stage"] = ps["plan"]["stages"][ps["stage_index"] + 1]["id"]
                entry = new_record(MSG, PLAN, eid, task, **fields)
                writes = [entry]
                self._apply(state, entry)

                if dec in MOVES_ON:
                    # Check that every step of the current stage has finished (REPORT or BLOCKED).
                    # Unstarted steps and started-but-incomplete steps both block moving on.
                    incomplete = (ps.get("waiting") or []) + (ps.get("unstarted") or [])
                    if incomplete:
                        raise PlanRejected(
                            f"step(s) {', '.join(incomplete)} have no report yet: wait for them, or "
                            f"block them first (blast bb block <task> --step <id> --reason <why>)")

                if dec in ("done", "give_up"):  # the decision closes the task: no separate resolve
                    rid = self._next_id(state, task, MSG)
                    planned = self._plan_learnings(f"{task}:{rid}", learnings, author=author)
                    st = "RESOLVED" if dec == "done" else ("BUDGET_LIMITED" if ps["over_budget"] else "ABANDONED")
                    res = new_record(MSG, "RESOLVE_TASK", rid, task, author=author, status=st,
                                     chosen_idea_id=None, summary=summary, refs=[eid],
                                     learning_ids=[p["id"] for p in planned],
                                     **({"learnings": planned} if planned else {}))
                    writes.append(res)
                    self._apply(state, res)

                if norm:  # validate inputs that reference closed tasks or refs/ (step ids validated at start_step time)
                    for st_stage in norm:
                        for step in st_stage["steps"]:
                            for inp in step["inputs"]:
                                # Step ids of this plan are resolved at run time; other inputs check now
                                is_plan_step = any(inp == s["id"] for s2 in norm for s in s2["steps"])
                                if not is_plan_step:
                                    self._resolve_input(state, inp, task, eid)

                self._commit_many(f, state, writes)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        self._push_planned_learnings(planned, task_id=task)
        return eid

    def reply_task(self, task: str, summary: str, *, author: str = "human",
                   refs: Optional[List[str]] = None, item: Optional[str] = None,
                   reject: bool = False) -> str:
        """A person's HUMAN_REPLY on ``task``.

        Without ``item``: answer the planner's open question on auto task ``task``.
        With ``item``: an accepting reply settles a ``human`` item; ``reject=True`` (on a
        ``human`` item or an item waiting for approval) also writes BLOCKED with the reply as
        its reason, in the same append. Returns the HUMAN_REPLY id."""
        summary = _require_summary(summary)
        if item is None:
            if reject:
                raise ValueError("reject needs an item key")
            return self._reply_plan(task, summary, author=author, refs=refs)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            it = self._item_of(t, item)
            st = item_state(t, item)
            if st in ("done", "dropped", "blocked"):
                raise ItemRejected(f"item {item!r} is {st}: there is nothing to reply to")
            if reject:
                if it.role != HUMAN_ROLE and not self._awaits_approval(t, it):
                    raise ItemRejected(f"item {item!r} is neither a {HUMAN_ROLE!r} item nor waiting for "
                                       f"approval: drop it instead of rejecting it")
            elif it.role != HUMAN_ROLE:
                raise ItemRejected(f"item {item!r} is not a {HUMAN_ROLE!r} item: approve it, or reply "
                                   f"with reject to refuse it")
            writes = [self._put(state, task, HUMAN_REPLY, author=author, item=item, text=summary,
                                reject=bool(reject), summary=summary, refs=list(refs or []))]
            if reject:
                writes.append(self._put(state, task, BLOCKED, author=author, item=item, reason=summary,
                                        summary=summary))
            return writes

        return self._write_items(task, build)[0]["id"]

    def _reply_plan(self, task: str, summary: str, *, author: str, refs: Optional[List[str]]) -> str:
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                ps = plan_status(t) if is_auto_task(t) else {"awaiting_reply": False}
                if t["status"] != "EXPLORING" or not ps["awaiting_reply"]:
                    raise PlanRejected(f"task {task!r} has no open question from the planner")
                entry = self._msg(state, task, HUMAN_REPLY, author=author, reply_to=ps["latest"]["id"],
                                  summary=summary, refs=list(refs or []))
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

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
        returns (records made with ``_put``) in one write. Nothing is written when ``build``
        raises, returns nothing, or ``validate(task_state)`` is False."""
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                t = state["tasks"][task]
                if validate is not None and not validate(t):
                    return []
                if t["status"] != "EXPLORING":
                    raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                writes = build(state, t)
                if writes:
                    self._commit_many(f, state, writes)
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

    @staticmethod
    def _item_of(t: Dict[str, Any], key: str) -> Item:
        it = items_of(t["entries"]).get(key) if isinstance(key, str) else None
        if it is None:
            raise ItemRejected(f"task {t['task']!r} has no item {key!r}")
        return it

    @staticmethod
    def _awaits_approval(t: Dict[str, Any], it: Item) -> bool:
        """``approve`` is set, no APPROVE yet, and the item is not done, dropped or blocked."""
        if not it.approve or item_state(t, it.key) in ("done", "dropped", "blocked"):
            return False
        return not any(r.get("action") == APPROVE and r.get("item") == it.key for r in t["entries"])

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
                  limits: ItemLimits = DEFAULT_ITEM_LIMITS) -> List[str]:
        """Add ``items`` to ``task``: ``validate_add`` on the board under the lock, then one ITEM
        per new item in one append. Returns the keys written; an item identical to one on the
        board is skipped, so adding twice writes nothing. ItemRejected, writing nothing, when
        the batch breaks a rule."""
        batch = self._as_items(items)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            new = validate_add(t, batch, roles=roles, from_handler=from_handler, limits=limits)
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
                if item_state(t, self._item_of(t, k).key) == "done":
                    raise ItemRejected(f"item {k!r} is done and cannot be dropped")
            names = self._drop_set(t, keys)
            if not names:
                return []
            return [self._put(state, task, DROP, author=author, keys=names, reason=reason, summary=reason)]

        writes = self._write_items(task, build)
        return writes[0]["id"] if writes else None

    @staticmethod
    def _drop_set(t: Dict[str, Any], keys: Iterable[str]) -> List[str]:
        """``keys`` and their dependants that are neither done nor dropped yet, in board order."""
        named = set(keys)
        named |= dependants(t, named)
        return [k for k in items_of(t["entries"])
                if k in named and item_state(t, k) not in ("done", "dropped")]

    def retry_item(self, task: str, key: str, *, author: str = "agent") -> str:
        """RETRY a blocked item: the block is cleared and its attempt count restarts."""
        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            st = item_state(t, self._item_of(t, key).key)
            if st != "blocked":
                raise ItemRejected(f"item {key!r} is {st}, not blocked: only a blocked item can be retried")
            return [self._put(state, task, RETRY, author=author, item=key, summary=f"retry {key}")]

        return self._write_items(task, build)[0]["id"]

    def approve_item(self, task: str, key: str, *, author: str = "human") -> str:
        """APPROVE an item waiting for approval (``approve`` set, not approved yet, and not
        done, dropped or blocked)."""
        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            if not self._awaits_approval(t, self._item_of(t, key)):
                raise ItemRejected(f"item {key!r} is not waiting for approval")
            return [self._put(state, task, APPROVE, author=author, item=key, summary=f"approve {key}")]

        return self._write_items(task, build)[0]["id"]

    def hold_task(self, task: str, reason: str, *, author: str = "human") -> str:
        """HOLD: nothing new starts on ``task`` and its task handler does not fire."""
        reason = _require_summary(reason)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            if held(t):
                raise ItemRejected(f"task {task!r} is already held")
            return [self._put(state, task, HOLD, author=author, reason=reason, summary=reason)]

        return self._write_items(task, build)[0]["id"]

    def release_task(self, task: str, reason: str = "released", *, author: str = "human") -> str:
        """RELEASE a held task."""
        reason = _require_summary(reason)

        def build(state: Dict[str, Any], t: Dict[str, Any]) -> List[Dict[str, Any]]:
            if not held(t):
                raise ItemRejected(f"task {task!r} is not held")
            return [self._put(state, task, RELEASE, author=author, reason=reason, summary=reason)]

        return self._write_items(task, build)[0]["id"]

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
            st = item_state(t, self._item_of(t, key).key)
            if st in ("done", "dropped", "blocked"):
                raise ItemRejected(f"item {key!r} is already {st}")
            return [self._put(state, task, BLOCKED, author=author, item=key, reason=reason, summary=reason)]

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
    ) -> str:
        """End item ``key`` with a REPORT: its success criterion was met.

        A worker's REPORT carries only ``summary`` and ``refs``. A director's (its role has
        ``directs`` set) must carry ``items``, ``retry`` or ``close``, and in the same append
        the engine writes: a DROP of ``drop`` and of every blocked item not in ``retry``, each
        with its dependants; a RETRY per key in ``retry``; the new ITEMs, with ``approve`` set
        from the task's ``approve`` setting; and RESOLVE_TASK for ``close`` (a status, or
        ``{"status", "summary", "learnings"}``). Learnings are pushed to memory after the
        append, as resolve_task does. ItemRejected, writing nothing, when any rule is broken.
        ``before_write(id)`` works as in report_step (attachments). Returns the REPORT id."""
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
            traits = roles.get(item.role)
            if traits is None:
                raise ItemRejected(f"item {key!r} has unknown role {item.role!r}")
            directs = bool(traits.directs)
            drop_names: List[str] = []
            if not directs:
                if batch or drop_keys or retry_keys or closing:
                    raise ItemRejected(
                        f"item {key!r} has role {item.role!r}, which does not direct: its report may not "
                        f"carry items, drop, retry or close")
            else:
                drop_names = self._check_director_report(t, item, batch, drop_keys, retry_keys, closing, roles)

            eid = self._next_id(state, task, MSG)
            extra = before_write(eid) if before_write else []
            fields: Dict[str, Any] = {
                "author": author, "item": key, "summary": summary,
                "refs": list(refs or []) + [r for r in (extra or []) if r not in (refs or [])],
            }
            if batch:
                fields["items"] = [it.key for it in batch]
            if drop_keys:
                fields["drop"] = drop_keys
            if retry_keys:
                fields["retry"] = retry_keys
            if closing:
                fields["close"] = closing[0]
            report = self._put(state, task, REPORT, **fields)
            writes = [report]
            if drop_names:
                reason = f"dropped by the report of {key}"
                writes.append(self._put(state, task, DROP, author=author, keys=drop_names, reason=reason,
                                        summary=reason))
            for k in retry_keys:
                writes.append(self._put(state, task, RETRY, author=author, item=k, summary=f"retry {k}"))
            if batch:
                mode = t.get("approve") or "none"
                gated = [replace(it, approve=mode == "all" or (
                    mode == "writes" and roles.get(it.role, RoleTraits()).writes)) for it in batch]
                # Against the board as it is after the DROP: an item may not wait on a key dropped here.
                for it in validate_add(t, gated, roles=roles, from_handler=False):
                    writes.append(self._put_item(state, task, it, author))
            if closing:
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
        plan_id: Optional[str] = None,
        step_id: Optional[str] = None,
        stage_id: Optional[str] = None,
        stage_index: Optional[int] = None,
        model: Optional[str] = None,
        step_author: Optional[str] = None,
        item: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Validate and claim a scheduled run in one board transaction.

        For a plan step, ``STEP_START`` and ``AGENT_STARTED`` are committed together.
        For a work item (``item``), AGENT_STARTED carries the item key and no STEP_START is
        written; the item must exist on the open task and not be done, dropped or blocked.
        The launcher runs under the board lock after validation; a process it creates
        cannot write to the board until its records are durable.
        """
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        if item is not None and step_id is not None:
            raise ValueError("a run claims either a work item or a plan step, not both")
        if step_id is not None and (plan_id is None or stage_id is None or stage_index is None):
            raise ValueError("a step claim requires plan id, stage id, and stage index")
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                t = state["tasks"].get(task)
                if t is None:
                    raise ValueError(f"unknown task {task!r}")
                if not validate(t):
                    return None

                pending: List[Dict[str, Any]] = []
                if item is not None:
                    if t["status"] != "EXPLORING":
                        raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                    st = item_state(t, self._item_of(t, item).key)
                    if st in ("done", "dropped", "blocked"):
                        raise ItemRejected(f"item {item!r} is {st}")
                if step_id is not None:
                    if not is_auto_task(t):
                        raise PlanRejected(f"task {task!r} is not an auto task")
                    if t["status"] != "EXPLORING":
                        raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                    ps = plan_state(t["entries"])
                    if ps is None or ps.plan["id"] != plan_id:
                        raise PlanRejected(f"plan {plan_id!r} is not current on task {task!r}")
                    if (stage_index != ps.stage_index or stage_index < 0
                            or stage_index >= len(ps.plan["stages"])
                            or ps.plan["stages"][stage_index].get("id") != stage_id):
                        raise PlanRejected(f"stage {stage_id!r} is not current on task {task!r}")
                    stage_steps = ps.plan["stages"][stage_index].get("steps") or []
                    step = next((item for item in stage_steps if item.get("id") == step_id), None)
                    if step is None or step.get("role") != role or step.get("model") != model:
                        raise PlanRejected(f"assignment for step {step_id!r} does not match the current plan")
                    step_state = ps.steps.get(step_id)
                    if step_state is None or step_state.status in ("reported", "blocked"):
                        raise PlanRejected(f"step {step_id!r} is already done or blocked")
                    step_entry = self._event(
                        state, task, STEP_START, author=step_author or author, step=step_id,
                        plan=plan_id, stage=stage_id, stage_index=stage_index, role=role,
                        **({"model": model} if model else {}))
                    pending.append(step_entry)
                    self._apply(state, step_entry)

                fields = launch(t, state["tasks"])
                if fields is None:
                    return None
                run_fields: Dict[str, Any] = {"role": role, "author": author, "cwd": cwd,
                                              "timeout": float(timeout), "host": socket.gethostname(), **fields}
                if step_id is not None:
                    run_fields["step"] = step_id
                    run_fields["plan"] = plan_id
                if item is not None:
                    run_fields["item"] = item
                run_fields["timestamp"] = time.time()
                entry = self._event(state, task, AGENT_STARTED, **run_fields)
                pending.append(entry)
                # STEP_START and AGENT_STARTED go out in this one locked append.
                self._commit_many(f, state, pending)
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
        plan_id: Optional[str] = None,
        step_id: Optional[str] = None,
        now: Optional[float] = None,
        item: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Start the externally assigned process and record its AGENT_STARTED event.

        Scheduling and concurrency limits belong to the caller, not the board. The
        caller may inspect ``task_state`` and ``all_task_states`` in ``launch`` to
        revalidate its assignment. Under the board's LOCK_EX this method invokes the
        launcher, then appends AGENT_STARTED. The lock serializes the start record with
        all other board writes; writes from the new process wait until that record is
        on disk. A None result from the launcher means no process was started and no
        entry is written. ``item`` is written on AGENT_STARTED as the run's work item key
        (not validated here, like ``step_id``).
        """
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        if item is not None and step_id is not None:
            raise ValueError("a run starts either a work item or a plan step, not both")
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                t = state["tasks"].get(task)
                if t is None:
                    raise ValueError(f"unknown task {task!r}")
                now = time.time() if now is None else now

                fields = launch(t, state["tasks"])
                if fields is None:
                    return None
                run_fields: Dict[str, Any] = {"role": role, "author": author, "cwd": cwd,
                                              "timeout": float(timeout), "host": socket.gethostname(), **fields}
                if step_id is not None:
                    run_fields["step"] = step_id
                    if plan_id is not None:
                        run_fields["plan"] = plan_id
                if item is not None:
                    run_fields["item"] = item
                run_fields["timestamp"] = now
                entry = self._event(state, task, AGENT_STARTED, **run_fields)
                self._commit(f, state, entry)
                return entry
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def record_harness_step(self, task: str, name: str, outcome: str, *, author: str = "harness",
                            detail: Optional[str] = None, data: Optional[Dict[str, Any]] = None) -> str:
        """Append HARNESS_STEP: an in-process step of a flow acted on ``task`` (``outcome`` as
        for a run: ok, error, ...). Not progress, and not a message. Returns the event id."""
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
                if task not in state["tasks"]:
                    raise ValueError(f"unknown task {task!r}")
                fields: Dict[str, Any] = {"name": name, "outcome": outcome, "author": author}
                if detail:
                    fields["detail"] = detail
                if data:
                    fields["data"] = data
                entry = self._event(state, task, HARNESS_STEP, **fields)
                self._commit(f, state, entry)
                return entry["id"]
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
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_for_write(f)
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
                self._commit(f, state, entry)
                return entry["id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def get_blackboard_state(self, task: Optional[str] = None) -> Dict[str, Any]:
        """Replay blackboard.jsonl and return full state or a specific task's state."""
        with open(self.blackboard_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                state = self._load_blackboard(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

        if task is not None:
            if task not in state["tasks"]:
                raise KeyError(f"unknown task {task!r}")
            return state["tasks"][task]
        return state
