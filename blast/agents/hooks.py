"""Stop hooks for the planner and explorer runs: ``python -m blast.agents hook-stop ROLE``.

Each blocks a run's stop once (Claude Code sets ``stop_hook_active`` on the retry) while
the run still owes the board something, and never raises: a hook that fails lets the
run stop, and the board's own rules (policy, attempts) pick it up from there.

    explorer  this session wrote a turn action without its decider check, or a STOP
              without the resolve (the same rule as ``blast hook stop``)
    planner   the auto task still needs a decision from the planner (policy.planner_due):
              no PLAN written, a done/give_up not yet resolved, ...
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core import BlastEngine
from .policy import EXPLORER, PLANNER, planner_due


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
        reasons = _owed(eng, data)
        if role == PLANNER:
            from ..cli import _plan_next

            tasks = eng.get_blackboard_state()["tasks"]
            t = tasks.get(task)
            if t is not None and planner_due(t, tasks) is not None:
                reasons.append(f"{task} still needs your decision. next: {_plan_next(t, tasks)}")
        if not reasons:
            return None
        what = "finish the planner run" if role == PLANNER else "finish the turn"
        return json.dumps({"decision": "block", "reason": f"blast {role}: {what} before stopping.\n"
                                                           + "\n".join(reasons)})
    except Exception as e:  # noqa: BLE001 - hooks fail open
        print(f"blast {role} hook: {e}", file=sys.stderr)
        return None


__all__ = ["hook_stop", "EXPLORER", "PLANNER"]
