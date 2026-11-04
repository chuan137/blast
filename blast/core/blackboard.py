"""Blackboard subsystem for blast.

Handles working memory: tasks, turns, proposals, empirical spikes, critiques,
mechanical stop rules, decider checks, checkpoints, and agent runs.
"""
import fcntl
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import IO, Any, Callable, Dict, List, Optional, Set, Tuple, TypedDict

from .projects import Project
from .runs import (
    AGENT_FINISHED,
    AGENT_STARTED,
    HOST,
    OUTCOMES,
    last_session,
    pair_runs,
    pid_alive,
    run_is_active,
)
from .common import (
    NUMBER_TASKS,
    TASK_PREFIX,
    assign_numbers,
    deterministic_learning_id,
    fold_task_numbers,
    iter_board_records,
    iter_records,
    match_task,
    new_entry_id,
    new_task_id,
    next_entry_id,
    number_tasks_record,
    task_number,
    validate_task_id,
    write_locked,
)
from .errors import (
    PlanRejected,
    TaskClosedError,
    TaskExistsError,
    TurnOrderError,
)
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
    STEP_START,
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
    """Tags after one TAG_TASK entry: removals first, then additions, both idempotent.
    Replay folds DECLARE_TASK's tags and every TAG_TASK through this in board order."""
    gone = set(remove or [])
    out = [t for t in tags if t not in gone]
    return out + [t for t in (add or []) if t not in out]


