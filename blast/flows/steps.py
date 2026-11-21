"""Steps: the unit a flow assembles. Every step is ``Callable[[Ctx], Future[Effect]]``.

``agent`` starts a scheduled agent run; ``harness`` runs ordinary Python on a thread pool.
Both resolve to an ``Effect`` and neither raises for a failure, so steps combine the same way.
"""
from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..harness.calls import Effect
from ..harness.scheduler import Scheduler
from ..core import BlastEngine


@dataclass
class Ctx:
    """What a step needs: the scheduler, the project and task it works on, and a thread pool."""
    sched: Scheduler
    project: str
    task: str
    cwd: Optional[str] = None
    pool: Optional[ThreadPoolExecutor] = None
    state: dict = field(default_factory=dict)  # scratch space a flow may share between steps
    _own_pool: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if self.pool is None:
            self.pool = ThreadPoolExecutor(thread_name_prefix="blast-flow")
            self._own_pool = True

    @property
    def home(self) -> Path:
        return self.sched.home

    def engine(self) -> BlastEngine:
        return BlastEngine(str(self.home), project=self.project)

    def close(self) -> None:
        if self._own_pool and self.pool is not None:
            self.pool.shutdown(wait=True)
            self.pool, self._own_pool = None, False

    def __enter__(self) -> "Ctx":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


Step = Callable[[Ctx], "Future[Effect]"]


def resolved(effect: Effect) -> "Future[Effect]":
    future: "Future[Effect]" = Future()
    future.set_result(effect)
    return future


def agent(role: str, *, task: Optional[str] = None, model: Optional[str] = None,
          item: Optional[str] = None) -> Step:
    """A step that asks the scheduler to run ``role`` on the flow's task (or ``task``): work item
    ``item`` (whose role must be ``role``); without ``item`` nothing runs (``skipped``).

    An item run is admitted only if the scheduler's gates allow it; otherwise the effect says why:
    ``deferred`` (not now), ``denied`` (a gate refused it; the item is blocked) or ``skipped``
    (nothing to run), with the detail in ``effect.reason``.
    """
    def run(ctx: Ctx) -> "Future[Effect]":
        return ctx.sched.submit(ctx.project, task or ctx.task, role, cwd=ctx.cwd, model=model, item=item)
    return run


def harness(fn: Callable[[Ctx], Any], *, name: Optional[str] = None, record: bool = True) -> Step:
    """A step that runs ``fn(ctx)`` in-process. Its return value is ``effect.data["value"]``;
    an exception becomes an ``error`` effect.

    ``record`` is kept for callers and does nothing: a step writes nothing to the board.
    """
    label = name or getattr(fn, "__name__", "harness")

    def work(ctx: Ctx) -> Effect:
        try:
            effect = Effect.of(fn(ctx), name=label)
        except Exception as exc:  # noqa: BLE001 - a failed step is an effect
            effect = Effect(outcome="error", name=label, data={"error": f"{type(exc).__name__}: {exc}"})
        return effect

    def step(ctx: Ctx) -> "Future[Effect]":
        assert ctx.pool is not None, "Ctx is closed"
        return ctx.pool.submit(work, ctx)
    return step


def wait(seconds: float) -> Step:
    """A step that does nothing for ``seconds`` (not recorded)."""
    return harness(lambda ctx: time.sleep(seconds), name="wait", record=False)
