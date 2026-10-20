import json
import shlex
import pytest

from blast.cli.setup_common import blast_executable, load_settings, project_root, save_settings


@pytest.mark.parametrize("worktree", [False, True])
def test_project_root_handles_git_directories_and_worktrees(tmp_path, worktree):
    marker = tmp_path / ".git"
    if worktree:
        marker.write_text("gitdir: /other/worktree")
    else:
        marker.mkdir()
    sub = tmp_path / "pkg"
    sub.mkdir()
    assert project_root(sub) == tmp_path
    outside = tmp_path.parent / "outside"
    assert project_root(outside) == outside.resolve()


@pytest.mark.parametrize("source", ["argv", "path", "python"])
def test_blast_executable_quotes_paths(tmp_path, monkeypatch, source):
    import blast.cli.setup_common as common

    executable = tmp_path / "directory with spaces" / "blast"
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setattr(common.sys, "argv", [str(executable) if source == "argv" else "pytest"])
    monkeypatch.setattr(common.shutil, "which", lambda name: str(executable) if source == "path" else None)
    python = str(tmp_path / "python with spaces")
    monkeypatch.setattr(common.sys, "executable", python)
    expected = [python, "-m", "blast.cli"] if source == "python" else [str(executable.resolve())]
    assert shlex.split(blast_executable()) == expected


def test_settings_round_trip_and_invalid_json(tmp_path):
    path = tmp_path / "nested" / "settings.json"
    assert load_settings(path) == {}
    settings = {"env": {"BLAST_HOME": "/home with spaces"}, "hooks": {}}
    save_settings(path, settings)
    assert load_settings(path) == settings
    assert json.loads(path.read_text()) == settings
    assert not path.with_suffix(".json.tmp").exists()
    path.write_text("{invalid")
    with pytest.raises(SystemExit, match="is not valid JSON"):
        load_settings(path)
