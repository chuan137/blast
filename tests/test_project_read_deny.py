"""A restricted Claude run refuses to start under a project Read deny rule (``--setting-sources project``
loads ``.claude/settings.json`` only, so a local-only rule neither counts nor blocks)."""
import json
from pathlib import Path

import pytest

from blast.agents import REVIEWER
from blast.agents.runner import RunContext
from blast.agents.runtimes import CLAUDE
from blast.core.fleet import builtin_coding_fleet
from blast.core.sandbox import effective


def _build(cwd: Path):
    policy = effective(builtin_coding_fleet().roles[REVIEWER], "normal", runtime="claude")
    assert policy.tool_surface == "mcp"
    ctx = RunContext(home=cwd, project="p", task="t1", role=REVIEWER, author="a", cwd=str(cwd),
                     work={"kind": "item", "item": "r", "title": "R"}, session_id="s-1", resume=False,
                     model="opus", item="r", policy=policy)
    return CLAUDE.build_command(ctx, prompt="P", system="S", tools="", allowed=[], hook={}, model=None)


def _settings(root, deny, name="settings.json"):
    d = root / ".claude"
    d.mkdir(exist_ok=True)
    (d / name).write_text(json.dumps({"permissions": {"deny": deny}}))


def test_no_settings_builds(tmp_path):
    assert "--mcp-config" in _build(tmp_path)


def test_project_read_deny_refuses_before_launch(tmp_path):
    _settings(tmp_path, ["Read(./secrets/**)"])
    with pytest.raises(ValueError, match="refusing to start"):
        _build(tmp_path)


def test_local_only_deny_is_not_loaded_so_it_builds(tmp_path):
    _settings(tmp_path, ["Read(./secrets/**)"], "settings.local.json")
    assert "--mcp-config" in _build(tmp_path)


def test_unrelated_deny_builds(tmp_path):
    _settings(tmp_path, ["Bash(rm *)"])
    assert "--mcp-config" in _build(tmp_path)


def test_unreadable_project_settings_refuse(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{")
    with pytest.raises(ValueError):
        _build(tmp_path)
