"""The reviewer's Stop hook: ``python -m blast.reviewer hook-stop`` (see role.hook_settings).

The rule is every role's (``blast.harness.hooks.hook_stop``): block once while the item has
no REPORT, BLOCKED or YIELD; a comment turn and a run without an item owe nothing."""
from __future__ import annotations

from typing import Optional


def hook_stop(stdin=None, env=None) -> Optional[str]:
    """Returns the block JSON (or None) and never raises."""
    from ..harness.hooks import hook_stop as shared

    return shared("reviewer", stdin, env)
