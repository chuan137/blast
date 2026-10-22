"""Audit of the ``turn.extracted`` events on a bus channel: does each turn's ``user`` hold what
the user typed? Read-only; the numbers are kept by recording ``Audit.data()`` on a board entry.

Categories of ``user`` (exclusive, first that applies): ``side_call_prompt``, ``empty``,
``skill_body_only``, ``prompt_buried`` (harness text around the prompt), ``prompt_clean``.
"""
from __future__ import annotations

import random
import re
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from .turns import SIDE_CALL_PREFIXES as SIDE_CALL

SKILL_BODY = "Base directory for this skill"
MID_TURN = "The user sent a new message while you were working"
MARKERS = ("[SUGGESTION MODE", "The user stepped away", "<local-command-caveat>", "SessionStart:", "# Environment",
           SKILL_BODY, MID_TURN, "<system-reminder>", "Today's date is", "You are powered by the model",
           "The user hasn't heard from you")
_XML_START = re.compile(r"\s*<[A-Za-z][\w:-]*[\s>]")
CATEGORIES = ("side_call_prompt", "empty", "skill_body_only", "prompt_buried", "prompt_clean")


def markers_in(user: str) -> List[str]:
    hits = [m for m in MARKERS if m in user]
    if _XML_START.match(user):
        hits.append("<xml-tag>")
    return hits


def categorize(user: str) -> str:
    u = user.strip()
    if not u or u.startswith("(no new user message"):
        return "empty"
    if u.startswith(SIDE_CALL):
        return "side_call_prompt"
    if u.startswith(SKILL_BODY):
        return "skill_body_only"
    if [m for m in markers_in(u) if m != MID_TURN]:
        return "prompt_buried"
    return "prompt_clean"


def _pct(sorted_vals: List[int], q: float) -> int:
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))] if sorted_vals else 0


def _git() -> Dict[str, Any]:
    root = Path(__file__).resolve().parents[2]
    try:
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True,
                                text=True, timeout=5).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--", "blast"],
                                    capture_output=True, text=True, timeout=5).stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}
    return {"commit": commit or None, "dirty": dirty}


def audit(events: List[Any], samples: int = 5, seed: int = 0) -> Dict[str, Any]:
    """``events``: bus events of one channel (any types)."""
    turns = [e.data for e in events if e.type == "turn.extracted"]
    exchanges = [e.data for e in events if e.type == "exchange.captured"]
    runs = {e.data.get("run_id") or e.data.get("session_id") for e in events if e.type == "session.started"}
    cats: Counter = Counter()
    marker_hits: Counter = Counter()
    lengths: List[int] = []
    per_conv: Counter = Counter()
    merged: List[str] = []
    cat_ids: Dict[str, List[str]] = {c: [] for c in CATEGORIES}
    for t in turns:
        user = t.get("user") or ""
        cat = categorize(user)
        cats[cat] += 1
        cat_ids[cat].append(t.get("turn_id"))
        lengths.append(len(user))
        marker_hits.update(markers_in(user))
        per_conv[(t.get("session_id"), t.get("conversation"))] += 1
        if cat == "side_call_prompt" and (t.get("steps") or 0) > 1 or (cat == "side_call_prompt" and t.get("tools")):
            merged.append(t.get("turn_id"))
    lengths.sort()
    rnd = random.Random(seed)
    picked = rnd.sample(turns, min(samples, len(turns)))
    return {
        "git": _git(),
        "turns": len(turns),
        "categories": {c: cats.get(c, 0) for c in CATEGORIES},
        "turn_ids": {c: ids[:5] for c, ids in cat_ids.items()},
        "marker_hits": dict(marker_hits),
        "turns_with_marker": sum(1 for t in turns if markers_in(t.get("user") or "")),
        "user_chars": {"p50": _pct(lengths, .5), "p90": _pct(lengths, .9), "max": lengths[-1] if lengths else 0,
                       "at_cap": sum(1 for n in lengths if n >= 4000)},
        "conversations": len(per_conv),
        "turns_per_conversation": {"max": max(per_conv.values(), default=0),
                                   "mean": round(len(turns) / len(per_conv), 2) if per_conv else 0},
        "sessions": len({t.get("session_id") for t in turns}),
        "incomplete_turns": sum(1 for t in turns if t.get("incomplete")),
        "session_starts": len(runs),
        "turns_joinable": sum(1 for t in turns if (t.get("run_id") or t.get("session_id")) in runs),
        "exchanges": len(exchanges),
        "exchanges_without_tools": sum(1 for x in exchanges if not x.get("has_tools")),
        "exchange_kinds": dict(Counter(x.get("kind", "unknown") for x in exchanges)),
        "merged_steps": {"count": len(merged), "turn_ids": merged[:5]},
        "parse_problems": {"bad_frames": sum(1 for x in exchanges if x.get("error")),
                           "unknown_providers": sum(1 for x in exchanges if not x.get("provider"))},
        "samples": [{"turn_id": t.get("turn_id"), "user": (t.get("user") or "")[:200],
                     "transcript": (t.get("transcript") or "").splitlines()[:3]} for t in picked],
    }


def data(report: Dict[str, Any]) -> Dict[str, Any]:
    """The flat numbers to record in a board entry's ``--data`` (same keys every iteration)."""
    out: Dict[str, Any] = {"turns": report["turns"], "sessions": report["sessions"],
                           "merged_steps": report["merged_steps"]["count"],
                           "turns_with_marker": report["turns_with_marker"],
                           "user_at_cap": report["user_chars"]["at_cap"],
                           "turns_joinable": report["turns_joinable"],
                           "side_call_exchanges": report["exchange_kinds"].get("side_call", 0),
                           "stale_exchanges": report["exchange_kinds"].get("stale", 0),
                           "commit": report["git"]["commit"], "dirty": report["git"]["dirty"]}
    out.update({f"user_{c}": n for c, n in report["categories"].items()})
    return out
