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
from ..harness.decision import BlockIntent, RunIntent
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
          step: Optional[str] = None) -> Step:
    """A step that asks the scheduler to run ``role`` on the flow's task (or ``task``);
    ``step`` names the plan step to run when several are due.

    The run is admitted only if scheduler decision would start it; otherwise the effect says why:
    ``deferred`` (not now), ``denied`` (a guard refused it) or ``skipped`` (nothing to run),
    with the detail in ``effect.reason``.
    """
    def run(ctx: Ctx) -> "Future[Effect]":
        return ctx.sched.submit(ctx.project, task or ctx.task, role, cwd=ctx.cwd, model=model, step=step)
    return run


def run(intent: RunIntent) -> Step:
    """A step that runs exactly ``intent``, one the flow took from ``sched.decision_for``.

    Unlike ``agent`` it does not select again: the flow chose the step, the scheduler only checks
    that the board still agrees and applies its guards and capacity. A refusal is an effect
    (``deferred``, ``denied`` or ``skipped``; ``effect.reason`` says why).
    """
    def go(ctx: Ctx) -> "Future[Effect]":
        return ctx.sched.launch(ctx.project, intent.task or ctx.task, intent, cwd=ctx.cwd)
    return go


def block(intent: BlockIntent) -> Step:
    """A step that writes the BLOCKED a denied plan step calls for (recorded as a harness step)."""
    return harness(lambda c: c.sched.block(c.project, intent.task or c.task, intent),
                   name=f"block {intent.step.step_id}")


def harness(fn: Callable[[Ctx], Any], *, name: Optional[str] = None, record: bool = True) -> Step:
    """A step that runs ``fn(ctx)`` in-process. Its return value is ``effect.data["value"]``;
    an exception becomes an ``error`` effect.

    ``record=True`` writes a HARNESS_STEP event on the flow's task, so the step shows up in
    board history like a run does. Pass ``record=False`` for pure reads and checks.
    """
    label = name or getattr(fn, "__name__", "harness")

    def work(ctx: Ctx) -> Effect:
        try:
            effect = Effect.of(fn(ctx), name=label)
        except Exception as exc:  # noqa: BLE001 - a failed step is an effect
            effect = Effect(outcome="error", name=label, data={"error": f"{type(exc).__name__}: {exc}"})
        if record:
            try:
                ctx.engine().record_harness_step(ctx.task, label, effect.outcome,
                                                 detail=effect.data.get("error"))
            except Exception:  # noqa: BLE001 - bookkeeping must not change the step's effect
                pass
        return effect

    def step(ctx: Ctx) -> "Future[Effect]":
        assert ctx.pool is not None, "Ctx is closed"
        return ctx.pool.submit(work, ctx)
    return step


def wait(seconds: float) -> Step:
    """A step that does nothing for ``seconds`` (not recorded)."""
    return harness(lambda ctx: time.sleep(seconds), name="wait", record=False)
