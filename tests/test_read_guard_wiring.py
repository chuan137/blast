"""Wiring tests: explorer/implementer/tester commands carry the read_guard PreToolUse hook;
planner/reviewer do not; SRT has no --settings at all.

Reference: tests/test_buddy_runtime.py:90, tests/test_pipeline_agent.py:95.
"""
from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest

from blast.agents import EXPLORER, IMPLEMENTER, PLANNER, REVIEWER, TESTER
from blast.agents.roles import hook_settings, spec_from_role
from blast.agents.runner import RunContext
from blast.agents.runtimes import CLAUDE
from blast.policy import resolve
from blast.setup.fleet import builtin_coding_fleet
from fakes import TEST_PROJECT

FLEET = builtin_coding_fleet().roles


def _item_ctx(tmp_path: Path, role: str, policy=None) -> RunContext:
    return RunContext(
        tmp_path, TEST_PROJECT, "t1", role, "agent", str(tmp_path),
        {"kind": "item"}, "s", False,
        item="a", model="sonnet", policy=policy,
    )


def _settings_json(cmd: list) -> dict:
    idx = cmd.index("--settings")
    return json.loads(cmd[idx + 1])


def _resolve(role: str, isolation: str = "none"):
    snap = resolve(FLEET[role], role, "normal", isolation)
    return CLAUDE.view(FLEET[role], snap, False)


# -- PreToolUse hook is present for shell=True roles ---------------------------


@pytest.mark.parametrize("role", [EXPLORER, IMPLEMENTER, TESTER])
def test_shell_role_command_has_read_guard_pretooluse(tmp_path, role):
    policy = _resolve(role)
    ctx = _item_ctx(tmp_path, role, policy)
    cmd = spec_from_role(FLEET[role]).command(ctx)

    settings = _settings_json(cmd)
    hooks = settings["hooks"]

    # Stop hook still present
    assert "Stop" in hooks, f"{role}: Stop hook missing from --settings"

    # PreToolUse hook present and targets Read|Grep
    assert "PreToolUse" in hooks, f"{role}: PreToolUse hook missing from --settings"
    entry = hooks["PreToolUse"][0]
    matcher_tools = set(entry["matcher"].split("|"))
    assert {"Read", "Grep"} <= matcher_tools, f"{role}: matcher {entry['matcher']!r} must include Read and Grep"

    # Command points at read_guard.py
    guard_cmd = entry["hooks"][0]["command"]
    guard_args = shlex.split(guard_cmd)
    assert any("read_guard.py" in a for a in guard_args), (
        f"{role}: PreToolUse command {guard_cmd!r} does not point to read_guard.py"
    )


@pytest.mark.parametrize("role", [EXPLORER, IMPLEMENTER, TESTER])
def test_hook_settings_has_pretooluse_for_shell_roles(role):
    h = hook_settings(role)
    assert "Stop" in h["hooks"]
    assert "PreToolUse" in h["hooks"]
    entry = h["hooks"]["PreToolUse"][0]
    assert "Read" in entry["matcher"] and "Grep" in entry["matcher"]
    guard_args = shlex.split(entry["hooks"][0]["command"])
    assert any("read_guard.py" in a for a in guard_args)


# -- No read_guard for planner/reviewer (shell=False) -------------------------


@pytest.mark.parametrize("role", [PLANNER, REVIEWER])
def test_shell_false_role_has_no_read_guard(tmp_path, role):
    policy = _resolve(role)
    ctx = _item_ctx(tmp_path, role, policy)
    cmd = spec_from_role(FLEET[role]).command(ctx)

    if "--settings" not in cmd:
        return  # no settings at all is also fine
    settings_str = cmd[cmd.index("--settings") + 1]
    assert "read_guard" not in settings_str, (
        f"{role}: unexpected read_guard in --settings: {settings_str!r}"
    )


@pytest.mark.parametrize("role", [PLANNER, REVIEWER])
def test_hook_settings_has_no_pretooluse_for_no_shell_roles(role):
    h = hook_settings(role)
    assert "PreToolUse" not in h["hooks"], f"{role}: should not have PreToolUse hook"


# -- No --settings at all under SRT -------------------------------------------


def test_srt_command_has_no_settings(tmp_path):
    """Under SRT the shell is sandboxed; hooks cannot fire (runtimes.py build_command srt branch)."""
    policy = _resolve(EXPLORER, isolation="srt")
    ctx = _item_ctx(tmp_path, EXPLORER, policy)
    cmd = spec_from_role(FLEET[EXPLORER]).command(ctx)

    assert "--settings" not in cmd, (
        "SRT explorer command must not carry --settings (hooks silently never fire in the sandbox)"
    )
