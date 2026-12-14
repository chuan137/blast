"""A scheduled agent's BLAST_HOME grants, as paths relative to the home. The model picks one: a
``codex-srt`` Reviewer is isolated, every other run is trusted."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class HomePolicy:
    mode: str
    read: Tuple[str, ...]
    write: Tuple[str, ...]


TRUSTED = HomePolicy("trusted", (".",), (".",))
ISOLATED = HomePolicy("isolated", (), ())
