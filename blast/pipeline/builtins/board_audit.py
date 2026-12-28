"""Builtins of the board audit pipeline (blast/pipelines/audit/)."""
from __future__ import annotations

from typing import Any, Dict, Mapping

from . import HookEnv, builtin

# records that report no decision and no problem; a finished run is routine only if it went well
ROUTINE = frozenset({"TASK_CREATED", "ITEM_UPDATED", "AGENT_STARTED", "PROGRESS", "WAKE", "FLOW", "BATCH_COMMIT"})


def _routine(record: Mapping[str, Any]) -> bool:
    if record.get("action") == "AGENT_FINISHED":
        return record.get("outcome") == "ok"
    return record.get("action") in ROUTINE


@builtin("board_audit_prefilter", params={})
def board_audit_prefilter(data: Dict[str, Any], env: HookEnv) -> Dict[str, Any]:
    """``{skip, reason?}``. Urgent windows and stalled units are never skipped as routine."""
    source = data["source"]
    if not source.get("cwd"):  # the review reads a checkout
        return {"skip": True, "reason": "no_checkout"}
    if source.get("trigger") == "records" and all(map(_routine, source.get("records") or ())):
        return {"skip": True, "reason": "routine_only"}
    return {"skip": False}


@builtin("board_audit_open_issues", params={})
def board_audit_open_issues(data: Dict[str, Any], env: HookEnv) -> Dict[str, Any]:
    """``{issues}``: the task's open issues from the results the pipeline's sink holds."""
    reader = getattr(env.sink, "open_issues", None)
    source = data["source"]
    return {"issues": reader(source["project"], source["task"]) if reader else []}
