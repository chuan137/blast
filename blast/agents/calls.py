"""Agent calls: a scheduled run as a future, and what it did as an ``Effect``.

``Scheduler.submit`` returns an ``AgentCall`` (a ``Future[Effect]``). A call never raises
for a run that failed: failure is an ``Effect`` whose ``outcome`` is not ``ok``. The
effect is read back from the board (the messages written between the run's
AGENT_STARTED and AGENT_FINISHED), so it can be rebuilt from the board alone.

``gather`` and ``as_completed`` combine calls; a harness step (``blast.flows``) returns the
same ``Future[Effect]``, so agent and in-process steps mix freely.
"""
from __future__ import annotations

from concurrent.futures import Future, as_completed as _as_completed
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..core.common import MSG
from ..core.runs import pair_runs

OK = "ok"


@dataclass(frozen=True)
class Effect:
    """What one step did. ``outcome`` is ok | error | timeout | abandoned | skipped."""
    outcome: str
    run_id: Optional[str] = None
    entries: Tuple[Mapping[str, Any], ...] = ()
    cost_usd: float = 0.0
    data: Mapping[str, Any] = field(default_factory=dict)
    name: Optional[str] = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def ok(self) -> bool:
        return self.outcome == OK

    @classmethod
    def of(cls, value: Any = None, *, name: Optional[str] = None, outcome: str = OK) -> "Effect":
        """A harness step's effect: ``value`` is kept under ``data["value"]``."""
        return cls(outcome=outcome, name=name, data=MappingProxyType({"value": value}))

    @classmethod
    def from_run(cls, out: Mapping[str, Any], entries: Sequence[Mapping[str, Any]] = ()) -> "Effect":
        """Effect of a runner result dict, with the board entries the run wrote."""
        if out.get("skipped"):
            outcome = "skipped"
        else:
            outcome = out.get("outcome") or (OK if out.get("ok") else "error")
        data = {key: out[key] for key in ("subtype", "seconds", "result", "error", "skipped",
                                          "billing_error", "session_id") if out.get(key) is not None}
        return cls(outcome=outcome, run_id=out.get("started"), entries=tuple(entries),
                   cost_usd=float(out.get("cost_usd") or 0.0), data=MappingProxyType(data),
                   name=out.get("role"), raw=MappingProxyType(dict(out)))


def run_entries(board_entries: Sequence[Mapping[str, Any]], run_id: Optional[str]) -> Tuple[Mapping[str, Any], ...]:
    """Messages on the board between a run's AGENT_STARTED and AGENT_FINISHED (or the end if unfinished).

    Another step running on the same task at the same time may interleave its messages.
    """
    if not run_id:
        return ()
    for run in pair_runs(board_entries):
        if run["started"].get("id") == run_id:
            end = run["finish_idx"] if run["finish_idx"] is not None else len(board_entries)
            return tuple(rec for rec in board_entries[run["start_idx"] + 1:end] if rec.get("kind") == MSG)
    return ()


class AgentCall(Future):
    """A scheduled agent run. Resolves to an ``Effect`` and never raises for a failed run."""

    def __init__(self, key: Tuple[str, str, Optional[str]], assignment: Any = None) -> None:
        super().__init__()
        self.key = key
        self.assignment = assignment

    def __repr__(self) -> str:
        return f"<AgentCall {self.key} {self._state.lower()}>"


def gather(calls: Iterable["Future[Effect]"], timeout: Optional[float] = None) -> List[Effect]:
    """Wait for every call; effects come back in the order given. A call that raised
    (a bug, not a failed run) re-raises here."""
    return [call.result(timeout) for call in list(calls)]


def as_completed(calls: Iterable["Future[Effect]"], timeout: Optional[float] = None) -> Iterator["Future[Effect]"]:
    """Yield calls as they finish."""
    return _as_completed(list(calls), timeout)
