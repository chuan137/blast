"""The runtime-bound half of permissions. ``blast.policy`` decides them (``resolve``: no runtime) and the
runtime adapters (``blast.agents.runtimes``) map the snapshot to launch arguments. This module re-exports
the policy names for older callers and keeps ``effective``, a compatibility wrapper (``resolve`` plus the
named runtime's view of the snapshot) that the launch paths no longer call."""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict

from ..policy import (BOARD_READ, CLAUDE_BLAST_RULES, CLAUDE_READ_TOOLS, CLAUDE_WRITE_TOOLS, GATEWAY_BOARD_OPS,  # noqa: F401
                      GATEWAY_NETWORK, GIT_BOARD_OPS, LAUNCHER_PROCESSES, MEMORY_READ, SCOPED_READS,
                      SHELL_PROCESSES, TOOL_BOARD_OPS, UNMAPPED_FILE_TOOLS, PermissionSnapshot, SandboxPolicy,
                      claude_command_lists, claude_mcp_rules, load_profile, lower_claude_lists, profile_capabilities,
                      resolve, resolve_isolation, resolve_without_lists, role_profile_name, scoped_grant, scoped_tools, split_claude_rules)
from ..policy.engine import _narrowed, _role_profile
from .fleet import RoleDef
from .home_policy import ISOLATED, THROUGH_TOOLS, TRUSTED  # noqa: F401  (ISOLATED etc.: used by callers of this module)

# The runtime adapters (``blast.agents.runtimes``) register themselves here when they are imported: core
# imports nothing of agents. name -> an object with ``view(role, policy, plugin)`` and ``supports_srt``.
ADAPTERS: Dict[str, Any] = {}
ADAPTER_FUNCTIONS: Dict[str, Any] = {}  # the Claude list mappings, registered the same way


def __getattr__(name: str):
    if name in ADAPTER_FUNCTIONS:
        return ADAPTER_FUNCTIONS[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def widened_reviewer(role: RoleDef, policy: PermissionSnapshot) -> PermissionSnapshot:
    """A reviewer's snapshot for a session that is not a scoped-tools run (a person's claimed session,
    a runtime without them): the read-only grant instead of the reviewer's scoped verbs."""
    if policy.profile == "comment" or profile_capabilities(_role_profile(role, role_profile_name(role))) != "reviewer":
        return policy
    return _narrowed(replace(policy, memory_ops=MEMORY_READ, board_ops=load_profile("read-only").board_ops),
                     role.sandbox)


def _no_adapter(name: str):
    raise ValueError(f"no runtime adapter named {name!r} is loaded")


def effective(role: RoleDef, mode: str = "normal", *, runtime: str = "claude",
              isolated: bool = False, plugin: bool = False) -> PermissionSnapshot:
    """Compatibility: ``resolve`` plus ``runtime``'s view of it (``ADAPTERS``, filled by ``agents.runtimes``). The
    runner, the role builders and ``claim`` call ``resolve`` and the adapter themselves.
    ``runtime`` is the adapter's name, or ``external`` for a claimed session."""
    adapter = ADAPTERS.get(runtime) or _no_adapter(runtime)
    isolated = isolated or role.isolation == "srt"  # the role's own declaration, apart from its model
    if isolated and not adapter.supports_srt:
        raise ValueError(f"SRT isolation is unavailable for {runtime}")
    decide = resolve if adapter.reads_claude_lists else resolve_without_lists
    policy = decide(role, role_profile_name(role), mode, "srt" if isolated else "none")
    return adapter.view(role, policy, plugin)
