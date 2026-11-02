"""Agents that take turns on the blackboard: one short-lived process per turn.

Modules:
    policy      which role is due on a task (``open_work``), derived from the board alone
    runner      execute assigned work: launch, AGENT_STARTED, wait or kill, AGENT_FINISHED
    dispatch    ``Dispatcher``: watches every project's board and starts runs for subscribed roles
    roles       the planner and explorer: their ``claude -p`` commands and prompts (``planner_spec``,
                ``explorer_spec``); the reviewer lives in ``blast.reviewer``
    hooks       the planner's and explorer's Stop hooks (``python -m blast.agents hook-stop ROLE``)

Run records themselves are read in ``blast.core.runs`` and written by ``BlastEngine.start_run`` /
``finish_run``. Design: docs/design/blackboard-events.md, docs/design/planner.md.
"""
from .policy import EXPLORER, REVIEWER, REVIEWER_AUTHOR, is_open_for_role, open_work
from .runner import LiveRuns, RoleSpec, RunContext, log_run, run_round

__all__ = [
    "EXPLORER",
    "REVIEWER",
    "REVIEWER_AUTHOR",
    "LiveRuns",
    "RoleSpec",
    "RunContext",
    "is_open_for_role",
    "log_run",
    "open_work",
    "run_round",
]
