"""The reviewer's Stop hook: ``python -m blast.reviewer hook-stop`` (see role.hook_settings)."""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

from ..core import BlastEngine


def hook_stop(stdin=None, env=None) -> Optional[str]:
    """Returns the block JSON (or None) and never raises.

    In an item run (``$BLAST_ITEM``), blocks once while the item has neither a REPORT nor a
    BLOCKED, the rule of every item run (``blast.harness.hooks.item_owed``). Without an item
    there is nothing owed.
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

        eng = BlastEngine(root_dir=env.get("BLAST_HOME"), project=env.get("BLAST_PROJECT"))
        state = eng.get_blackboard_state(task)
        item = env.get("BLAST_ITEM")
        if item:  # a work item: it owes its REPORT or BLOCKED, nothing else
            reason = item_owed(state, task, item)
            return json.dumps({"decision": "block", "reason": f"blast reviewer: end item {item} before "
                                                              f"stopping.\n{reason}"}) if reason else None
        return None
    except Exception as e:  # noqa: BLE001 - hooks fail open
        print(f"blast reviewer hook: {e}", file=sys.stderr)
        return None
