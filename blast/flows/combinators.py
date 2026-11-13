"""Combinators: ``item``, ``seq``, ``par``, ``retry``, ``when``, ``switch`` build a flow as a value
that compiles to work items. ``seq``, ``par`` and ``retry`` set ``after`` and ``max_attempts``;
``when`` and ``switch`` are branch points the ``fixed`` task handler decides on idle.

They live in ``blast.harness.flowspec`` (with the key rule, the ``Reports`` predicates receive and
the flow registry) because the ``fixed`` handler in ``blast.harness`` needs them, and
``blast.harness`` does not import ``blast.flows``. This module re-exports them.
"""
from ..harness.flowspec import (FLOWS, Reports, check_flow, compile, item, load_flow_modules, next_items, par,
                                register, retry, seq, switch, when)

__all__ = ["FLOWS", "Reports", "check_flow", "compile", "item", "load_flow_modules", "next_items", "par",
           "register", "retry", "seq", "switch", "when"]
