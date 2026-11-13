"""Harness calls: a scheduled run as a future, and what it did as an ``Effect``.

``Scheduler.submit`` always returns an ``AgentCall`` (a ``Future[Effect]``). A call never raises
for a run that failed or was refused: both are an ``Effect`` whose ``outcome`` is not ``ok``. The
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
# Refusals: the run never started, and ``data["reason"]`` says why.
DEFERRED = "deferred"   # not now (capacity, billing backoff, budget); asking again later may work
DENIED = "denied"       # a guard refused it as it stands (retries exhausted, no agent for the role)
SKIPPED = "skipped"     # nothing to run: no matching intent, a stale assignment, a missing task
REFUSALS = (DEFERRED, DENIED, SKIPPED)


@dataclass(frozen=True)
class Effect:
    """What one step did. ``outcome`` is ok | error | timeout | abandoned | dropped, or a refusal:
    deferred | denied | skipped (the step never started; see ``refused`` and ``reason``).
    ``item`` is the work item key of an item run (None for an ad hoc run or a harness step)."""
    outcome: str
    run_id: Optional[str] = None
    entries: Tuple[Mapping[str, Any], ...] = ()
    cost_usd: float = 0.0
    data: Mapping[str, Any] = field(default_factory=dict)
    name: Optional[str] = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)
    item: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.outcome == OK

    @property
    def refused(self) -> bool:
        return self.outcome in REFUSALS

    @property
    def reason(self) -> Optional[str]:
        return self.data.get("reason") or self.data.get("skipped") or self.data.get("error")

    @classmethod
    def refusal(cls, outcome: str, reason: str, *, name: Optional[str] = None,
                item: Optional[str] = None) -> "Effect":
        """A step that did not start. ``skipped`` also fills ``data["skipped"]``, as a runner's result does."""
        data = {"reason": reason, **({"skipped": reason} if outcome == SKIPPED else {})}
        return cls(outcome=outcome, name=name, data=MappingProxyType(data), item=item)

    @classmethod
    def of(cls, value: Any = None, *, name: Optional[str] = None, outcome: str = OK) -> "Effect":
        """A harness step's effect: ``value`` is kept under ``data["value"]``."""
        return cls(outcome=outcome, name=name, data=MappingProxyType({"value": value}))

    @classmethod
    def from_run(cls, out: Mapping[str, Any], entries: Sequence[Mapping[str, Any]] = (), *,
                 item: Optional[str] = None) -> "Effect":
        """Effect of a runner result dict, with the board entries the run wrote."""
        if out.get("skipped"):
            outcome = "skipped"
        else:
            outcome = out.get("outcome") or (OK if out.get("ok") else "error")
        data = {key: out[key] for key in ("subtype", "seconds", "result", "error", "skipped",
                                          "billing_error", "session_id") if out.get(key) is not None}
        return cls(outcome=outcome, run_id=out.get("started"), entries=tuple(entries),
                   cost_usd=float(out.get("cost_usd") or 0.0), data=MappingProxyType(data),
                   name=out.get("role"), raw=MappingProxyType(dict(out)), item=item)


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
    """A scheduled agent run. Resolves to an ``Effect`` and never raises for a failed run.
    ``key`` is (project, task, item key), or ``adhoc:<role>`` in place of the item key for an
    ad hoc run."""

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
