"""Cost, cache and context health of a task's runs, derived from its board.

The runner records the measurements on AGENT_FINISHED ``data`` (``gap_s``, ``first_call_in``,
``first_call_cr``, ``prompt_sections``, ``last_ctx_tokens``, ``warnings``). A field that could not be
measured is left out, never written as 0. ``blast bb audit`` and the dashboard read them here; a run
recorded before these fields existed is reported with what it has.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .runs import COMMENT, pair_runs, turn_of

# Fixed thresholds of the run warnings.
COLD_RELOAD_TOKENS = 50_000      # cold_reload: a resumed run's first call reads this much uncached input
SNOWBALL_CTX_TOKENS = 100_000    # session_snowball: the context of the run's last call (default of
#                                  ``session.compact_ctx_tokens``; a run records another value as ``snowball_at``)
REF_STORM_READS = 12             # ref_storm: `blast bb ref` reads in one run
LARGE_REF_CHARS = 20_000         # dup_large_ref: a file this large ...
DUP_REF_READS = 2                # ... read this often in one run
HIGH_REWORK_ROUNDS = 2           # high_rework: the item's runs that answer a handoff, this one included

WARNINGS = ("cold_reload", "session_snowball", "ref_storm", "dup_large_ref", "high_rework")
CATEGORIES = ("first", "rework", "cold_reload")  # where a run's cost goes

_SECTION = re.compile(r"^<([a-z_]+)(?: [^>\n]*)?>\n.*?^</\1>$", re.M | re.S)


def _number(v: Any) -> Optional[float]:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def prompt_sections(prompt: str) -> Dict[str, int]:
    """Characters of each top-level ``<tag>`` block of a run's prompt, tags included; ``other`` is the
    rest. {} for a prompt with no text."""
    out: Dict[str, int] = {}
    for m in _SECTION.finditer(prompt):
        out[m.group(1)] = out.get(m.group(1), 0) + len(m.group(0))
    rest = len(prompt) - sum(out.values())
    if rest > 0:
        out["other"] = rest
    return out


def _context(data: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The ``refs_read`` rows of a finished run's data that are well formed."""
    context = data.get("context")
    rows = context.get("refs_read") if isinstance(context, Mapping) else None
    return [r for r in rows or () if isinstance(r, Mapping) and isinstance(r.get("path"), str)]


