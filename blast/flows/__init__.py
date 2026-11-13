"""Flows: assemble agent runs and in-process steps into a process.

    steps         ``Ctx``, ``agent`` (a work item, or an ad hoc run of a role), ``harness``, ``wait``: every step returns ``Future[Effect]``
    driver        ``@flow`` generators: ``yield`` a step, a list (gathered) or ``any_of``
    combinators   ``seq``, ``par``, ``when``, ``switch``, ``retry`` as values

A flow owns its task while it runs: scheduler scans skip it, so a flow and the scan loop never both
dispatch work on the same task. Agent steps still go through the scheduler's gates and reservation.
Design: docs/design/agent-calls-and-flows.md.
"""
from .combinators import par, retry, seq, switch, when
from .driver import Flow, FlowRun, any_of, flow
from .steps import Ctx, Step, agent, harness, wait

__all__ = ["Ctx", "Flow", "FlowRun", "Step", "agent", "any_of", "flow", "harness", "par", "retry",
           "seq", "switch", "wait", "when"]
