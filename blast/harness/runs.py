"""Retry accounting derived from board run records.

Since phase 3 of docs/design/item-state.md the harness reads ``attempts`` from the stored fold, not
from here. ``attempts_for_item`` is kept as the migration oracle: ``tests/shadow.py`` and
``tests/test_migration.py`` cross-check the stored ``attempts`` against this derivation. Nothing in
``blast/`` calls it."""
from __future__ import annotations

from typing import Any, Dict, Sequence

from ..core.common import AGENT_FINISHED, AGENT_STARTED
from ..core.items import RETRY


def attempts_for_item(entries: Sequence[Dict[str, Any]], key: str) -> int:
    """Runs started for work item ``key`` since its last RETRY record, excluding billing failures
    (``data.billing_error`` and ``abandoned`` runs are retriable once the account is topped up and burn no attempt)
    and reply turns (``work.reply``: a person's reply, not a
    restart; comment turns carry ``work.reply`` too). A run that ended with the item blocked still counts."""
    last = -1
    for i, rec in enumerate(entries):
        if rec.get("action") == RETRY and rec.get("item") == key and not rec.get("comment"):
            last = i  # a comment turn's RETRY (``comment: true``) restarts no count
    window = entries[last + 1:]
    starts = [rec for rec in window if rec.get("action") == AGENT_STARTED and rec.get("item") == key
              and not is_reply_turn(rec)]
    return _count_non_billing_starts(window, starts)


def is_reply_turn(started: Dict[str, Any]) -> bool:
    """An AGENT_STARTED of a reply turn: ``work.reply`` (the HUMAN_REPLY id); or ``work.yielded``, the resume of an item after its
    yield (docs/design/work-item-forms.md §3.3): no attempt either."""
    work = started.get("work") or {}
    return bool(work.get("reply")) or work.get("yielded") is not None or work.get("handoff") is not None


def _count_non_billing_starts(entries: Sequence[Dict[str, Any]],
                              starts: Sequence[Dict[str, Any]]) -> int:
    finished_data = {
        rec.get("started"): {**(rec.get("data") or {}), **({"billing_error": True} if rec.get("outcome") == "abandoned" else {})}
        for rec in entries if rec.get("action") == AGENT_FINISHED and rec.get("started")
    }
    billing_ids = {
        rec.get("id") for rec in starts
        if finished_data.get(rec.get("id") or "", {}).get("billing_error")
    }
    return sum(1 for rec in starts if rec.get("action") == AGENT_STARTED and rec.get("id") not in billing_ids)
