"""Flows: assemble agent runs and in-process steps into a process.

    steps         ``Ctx``, ``agent`` (ask the decision by role), ``run`` (one exact intent), ``block``, ``harness``, ``wait``: every step returns ``Future[Effect]``
    driver        ``@flow`` generators: ``yield`` a step, a list (gathered) or ``any_of``
    combinators   ``seq``, ``par``, ``when``, ``switch``, ``retry`` as values
    plan          ``run_plan``: drive an auto task from board state, one round per stage boundary

A flow owns its task while it runs: scheduler scans skip it, so a flow and the scan loop never both
dispatch the same step. Agent steps still go through scheduler decision, admission and reservation.
Design: docs/design/agent-calls-and-flows.md.
"""
from .combinators import par, retry, seq, switch, when
from .driver import Flow, FlowRun, any_of, flow
from .plan import run_plan
from .steps import Ctx, Step, agent, block, harness, run, wait

__all__ = ["Ctx", "Flow", "FlowRun", "Step", "agent", "any_of", "block", "flow", "harness", "par", "retry",
           "run", "run_plan", "seq", "switch", "wait", "when"]
