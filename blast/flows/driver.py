"""The flow driver: run a generator that yields steps and receives their effects.

    @flow
    def feature(ctx):
        plan = yield agent("planner", item="plan")                # a step: resumes with its Effect
        results = yield [agent("explorer", item=k) for k in ("a", "b")]   # a list: gathered, in order
        if all(r.ok for r in results):                 # conditions are plain ``if``
            yield agent("reviewer", item="check")

A yielded step, list of steps, or Future resolves to its Effect(s). ``any_of`` resolves to the first
effect that finishes. Failed steps are effects, not exceptions; an exception a flow raises itself is
a bug and surfaces from ``FlowRun.result()``. There is no replay: a flow that dies mid-way is lost,
so keep long-running work on the scan path.
"""
from __future__ import annotations

import threading
from concurrent.futures import FIRST_COMPLETED, Future, wait as _wait_futures
from typing import Any, Callable, Generator, List, Optional, Sequence, Tuple, Union

from ..harness.calls import Effect
from .steps import Ctx, Step


class AnyOf:
    """Yielded to resume with the first of several steps to finish; the others keep running."""

    def __init__(self, steps: Sequence[Any]) -> None:
        self.steps = list(steps)


def any_of(*steps: Any) -> AnyOf:
    return AnyOf(steps)


def _future(item: Any, ctx: Ctx) -> "Future[Effect]":
    if isinstance(item, Future):
        return item
    if callable(item):
        return item(ctx)
    raise TypeError(f"a flow can yield a step, a Future, a list or any_of(), not {item!r}")


def resolve(item: Any, ctx: Ctx) -> Any:
    """Wait for what a flow yielded."""
    if isinstance(item, AnyOf):
        futures = [_future(step, ctx) for step in item.steps]
        done, _ = _wait_futures(futures, return_when=FIRST_COMPLETED)
        return next(f for f in futures if f in done).result()
    if isinstance(item, (list, tuple)):
        futures = [_future(step, ctx) for step in item]   # start them all, then wait
        return [f.result() for f in futures]
    return _future(item, ctx).result()


class FlowRun(Future):
    """A running flow; resolves to the flow's return value."""


class Flow:
    def __init__(self, fn: Callable[..., Generator], *, owns: bool = True) -> None:
        self.fn, self.owns = fn, owns
        self.__name__ = getattr(fn, "__name__", "flow")
        self.__doc__ = fn.__doc__

    def start(self, ctx: Ctx, *args: Any, **kwargs: Any) -> FlowRun:
        """Run the flow on its own thread."""
        run = FlowRun()
        threading.Thread(target=self._drive, args=(run, ctx, args, kwargs),
                         name=f"blast-flow-{self.__name__}", daemon=True).start()
        return run

    def run(self, ctx: Ctx, *args: Any, **kwargs: Any) -> Any:
        """Run the flow and wait for its return value."""
        return self.start(ctx, *args, **kwargs).result()

    __call__ = start

    def _drive(self, run: FlowRun, ctx: Ctx, args: Tuple, kwargs: dict) -> None:
        if not run.set_running_or_notify_cancel():
            return
        try:
            if self.owns:
                with ctx.sched.own(ctx.project, ctx.task):
                    value = self._loop(ctx, args, kwargs)
            else:
                value = self._loop(ctx, args, kwargs)
        except BaseException as exc:  # noqa: BLE001
            run.set_exception(exc)
        else:
            run.set_result(value)

    def _loop(self, ctx: Ctx, args: Tuple, kwargs: dict) -> Any:
        gen = self.fn(ctx, *args, **kwargs)
        send: Any = None
        error: Optional[BaseException] = None
        while True:
            try:
                yielded = gen.throw(error) if error is not None else gen.send(send)
            except StopIteration as stop:
                return stop.value
            error, send = None, None
            try:
                send = resolve(yielded, ctx)
            except Exception as exc:  # noqa: BLE001 - delivered to the flow, which may catch it
                error = exc


def flow(fn: Optional[Callable[..., Generator]] = None, *, owns: bool = True) -> Any:
    """Decorate a generator function ``fn(ctx, ...)`` as a flow. By default a running flow owns its
    task: the scheduler's scan leaves it alone (``owns=False`` to share it)."""
    if fn is None:
        return lambda f: Flow(f, owns=owns)
    return Flow(fn, owns=owns)
