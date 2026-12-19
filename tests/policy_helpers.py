"""Shared helpers for the permission tests (t193 P6a). They replace the removed compatibility names:
``effective()``, ``SandboxPolicy.for_role``, ``SandboxPolicy.preset`` and the ``blast.core.sandbox`` module.

Everything here goes through the public layers: ``blast.policy.resolve`` (runtime-free) plus the named
runtime's adapter ``view_for(runtime).view`` (the runtime-bound half). No test should need more than this.
"""
from __future__ import annotations

from typing import List, Tuple

from blast.agents.runtimes import claude_tool_lists, view_for
from blast.policy import PermissionSnapshot, legacy_profile, resolve, role_profile_name

__all__ = ["run_policy", "preset_policy", "claude_lists", "preset_lists", "PermissionSnapshot"]


def run_policy(role, mode: str = "normal", *, runtime: str = "claude", isolated: bool = False,
               plugin: bool = False):
    """The snapshot a run of ``role`` gets on ``runtime``: ``resolve`` then the runtime's view of it.

    ``mode`` is ``normal`` or ``comment``. A role that declares ``isolation: srt`` is isolated whatever
    ``isolated`` says. Raises ValueError when the runtime cannot run under SRT, as the launch does.
    """
    adapter = view_for(runtime)
    isolated = isolated or role.isolation == "srt"
    if isolated and not adapter.supports_srt:
        raise ValueError(f"SRT isolation is unavailable for {runtime}")
    policy = resolve(role, role_profile_name(role), mode, "srt" if isolated else "none")
    return adapter.view(role, policy, plugin)


def preset_policy(name: str) -> PermissionSnapshot:
    """The runtime-free snapshot of a built-in capability preset (``director``, ``reviewer``, ...)."""
    return PermissionSnapshot.from_profile(legacy_profile(name, name == "workspace-write"))


def claude_lists(policy) -> Tuple[str, List[str]]:
    """A snapshot's Claude ``--tools`` string and ``--allowed-tools`` list."""
    tools, allowed = claude_tool_lists(policy)
    return ",".join(tools), allowed


def preset_lists(name: str) -> Tuple[str, List[str]]:
    """The Claude lists of a built-in capability preset (what the old ``CAPABILITY_TOOLS`` held)."""
    return claude_lists(preset_policy(name))
