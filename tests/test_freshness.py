import json
import os
import subprocess
from pathlib import Path

from blast.memory.freshness import find_stale_memories, memory_source


def _git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)


def _repo(path):
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "x.py").write_text("value = 1\n")
    (path / "y.py").write_text("value = 1\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    initial = _git(path, "rev-parse", "HEAD").stdout.strip()
    timestamp = int(_git(path, "show", "-s", "--format=%ct", "HEAD").stdout)
    env = {**os.environ, "GIT_AUTHOR_DATE": f"@{timestamp + 10}", "GIT_COMMITTER_DATE": f"@{timestamp + 10}"}
    (path / "x.py").write_text("value = 2\n")
    _git(path, "add", "x.py")
    _git(path, "commit", "-m", "change x", env=env)
    return initial, timestamp


def test_memory_source_anchors_historical_turn_to_historical_commit(tmp_path):
    repo = tmp_path / "subrepo"
    initial, timestamp = _repo(repo)

    source = memory_source(str(repo), observed_at=timestamp + 5, task="t7", item="fix")

    assert source == {"repo": str(repo), "commit": initial, "task": "t7", "item": "fix"}


def test_stale_memories_only_reports_named_files_changed_since_anchor(tmp_path):
    repo = tmp_path / "repo"
    initial, timestamp = _repo(repo)
    records = [
        {"id": "e_changed", "summary": "The value is in `x.py`.", "timestamp": timestamp + 5,
         "payload": {"source": {"repo": str(repo), "commit": initial, "task": "t7"}}},
        {"id": "e_unchanged", "summary": "The value is in `y.py`.", "timestamp": timestamp + 5,
         "payload": {"source": {"repo": str(repo), "commit": initial}}},
        {"id": "e_unanchored", "summary": "The coding rule is stable.", "timestamp": timestamp + 5,
         "payload": {}},
    ]

    stale = find_stale_memories(records)

    assert [memory["id"] for memory in stale] == ["e_changed"]
    assert stale[0]["changed_paths"] == ["x.py"]
    assert stale[0]["task"] == "t7"


def test_memory_source_in_a_worktree_names_the_main_repo(tmp_path):
    repo = tmp_path / "blast"
    _repo(repo)
    worktree = repo / ".worktrees" / "t7"
    _git(repo, "worktree", "add", "-q", "-b", "t7", str(worktree))
    (worktree / "z.py").write_text("value = 3\n")
    _git(worktree, "add", "z.py")
    _git(worktree, "commit", "-q", "-m", "worktree change")

    source = memory_source(str(worktree), task="t7")

    assert source["repo"] == str(repo.resolve())
    assert source["commit"] == _git(worktree, "rev-parse", "HEAD").stdout.strip()


def test_stale_lookup_maps_a_removed_worktree_to_its_repo(tmp_path):
    repo = tmp_path / "repo"
    initial, timestamp = _repo(repo)
    records = [{"id": "e_wt", "summary": "The value is in `x.py`.", "timestamp": timestamp + 5,
                "payload": {"source": {"repo": str(repo / ".worktrees" / "t9"), "commit": initial}}}]

    assert [memory["id"] for memory in find_stale_memories(records)] == ["e_wt"]
