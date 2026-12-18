"""Guard (t193.129): a role whose profile has no shell never gets one on Codex from Claude's
``allowed``/``tools`` lists, bare ``Bash`` or ``Bash(...)``. Lists only narrow the profile."""
from __future__ import annotations

import textwrap

import pytest

from blast.agents.runtimes import codex_launch
from blast.core.fleet import builtin_coding_fleet, clear_cache, load_fleet
from blast.policy import resolve_without_lists, role_profile_name


def _reviewer(tmp_path, body):
    fdir = tmp_path / "fleets" / "mine"
    (fdir / "roles" / "reviewer").mkdir(parents=True, exist_ok=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / "reviewer" / "role.yaml").write_text(
        textwrap.dedent(f"schema: role.blast/v1\nname: reviewer\n{body}"))
    clear_cache()
    return load_fleet("mine", tmp_path).roles["reviewer"]


def _codex_shell(role, mode):
    snap = resolve_without_lists(role, role_profile_name(role), mode, "none")
    return codex_launch(snap)["shell_tool"]


def test_builtin_reviewer_has_no_codex_shell():
    role = builtin_coding_fleet().roles["reviewer"]
    assert _codex_shell(role, "normal") is False


@pytest.mark.parametrize("field", ["allowed", "tools"])
@pytest.mark.parametrize("rule", ["Bash", "Bash(git log *)"])
@pytest.mark.parametrize("mode", ["normal", "comment"])
def test_lists_with_bash_do_not_give_codex_a_shell(tmp_path, field, rule, mode):
    role = _reviewer(tmp_path, f"{field}: ['{rule}', Read]\n")
    assert role.profile_spec is None or role.profile_spec.shell is False
    assert _codex_shell(role, mode) is False
