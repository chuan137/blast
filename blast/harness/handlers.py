"""Task handlers: per-task-kind code that decides how a task starts, continues and ends.

The scheduler calls a task's handler only when the task is idle (``blast.core.items.idle``):
``on_idle(task, why)`` returns a batch of items to add, or ``Close`` to resolve the task. The
scheduler's ``apply`` checks the batch rules and writes the result; a handler that raises or
returns a result ``apply`` rejects gets one HARNESS_STEP error, and the task is skipped until a
newer record lands on it. Design: docs/design/work-items.md (Task handler).

Handlers are pure: they read their arguments and return a value. ``TASK_HANDLERS`` maps a task's
``kind`` to its handler; the built-in ``planned`` handler is added in a later step.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Union

from ..core.items import Item, Why

DEFAULT_KIND = "planned"


@dataclass(frozen=True)
class Close:
    """Resolve the task: ``status`` is RESOLVED, ABANDONED or BUDGET_LIMITED."""
    status: str
    summary: str
    learnings: Optional[List[Dict[str, Any]]] = None


Result = Union[Sequence[Item], Close]


class TaskHandler(Protocol):
    def on_idle(self, task: Mapping[str, Any], why: Why) -> Result: ...


TASK_HANDLERS: Dict[str, TaskHandler] = {}


def task_handler(task: Mapping[str, Any],
                 handlers: Optional[Mapping[str, TaskHandler]] = None) -> TaskHandler:
    """The handler for ``task``'s kind (default ``planned``) from ``handlers`` (default
    ``TASK_HANDLERS``). KeyError when the kind has none."""
    registry = TASK_HANDLERS if handlers is None else handlers
    kind = task.get("kind") or DEFAULT_KIND
    return registry[kind]


__all__ = ["Close", "DEFAULT_KIND", "Result", "TASK_HANDLERS", "TaskHandler", "task_handler"]