def entry_text(rec: Dict[str, Any]) -> str:
    """The entry's full text. Records written before `summary` became the only text
    field also carry title/content/finding/reason/conclusion; fold those in so old
    and new records read the same."""
    summary = (rec.get("summary") or "").strip()
    act = rec.get("action")
    if act == "DECIDER_CHECK":  # legacy summary was "Turn N Decider: X. <reason>"
        return (rec.get("reason") or summary).strip()
    if act == "RESOLVE_TASK":  # legacy summary was "Task t_ STATUS: <conclusion>"
        return (rec.get("conclusion") or summary).strip()
    if act == "EXTEND_BUDGET":
        return (rec.get("reason") or summary).strip()
    head = summary or (rec.get("title") or "").strip()
    parts = [head] if head else []
    for key in ("finding", "content"):
        body = (rec.get(key) or "").strip()
        if not body or any(body in p for p in parts):
            continue
        if head and body.startswith(head):
            body = body[len(head):].strip()
        if body:
            parts.append(body)
    return "\n\n".join(parts)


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

    ``entries`` is the task's record stream: agents append to it, and every other
    field is derived from it. An auto task's plan lives there too (see plans.plan_state)."""
    task: str  # the task id
    number: Optional[int]
    declare_entry_id: Optional[str]
    title: str
    target: str
    constraints: List[str]
    tags: List[str]
    auto: bool  # AUTO_TAG is in tags: the planner runs it
    status: str  # EXPLORING, or one of CLOSED
    max_cost_usd: Optional[float]  # auto tasks only
    conclusion: Optional[str]  # from the latest RESOLVE_TASK
    learning_ids: List[str]
    resolve_count: int
    entries: List[Dict[str, Any]]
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
    def _new_entry_id(existing: Optional[Dict[str, Any]] = None) -> str:
        return new_entry_id(existing)

    @staticmethod
    def _new_task_id(used: Any = ()) -> str:
        return new_task_id(used)

    @staticmethod
    def _entry_id(state: Dict[str, Any], task: str, entry_id: Optional[str] = None) -> str:
        """The id for a new entry of ``task``: ``entry_id`` if the caller fixed one, else the
        task's next sequence number (tN.<seq>). Callers hold the board's LOCK_EX, so two
        writers can never take the same number."""
        if entry_id is None:
            t = state["tasks"][task]
            entry_id = next_entry_id(task, t["entries"], t.get("number"))
        if entry_id in state["entries"]:
            raise ValueError(f"entry id {entry_id!r} already exists")
        return entry_id

    def find_task(self, query: str) -> str:
        """Resolve what a person or agent typed to a task id: an exact id (t12, old
        t_<8hex>, hand-written), a number (t12, 12 or #12, including numbers given to old
        tasks), else words of the title. Raises LookupError listing every match when the
        title matches several tasks, UnknownTaskError (a LookupError) when none."""
        return match_task(query, self.get_blackboard_state()["tasks"])

    def _load_for_write(self, f: IO[str]) -> Dict[str, Any]:
        """Replay for a writer holding LOCK_EX, numbering every task that has no number yet
        (old t_ tasks, or tasks an older blast declared since). The numbers apply to the
        returned state at once; _commit appends them as one NUMBER_TASKS record just before
        the writer's own entry, so a refused write still writes nothing.

        Why lazily in every writer: numbering on load would turn reads (LOCK_SH, the
        dashboard's GET) into writers, and a one-off migration would miss tasks that older
        installs keep declaring. Here every task is numbered before any new number is
        handed out, under the same lock, so aliases and new tasks can never clash."""
        state = self._load_blackboard(f)
        pending = state["unnumbered"]
        if pending:
            assigned = assign_numbers({t: n for n, t in state["numbers"].items()}, pending)
            for tid, n in assigned.items():
                state["tasks"][tid]["number"] = n
                state["numbers"][n] = tid
            state["unnumbered"] = []
            state["assigned"] = assigned
        return state

    @staticmethod
    def _commit(f: IO[str], state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """Append ``entry``, preceded by the NUMBER_TASKS record _load_for_write planned."""
        assigned = state.pop("assigned", None)
        if assigned:
            write_locked(f, number_tasks_record(assigned))
        write_locked(f, entry)

    @staticmethod
    def _commit_many(f: IO[str], state: Dict[str, Any], entries: List[Dict[str, Any]]) -> None:
        """Append several entries in one locked write, preceded by planned NUMBER_TASKS."""
        assigned = state.pop("assigned", None)
        if assigned:
            write_locked(f, number_tasks_record(assigned))
        for entry in entries:
            write_locked(f, entry)

    def number_tasks(self) -> Dict[str, int]:
        """Give every unnumbered task its number now (``blast bb number``). Idempotent:
        returns the numbers assigned by this call, {} when all tasks had one."""
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                assigned = self._load_for_write(f).get("assigned") or {}
                if assigned:
                    write_locked(f, number_tasks_record(assigned))
                return assigned
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def _load_blackboard(self, f: IO[str]) -> Dict[str, Any]:
        """Replay blackboard.jsonl into derived task, idea, and entry states.
        Caller holds the lock on f."""
        f.seek(0)
        tasks: Dict[str, Dict[str, Any]] = {}
        entries_by_id: Dict[str, Dict[str, Any]] = {}
        ideas: Dict[str, Dict[str, Any]] = {}
        numbering: List[Dict[str, Any]] = []  # DECLARE_TASK and NUMBER_TASKS records, in order

        for rec in iter_board_records(f, self.blackboard_file):
            if rec.get("action") in ("DECLARE_TASK", NUMBER_TASKS):
                numbering.append(rec)
            eid = rec.get("entry_id")
            if eid:
                entries_by_id[eid] = rec

            tid = rec.get("task")
            if not tid:
                continue

            action = rec.get("action")
            if action == "DECLARE_TASK":
                if tid not in tasks:
                    budget = rec.get("budget_max_turns", 3)
                    tasks[tid] = {
                        "task": tid,
                        "declare_entry_id": eid,
                        "title": rec.get("title", tid),
                        "target": rec.get("target", ""),
                        "constraints": list(rec.get("constraints") or []),
                        "tags": list(rec.get("tags") or []),
                        "status": rec.get("status", "EXPLORING"),
                        "budget_max_turns": budget,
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
                        "resolve_count": 0,
                        "max_cost_usd": rec.get("max_cost_usd"),
                    }
                else:
                    if "budget_max_turns" in rec:
                        tasks[tid]["budget_max_turns"] = rec["budget_max_turns"]
                    tasks[tid]["status"] = "EXPLORING"
                    tasks[tid]["halted_by_decider"] = False
                    tasks[tid]["tags"] = apply_tag_change(tasks[tid]["tags"], add=rec.get("tags"))

            t = tasks.get(tid)
            if t is None:
                continue

            t["entries"].append(rec)
            raw_turn = rec.get("turn")
            if isinstance(raw_turn, int) and raw_turn > 0:
                t["turns_map"].setdefault(raw_turn, []).append(rec)

            if action == "PROPOSE":
                act_turn = raw_turn if isinstance(raw_turn, int) and raw_turn > 0 else (t["current_turn"] + 1)
                t["current_turn"] = max(t["current_turn"], act_turn)
                t["awaiting_decider"] = True
                if eid:
                    ideas[eid] = {
                        **rec,
                        "status": rec.get("status", "PROPOSED"),
                        "task": tid,
                    }
            elif action == "SPIKE_RESULT":
                act_turn = raw_turn if isinstance(raw_turn, int) and raw_turn > 0 else (t["current_turn"] + 1)
                t["current_turn"] = max(t["current_turn"], act_turn)
                t["awaiting_decider"] = True
            elif action == "CRITIQUE":
                act_turn = raw_turn if isinstance(raw_turn, int) and raw_turn > 0 else (t["current_turn"] + 1)
                t["current_turn"] = max(t["current_turn"], act_turn)
                t["awaiting_decider"] = True
            elif action == "DECIDER_CHECK":
                t["last_decider_check"] = rec
                t["awaiting_decider"] = False
                verdict = str(rec.get("verdict", "CONTINUE")).upper()
                if verdict == "STOP":
                    t["halted_by_decider"] = True
                else:
                    t["halted_by_decider"] = False
            elif action in ("CHECKPOINT", "COMPACT_SUMMARY"):
                t["latest_checkpoint"] = rec
            elif action == "EXTEND_BUDGET":
                add = rec.get("additional_turns", 1)
                t["budget_max_turns"] += add
                t["status"] = "EXPLORING"
                t["halted_by_decider"] = False
                t["conclusion"] = None
                t["chosen_idea_id"] = None
                t["learning_ids"] = []
            elif action == "TAG_TASK":
                t["tags"] = apply_tag_change(t["tags"], rec.get("add"), rec.get("remove"))
            elif action == "RESOLVE_TASK":
                t["status"] = str(rec.get("status", "RESOLVED")).upper()
                t["conclusion"] = entry_text(rec)
                t["chosen_idea_id"] = rec.get("chosen_idea_id")
                t["learning_ids"] = list(rec.get("learning_ids") or [])
                t["awaiting_decider"] = False
                t["halted_by_decider"] = True
                t["resolve_count"] = t.get("resolve_count", 0) + 1

        for t in tasks.values():
            action_turns = set()
            for rec in t["entries"]:
                rn = rec.get("turn")
                if isinstance(rn, int) and rn > 0 and rec.get("action") in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
                    action_turns.add(rn)
            t["turns_used"] = len(action_turns)
            t["budget_remaining"] = max(0, t["budget_max_turns"] - t["turns_used"])
            t["auto"] = AUTO_TAG in t["tags"]

        numbers, unnumbered = fold_task_numbers(numbering)
        for tid, t in tasks.items():
            t["number"] = numbers.get(tid)
        return {
            "tasks": tasks,
            "entries": entries_by_id,
            "ideas": ideas,
            "numbers": {n: tid for tid, n in numbers.items() if tid in tasks},  # number -> task id
            "unnumbered": [tid for tid in unnumbered if tid in tasks],
        }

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
    ) -> str:
        """Initialize an exploration task. Task declaration is a bookend and does
        not consume a numbered turn. Rejects duplicates unless exist_ok=True (R4).

        ``task=None`` takes the project's next task number (t1, t2, ...) under the lock.
        Returns the declaration's entry id, ``<task>.0`` for a new task.

        ``auto=True`` tags it ``auto``, which hands it to the planner (docs/design/planner.md):
        its work is done by the planner via plan steps (entries on this task),
        with ``max_cost_usd`` (default DEFAULT_MAX_COST_USD) capping total spend."""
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
                        return state["tasks"][task]["declare_entry_id"] or ""
                    raise TaskExistsError(f"task {task!r} is already declared")
                validate_task_id(task)
                number = task_number(task)
                if number is None:  # a hand-written id: its number goes in the declaration
                    number = int(new_task_id(state["numbers"])[len(TASK_PREFIX):])
                elif number in state["numbers"]:
                    raise TaskExistsError(
                        f"task number {number} is already taken by {state['numbers'][number]!r}")

                eid = next_entry_id(task, [], number)
                if eid in state["entries"]:
                    raise ValueError(f"entry id {eid!r} already exists")
                entry = {
                    "entry_id": eid,
                    "task": task,
                    "action": "DECLARE_TASK",
                    "author": author,
                    "title": title,
                    "target": target,
                    "constraints": list(constraints or []),
                    "tags": tags,
                    "status": "EXPLORING",
                    "budget_max_turns": budget_max_turns,
                    "summary": summary or f"Declare task: {title}",
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                if task_number(task) is None:
                    entry["number"] = number
                if metadata:
                    entry["metadata"] = metadata
                if auto:
                    entry["max_cost_usd"] = float(max_cost_usd if max_cost_usd is not None else DEFAULT_MAX_COST_USD)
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
        entry_id: Optional[str] = None,
        before_write: Optional[Callable[[str], List[str]]] = None,
    ) -> str:
        """Append exactly one agent contribution for the current turn (PROPOSE,
        SPIKE_RESULT, or CRITIQUE). Enforces 1-action per turn gating (TurnOrderError).

        ``before_write(entry_id)`` runs under the lock once the turn rules pass and the id
        is assigned, and returns extra refs (the CLI copies attachments named after the id)."""
        act = action.upper()
        if act not in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
            raise ValueError(f"action must be one of ('PROPOSE', 'SPIKE_RESULT', 'CRITIQUE'), got {action!r}")
        summary = _require_summary(summary)
        expected_relation = {"PROPOSE": "refines", "SPIKE_RESULT": "tests", "CRITIQUE": "reviews"}[act]
        normalized_links = list(links or [])
        for link in normalized_links:
            if (not isinstance(link, dict) or link.get("relation") != expected_relation
                    or not isinstance(link.get("entry_id"), str) or not link["entry_id"]):
                raise ValueError(f"{act} links must use relation {expected_relation!r} and a non-empty entry_id")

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

                eid = self._entry_id(state, task, entry_id)
                extra_refs = before_write(eid) if before_write else []
                entry: Dict[str, Any] = {
                    "entry_id": eid,
                    "task": task,
                    "action": act,
                    "author": author,
                    "turn": next_turn,
                    "summary": summary,
                    "links": normalized_links,
                    "refs": list(refs or []) + list(extra_refs or []),
                    "timestamp": time.time(),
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
                self._commit(f, state, entry)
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
        stagnant_turns = cls._compute_stagnant_turns(task_state["entries"])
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
        entry_id: Optional[str] = None,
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

                eid = self._entry_id(state, task, entry_id)
                entry = {
                    "entry_id": eid,
                    "task": task,
                    "action": "DECIDER_CHECK",
                    "author": author,
                    "verdict": effective_verdict,
                    "turn": cur_turn,
                    "budget_remaining": rem,
                    "summary": effective_summary,
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                self._commit(f, state, entry)
                return eid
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
        """Append EXTEND_BUDGET record reopening deliberation or adding turns (R4 governance).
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

                eid = self._entry_id(state, task)
                entry = {
                    "entry_id": eid,
                    "task": task,
                    "action": "EXTEND_BUDGET",
                    "author": author,
                    "additional_turns": additional_turns,
                    "summary": (summary or "").strip() or f"Budget extended by {additional_turns} turn(s)",
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                self._commit(f, state, entry)
                return eid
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
        """Append TAG_TASK adding and removing tags. Tags are metadata: the entry takes
        no turn, works while a decision is pending and on closed tasks, and never
        reopens one. Only the effective change is recorded; returns None, writing
        nothing, when the task already has exactly the requested tags."""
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
                    return None  # nothing written, the planned numbering included

                change = " ".join([f"+{t}" for t in add] + [f"-{t}" for t in remove])
                eid = self._entry_id(state, task)
                entry = {
                    "entry_id": eid,
                    "task": task,
                    "action": "TAG_TASK",
                    "author": author,
                    "add": add,
                    "remove": remove,
                    "summary": _require_summary((summary or "").strip() or f"Tags {change}"),
                    "timestamp": time.time(),
                }
                self._commit(f, state, entry)
                return eid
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
                eid = self._entry_id(state, task)
                entry = {
                    "entry_id": eid,
                    "task": task,
                    "action": "CHECKPOINT",
                    "author": author,
                    "summary": summary,
                    "turn": t["current_turn"],
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                self._commit(f, state, entry)
                return eid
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
        entry_id: Optional[str] = None,
        before_write: Optional[Callable[[str], List[str]]] = None,
    ) -> str:
        """Resolve a task, complete-first: RESOLVE_TASK is committed under the board's
        LOCK_EX with the learnings embedded and their ids keyed on its entry_id, then the
        learnings are pushed idempotently. A losing resolver raises TaskClosedError having
        written nothing; a crash after the commit is repaired by recover_learnings().

        Only the planner, a legacy manager author or a person closes a plan step (STEP_CLOSERS); the
        step's own worker ends it with a REPORT instead. ``before_write(entry_id)`` works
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

                link = None  # no plan_link in new design; steps are entries on the parent
                eid = self._entry_id(state, task, entry_id)
                extra_refs = before_write(eid) if before_write else []
                plan = self._plan_learnings(f"{task}:{eid}", learnings, author=author)
                learning_ids = [p["id"] for p in plan]
                all_refs = list(refs or []) + [r for r in (extra_refs or []) if r not in (refs or [])]
                for lid in learning_ids:
                    if lid not in all_refs:
                        all_refs.append(lid)

                entry = {
                    "entry_id": eid,
                    "task": task,
                    "action": "RESOLVE_TASK",
                    "author": author,
                    "status": st,
                    "chosen_idea_id": chosen_idea_id,
                    "summary": summary,
                    "refs": all_refs,
                    "learning_ids": learning_ids,
                    "timestamp": time.time(),
                }
                if plan:
                    entry["learnings"] = plan
                if turn is not None:
                    entry["turn"] = turn
                self._commit(f, state, entry)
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
        - An entry id or refs/ path: itself.
        Raises PlanRejected when nothing matches.
        """
        # Same-plan step id: look for a REPORT with step == inp on the parent
        p = state["tasks"].get(parent_task)
        if p is not None:
            rep = step_report_entry(p["entries"], inp)
            if rep is not None:
                return [rep["entry_id"]] + [r for r in rep.get("refs") or [] if _is_ref_file(r)]
            # The step exists in the plan but hasn't reported yet — allowed at plan-write time
            # for earlier-stage steps; the engine validates ordering.

        # Task id (resolved to task object)
        tid = inp if inp in state["tasks"] else None
        if tid is None and re.fullmatch(rf"{TASK_PREFIX}\d+", inp):
            tid = state["numbers"].get(int(inp[len(TASK_PREFIX):]))
        if tid is not None:
            t = state["tasks"][tid]
            res = next((r for r in reversed(t["entries"]) if r.get("action") == "RESOLVE_TASK"), None)
            if t["status"] not in CLOSED or res is None:
                raise PlanRejected(f"input {inp!r}: task {tid} is still open, so it has nothing to hand over yet")
            return [res["entry_id"]] + [r for r in res.get("refs") or [] if _is_ref_file(r)]

        if inp in state["entries"]:
            return [inp]
        if _is_ref_file(inp):
            if (self._bound().dir / inp).is_file():
                return [inp]
            raise PlanRejected(f"input {inp!r}: no such file in this project")
        raise PlanRejected(f"input {inp!r} is not a step id of this plan, a task id, an entry id or a refs/ file")

    @staticmethod
    def _apply(state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """Fold an entry about to be written into ``state``, so later checks in the same
        locked write see it."""
        t = state["tasks"].get(entry.get("task"))
        if t is not None:
            t["entries"].append(entry)
            if entry.get("action") == "RESOLVE_TASK":
                t["status"] = entry["status"]
        state["entries"][entry["entry_id"]] = entry

    def plan_status(self, task: str) -> Dict[str, Any]:
        """Where parent ``task`` stands: see blast.core.plans.plan_status."""
        state = self.get_blackboard_state()
        if task not in state["tasks"]:
            raise KeyError(f"unknown task {task!r}")
        return plan_status(state["tasks"][task])

    def start_step(self, task: str, step_id: str, *, plan_entry_id: str, stage_id: str,
                   stage_index: int, role: str, model: Optional[str], author: str = "agent") -> str:
        """Record STEP_START on ``task`` for ``step_id``.

        Written by the dispatcher just before it launches the step's run, so the board
        shows the step as active. Returns the STEP_START entry id."""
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
                if ps is None or ps.plan["entry_id"] != plan_entry_id:
                    raise PlanRejected(f"plan {plan_entry_id!r} is not the current plan on task {task!r}")
                step_state = ps.steps.get(step_id)
                if step_state is None:
                    raise PlanRejected(f"step {step_id!r} is not in the current plan")
                stages = ps.plan.get("stages") or []
                if (stage_index != ps.stage_index or stage_index < 0 or stage_index >= len(stages)
                        or stages[stage_index].get("id") != stage_id
                        or not any(step.get("id") == step_id
                                   for step in (stages[stage_index].get("steps") or []))):
                    raise PlanRejected(f"step {step_id!r} is not in the current stage of plan {plan_entry_id!r}")
                if step_state.step.get("role") != role or step_state.step.get("model") != model:
                    raise PlanRejected(f"assignment for step {step_id!r} does not match the current plan")
                if step_state.status in ("reported", "blocked"):
                    raise PlanRejected(f"step {step_id!r} on task {task!r} is already done or blocked")
                eid = self._entry_id(state, task)
                entry = {
                    "entry_id": eid, "task": task, "action": STEP_START, "author": author,
                    "step": step_id, "plan_entry": plan_entry_id, "stage": stage_id,
                    "stage_index": stage_index, "role": role,
                    "timestamp": time.time(),
                }
                if model:
                    entry["model"] = model
                self._commit(f, state, entry)
                return eid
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
                eid = self._entry_id(state, task)
                extra = before_write(eid) if before_write else []
                all_refs = list(refs or []) + [r for r in (extra or []) if r not in (refs or [])]
                if not _has_ref_file(all_refs):
                    raise PlanRejected("a report needs a handoff doc (blast bb report --handoff TEXT or --attach "
                                       "FILE): what you found, the evidence, decisions, files involved, what is open")
                entry = {"entry_id": eid, "task": task, "action": REPORT, "author": author,
                         "plan_entry": ps.plan["entry_id"], "step": step_id,
                         "summary": summary, "refs": all_refs, "timestamp": time.time()}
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
        are used up. Returns the BLOCKED entry id."""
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
                eid = self._entry_id(state, task)
                entry = {"entry_id": eid, "task": task, "action": BLOCKED, "author": author,
                         "plan_entry": ps.plan["entry_id"], "step": step_id,
                         "summary": reason, "timestamp": time.time()}
                self._commit(f, state, entry)
                return eid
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
        for existing boards. Steps are tracked as STEP_START/REPORT/BLOCKED entries on
        this task; no child tasks are created.  ``done`` and ``give_up`` close the task in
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
                        raise PlanRejected(f"plan {ps['plan']['entry_id']} has no stage after "
                                           f"{ps['plan']['stages'][ps['stage_index']]['id']}: write done, or a new plan")
                eid = self._entry_id(state, task)
                extra = before_write(eid) if before_write else []
                all_refs = list(refs or []) + [r for r in (extra or []) if r not in (refs or [])]
                entry: Dict[str, Any] = {
                    "entry_id": eid, "task": task, "action": PLAN, "author": author,
                    "seq": sum(1 for r in t["entries"] if r.get("action") == PLAN) + 1,
                    "decision": dec, "summary": summary, "refs": all_refs, "timestamp": time.time(),
                }
                if norm:
                    entry["stages"] = norm
                if dec == "ask":
                    entry["question"] = question.strip()
                if outlook:
                    entry["outlook"] = [o.strip() for o in outlook if o.strip()]
                if dec == "next":
                    entry["plan_entry"] = ps["plan"]["entry_id"]
                    entry["stage"] = ps["plan"]["stages"][ps["stage_index"] + 1]["id"]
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
                    rid = self._entry_id(state, task)
                    planned = self._plan_learnings(f"{task}:{rid}", learnings, author=author)
                    st = "RESOLVED" if dec == "done" else ("BUDGET_LIMITED" if ps["over_budget"] else "ABANDONED")
                    res = {"entry_id": rid, "task": task, "action": "RESOLVE_TASK", "author": author,
                           "status": st, "chosen_idea_id": None, "summary": summary, "refs": [eid],
                           "learning_ids": [p["id"] for p in planned], "timestamp": time.time()}
                    if planned:
                        res["learnings"] = planned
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
                   refs: Optional[List[str]] = None) -> str:
        """Answer the planner's open question on auto task ``task`` (a HUMAN_REPLY entry)."""
        summary = _require_summary(summary)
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
                eid = self._entry_id(state, task)
                entry = {"entry_id": eid, "task": task, "action": HUMAN_REPLY, "author": author,
                         "reply_to": ps["latest"]["entry_id"], "summary": summary,
                         "refs": list(refs or []), "timestamp": time.time()}
                self._commit(f, state, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # -- agent runs (AGENT_STARTED / AGENT_FINISHED, see blast/core/runs.py) ------

    def last_run_session(self, task: str, role: str, cwd: Optional[str], *,
                         entries: Optional[List[Dict[str, Any]]] = None) -> Optional[Tuple[str, int]]:
        """Return the last successful session for ``role`` and ``cwd`` on ``task``."""
        task_entries = entries if entries is not None else self.get_blackboard_state(task)["entries"]
        return last_session(task_entries, role, cwd)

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
        plan_entry_id: Optional[str] = None,
        step_id: Optional[str] = None,
        stage_id: Optional[str] = None,
        stage_index: Optional[int] = None,
        model: Optional[str] = None,
        step_author: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Validate and claim a scheduled run in one board transaction.

        For a plan step, ``STEP_START`` and ``AGENT_STARTED`` are committed together.
        The launcher runs under the board lock after validation; a process it creates
        cannot write to the board until both records are durable.
        """
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        if step_id is not None and (plan_entry_id is None or stage_id is None or stage_index is None):
            raise ValueError("a step claim requires plan entry, stage id, and stage index")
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
                if step_id is not None:
                    if not is_auto_task(t):
                        raise PlanRejected(f"task {task!r} is not an auto task")
                    if t["status"] != "EXPLORING":
                        raise TaskClosedError(f"task {task!r} is closed ({t['status']})")
                    ps = plan_state(t["entries"])
                    if ps is None or ps.plan["entry_id"] != plan_entry_id:
                        raise PlanRejected(f"plan {plan_entry_id!r} is not current on task {task!r}")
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
                    step_entry_id = self._entry_id(state, task)
                    step_entry = {
                        "entry_id": step_entry_id, "task": task, "action": STEP_START,
                        "author": step_author or author, "step": step_id,
                        "plan_entry": plan_entry_id, "stage": stage_id,
                        "stage_index": stage_index, "role": role, "timestamp": time.time(),
                    }
                    if model:
                        step_entry["model"] = model
                    pending.append(step_entry)
                    t["entries"].append(step_entry)
                    state["entries"][step_entry_id] = step_entry

                fields = launch(t, state["tasks"])
                if fields is None:
                    return None
                entry: Dict[str, Any] = {
                    "entry_id": self._entry_id(state, task),
                    "task": task,
                    "action": AGENT_STARTED,
                    "role": role,
                    "author": author,
                    "cwd": cwd,
                    "timeout": float(timeout),
                    "host": HOST,
                    **fields,
                }
                if step_id is not None:
                    entry["step"] = step_id
                    entry["plan_entry"] = plan_entry_id
                entry.setdefault("summary", f"{role} run started (pid {entry.get('pid')})")
                entry["timestamp"] = time.time()
                pending.append(entry)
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
        plan_entry_id: Optional[str] = None,
        step_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Start the externally assigned process and record its AGENT_STARTED entry.

        Scheduling and concurrency limits belong to the caller, not the board. The
        caller may inspect ``task_state`` and ``all_task_states`` in ``launch`` to
        revalidate its assignment. Under the board's LOCK_EX this method invokes the
        launcher, then appends AGENT_STARTED. The lock serializes the start record with
        all other board writes; writes from the new process wait until that record is
        on disk. A None result from the launcher means no process was started and no
        entry is written.
        """
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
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
                entry: Dict[str, Any] = {
                    "entry_id": self._entry_id(state, task),
                    "task": task,
                    "action": AGENT_STARTED,
                    "role": role,
                    "author": author,
                    "cwd": cwd,
                    "timeout": float(timeout),
                    "host": HOST,
                    **fields,
                }
                if step_id is not None:
                    entry["step"] = step_id
                    if plan_entry_id is not None:
                        entry["plan_entry"] = plan_entry_id
                entry.setdefault("summary", f"{role} run started (pid {entry.get('pid')})")
                entry["timestamp"] = now
                self._commit(f, state, entry)
                return entry
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def finish_run(
        self,
        task: str,
        started_id: str,
        outcome: str,
        *,
        session_id: Optional[str] = None,
        cost_usd: Optional[float] = None,
        data: Optional[Dict[str, Any]] = None,
        author: Optional[str] = None,
    ) -> str:
        """Append AGENT_FINISHED for the run started by entry ``started_id``.

        Idempotent: if the run already has a finish, its entry id is returned and nothing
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
                run = next((r for r in pair_runs(t["entries"]) if r["started"].get("entry_id") == started_id), None)
                if run is None:
                    raise ValueError(f"no {AGENT_STARTED} {started_id!r} on task {task!r}")
                if run["finished"] is not None:
                    return run["finished"]["entry_id"]
                s = run["started"]
                entry: Dict[str, Any] = {
                    "entry_id": self._entry_id(state, task),
                    "task": task,
                    "action": AGENT_FINISHED,
                    "started_id": started_id,
                    "role": s.get("role"),
                    "author": author or s.get("author"),
                    "session_id": session_id or s.get("session_id"),
                    "outcome": outcome,
                    "summary": f"{s.get('role')} run finished: {outcome}",
                }
                if cost_usd is not None:
                    entry["cost_usd"] = cost_usd
                if data:
                    entry["data"] = data
                entry["timestamp"] = time.time()
                self._commit(f, state, entry)
                return entry["entry_id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def reconcile_runs(self, task: str, *, now: Optional[float] = None,
                       alive: Callable[[Any], bool] = pid_alive) -> int:
        """Finish unmatched runs whose process exited or whose timeout expired."""
        task_state = self.get_blackboard_state(task)
        stale_runs = [
            run["started"]
            for run in pair_runs(task_state["entries"])
            if run["finished"] is None and not run_is_active(run, now, alive)
        ]
        for started in stale_runs:
            self.finish_run(
                task, started["entry_id"], "abandoned",
                data={"subtype": "orphaned_run",
                      "result": "Reconciled after the process exited or its timeout expired."},
            )
        return len(stale_runs)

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
