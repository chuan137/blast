"""The reviewer's Stop hook: ``python -m blast.reviewer hook-stop`` (see role.hook_settings)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from ..agents.policy import REVIEWER_AUTHOR
from ..core import BlastEngine
from ..core.runs import TURN_ACTIONS


def reviewer_due(t: Dict[str, Any], author: str = REVIEWER_AUTHOR) -> Optional[Dict[str, Any]]:
    """Legacy interactive review obligation; not a managed scheduling rule."""
    if (t["status"] != "EXPLORING" or t["awaiting_decider"] or t["halted_by_decider"]
            or t["turns_used"] >= t["budget_max_turns"]):
        return None
    dc = t.get("last_decider_check")
    if not dc:
        return None
    action = next((r for r in reversed(t["turns_map"].get(dc.get("turn"), []))
                   if r.get("action") in TURN_ACTIONS), None)
    if action and action.get("action") in ("PROPOSE", "SPIKE_RESULT") and action.get("author") != author:
        return action
    return None


def hook_stop(stdin=None, env=None) -> Optional[str]:
    """Returns the block JSON (or None) and never raises.

    Blocks once while (a) this session owes a decider check or a resolve
    (same rule as `blast hook stop`), or (b) the task is still due for review.
    """
    env = env if env is not None else os.environ
    try:
        data = json.load(stdin or sys.stdin)
    except (ValueError, OSError):
        data = {}
    if not isinstance(data, dict) or data.get("stop_hook_active"):
        return None
    task = env.get("BLAST_TASK")
    if not task:
        return None
    try:
        from ..agents.hooks import step_owed
        from ..cli import owed_by_transcript

        eng = BlastEngine(root_dir=env.get("BLAST_HOME"), project=env.get("BLAST_PROJECT"))
        state = eng.get_blackboard_state(task)
        if state.get("plan_link"):  # a plan step: it owes its report, nothing else
            reason = step_owed(state, task)
            return json.dumps({"decision": "block", "reason": f"blast reviewer: {reason}"}) if reason else None
        reasons = []
        path = data.get("transcript_path")
        if path:
            try:
                transcript = Path(path).expanduser().read_text(encoding="utf-8", errors="replace")
                reasons += owed_by_transcript(eng, transcript)
            except OSError:
                pass
        pending = reviewer_due(eng.get_blackboard_state(task), env.get("BLAST_AUTHOR", REVIEWER_AUTHOR))
        if pending:
            reasons.append(
                f"{task}: {pending['action']} {pending['entry_id']} (turn {pending.get('turn')}) still has no "
                f"review. Record exactly one `blast bb record {task} --kind critique --verdict ENDORSEMENT|CHALLENGE ...`, "
                f"then `blast bb decide {task} continue|stop --summary ...` "
                f"(optional preview: `blast bb check {task}`).")
        if not reasons:
            return None
        return json.dumps({"decision": "block",
                           "reason": "blast reviewer: finish the review turn before stopping.\n" + "\n".join(reasons)})
    except Exception as e:  # noqa: BLE001 - hooks fail open
        print(f"blast reviewer hook: {e}", file=sys.stderr)
        return None
