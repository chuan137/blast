"""Combinators: build a Step from steps, for pipelines that are fixed in advance.

A flow generator uses plain ``if`` / ``match`` / loops instead; these are the same things as values.
Each returns a Step (``Callable[[Ctx], Future[Effect]]``) that runs on its own thread, so they nest.
Predicates and key functions take the ``Ctx``; ``seq`` leaves the previous effect in
``ctx.state["last"]`` for them.
"""
from __future__ import annotations

import threading
from concurrent.futures import Future
from typing import Any, Callable, Dict, Hashable, Mapping, Optional

from ..harness.calls import Effect
from .steps import Ctx, Step


def _spawn(fn: Callable[[], Effect], name: str) -> "Future[Effect]":
    future: "Future[Effect]" = Future()

    def work() -> None:
        try:
            future.set_result(fn())
        except Exception as exc:  # noqa: BLE001 - a failed combinator is an effect
            future.set_result(Effect(outcome="error", name=name, data={"error": f"{type(exc).__name__}: {exc}"}))

    threading.Thread(target=work, name=f"blast-{name}", daemon=True).start()
    return future


def skipped(name: str, why: str) -> Effect:
    return Effect(outcome="skipped", name=name, data={"skipped": why})


def seq(*steps: Step) -> Step:
    """Run steps one after another; stop at the first that is not ok and return its effect,
    else return the last effect."""
    def step(ctx: Ctx) -> "Future[Effect]":
        def run() -> Effect:
            effect = Effect.of(None, name="seq")
            for item in steps:
                effect = item(ctx).result()
                ctx.state["last"] = effect
                if not effect.ok:
                    break
            return effect
        return _spawn(run, "seq")
    return step


def par(*steps: Step) -> Step:
    """Run steps at the same time. ok when all are ok; ``data["effects"]`` has each, in order."""
    def step(ctx: Ctx) -> "Future[Effect]":
        def run() -> Effect:
            futures = [item(ctx) for item in steps]
            effects = [f.result() for f in futures]
            bad = next((e for e in effects if not e.ok), None)
            return Effect(outcome="ok" if bad is None else bad.outcome, name="par",
                          cost_usd=sum(e.cost_usd for e in effects), data={"effects": effects})
        return _spawn(run, "par")
    return step


def when(pred: Callable[[Ctx], bool], then: Step, otherwise: Optional[Step] = None) -> Step:
    """Run ``then`` if ``pred(ctx)``, else ``otherwise`` (or skip)."""
    def step(ctx: Ctx) -> "Future[Effect]":
        def run() -> Effect:
            chosen = then if pred(ctx) else otherwise
            return skipped("when", "condition false") if chosen is None else chosen(ctx).result()
        return _spawn(run, "when")
    return step


def switch(key: Callable[[Ctx], Hashable], cases: Mapping[Hashable, Step], default: Optional[Step] = None) -> Step:
    """Run the step ``cases[key(ctx)]``, else ``default`` (or skip)."""
    def step(ctx: Ctx) -> "Future[Effect]":
        def run() -> Effect:
            chosen = cases.get(key(ctx), default)
            return skipped("switch", "no matching case") if chosen is None else chosen(ctx).result()
        return _spawn(run, "switch")
    return step


def retry(item: Step, times: int = 2, until: Callable[[Effect], bool] = lambda e: e.ok) -> Step:
    """Run ``item`` again, up to ``times`` more attempts, until ``until(effect)``; return the last effect."""
    def step(ctx: Ctx) -> "Future[Effect]":
        def run() -> Effect:
            effect = item(ctx).result()
            for _ in range(times):
                if until(effect):
                    break
                effect = item(ctx).result()
            return effect
        return _spawn(run, "retry")
    return step
