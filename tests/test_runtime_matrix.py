"""Shell, MCP and prompt of the explorer and reviewer on Claude, Codex and Copilot (argv only, no real run)."""
from __future__ import annotations

import pytest

from blast.agents.runner import RunContext
from blast.agents.runtimes import ClaudeRuntime, CodexRuntime, CopilotRuntime, scoped_note
from blast.setup.fleet import builtin_coding_fleet
from blast.agents.runtimes import claude_tool_lists
from policy_helpers import run_policy

FLEET = builtin_coding_fleet().roles


def ctx(tmp_path, policy):
    return RunContext(tmp_path, "prj", "t1", "explorer" if policy.general_shell else "reviewer", "agent", str(tmp_path), {}, "s", False, policy=policy)


@pytest.mark.unit
def test_note_names_shell_only_when_there_is_one():
    shell = run_policy(FLEET["explorer"], runtime="codex", isolated=True)
    assert shell.general_shell and "Your shell is available" in scoped_note(shell)
    assert "no shell" not in scoped_note(shell)
    bare = run_policy(FLEET["reviewer"], runtime="codex", isolated=True)
    assert not bare.general_shell and "You have no shell" in scoped_note(bare)


@pytest.mark.unit
def test_shell_less_codex_reviewer_gets_no_shell_hint_and_no_shell_tool(tmp_path):
    policy = run_policy(FLEET["reviewer"], runtime="codex", isolated=True)
    c = ctx(tmp_path, policy)
    cmd = CodexRuntime().build_command(c, system="S", prompt="P")
    joined = " ".join(cmd)
    assert "features.shell_tool=false" in cmd and "features.unified_exec=false" in cmd
    assert "Your shell starts" not in joined and "scratch directory" not in joined
    assert "Your shell is available" not in joined
    assert "scratch directory" not in CodexRuntime.task_prompt(c, "P")


@pytest.mark.unit
def test_codex_explorer_keeps_shell_with_mcp(tmp_path):
    policy = run_policy(FLEET["explorer"], runtime="codex", isolated=True)
    assert policy.tool_surface == "mcp" and policy.general_shell
    cmd = CodexRuntime().build_command(ctx(tmp_path, policy), system="S", prompt="P")
    assert "features.shell_tool=false" not in cmd
    assert any(a.startswith("mcp_servers.blast=") for a in cmd)
    assert "scratch directory" in cmd[-1] and str(tmp_path) in cmd[-1]


@pytest.mark.unit
@pytest.mark.parametrize("runtime", ["claude", "copilot", "codex"])
@pytest.mark.parametrize("role", ["explorer", "reviewer"])
def test_native_tool_surface(tmp_path, runtime, role):
    policy = run_policy(FLEET[role], runtime=runtime)
    c = ctx(tmp_path, policy)
    if runtime == "claude":
        tools, allowed = claude_tool_lists(policy)
        cmd = ClaudeRuntime().build_command(c, system="S", prompt="P", tools=",".join(tools),
                                            allowed=allowed, hook={}, model=None)
        shell = "Bash" in cmd[cmd.index("--tools") + 1].split(",")
        mcp = "--mcp-config" in cmd
    elif runtime == "copilot":
        cmd = CopilotRuntime().build_command(c, system="S", prompt="P")
        shell = "bash" in cmd[cmd.index("--available-tools") + 1:]
        mcp = "--additional-mcp-config" in cmd
    else:
        cmd = CodexRuntime().build_command(c, system="S", prompt="P")
        shell = "features.shell_tool=false" not in cmd
        mcp = any(arg.startswith("mcp_servers.blast=") for arg in cmd)
    assert shell == policy.general_shell == (role == "explorer")
    assert mcp == (role == "reviewer")
    assert ("You have no shell" in " ".join(cmd)) == (not shell)


# Claude qualifies for read-only Explorer SRT (t194 P2); Copilot does not.
@pytest.mark.parametrize("runtime", ["copilot"])
def test_unsupported_isolation_fails_closed(runtime):
    with pytest.raises(ValueError, match="SRT isolation"):
        run_policy(FLEET["explorer"], runtime=runtime, isolated=True)
