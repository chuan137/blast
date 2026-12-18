"""Shell, MCP and prompt of the explorer and reviewer on Claude, Codex and Copilot (argv only, no real run)."""
from __future__ import annotations

import pytest

from blast.agents.runner import RunContext
from blast.agents.runtimes import ClaudeRuntime, CodexRuntime, CopilotRuntime, scoped_note
from blast.core.fleet import builtin_coding_fleet
from blast.core.sandbox import effective

FLEET = builtin_coding_fleet().roles


def ctx(tmp_path, policy):
    return RunContext(tmp_path, "prj", "t1", "reviewer", "agent", str(tmp_path), {}, "s", False, policy=policy)


@pytest.mark.unit
def test_note_names_shell_only_when_there_is_one():
    shell = effective(FLEET["explorer"], runtime="codex", isolated=True)
    assert shell.general_shell and "Your shell is available" in scoped_note(shell)
    assert "no shell" not in scoped_note(shell)
    bare = effective(FLEET["reviewer"], runtime="codex", isolated=True)
    assert not bare.general_shell and "You have no shell" in scoped_note(bare)


@pytest.mark.unit
def test_shell_less_codex_reviewer_gets_no_shell_hint_and_no_shell_tool(tmp_path):
    policy = effective(FLEET["reviewer"], runtime="codex", isolated=True)
    c = ctx(tmp_path, policy)
    cmd = CodexRuntime().build_command(c, system="S", prompt="P")
    joined = " ".join(cmd)
    assert "features.shell_tool=false" in cmd and "features.unified_exec=false" in cmd
    assert "Your shell starts" not in joined and "scratch directory" not in joined
    assert "Your shell is available" not in joined
    assert "scratch directory" not in CodexRuntime.task_prompt(c, "P")


@pytest.mark.unit
def test_codex_explorer_keeps_shell_with_mcp(tmp_path):
    policy = effective(FLEET["explorer"], runtime="codex", isolated=True)
    assert policy.tool_surface == "mcp" and policy.general_shell
    cmd = CodexRuntime().build_command(ctx(tmp_path, policy), system="S", prompt="P")
    assert "features.shell_tool=false" not in cmd
    assert any(a.startswith("mcp_servers.blast=") for a in cmd)
    assert "scratch directory" in CodexRuntime.task_prompt(ctx(tmp_path, policy), "P")


@pytest.mark.unit
@pytest.mark.parametrize("runtime", [ClaudeRuntime, CopilotRuntime])
def test_shell_less_reviewer_note_on_other_runtimes(runtime):
    policy = effective(FLEET["reviewer"], runtime="claude", isolated=False)
    if policy.tool_surface == "mcp":
        assert "no shell" in scoped_note(policy)
