"""Types and constants for the blackboard subsystem."""
import logging
import re
from typing import Any, Dict, List, Mapping, Optional, TypedDict, Union

log = logging.getLogger(__name__)

# A message that says something carries a structured ``summary``: ``{"title": one line, "points": [...]}``
# (docs/design/work-item-forms.md §4). Anything longer than the cap belongs in an attached refs/ file.
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
Summary = Union[str, Mapping[str, Any]]

_ITEM_TOKEN = re.compile(r"(?<![\w@])@([A-Za-z0-9][\w.@-]*)")
_REF_TOKEN = re.compile(r"\[\[([^\[\]\n]+?)\]\]")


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
