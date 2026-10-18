"""Claude Code reviewer for the blast blackboard: one short-lived ``claude -p`` per review turn.

The reviewer is a role (``reviewer_spec``) run by ``blast.agents``: the dispatcher
(``blast-server --reviewer``, or ``python -m blast.reviewer watch``) starts a round on a
topic whenever its last finished turn was another author's PROPOSE or SPIKE_RESULT and the
decider said CONTINUE. The round claims the topic with AGENT_STARTED, runs ``claude -p``
with the bundled plugin (resuming the reviewer's session on that topic, found on the board),
and records AGENT_FINISHED when it exits. The reviewer writes its CRITIQUE and
DECIDER_CHECK itself through the ``blast bb`` CLI; the plugin's Stop hook keeps the turn
open until both are on the board.

Modules:
    role        the ``claude -p`` command and environment, ``reviewer_spec``
    hook        the plugin's Stop hook
    __main__    ``python -m blast.reviewer round|watch|hook-stop``
    plugin/     the Claude Code plugin: review-turn skill + Stop hook config
                (built for distribution by scripts/build_reviewer_plugin.sh)
"""
from .hook import hook_stop
from .role import PLUGIN_DIR, build_command, default_plugin_dir, reviewer_env, reviewer_spec

__all__ = [
    "PLUGIN_DIR",
    "build_command",
    "default_plugin_dir",
    "hook_stop",
    "reviewer_env",
    "reviewer_spec",
]
