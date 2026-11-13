"""Orchestration above the board and agent runtime.

``scheduler`` reconciles open tasks: it asks the task handler (``handlers``; the ``fixed`` one runs
a compiled flow from ``flowspec``) what an idle task needs, starts the work items that are ready,
and coordinates capacity and execution. ``admit`` and ``runs`` implement admission and retry
policy, ``calls`` exposes scheduled effects, and ``hooks`` checks board obligations. Flows compose
these APIs from ``blast.flows``.
"""
