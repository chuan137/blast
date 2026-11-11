"""Agents executing board-planned work: one short-lived process per assignment.

Modules:
    decision    typed run/block intents derived from task board records: ``next_steps`` (what could run),
                ``decide`` (next_steps + roles/retry gates)
    admit       admission gates: may an intent run now (roles, retries, throttle, budget)
    calls       ``AgentCall`` (a Future) and ``Effect`` (what a run did), ``gather``
    runner      execute assigned work: launch, AGENT_STARTED, wait or kill, AGENT_FINISHED
    scheduler   ``Scheduler``: watches every project's board and starts runs for subscribed roles
    scheduling  capacity, billing backoff, project fairness, and scheduler ownership lock
    roles       the planner and explorer: their ``claude -p`` commands and prompts (``planner_spec``,
                ``explorer_spec``); the reviewer lives in ``blast.reviewer``
    hooks       the planner's and explorer's Stop hooks (``python -m blast.agents hook-stop ROLE``)

Run records themselves are read in ``blast.core.runs`` and written by ``BlastEngine.start_run`` /
``finish_run``. Design: docs/design/blackboard-events.md, docs/design/planner.md.
"""
from .decision import (
    EXPLORER,
    REVIEWER,
    REVIEWER_AUTHOR,
    BlockIntent,
    Decision,
    DecisionConfig,
    PlannerReason,
    RunIntent,
    StepRef,
    admit_decision,
    config_gates,
    decide,
    next_steps,
    planner_due,
)
from .runner import LiveRuns, RoleSpec, RunContext, log_run

__all__ = [
    "EXPLORER",
    "REVIEWER",
    "REVIEWER_AUTHOR",
    "BlockIntent",
    "Decision",
    "LiveRuns",
    "DecisionConfig",
    "PlannerReason",
    "RoleSpec",
    "RunIntent",
    "RunContext",
    "StepRef",
    "admit_decision",
    "config_gates",
    "decide",
    "next_steps",
    "log_run",
    "planner_due",
]
