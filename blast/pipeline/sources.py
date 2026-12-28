"""Where a pipeline's input comes from. Each source kind of pipeline.yaml is registered here.

    bus    BusSource    the events of one bus channel (ltm)
    board  BoardSource  one stream per task's board.jsonl (board_source.py)
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


class BusSource:
    """One channel of a bus (``LocalBus`` or ``HTTPBus``); a position is an event id. Where a consumer
    stands on it is the consumer's own cursor."""

    def __init__(self, bus: Any, channel: str):
        self.bus, self.channel = bus, channel

    def read(self, since: int = 0, types: Optional[Sequence[str]] = None,
             limit: Optional[int] = None) -> Tuple[List[Any], int]:
        """(the events after ``since``, the position to continue from)."""
        more = {} if limit is None else {"limit": limit}
        return self.bus.read(self.channel, since, types, **more)

    def head(self) -> int:
        """The position to read only what is published from now on."""
        head = getattr(self.bus, "head", None)
        return head(self.channel) if head is not None else self.bus.read(self.channel, 0)[1]


def _board(pipeline: Any, **options: Any) -> Any:
    from .board_source import BoardSource  # late: it reads boards with blast.agents, which imports this package
    return BoardSource(pipeline, **options)


SOURCES: Dict[str, Callable[..., Any]] = {}


def register_source(kind: str, factory: Callable[..., Any]) -> None:
    if kind in SOURCES:
        raise ValueError(f"source {kind!r} is already registered")
    SOURCES[kind] = factory


def build_source(kind: str, **options: Any) -> Any:
    """A source of ``kind``: ``bus`` takes ``bus`` and ``channel``; ``board`` takes ``pipeline`` and
    BoardSource's options. ValueError if none is registered."""
    if kind not in SOURCES:
        raise ValueError(f"source {kind!r} is not available (registered: {', '.join(sorted(SOURCES))})")
    return SOURCES[kind](**options)


register_source("bus", BusSource)
register_source("board", _board)


__all__ = ["BusSource", "SOURCES", "build_source", "register_source"]
