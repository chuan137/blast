"""Claude Code reviewer for the blast blackboard: one short-lived ``claude -p`` per review turn.

The reviewer is a role (``reviewer_spec``) run by ``blast.agents``: the dispatcher
(``blast-server``, or ``python -m blast.reviewer watch``) starts a round on an ``auto``-tagged
task whenever its last finished turn was another author's PROPOSE or SPIKE_RESULT and the
decider said CONTINUE. The dispatcher assigns work; the runner records AGENT_STARTED and
runs ``claude -p`` in isolation (no MCP servers, user plugins, skills or user settings; the review procedure is
in its system prompt), resuming the reviewer's session on that task, found on the board, and
records AGENT_FINISHED when it exits. The reviewer writes its CRITIQUE and DECIDER_CHECK
itself through the ``blast bb`` CLI; a Stop hook keeps the turn open until both are on the
board.

Modules:
    role                           the ``claude -p`` command and environment, ``reviewer_spec``
    prompts/reviewer/review_task.md and finish_task.md the child task prompts
    prompts/reviewer/review_turn.md the review procedure, appended to the reviewer's system prompt
    hook            the Stop hook (passed to the child with ``--settings``)
    __main__        ``python -m blast.reviewer round|watch|hook-stop``
"""
from .hook import hook_stop
from .role import INSTRUCTIONS, build_command, reviewer_env, reviewer_spec

__all__ = [
    "INSTRUCTIONS",
    "build_command",
    "hook_stop",
    "reviewer_env",
    "reviewer_spec",
]
