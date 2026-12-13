"""The usage records of one agent session, from every event source, each model reply counted once.

Sources on the ``extract`` channel:

    usage.observed     a native usage record (``blast.extract.native``), written by ``publish``
    exchange.captured  one model call of the capture proxy; records written before ``message_id`` have none

Records are merged when they are read, so publishing the same one again (a replay, a flush after an
interruption, the transcript of a streamed run) adds nothing. ``at`` of a merged record is its earliest
observation: a replay never moves usage into a later run's window.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from ..bus import Bus, LocalBus

CHANNEL = "extract"
NATIVE = "usage.observed"
PROXY = "exchange.captured"
FIELDS = (("in", "input_tokens"), ("cache_write", "cache_creation_input_tokens"),
          ("cache_read", "cache_read_input_tokens"), ("out", "output_tokens"))
_REQUIRED = ("in", "cache_read", "out")  # Codex reports no cache writes; these absent is missing data


def publish(bus: Bus, records: Iterable[Mapping[str, Any]], *, source: str = "native") -> int:
    """Write native usage records. One without a session or event id cannot be attributed: skipped."""
    sent = 0
    for record in records:
        if record.get("session_id") and record.get("event_id"):
            bus.publish(CHANNEL, NATIVE, dict(record), source=source)
            sent += 1
    return sent


def _count(value: Any) -> Optional[int]:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _record(data: Mapping[str, Any], ts: float, native: bool) -> Optional[Dict[str, Any]]:
    counts = data if native else data.get("usage")
    if not isinstance(counts, Mapping):
        return None
    at = data.get("at") if native else ts
    total = data.get("total") if native else None
    return {"id": str((data.get("event_id") if native else data.get("message_id")) or ""),
            "at": at if isinstance(at, (int, float)) else ts,
            "model": data.get("model"), "tokens": {k: _count(counts.get(src)) for k, src in FIELDS},
            "estimated": native and bool(data.get("estimated")),
            "total": dict(total) if isinstance(total, Mapping) else None,
            "unbaselined": native and bool(data.get("unbaselined")), "sources": {"native" if native else "proxy"}}


def _merge(old: Dict[str, Any], new: Dict[str, Any]) -> None:
    """Two observations of one reply: its counts only grow, and a final one settles an estimate."""
    for k, v in new["tokens"].items():
        if v is not None:
            old["tokens"][k] = max(old["tokens"][k] or 0, v)
    old["at"] = min(old["at"], new["at"])
    old["model"] = old["model"] or new["model"]
    old["total"] = old["total"] or new["total"]
    old["estimated"] = old["estimated"] and new["estimated"]
    old["unbaselined"] = old["unbaselined"] and new["unbaselined"]
    old["sources"] |= new["sources"]


def _as_tokens(total: Mapping[str, Any]) -> Dict[str, int]:
    """A Codex cumulative snapshot (input includes cached) in the board's token names."""
    cached = _count(total.get("cached_input_tokens")) or 0
    return {"in": max(0, (_count(total.get("input_tokens")) or 0) - cached), "cache_read": cached,
            "out": _count(total.get("output_tokens")) or 0}


def _rebase(records: List[Dict[str, Any]]) -> None:
    """A resumed Codex thread observed without its last total reports the whole thread as one record:
    subtract the total recorded before it, when there is one."""
    previous: Optional[Dict[str, int]] = None
    for r in records:
        if r["total"] is None:
            continue
        now = _as_tokens(r["total"])
        if r["unbaselined"] and previous and all(now[k] >= previous[k] for k in now):
            r["tokens"].update({k: now[k] - previous[k] for k in now})
            r["estimated"] = False
        previous = now


def session_records(home: Path, session_id: str) -> List[Dict[str, Any]]:
    """Every usage record of ``session_id``, merged by native event identity, oldest first:
    ``{id, at, model, tokens, estimated, total, sources}``. ``id`` is '' for a proxy call that has none.
    Raises what reading the channel raises."""
    events, _ = LocalBus(home).read(CHANNEL, types=[NATIVE, PROXY])
    records: List[Dict[str, Any]] = []
    known: Dict[str, Dict[str, Any]] = {}
    for e in events:
        if e.data.get("session_id") != session_id:
            continue
        record = _record(e.data, e.ts, e.type == NATIVE)
        if record is None:
            continue
        if record["id"] in known:
            _merge(known[record["id"]], record)
            continue
        if record["id"]:
            known[record["id"]] = record
        records.append(record)
    records.sort(key=lambda r: r["at"])
    _rebase(records)
    return records


def total_tokens(records: Iterable[Mapping[str, Any]]) -> int:
    return sum(v or 0 for r in records for v in r["tokens"].values())


def once(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``records`` without double counting: a proxy call that carries no id cannot be matched to a
    native record, so where both kinds exist only the side that saw more tokens counts."""
    anonymous = [r for r in records if not r["id"]]
    known = [r for r in records if r["id"]]
    if anonymous and any("native" in r["sources"] for r in known):
        return anonymous if total_tokens(anonymous) > total_tokens(known) else known
    return records


def missing(records: Iterable[Mapping[str, Any]]) -> List[str]:
    """The token kinds some record does not report."""
    records = list(records)
    return [k for k in _REQUIRED if any(r["tokens"][k] is None for r in records)]


def cumulative(records: List[Dict[str, Any]]) -> Optional[Dict[str, int]]:
    """The thread total after ``records`` (Codex), in the board's ``session_usage`` form, else None."""
    totals = [r["total"] for r in records if r["total"] is not None]
    return _as_tokens(totals[-1]) if totals else None


def last_total(home: Path, session_id: str) -> Optional[Dict[str, int]]:
    """The latest cumulative snapshot recorded for a Codex thread: the ``baseline`` of its next
    ``CodexStream``, else None."""
    totals = [r["total"] for r in session_records(home, session_id) if r["total"] is not None]
    return totals[-1] if totals else None


__all__ = ["cumulative", "last_total", "missing", "once", "publish", "session_records"]
