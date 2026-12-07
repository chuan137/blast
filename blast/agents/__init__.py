"""Agent runtime: role identities, commands, sessions, and child-process lifecycle.

``runner`` executes an accepted assignment; ``runs`` interprets process liveness,
selects resumable sessions, and reconciles orphaned runs through the board API.
``roles`` builds every role's command (fleet roles such as the reviewer through
``spec_from_role``). ``prompting`` builds an item run's first prompt from the item, and
``traits`` holds the built-in role -> RoleTraits mapping the scheduler and ``blast bb report``
share. Work selection, admission, scheduling, and Stop-hook policy
belong to ``blast.harness``. The ``python -m blast.agents`` CLI forwards
there without making the runtime depend on harness policy.
"""
from .runner import LiveRuns, RoleSpec, RunContext, log_run

CHAIR = "chair"
DISCUSSANT = "discussant"
EXPLORER = "explorer"
IMPLEMENTER = "implementer"
PLANNER = "planner"
REVIEWER = "reviewer"
REVIEWER_AUTHOR = "claude-reviewer"
TESTER = "tester"

__all__ = [
    "CHAIR",
    "DISCUSSANT",
    "EXPLORER",
    "IMPLEMENTER",
    "PLANNER",
    "REVIEWER",
    "REVIEWER_AUTHOR",
    "TESTER",
    "LiveRuns",
    "RoleSpec",
    "RunContext",
    "log_run",
]
