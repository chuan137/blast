"""``effective`` decides ``tool_surface``: every run without a general shell gets the scoped tools, whatever
its runtime. The runtime adapters only translate that. A run with a shell keeps its runtime's own tools."""

import pytest

from blast.setup.fleet import builtin_coding_fleet
from policy_helpers import run_policy

ROLES = builtin_coding_fleet().roles
REVIEWER, PLANNER, EXPLORER = ROLES["reviewer"], ROLES["planner"], ROLES["explorer"]


@pytest.mark.parametrize("runtime", ["claude", "codex", "copilot"])
@pytest.mark.parametrize("role", [REVIEWER, PLANNER])
def test_a_run_without_a_shell_is_scoped_on_every_runtime(role, runtime):
    policy = run_policy(role, runtime=runtime)
    assert not policy.general_shell
    assert policy.tool_surface == "mcp"
    assert policy.snapshot()["tool_surface"] == "mcp"


@pytest.mark.parametrize("runtime", ["claude", "codex", "copilot"])
def test_a_comment_turn_without_a_shell_is_scoped_too(runtime):
    policy = run_policy(REVIEWER, "comment", runtime=runtime)
    assert not policy.general_shell and policy.tool_surface == "mcp"


@pytest.mark.parametrize("runtime", ["claude", "codex", "copilot"])
def test_a_run_with_a_shell_keeps_its_runtime_tools(runtime):
    policy = run_policy(EXPLORER, runtime=runtime)
    assert policy.general_shell and policy.tool_surface == "runtime"


