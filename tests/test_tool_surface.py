"""``effective`` decides ``tool_surface``: every run without a general shell gets the scoped tools, whatever
its runtime. The runtime adapters only translate that. A run with a shell keeps its runtime's own tools."""
from dataclasses import replace

import pytest

from blast.core.fleet import builtin_coding_fleet
from blast.core.sandbox import effective

ROLES = builtin_coding_fleet().roles
REVIEWER, PLANNER, EXPLORER = ROLES["reviewer"], ROLES["planner"], ROLES["explorer"]


@pytest.mark.parametrize("runtime", ["claude", "codex", "copilot"])
@pytest.mark.parametrize("role", [REVIEWER, PLANNER])
def test_a_run_without_a_shell_is_scoped_on_every_runtime(role, runtime):
    policy = effective(role, runtime=runtime)
    assert not policy.general_shell
    assert policy.tool_surface == "mcp"
    assert policy.snapshot()["tool_surface"] == "mcp"


@pytest.mark.parametrize("runtime", ["claude", "codex", "copilot"])
def test_a_comment_turn_without_a_shell_is_scoped_too(runtime):
    policy = effective(REVIEWER, "comment", runtime=runtime)
    assert not policy.general_shell and policy.tool_surface == "mcp"


@pytest.mark.parametrize("runtime", ["claude", "codex", "copilot"])
def test_a_run_with_a_shell_keeps_its_runtime_tools(runtime):
    policy = effective(EXPLORER, runtime=runtime)
    assert policy.general_shell and policy.tool_surface == "runtime"


def test_removing_the_claude_shell_rule_scopes_the_run():
    """Policy-driven: the same role changes its surface when its granted shell rules change."""
    with_shell = effective(EXPLORER)
    without = effective(replace(EXPLORER, tools=("Read", "Grep", "Glob"), allowed=()))
    assert with_shell.tool_surface == "runtime" and with_shell.general_shell
    assert not without.general_shell and without.tool_surface == "mcp"
