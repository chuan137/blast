"""Compacting a Claude session before it is resumed (docs/design/agent-runtime.md).

A compaction is not a board run, so its time is kept in ``$BLAST_HOME/compactions/<session>.json``, written
as soon as it succeeds: a run that is then never claimed or never starts still leaves it behind. What the
session was sent before that time no longer counts as read (``ledger.seen``, ``context._baseline``).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from ..core.items import is_comment_run
from ..core.runs import pair_runs

log = logging.getLogger("blast.agents")


def _path(home: Path, sid: str) -> Path:
    return Path(home) / "compactions" / f"{Path(sid).name}.json"


def compacted_at(home: Path, sid: str) -> float:
    """When session ``sid`` was last compacted (epoch seconds); 0.0 when it never was."""
    try:
        return float(json.loads(_path(home, sid).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def mark(home: Path, sid: str, at: float) -> None:
    path = _path(home, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"at": at}), encoding="utf-8")
    os.replace(tmp, path)


def _session_runs(entries: Sequence[Mapping[str, Any]], sid: str):
    for run in pair_runs(list(entries)):
        started, finished = run["started"], run["finished"] or {}
        if (finished.get("session_id") or started.get("session_id")) == sid:
            yield started, finished


def last_ctx_tokens(entries: Sequence[Mapping[str, Any]], sid: str, since: float = 0.0) -> int:
    """The context of the latest measured call of ``sid`` in a run started at or after ``since``; 0 when
    none was measured. Comment turns count: they add to the session."""
    last = 0
    for started, finished in _session_runs(entries, sid):
        value = (finished.get("data") or {}).get("last_ctx_tokens")
        if value and (started.get("timestamp") or 0.0) >= since:
            last = int(value)
    return last


def must_resend(entries: Sequence[Mapping[str, Any]], sid: str, item: Optional[str], at: float) -> bool:
    """True while what a compaction at ``at`` summarized away has not been sent again: no run of the
    session finished ok since, or ``item`` ran in it before and has not since."""
    before, after = set(), set()
    for started, finished in _session_runs(entries, sid):
        if is_comment_run(started):
            continue
        if (started.get("timestamp") or 0.0) < at:
            before.add(started.get("item"))
        elif finished.get("outcome") == "ok":
            after.add(started.get("item"))
    return not after or (item in before and item not in after)
