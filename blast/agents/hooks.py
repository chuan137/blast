"""Stop hooks for agent runs: ``python -m blast.agents hook-stop ROLE``.

Each blocks a run's stop once (Claude Code sets ``stop_hook_active`` on the retry) while
the run still owes the board something, and never raises: a hook that fails lets the
run stop, and the board's own rules (policy, retries) pick it up from there.

    explorer  on a plan step: the parent task has no REPORT for this step yet.
              On a task driven by hand: this session wrote a turn action without its
              decider check, or a STOP without the resolve (the same rule as ``blast hook stop``)
    planner   the auto task still needs a decision from the planner (policy.planner_due)
    manager   the stage it was called for still waits for its next or escalate
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core import BlastEngine
from ..core.plans import next_step as _next_plan_step, step_report_entry
from .policy import EXPLORER, MANAGER, PLANNER, coordinator_due, planner_due


def _input(stdin) -> Dict[str, Any]:
    try:
        data = json.load(stdin or sys.stdin)
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _owed(eng: BlastEngine, data: Dict[str, Any]) -> List[str]:
    from ..cli import owed_by_transcript

    path = data.get("transcript_path")
    if not path:
        return []
    try:
        transcript = Path(path).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return owed_by_transcript(eng, transcript)


def step_owed(t: Dict[str, Any], task: str, step_id: Optional[str] = None) -> Optional[str]:
    """Why a plan step's run on ``task`` may not stop yet, or None.

    ``step_id`` is the step currently running (from BLAST_STEP env var).
    """
    if t["status"] != "EXPLORING":
        return None
    # Check if there's an active step (via BLAST_STEP or the latest STEP_START)
    entries = t.get("entries") or []
    if step_id is None:
        # Find the latest STEP_START that has no REPORT or BLOCKED
        from ..core.plans import step_blocked_entry, step_started_entry, STEP_START, REPORT, BLOCKED
        for e in reversed(entries):
            if e.get("action") == STEP_START:
                sid = e.get("step")
                if sid and not step_report_entry(entries, sid) and not step_blocked_entry(entries, sid):
                    step_id = sid
                    break
    if step_id is None:
        return None
    if step_report_entry(entries, step_id):
        return None
    return (f"{task} step {step_id!r} has no report. End it with "
            f"blast bb report {task} --step {step_id} --summary \"...\" "
            f"--handoff \"...\": what you found, and whether its success criterion is met.")


def hook_stop(role: str, stdin=None, env=None) -> Optional[str]:
    """The block JSON for ``role``'s Stop hook, or None to let it stop."""
    env = env if env is not None else os.environ
    data = _input(stdin)
    if data.get("stop_hook_active"):
        return None
    task = env.get("BLAST_TASK")
    if not task:
        return None
    try:
        eng = BlastEngine(root_dir=env.get("BLAST_HOME"), project=env.get("BLAST_PROJECT"))
        tasks = eng.get_blackboard_state()["tasks"]
        t = tasks.get(task)
        if t is None:
            return None
        reasons: List[str] = []
        if role in (PLANNER, MANAGER):
            from ..cli import _plan_next

            due = coordinator_due(t, tasks)
            if due and due[0] == role:
                reasons.append(f"{task} still needs your decision. next: {_plan_next(t, tasks)}")
        elif t.get("auto"):
            # Worker role on an auto task: check if the current step is unreported
            step_id = env.get("BLAST_STEP")
            owed = step_owed(t, task, step_id)
            if owed:
                reasons.append(owed)
        else:
            reasons += _owed(eng, data)
        if not reasons:
            return None
        what = {PLANNER: "finish the planner run", MANAGER: "finish the check"}.get(role, "finish the step")
        return json.dumps({"decision": "block", "reason": f"blast {role}: {what} before stopping.\n"
                                                           + "\n".join(reasons)})
    except Exception as e:  # noqa: BLE001 - hooks fail open
        print(f"blast {role} hook: {e}", file=sys.stderr)
        return None


__all__ = ["hook_stop", "step_owed", "EXPLORER", "MANAGER", "PLANNER"]
