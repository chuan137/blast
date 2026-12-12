"""Board projections of ``AGENT_STARTED`` and ``AGENT_FINISHED`` records.

Pairing is derived from the log alone. Process liveness and session resumption
belong to ``blast.agents.runs``; retry policy belongs to ``blast.harness.runs``.
"""
from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .common import AGENT_FINISHED, AGENT_STARTED

OUTCOMES = ("ok", "error", "timeout", "abandoned", "dropped")  # dropped: its work item was dropped while it ran
Run = Dict[str, Any]  # {"started", "finished", "start_idx", "finish_idx"}
# Set by the runner in a run's environment: the id of its AGENT_STARTED.
RUN_ID_ENV = "BLAST_RUN_ID"
COMMENT = "comment"
TURN_ENV = "BLAST_TURN"


def claim_digest(token: str) -> str:
    """The board stores only the fingerprint of an external session's secret."""
    return hashlib.sha256(token.encode()).hexdigest()


def turn_of(work: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Only comment work runs with a special turn in the agent environment."""
    return COMMENT if work and work.get("kind") == COMMENT else None


def in_comment_turn(env: Optional[Mapping[str, str]] = None) -> bool:
    return (os.environ if env is None else env).get(TURN_ENV) == COMMENT


def pair_runs(entries: Sequence[Dict[str, Any]], *, item: Optional[str] = None) -> List[Run]:
    """One dict per AGENT_STARTED, in board order, with its AGENT_FINISHED (or None).

    ``start_idx`` / ``finish_idx`` are positions in ``entries``, so callers can tell
    which other records a run wrote (those between the two). ``item`` keeps only the runs of
    that work item (by the AGENT_STARTED's ``item`` field).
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
        elif action == "CLAIM_RENEWED":
            run = by_id.get(rec.get("started"))
            if run and run["finished"] is None and run["started"].get("external"):
                run["started"] = {**run["started"], "expires_at": rec["expires_at"]}
        elif action == AGENT_FINISHED:
            started = rec.get("started")
            matched_run = by_id.get(started) if isinstance(started, str) else None
            if matched_run is not None and matched_run["finished"] is None:
                matched_run["finished"], matched_run["finish_idx"] = rec, i
    if item is not None:
        runs = [run for run in runs if run["started"].get("item") == item]
    return runs


def item_gits(entries: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Each work item's git summary: the ``data.git`` of its latest finished run that carries one
    (``runner._record_git`` writes it cumulative over the item's turns: docs/design/step-outputs-and-diff.md).

    The one reader behind ``prompting.step_gits``, the CLI and the dashboard. A later run that
    changed nothing (no ``diff_ref``) and is not cumulative (no ``turn_files``: a board written
    before cumulative diffs) does not replace an earlier run's diff."""
    out: Dict[str, Dict[str, Any]] = {}
    for run in pair_runs(entries):
        key, g = run["started"].get("item"), ((run["finished"] or {}).get("data") or {}).get("git")
        if isinstance(key, str) and isinstance(g, dict) and (g.get("diff_ref") or "turn_files" in g or key not in out):
            out[key] = g
    return out


def item_base_tree(entries: Sequence[Dict[str, Any]], key: str) -> Optional[str]:
    """The working tree item ``key`` really started from: the cumulative git summary's
    ``base_tree`` (``item_gits``, a multi-turn item), else the ``base_tree`` of its unfinished
    run (the first turn). None outside git and on boards written before the field."""
    base = (item_gits(entries).get(key) or {}).get("base_tree")
    if base:
        return base
    return next((r["started"].get("base_tree") for r in reversed(pair_runs(entries, item=key))
                 if r["finished"] is None and not turn_of(r["started"].get("work"))), None)
