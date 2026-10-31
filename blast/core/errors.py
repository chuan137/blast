"""Exceptions for the blast core subsystems."""
from typing import Any, Dict, List, Optional


class SupersedeError(ValueError):
    """supersede_event() was called with an invalid or already-retired memory ID."""


class DuplicateMemoryError(ValueError):
    """push_event() found conflicting/duplicate active memories under on_conflict='raise'."""

    def __init__(self, message: str, candidates: Optional[List[Dict[str, Any]]] = None):
        super().__init__(message)
        self.candidates = candidates or []


class TaskExistsError(ValueError):
    """declare_task() was called with a task ID that is already declared."""


class TaskClosedError(ValueError):
    """An operation was attempted on a task that is resolved, abandoned, budget-limited, or halted."""


class TurnOrderError(ValueError):
    """Turn lifecycle invariant was violated (e.g. action when awaiting decision or invalid turn order)."""


class RunConflictError(ValueError):
    """start_run() refused: another agent run is active on the task, or the role's per-directory limit is reached."""


class PlanRejected(ValueError):
    """record_plan(), reply_task() or a planned child's resolve broke a plan rule (schema, limits, handoff)."""
