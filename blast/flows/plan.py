"""``run_plan``: drive one auto task from board state to a stop, as a flow.

Each round re-reads the board (so people's edits to a running plan are seen), asks scheduler
policy what to do, writes any blocks, and starts the due runs together. It stops when policy has
nothing more to run (the task is done, waiting on a person, or out of retries) or when nothing it
asked for was admitted for ``patience`` rounds in a row (capacity, throttle or budget).
"""
from __future__ import annotations

from ..agents.calls import Effect
from .driver import flow
from .steps import Ctx, agent, harness, wait


@flow
def run_plan(ctx: Ctx, *, poll: float = 1.0, patience: int = 60, max_rounds: int = 1000):
    """Returns an Effect: ok when policy ran out of work, ``skipped`` (``stalled``) when nothing
    was admitted for ``patience`` rounds, error after ``max_rounds``."""
    cost, stalled = 0.0, 0
    for _ in range(max_rounds):
        decision = (yield harness(lambda c: c.sched.decision_for(c.project, c.task),
                                  name="decide", record=False)).data["value"]
        if decision is None or not (decision.blocks or decision.runs):
            return Effect(outcome="ok", name="run_plan", cost_usd=cost)
        for intent in decision.blocks:
            yield harness(lambda c, i=intent: c.sched.block(c.project, c.task, i),
                          name=f"block {intent.step.step_id}")
        effects = yield [agent(i.role, model=i.model, step=i.step.step_id if i.step else None)
                         for i in decision.runs]
        cost += sum(e.cost_usd for e in effects)
        if all(e.outcome == "skipped" for e in effects):
            stalled = stalled + 1 if effects else 0
            if stalled >= patience:
                return Effect(outcome="skipped", name="run_plan", cost_usd=cost,
                              data={"skipped": "stalled: nothing admitted"})
            yield wait(poll)
        else:
            stalled = 0
    return Effect(outcome="error", name="run_plan", cost_usd=cost, data={"error": "max_rounds reached"})
