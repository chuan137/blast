"""Side tasks, one registry: ``comment`` is a turn (``BLAST_TURN=comment``: no board writes), ``close`` a HUMAN_REPLY
with ``side: "close"``, ``checkpoint`` folds into ``latest_checkpoint``, ``commit_draft`` is inline (no board)."""
import os
from typing import Any, Iterable, Mapping, Optional

COMMENT = "comment"  # ``work.kind`` of a comment turn
TURN_ENV = "BLAST_TURN"  # a side task's ``turn`` in its process environment


SIDE_TASKS = {"comment": COMMENT, "close": None, "checkpoint": None, "commit_draft": None}  # kind -> its BLAST_TURN


def turn_of(work: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The turn a run's ``work`` runs as (the CLI and the Stop hook write nothing in it), None for a plain run."""
    return SIDE_TASKS.get((work or {}).get("kind"))


def in_comment_turn(env: Optional[Mapping[str, str]] = None) -> bool:
    """The process runs in a side-task turn (``$BLAST_TURN`` is a registered turn)."""
    return (os.environ if env is None else env).get(TURN_ENV) in set(SIDE_TASKS.values()) - {None}


def closing(records: Iterable[Mapping[str, Any]]) -> bool:
    """A close request (HUMAN_REPLY ``side: close``) is out; no close REPORT or RESOLVE_TASK followed it."""
    out = False
    for r in records:
        if r.get("side") == "close" and r.get("action") == "HUMAN_REPLY":
            out = True
        elif r.get("action") == "RESOLVE_TASK" or (r.get("action") == "REPORT" and r.get("close")):
            out = False
    return out
