"""Flows: two ways to assemble work beyond what a planner decides.

**Compiled flows** (``combinators``, defined in ``blast.harness.flowspec``) are values: ``item``,
``seq``, ``par``, ``retry``, ``when``, ``switch``. ``seq``, ``par`` and ``retry`` compile to work
items (``compile``) with ``after`` and ``max_attempts`` set, and keys taken from the flow's
structure, so adding a flow twice is a no-op. ``when`` and ``switch`` are branch points: a
``fixed`` task names a flow ``register``-ed under a stable name (``blast bb declare --kind fixed
--flow NAME``), and its task handler walks the flow on every idle, decides the next branch point on
the reports so far and adds the items up to the following one. Everything lives on the board, so a
compiled flow survives a scheduler restart. The scanner never sees a flow, only its items.

**Generator flows** (``driver``, ``steps``) are scripted runs: a ``@flow`` generator yields steps
(``agent``, ``harness``, ``wait``), lists of steps (gathered) or ``any_of``, and branches with plain
``if``. A running generator flow owns its task (``Scheduler.own``), so scans skip it; agent steps
still go through the scheduler's gates and reservation. Its position lives in memory only: a
generator flow that dies mid-way is lost. Use it for short scripted runs, compiled flows for work
that must survive a crash.

    combinators   ``item``, ``seq``, ``par``, ``retry``, ``when``, ``switch``; ``compile``, ``register``
    steps         ``Ctx``, ``agent`` (a work item, or an ad hoc run of a role), ``harness``, ``wait``: every step returns ``Future[Effect]``
    driver        ``@flow`` generators: ``yield`` a step, a list (gathered) or ``any_of``

Design: docs/design/work-items.md (Flows), docs/design/agent-calls-and-flows.md.
"""
from .combinators import compile, item, par, register, retry, seq, switch, when
from .driver import Flow, FlowRun, any_of, flow
from .steps import Ctx, Step, agent, harness, wait

__all__ = ["Ctx", "Flow", "FlowRun", "Step", "agent", "any_of", "compile", "flow", "harness", "item", "par",
           "register", "retry", "seq", "switch", "wait", "when"]
