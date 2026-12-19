"""Guard (t193.129): a role whose profile has no shell never gets one on Codex from Claude's
``allowed``/``tools`` lists, bare ``Bash`` or ``Bash(...)``. Lists only narrow the profile."""
from __future__ import annotations



from blast.agents.runtimes import codex_launch
from blast.core.fleet import builtin_coding_fleet
from blast.policy import resolve_without_lists, role_profile_name


def _codex_shell(role, mode):
    snap = resolve_without_lists(role, role_profile_name(role), mode, "none")
    return codex_launch(snap)["shell_tool"]


def test_builtin_reviewer_has_no_codex_shell():
    role = builtin_coding_fleet().roles["reviewer"]
    assert _codex_shell(role, "normal") is False


