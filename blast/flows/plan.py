"""``run_plan``: drive one auto task from board state to a stop, as a flow.

Every round reads the board, takes the decision (``next_steps`` plus the roles and retry gates),
writes the blocks it calls for, and runs the due steps together with ``run``. Nothing a round
decides is remembered for the next: edits to the plan, a person's reply or a restart are all
seen because the board is read again. After a crash, start ``run_plan`` again on the same task.
(The locals ``cost`` and ``stalled`` only report and bound the loop; they never choose a step.)

It stops when the decision has nothing more to run (the task is done, waiting on a person, or out
of retries), or when no step started for ``patience`` rounds in a row (capacity, throttle, budget).
"""
from __future__ import annotations

from ..harness.calls import DEFERRED, SKIPPED, Effect
from .driver import flow
from .steps import Ctx, block, harness, run, wait


@flow
def run_plan(ctx: Ctx, *, poll: float = 1.0, patience: int = 60, max_rounds: int = 1000):
    """Returns an Effect: ok when there was nothing left to run, ``skipped`` (``stalled``, with the
    last reasons) when no step started for ``patience`` rounds, error after ``max_rounds``."""
    cost, stalled = 0.0, 0
    for _ in range(max_rounds):
        decision = (yield harness(lambda c: c.sched.decision_for(c.project, c.task),
                                  name="decide", record=False)).data["value"]
        if decision is None or not (decision.blocks or decision.runs):
            return Effect(outcome="ok", name="run_plan", cost_usd=cost)
        for intent in decision.blocks:
            yield block(intent)
        if not decision.runs:
            stalled = 0          # only blocks: they changed the board, so look again
            continue
        effects = yield [run(intent) for intent in decision.runs]
        cost += sum(e.cost_usd for e in effects)
        if all(e.refused for e in effects):
            stalled += 1
            if stalled >= patience:
                why = "; ".join(sorted({e.reason or e.outcome for e in effects}))
                return Effect.refusal(SKIPPED, f"stalled: nothing started ({why})", name="run_plan")
            if any(e.outcome == DEFERRED for e in effects):
                yield wait(poll)   # not now: capacity, throttle or budget; the others re-read at once
        else:
            stalled = 0
    return Effect(outcome="error", name="run_plan", cost_usd=cost, data={"error": "max_rounds reached"})
