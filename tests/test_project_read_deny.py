import json

import pytest

from blast.agents.runtimes import refuse_project_read_denials


def _settings(tmp_path, deny, name="settings.json"):
    d = tmp_path / ".claude"
    d.mkdir(exist_ok=True)
    (d / name).write_text(json.dumps({"permissions": {"deny": deny}}))


def test_no_settings_is_fine(tmp_path):
    refuse_project_read_denials(tmp_path)


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_read_deny_refuses(tmp_path, name):
    _settings(tmp_path, ["Read(./secrets/**)"], name)
    with pytest.raises(ValueError):
        refuse_project_read_denials(tmp_path)


def test_unrelated_deny_passes(tmp_path):
    _settings(tmp_path, ["Bash(rm *)"])
    refuse_project_read_denials(tmp_path)


def test_broken_settings_refuse(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{")
    with pytest.raises(ValueError):
        refuse_project_read_denials(tmp_path)
