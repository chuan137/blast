from dataclasses import replace

import pytest

from blast.agents.roles import _tools_for_role
from blast.core.fleet import builtin_coding_fleet
from blast.core.sandbox import BOARD_READ, SandboxPolicy


@pytest.mark.parametrize("role", list(builtin_coding_fleet().roles))
def test_policy_matrix(role):
    definition = builtin_coding_fleet().roles[role]
    p = SandboxPolicy.for_role(definition)
    writer = role in ("implementer", "tester")
    assert p.workspace_write == writer
    assert p.scratch_write and not p.git_metadata_write and p.board_direct_write  # trusted legacy default
    assert p.general_shell == (role not in ("reviewer", "planner"))
    assert p.memory_ops == ("query",)
    assert set(p.board_ops) == set(BOARD_READ) | {"report", "ask", "yield"} | (
        {"test run"} if writer else {"commit", "merge"} if role == "planner" else set())
    comment = SandboxPolicy.for_role(definition, comment=True)
    assert not comment.workspace_write and not comment.general_shell and not comment.code_tool
    assert comment.board_ops == BOARD_READ
    assert p.snapshot()["network_allowlist"] is None
    assert replace(p, network_allowlist=()).snapshot()["network_allowlist"] == []


def test_reviewer_and_custom_claude_overrides():
    reviewer = builtin_coding_fleet().roles["reviewer"]
    _, allowed = _tools_for_role(reviewer)
    assert "Bash(blast bb refs:*)" in allowed and "Bash(blast bb report:*)" in allowed
    assert "Bash(blast bb:*)" not in allowed and "Bash(blast bb merge:*)" not in allowed
    custom = replace(reviewer, capabilities="director", tools=("Read",), allowed=())
    assert _tools_for_role(custom) == ("Read", [])
    assert "merge" not in SandboxPolicy.for_role(custom).board_ops
