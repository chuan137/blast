"""Which role should take the next turn on a topic, derived from the board alone.

A topic is *open* for role R when (design: docs/design/blackboard-events.md §3):

1. it is EXPLORING and no agent run of any role is active on it (turns within a
   topic are sequential);
2. R is eligible for the next piece of work:
   - at an open turn boundary (no action awaiting its decider check, not halted,
     budget left), the reviewer is due when the latest finished turn was someone
     else's PROPOSE or SPIKE_RESULT; explore is due otherwise;
   - mid-turn, only if a run wrote the turn's action (or a STOP) and then ended
     without closing the turn: the role of that run comes back to finish it. A
     turn written by an interactive session is never touched;
3. R has fewer than ``max_attempts`` runs since the topic's last domain entry.
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from ..runs import (
    TURN_ACTIONS,
    Alive,
    active_runs,
    attempts_since_progress,
    pair_runs,
    pid_alive,
    run_is_active,
)

REVIEWER = "reviewer"
EXPLORE = "explore"
REVIEWER_AUTHOR = "claude-reviewer"
REVIEWABLE = ("PROPOSE", "SPIKE_RESULT")

Topic = Dict[str, Any]   # one topic's state from BlastEngine.get_blackboard_state()
Work = Dict[str, Any]    # {"kind": "review" | "turn" | "finish", "entry": record or None}


def at_turn_boundary(t: Topic) -> bool:
    """A new turn may start: nothing awaits a decider check, not halted, budget left."""
    return (t["status"] == "EXPLORING" and not t["awaiting_decider"] and not t["halted_by_decider"]
            and t["turns_used"] < t["budget_max_turns"])


def last_turn_action(t: Topic) -> Optional[Dict[str, Any]]:
    """The action of the latest turn closed by a decider check (None before the first)."""
    dc = t.get("last_decider_check")
    if not dc:
        return None
    acts = [r for r in t["turns_map"].get(dc.get("turn"), []) if r.get("action") in TURN_ACTIONS]
    return acts[-1] if acts else None


def reviewer_due(t: Topic, author: str = REVIEWER_AUTHOR) -> Optional[Dict[str, Any]]:
    """The PROPOSE or SPIKE_RESULT the reviewer should take its turn on, or None.

    Due at an open turn boundary whose latest finished turn was another author's
    PROPOSE or SPIKE_RESULT. The reviewer's own turn is a CRITIQUE, so turns alternate
    author, reviewer, author. A turn that ended with CONTINUE but used up the budget
    becomes due once a human extends the budget.
    """
    if not at_turn_boundary(t):
        return None
    rec = last_turn_action(t)
    if rec is None or rec.get("action") not in REVIEWABLE or rec.get("author") == author:
        return None
    return rec


def explore_due(t: Topic, reviewer_enabled: bool = True) -> bool:
    """At an open turn boundary that is not the reviewer's (or with no reviewer subscribed)."""
    return at_turn_boundary(t) and not (reviewer_enabled and reviewer_due(t))


def pending_entry(t: Topic) -> Optional[Dict[str, Any]]:
    """The record that leaves the current turn open: an action awaiting its decider
    check, or a decider STOP awaiting its resolve. None at a turn boundary."""
    if t["status"] != "EXPLORING":
        return None
    if t["awaiting_decider"]:
        return next((r for r in reversed(t["entries"]) if r.get("action") in TURN_ACTIONS), None)
    if t["halted_by_decider"]:
        dc = t.get("last_decider_check") or {}
        return dc if str(dc.get("verdict", "")).upper() == "STOP" else None
    return None


def orphaned_turn(t: Topic, now: Optional[float] = None,
                  alive: Alive = pid_alive) -> Optional[Tuple[str, Dict[str, Any]]]:
    """(role, pending entry) when an agent run wrote the open turn's pending entry and
    ended without closing the turn. None when there is no open turn, when the run that
    wrote it is still active, or when no run wrote it (an interactive session's turn)."""
    pend = pending_entry(t)
    if pend is None:
        return None
    entries = t["entries"]
    idx = next((i for i, e in enumerate(entries) if e is pend), None)
    if idx is None:
        return None
    for run in reversed(pair_runs(entries)):
        if run["start_idx"] < idx and (run["finish_idx"] is None or run["finish_idx"] > idx):
            if run_is_active(run, now, alive):
                return None
            return run["started"].get("role"), pend
    return None


def next_work(t: Topic, role: str, *, reviewer_enabled: bool = True, now: Optional[float] = None,
              alive: Alive = pid_alive) -> Optional[Work]:
    """What ``role`` would do on this topic now, ignoring active runs and retry limits."""
    if t["status"] != "EXPLORING":
        return None
    orphan = orphaned_turn(t, now, alive)
    if orphan is not None:
        return {"kind": "finish", "entry": orphan[1]} if orphan[0] == role else None
    if role == REVIEWER:
        rec = reviewer_due(t)
        return {"kind": "review", "entry": rec} if rec else None
    if role == EXPLORE:
        return {"kind": "turn", "entry": None} if explore_due(t, reviewer_enabled) else None
    return None


def open_work(t: Topic, role: str, *, max_attempts: int = 2, reviewer_enabled: bool = True,
              now: Optional[float] = None, alive: Alive = pid_alive) -> Optional[Work]:
    """The work ``role`` should start now, or None when the topic is not open for it."""
    if active_runs(t["entries"], now, alive):
        return None
    work = next_work(t, role, reviewer_enabled=reviewer_enabled, now=now, alive=alive)
    if work is None or attempts_since_progress(t["entries"], role) >= max_attempts:
        return None
    return work


def is_open_for_role(t: Topic, role: str, **kw: Any) -> bool:
    return open_work(t, role, **kw) is not None
