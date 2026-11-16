"""The reviewer's Stop hook: ``python -m blast.reviewer hook-stop`` (see role.hook_settings)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from ..agents import REVIEWER_AUTHOR
from ..core import BlastEngine
from ..core.common import TURN_ACTIONS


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

    In an item run (``$BLAST_ITEM``), blocks once while the item has neither a REPORT nor a
    BLOCKED, the rule of every item run (``blast.harness.hooks.item_owed``). On a task driven
    by hand, blocks once while (a) this session owes a decider check or a resolve (same rule
    as `blast hook stop`), or (b) the task is still due for review.
    """
    env = env if env is not None else os.environ
    try:
        data = json.load(stdin or sys.stdin)
    except (ValueError, OSError):
        data = {}
    if not isinstance(data, dict) or data.get("stop_hook_active"):
        return None
    task = env.get("BLAST_TASK")
    if not task or env.get("BLAST_TURN") == "comment":  # a comment turn owes nothing
        return None
    try:
        from ..harness.hooks import item_owed
        from ..cli import owed_by_transcript

        eng = BlastEngine(root_dir=env.get("BLAST_HOME"), project=env.get("BLAST_PROJECT"))
        state = eng.get_blackboard_state(task)
        item = env.get("BLAST_ITEM")
        if item:  # a work item: it owes its REPORT or BLOCKED, nothing else
            reason = item_owed(state, task, item)
            return json.dumps({"decision": "block", "reason": f"blast reviewer: end item {item} before "
                                                              f"stopping.\n{reason}"}) if reason else None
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
                f"{task}: {pending['action']} {pending['id']} (turn {pending.get('turn')}) still has no "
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
