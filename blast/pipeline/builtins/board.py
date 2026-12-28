"""Builtins for board pipelines."""
from __future__ import annotations

from typing import Any, Dict

from . import HookEnv, builtin


@builtin("board_urgent", params={})
def board_urgent(data: Dict[str, Any], env: HookEnv) -> Dict[str, Any]:
    """``trigger.urgent``: ``source.records`` are the new records, ``source.waiting`` the items that
    have come to wait for a person with them."""
    source = data["source"]
    blocked = any(r.get("action") == "BLOCKED" for r in source.get("records") or ())
    return {"urgent": blocked or bool(source.get("waiting"))}
