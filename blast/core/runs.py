"""Board projections of ``AGENT_STARTED`` and ``AGENT_FINISHED`` records.

Pairing is derived from the log alone. Process liveness and session resumption
belong to ``blast.agents.runs``; retry policy belongs to ``blast.harness.runs``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .common import AGENT_FINISHED, AGENT_STARTED

OUTCOMES = ("ok", "error", "timeout", "abandoned", "dropped")  # dropped: its work item was dropped while it ran
Run = Dict[str, Any]  # {"started", "finished", "start_idx", "finish_idx"}


def pair_runs(entries: Sequence[Dict[str, Any]], *, step_id: Optional[str] = None,
              plan: Optional[str] = None, item: Optional[str] = None) -> List[Run]:
    """One dict per AGENT_STARTED, in board order, with its AGENT_FINISHED (or None).

    ``start_idx`` / ``finish_idx`` are positions in ``entries``, so callers can tell
    which other records a run wrote (those between the two). ``step_id``, ``plan`` and
    ``item`` keep only the runs of that step / plan / work item (by the AGENT_STARTED's
    ``step``, ``plan`` and ``item`` fields).
    """
    runs: List[Run] = []
    by_id: Dict[str, Run] = {}
    for i, rec in enumerate(entries):
        action = rec.get("action")
        if action == AGENT_STARTED:
            run: Run = {"started": rec, "finished": None, "start_idx": i, "finish_idx": None}
            runs.append(run)
            if isinstance(rec.get("id"), str):
                by_id[rec["id"]] = run
        elif action == AGENT_FINISHED:
            started = rec.get("started")
            matched_run = by_id.get(started) if isinstance(started, str) else None
            if matched_run is not None and matched_run["finished"] is None:
                matched_run["finished"], matched_run["finish_idx"] = rec, i
    if step_id is not None:
        runs = [run for run in runs if run["started"].get("step") == step_id]
    if plan is not None:
        runs = [run for run in runs if run["started"].get("plan") == plan]
    if item is not None:
        runs = [run for run in runs if run["started"].get("item") == item]
    return runs
