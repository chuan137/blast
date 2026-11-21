"""Guess a report's ``next`` from a person's free text (docs/design/work-item-forms.md §3.1).

A person who types only text on a card and picks no ``next`` leaves the branch point open. One
light model call (Haiku) reads the text and the siblings that have not run yet, and names which
of them should run, or none. Any failure, an unknown key or a doubt gives ``[]``: the empty
``next`` that wakes the planner (or stops a flow task for a person).
"""
from __future__ import annotations

import logging
from typing import Any, List, Optional, Protocol, Sequence, Tuple

from .items import folded, items_of, stored_state

log = logging.getLogger(__name__)

DEFAULT_SPEC = "claude:haiku"
_SYSTEM = ("You route a work item's follow-up. A person answered a card with free text. Pick which of the "
           "candidate items should run next, only if the text clearly asks for it. Answer with a JSON "
           "array of candidate keys, for example [\"merge\"], or [] when unsure or none fits.")


class Completer(Protocol):
    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024) -> str: ...


def candidates(task: Any, key: str) -> List[Tuple[str, str]]:
    """``(key, title)`` of the siblings of ``key`` that have not run yet."""
    board = items_of(task["entries"])
    me = board.get(key)
    if me is None:
        return []
    states = folded(task)
    out = []
    for k, it in board.items():
        if k == key or it.parent != me.parent:
            continue
        if k in states and stored_state(states[k]) in ("staged", "open"):
            out.append((k, it.title))
    return out


def guess_next(engine: Optional[Completer], text: str, options: Sequence[Tuple[str, str]]) -> List[str]:
    """The keys of ``options`` the model picks for ``text``; ``[]`` on any failure."""
    if engine is None or not options or not (text or "").strip():
        return []
    from ..pipeline.engines import parse_json
    prompt = "Candidates:\n" + "\n".join(f"- {k}: {t}" for k, t in options) + f"\n\nThe person wrote:\n{text.strip()}"
    try:
        got = parse_json(engine.complete(_SYSTEM, prompt, max_tokens=100))
    except Exception as e:  # noqa: BLE001 - no model, no answer, no JSON: all mean "unsure"
        log.warning("next guess failed: %s", e)
        return []
    keys = {k for k, _ in options}
    if not isinstance(got, list) or not all(isinstance(k, str) and k in keys for k in got):
        return []
    return list(dict.fromkeys(got))
