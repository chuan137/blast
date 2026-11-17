"""Stop hooks for agent runs: ``python -m blast.agents hook-stop ROLE``.

Each blocks a run's stop once (Claude Code sets ``stop_hook_active`` on the retry) while
the run still owes the board something, and never raises: a hook that fails lets the
run stop, and the board's own rules (retries, the task handler) pick it up from there.

    item run (``$BLAST_ITEM`` set), any role: the item has neither a REPORT nor a BLOCKED
    a task driven by hand: this session wrote a turn action without its decider check, or a
              STOP without the resolve (the same rule as ``blast hook stop``)
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from ..agents import EXPLORER, PLANNER
from ..agents.traits import default_role_traits
from ..core import BlastEngine
from ..core.items import HUMAN_ROLE, RoleTraits, folded, in_comment_turn, items_of, stored_state, waits_how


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


def item_owed(t: Dict[str, Any], task: str, key: str,
              roles: Optional[Mapping[str, RoleTraits]] = None) -> Optional[str]:
    """Why the run of item ``key`` on ``task`` may not stop yet, or None: the task is open and
    the item has neither a REPORT nor a BLOCKED (and was not dropped). A ``human`` item owes
    nothing: it only ever runs comment turns, which answer a person and change nothing on the board."""
    if t["status"] != "EXPLORING":
        return None
    item = items_of(t.get("entries") or []).get(key)
    fit = folded(t).get(key) or {}
    if (item is None or item.role == HUMAN_ROLE or stored_state(fit) in ("done", "blocked", "dropped")
            or fit.get("ask") or waits_how(fit) == "approval"):
        return None  # done, blocked, asking, or reported and waiting for approval
    traits = (roles if roles is not None else default_role_traits()).get(item.role)
    if traits is not None and traits.directs:
        ends = ("`blast bb report --summary \"...\"` with `--items '[...]'`, `--retry KEY` or "
                "`--close STATUS` (or `blast bb report --blocked --reason \"...\"` if you cannot decide)")
    else:
        ends = ("`blast bb report --summary \"...\" --handoff \"...\"` when its success criterion is met, or "
                "`blast bb report --ask \"...\"` when only a person's answer unblocks it, or "
                "`blast bb report --blocked --reason \"...\"` when it cannot be met")
    return f"{task} item {key!r} has no REPORT and no BLOCKED. End it with {ends}."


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
        t = eng.get_blackboard_state()["tasks"].get(task)
        if t is None:
            return None
        item = env.get("BLAST_ITEM")
        if in_comment_turn(env):  # a comment turn answers in its final message and owes the board nothing
            return None
        if item:
            owed = item_owed(t, task, item)
            reasons = [owed] if owed else []
            what = f"end item {item}"
        else:
            reasons = _owed(eng, data)
            what = "finish the turn"
        if not reasons:
            return None
        return json.dumps({"decision": "block", "reason": f"blast {role}: {what} before stopping.\n"
                                                           + "\n".join(reasons)})
    except Exception as e:  # noqa: BLE001 - hooks fail open
        print(f"blast {role} hook: {e}", file=sys.stderr)
        return None


__all__ = ["hook_stop", "item_owed", "EXPLORER", "PLANNER"]
