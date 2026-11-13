"""Retry accounting and progress policy derived from board run records."""
from __future__ import annotations

from typing import Any, Dict, Optional, Sequence

from ..core.common import AGENT_FINISHED, AGENT_STARTED, MSG, TASK_CREATED, TASK_UPDATED
from ..core.items import RETRY


def is_progress(rec: Dict[str, Any]) -> bool:
    """A record that changes what a task needs next: any message, or a task metadata event
    (TASK_CREATED / TASK_UPDATED). Run bookkeeping and STEP_START are not progress."""
    return rec.get("kind") == MSG or rec.get("action") in (TASK_CREATED, TASK_UPDATED)


def attempts_since_progress(entries: Sequence[Dict[str, Any]], role: str) -> int:
    """Runs of ``role`` started since the task's last progress record (see is_progress): failed
    or still running tries at the same piece of work. A successful run writes a message, which
    resets the count.

    Billing error runs (``data.billing_error``) are excluded: they are retriable once the account
    is topped up and should not burn the attempt budget."""
    last = -1
    for i, rec in enumerate(entries):
        if is_progress(rec):
            last = i
    window = entries[last + 1:]
    starts = [rec for rec in window
              if rec.get("action") == AGENT_STARTED and rec.get("role") == role]
    return _count_non_billing_starts(window, starts, role)


def attempts_for_step(entries: Sequence[Dict[str, Any]], role: str, step_id: str,
                      plan: Optional[str] = None) -> int:
    """Runs for one plan step (of plan ``plan``, if given), excluding billing failures
    from its retry budget."""
    starts = [rec for rec in entries
              if rec.get("action") == AGENT_STARTED and rec.get("role") == role
              and rec.get("step") == step_id
              and (plan is None or rec.get("plan") == plan)]
    return _count_non_billing_starts(entries, starts, role)


def attempts_for_item(entries: Sequence[Dict[str, Any]], key: str) -> int:
    """Runs started for work item ``key`` since its last RETRY record, excluding billing failures
    (as ``attempts_for_step``). A run that ended with the item blocked still counts."""
    last = -1
    for i, rec in enumerate(entries):
        if rec.get("action") == RETRY and rec.get("item") == key:
            last = i
    window = entries[last + 1:]
    starts = [rec for rec in window if rec.get("action") == AGENT_STARTED and rec.get("item") == key]
    return _count_non_billing_starts(window, starts, None)


def _count_non_billing_starts(entries: Sequence[Dict[str, Any]],
                              starts: Sequence[Dict[str, Any]], role: Optional[str]) -> int:
    finished_data = {
        rec.get("started"): rec.get("data") or {}
        for rec in entries if rec.get("action") == AGENT_FINISHED and rec.get("started")
    }
    billing_ids = {
        rec.get("id") for rec in starts
        if finished_data.get(rec.get("id") or "", {}).get("billing_error")
    }
    return sum(1 for rec in starts if rec.get("action") == AGENT_STARTED
               and (role is None or rec.get("role") == role) and rec.get("id") not in billing_ids)
