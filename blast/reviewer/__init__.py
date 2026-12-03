"""Claude Code reviewer for the blast blackboard: one short-lived ``claude -p`` per review item.

The reviewer is a role (``reviewer_spec``) run by ``blast.agents``: the scheduler
(``blast-server``, or ``python -m blast.reviewer watch``) starts it on a ready reviewer item of an
auto task. The runner records AGENT_STARTED and runs ``claude -p`` in isolation (no MCP servers,
user plugins, skills or user settings; the review procedure is in its system prompt), and records
AGENT_FINISHED when it exits. The reviewer ends its item with a REPORT or ``--blocked`` through the
``blast bb`` CLI; a Stop hook keeps the run open until one is on the board.

Modules:
    role                           the ``claude -p`` command and environment, ``reviewer_spec``
    fleets/coding/roles/prompts/reviewer.md
                    the review procedure, appended to the reviewer's system prompt
    hook            the Stop hook (passed to the child with ``--settings``)
    __main__        ``python -m blast.reviewer round|watch|hook-stop``
"""
from .hook import hook_stop
from .role import build_command, reviewer_env, reviewer_spec

__all__ = [
    "build_command",
    "hook_stop",
    "reviewer_env",
    "reviewer_spec",
]
