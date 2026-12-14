"""The usage records of one agent session, from every event source, each model reply counted once.

Sources on the ``extract`` channel:

    usage.observed     a native usage record (``blast.extract.native``), written by ``publish``
    exchange.captured  one model call of the capture proxy; records written before ``message_id`` have none

A native record belongs to a session and to the host's run: ``(project, run_id)``, ``run_id`` being the
AGENT_STARTED id. A new Codex run has no thread id when it starts, so only the run finds its records.

Records are merged when they are read, so publishing the same one again (a replay, a flush after an
interruption, the transcript of a streamed run) adds nothing. ``at`` of a merged record is its earliest
observation: a replay never moves usage into a later run's window.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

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
            "session": str(data.get("session_id") or ""),
            "runs": {(str(data.get("project") or ""), str(data["run_id"]))} if native and data.get("run_id") else set(),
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
    old["runs"] |= new["runs"]


_RAW = ("input_tokens", "cached_input_tokens", "output_tokens")


def _raw(total: Mapping[str, Any]) -> Dict[str, int]:
    return {k: _count(total.get(k)) or 0 for k in _RAW}


def _as_tokens(total: Mapping[str, Any]) -> Dict[str, int]:
    """Codex counts (input includes cached) in the board's token names."""
    t = _raw(total)
    return {"in": max(0, t["input_tokens"] - t["cached_input_tokens"]), "cache_read": t["cached_input_tokens"],
            "out": t["output_tokens"]}


def _rebase(records: List[Dict[str, Any]]) -> None:
    """A resumed Codex thread observed without its last total reports the whole thread as one record:
    subtract the total recorded before it, when there is one. Totals are compared and subtracted as
    Codex counts them; uncached input alone may shrink while the thread only grows."""
    previous: Optional[Dict[str, int]] = None
    for r in records:
        if r["total"] is None:
            continue
        now = _raw(r["total"])
        if r["unbaselined"] and previous and all(now[k] >= previous[k] for k in _RAW):
            r["tokens"].update(_as_tokens({k: now[k] - previous[k] for k in _RAW}))
            r["estimated"] = False
        previous = now


def session_records(home: Path, session_id: Optional[str], run: Optional[Tuple[str, str]] = None,
                    ) -> List[Dict[str, Any]]:
    """Every usage record of ``session_id`` or of the host's ``run`` (``(project, run_id)``), merged by
    native event identity, oldest first: ``{id, session, runs, at, model, tokens, estimated, total,
    sources}``. ``id`` is '' for a proxy call that has none. With ``run``, records that only another
    project observed are left out. Raises what reading the channel raises."""
    events, _ = LocalBus(home).read(CHANNEL, types=[NATIVE, PROXY])
    parsed = [r for r in (_record(e.data, e.ts, e.type == NATIVE) for e in events) if r is not None]
    wanted = {session_id} if session_id else set()
    wanted |= {r["session"] for r in parsed if run in r["runs"]}
    sessions: Dict[str, List[Dict[str, Any]]] = {}
    known: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for record in parsed:
        if record["session"] not in wanted:
            continue
        key = (record["session"], record["id"])
        if key in known:
            _merge(known[key], record)
            continue
        if record["id"]:
            known[key] = record
        sessions.setdefault(record["session"], []).append(record)
    for records in sessions.values():
        records.sort(key=lambda r: r["at"])
        _rebase(records)  # the whole thread, so a run's first record finds the total before it
    def ours(r: Dict[str, Any]) -> bool:
        if run is None or run in r["runs"]:
            return run is not None or r["session"] == session_id
        projects = {project for project, _ in r["runs"]} - {""}
        return r["session"] == session_id and (not projects or run[0] in projects)

    return sorted((r for records in sessions.values() for r in records if ours(r)), key=lambda r: r["at"])


def total_tokens(records: Iterable[Mapping[str, Any]]) -> int:
    return sum(v or 0 for r in records for v in r["tokens"].values())


def once(records: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    """``(records without double counting, whether that is uncertain)``. A proxy call with no id can
    only be one of the records that native collection alone saw, of the same model (any model when a
    native record names none). Where both exist, the side of that model that saw fewer tokens is
    dropped. Everything else is independent and kept."""
    anonymous = [r for r in records if not r["id"]]
    native = [r for r in records if r["sources"] == {"native"}]
    by_model = all(r["model"] for r in native)
    dropped: set = set()
    uncertain = False
    for model in {r["model"] for r in anonymous} if by_model else {None}:
        a = [r for r in anonymous if not by_model or r["model"] == model]
        n = [r for r in native if not by_model or r["model"] == model]
        if a and n:
            uncertain = True
            dropped.update(id(r) for r in (a if total_tokens(n) >= total_tokens(a) else n))
    return [r for r in records if id(r) not in dropped], uncertain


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
