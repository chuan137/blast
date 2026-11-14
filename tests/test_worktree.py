"""Task worktrees: made from HEAD on first use, idempotent, kept out of git status."""
import subprocess

import pytest

from blast.harness.worktree import WorktreeError, ensure_worktree, task_cwd, worktree_path


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("a\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    return root


def test_ensure_worktree_makes_branch_and_is_idempotent(repo):
    path = ensure_worktree(str(repo), "t3")
    assert path == worktree_path(str(repo), "t3") and (path / "a.txt").exists()
    assert _git(path, "branch", "--show-current").strip() == "blast/t3"
    assert ensure_worktree(str(repo), "t3") == path                     # second call: same worktree
    assert "/.worktrees/" in (repo / ".git" / "info" / "exclude").read_text()
    assert _git(repo, "status", "--porcelain") == ""                    # the main checkout stays clean


def test_ensure_worktree_reuses_an_existing_branch(repo):
    path = ensure_worktree(str(repo), "t4")
    _git(repo, "worktree", "remove", str(path))
    assert ensure_worktree(str(repo), "t4") == path
    assert _git(path, "branch", "--show-current").strip() == "blast/t4"


def test_task_cwd_is_root_for_plain_tasks_and_refuses_non_git(tmp_path, repo):
    assert task_cwd(str(repo), "t1", {}) == str(repo.resolve())
    with pytest.raises(WorktreeError, match="not a git work tree"):
        task_cwd(str(tmp_path / "plain"), "t1", {"worktree": True})
