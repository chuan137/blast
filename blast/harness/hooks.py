"""Stop hooks for agent runs: ``python -m blast.agents hook-stop ROLE``.

Each blocks a run's stop once (Claude Code sets ``stop_hook_active`` on the retry) while
the run still owes the board something, and never raises: a hook that fails lets the
run stop, and the board's own rules (retries, the task handler) pick it up from there.

    item run (``$BLAST_ITEM`` set), any role: the item has no REPORT, no BLOCKED and no YIELD
    no item: nothing is owed
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

from ..agents import EXPLORER, PLANNER
from ..agents.stop import item_owed
from ..core import BlastEngine
from ..core.items import in_comment_turn


def _input(stdin) -> Dict[str, Any]:
    try:
        data = json.load(stdin or sys.stdin)
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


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
        item = env.get("BLAST_ITEM")
        if not item or in_comment_turn(env):
            return None
        from ..agents.gateway import SOCKET, TOKEN, call_gateway
        if SOCKET in env or TOKEN in env:
            owed = call_gateway(env, dict(op="hook_stop", project=env["BLAST_PROJECT"],
                                          task=task, item=item, run=env["BLAST_RUN_ID"]))
        else:
            eng = BlastEngine(root_dir=env.get("BLAST_HOME"), project=env.get("BLAST_PROJECT"))
            try:
                t = eng.get_blackboard_state(task)
            except KeyError:
                return None
            fleet = eng.task_fleet(task)
            owed = item_owed(t, task, item, roles=fleet.role_traits(), templates=fleet.templates())
        if not owed:
            return None
        return json.dumps({"decision": "block",
                           "reason": f"blast {role}: end item {item} before stopping.\n{owed}"})
    except Exception as e:  # noqa: BLE001 - hooks fail open
        print(f"blast {role} hook: {e}", file=sys.stderr)
        return None


__all__ = ["hook_stop", "item_owed", "EXPLORER", "PLANNER"]
