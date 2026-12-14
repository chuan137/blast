"""The disclosure ledger: what each run's first prompt sent, and so what a session has read.

AGENT_STARTED ``disclosed`` holds one record per material sent: ``level`` ``line`` (a list row),
``summary`` (a report's summary and form inline) or ``full`` (its body inline), with ``ref``, ``sha`` and
``chars`` of the file listed, ``report`` / ``item``, and ``base`` (the tree an incremental diff starts
from). The ledger is derived from those records alone, never stored.

A session has read a material only in a run of its own that finished ``ok``: the body was inline, or the
run read the listed file with ``blast bb ref`` (``data.context.refs_read``). A line or a summary does not
count, and neither does a failed, stopped or unfinished run.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

from ..core.items import REPORT
from ..core.runs import pair_runs


def seen(entries: Sequence[Mapping[str, Any]], session_id: str) -> Dict[str, Any]:
    """``{"materials": {(ref, sha)}, "reports": {report id: ref}}`` that session ``session_id`` read in full."""
    materials: set = set()
    reports: Dict[str, str] = {}
    for run in pair_runs(list(entries)):
        started, finished = run["started"], run["finished"] or {}
        if finished.get("outcome") != "ok" or (finished.get("session_id") or started.get("session_id")) != session_id:
            continue
        context = (finished.get("data") or {}).get("context") or {}
        reads = {r.get("path"): r.get("chars") for r in context.get("refs_read") or ()}
        for row in started.get("disclosed") or ():
            ref, sha = row.get("ref"), row.get("sha")
            # The length tells a read of the listed content from a read of a file rewritten meanwhile.
            if not ref or not sha or not (row.get("level") == "full" or (ref in reads and reads[ref] == row.get("chars"))):
                continue
            materials.add((ref, sha))
            if row.get("report"):
                reports[row["report"]] = ref
    return {"materials": materials, "reports": reports}


def record(entries: Sequence[Mapping[str, Any]], disclosed: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """``disclosed`` for AGENT_STARTED: a row that names only an item gets that item's latest REPORT id."""
    latest = {e.get("item"): e.get("id") for e in entries if e.get("action") == REPORT}
    return [{**row, "report": latest[row["item"]]} if not row.get("report") and latest.get(row.get("item")) else dict(row)
            for row in disclosed]