def _sampled(data: Mapping[str, Any], started: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The ``refs_read`` rows the statistics count: without the reads of content the run's prompt already
    inlined (``disclosed`` level ``full``), which say nothing about what a list row makes an agent read.
    Only reads known to have returned that content are dropped; other versions of the file still count."""
    inlined = {(r.get("ref"), r.get("sha")) for r in started.get("disclosed") or ()
               if isinstance(r, Mapping) and r.get("level") == "full"}
    out = []
    for row in _context(data):
        shas = row.get("shas") or ()
        hit = {sha for sha in shas if (row["path"], sha) in inlined}
        if not hit:
            out.append(row)
            continue
        if len(hit) == len(shas):
            continue
        versions = row.get("versions")
        if isinstance(versions, Mapping):
            kept = {sha: v for sha, v in versions.items() if sha not in hit and isinstance(v, Mapping)}
            row = {**row, "shas": list(kept), "versions": kept,
                   "reads": sum(_number(v.get("reads")) or 0 for v in kept.values()),
                   "chars": max((_number(v.get("chars")) or 0 for v in kept.values()), default=0)}
        out.append(row)  # a record without per-version counts cannot be split: all of it counts
    return out


def _sid(run: Mapping[str, Any]) -> Optional[str]:
    return (run["finished"] or {}).get("session_id") or run["started"].get("session_id")


def _gap(started: Mapping[str, Any], ends: Sequence[float]) -> Optional[float]:
    """Seconds from the latest of ``ends`` before the run started to its start, or None."""
    t0 = _number(started.get("timestamp"))
    before = [e for e in ends if t0 is not None and e <= t0]
    return round(t0 - max(before), 1) if before else None


def gap_seconds(entries: Sequence[Mapping[str, Any]], started: Mapping[str, Any],
                session_id: Optional[str] = None) -> Optional[float]:
    """Seconds between the end of the previous run of this run's session and its start, or None."""
    sid = session_id or started.get("session_id")
    if not sid:
        return None
    ends = []
    for run in pair_runs(entries):
        if run["started"].get("id") == started.get("id"):
            break
        end = _number((run["finished"] or {}).get("timestamp"))
        if end is not None and _sid(run) == sid:
            ends.append(end)
    return _gap(started, ends)


def handoff_rounds(entries: Sequence[Mapping[str, Any]], started: Mapping[str, Any]) -> int:
    """The runs of this run's item that answer a handoff, up to and including this one."""
    item = started.get("item")
    if not item or not (started.get("work") or {}).get("handoff"):
        return 0
    n = 0
    for run in pair_runs(entries, item=item):
        n += bool((run["started"].get("work") or {}).get("handoff"))
        if run["started"].get("id") == started.get("id"):
            break
    return n


def run_warnings(data: Mapping[str, Any], started: Mapping[str, Any], rounds: int = 0) -> List[str]:
    """The warnings of a finished run, in ``WARNINGS`` order. ``rounds``: its ``handoff_rounds``.
    A missing measurement raises none."""
    found = set()
    if started.get("resumed") and (_number(data.get("first_call_in")) or 0) >= COLD_RELOAD_TOKENS:
        found.add("cold_reload")
    if (_number(data.get("last_ctx_tokens")) or 0) >= (_number(data.get("snowball_at")) or SNOWBALL_CTX_TOKENS):
        found.add("session_snowball")
    reads = _sampled(data, started)
    if sum(_number(r.get("reads")) or 0 for r in reads) >= REF_STORM_READS:
        found.add("ref_storm")
    if any((_number(r.get("reads")) or 0) >= DUP_REF_READS and (_number(r.get("chars")) or 0) >= LARGE_REF_CHARS
           for r in reads):
        found.add("dup_large_ref")
    if rounds >= HIGH_REWORK_ROUNDS:
        found.add("high_rework")
    return [w for w in WARNINGS if w in found]


def run_health(entries: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """By AGENT_STARTED id, for every finished run: ``category`` (the item's first run, a later one, or a
    cold reload), ``warnings``, the recorded measurements, ``refs_read`` and ``cache_hit``."""
    out: Dict[str, Dict[str, Any]] = {}
    ran: set = set()
    rounds: Dict[str, int] = {}          # by item: its handoff runs so far
    ends: Dict[str, List[float]] = {}    # by session: when its earlier runs finished
    for run in pair_runs(entries):
        s, f = run["started"], run["finished"]
        item, comment = s.get("item"), turn_of(s.get("work")) == COMMENT
        later = comment or (item is not None and item in ran)
        if item is not None and not comment:
            ran.add(item)
        handoff = 0
        if item and (s.get("work") or {}).get("handoff"):
            handoff = rounds[item] = rounds.get(item, 0) + 1
        if f is None:
            continue
        data = f.get("data") or {}
        warnings = [w for w in data.get("warnings") or () if w in WARNINGS] or run_warnings(data, s, handoff)
        row: Dict[str, Any] = {
            "category": "cold_reload" if "cold_reload" in warnings else "rework" if later else "first",
            "warnings": warnings}
        for key in ("first_call_in", "first_call_cr", "last_ctx_tokens", "prompt_sections"):
            if data.get(key) is not None:
                row[key] = data[key]
        gap = data.get("gap_s")
        if gap is None:
            gap = _gap(s, ends.get(_sid(run), ()))
        if gap is not None:
            row["gap_s"] = gap
        if isinstance(data.get("context"), Mapping):
            row["refs_read"] = [dict(r) for r in _sampled(data, s)]
        usage = data.get("usage")
        if isinstance(usage, Mapping):
            total = sum(_number(usage.get(k)) or 0 for k in ("in", "cache_write", "cache_read"))
            if total:
                row["cache_hit"] = round((_number(usage.get("cache_read")) or 0) / total, 3)
        out[s.get("id")] = row
        end = _number(f.get("timestamp"))
        if _sid(run) and end is not None:
            ends.setdefault(_sid(run), []).append(end)
    return out


def warning_counts(entries: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """How many finished runs raised each warning, in ``WARNINGS`` order."""
    rows = run_health(entries).values()
    counts = {w: sum(w in r["warnings"] for r in rows) for w in WARNINGS}
    return {w: n for w, n in counts.items() if n}


def warnings_text(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{w} x{n}" for w, n in counts.items())


def audit(entries: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The task's cost attribution, per-run cache health and ref hotspots (``blast bb audit``)."""
    health = run_health(entries)
    attribution = {c: {"runs": 0, "cost_usd": 0.0} for c in CATEGORIES}
    runs: List[Dict[str, Any]] = []
    hot: Dict[str, Dict[str, Any]] = {}
    unpriced = running = 0
    for run in pair_runs(entries):
        s, f = run["started"], run["finished"]
        if f is None:
            running += 1
            continue
        row = health[s.get("id")]
        cost = _number(f.get("cost_usd"))
        bucket = attribution[row["category"]]
        bucket["runs"] += 1
        if cost is None:
            unpriced += 1
        else:
            bucket["cost_usd"] += cost
        runs.append({"run": s.get("id"), "item": s.get("item"), "role": s.get("role"), "model": s.get("model"),
                     "resumed": s.get("resumed"), "outcome": f.get("outcome"), "cost_usd": cost, **row})
        for r in row.get("refs_read") or ():
            spot = hot.setdefault(r["path"], {"path": r["path"], "reads": 0, "runs": 0, "chars": 0, "total_chars": 0})
            reads, chars = int(_number(r.get("reads")) or 0), int(_number(r.get("chars")) or 0)
            spot["reads"] += reads
            spot["runs"] += 1
            spot["chars"] = max(spot["chars"], chars)
            spot["total_chars"] += reads * chars
    total = sum(b["cost_usd"] for b in attribution.values())
    for bucket in attribution.values():
        bucket["cost_usd"] = round(bucket["cost_usd"], 4)
    counts = {w: sum(w in r["warnings"] for r in runs) for w in WARNINGS}
    return {"cost_usd": round(total, 4), "finished_runs": len(runs), "running_runs": running,
            "unpriced_runs": unpriced, "attribution": attribution,
            "warnings": {w: n for w, n in counts.items() if n}, "runs": runs,
            "hotspots": sorted(hot.values(), key=lambda h: (-h["total_chars"], h["path"])),
            # runs that lack a measurement: what the tables above could not see
            "missing": {key: sum(key not in r for r in runs)
                        for key in ("first_call_in", "last_ctx_tokens", "prompt_sections", "refs_read")}}
