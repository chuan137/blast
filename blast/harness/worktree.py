"""Task worktrees: where a task's items run when it was declared with ``--worktree``.

A worktree task runs every item (explorer, implementer, reviewer) in its own git worktree,
``<root>/.worktrees/<task>`` on branch ``blast/<task>``, made from the root's HEAD the first
time the scheduler starts one of its items. The board stores only the flag; the location is
derived here, so no agent chooses it. Changes stay uncommitted in the worktree for a person to
review and merge; nothing here merges or removes a worktree.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Mapping

WORKTREES_DIR = ".worktrees"
BRANCH_PREFIX = "blast/"


class WorktreeError(RuntimeError):
    """The worktree could not be made (the root is not a git work tree, git failed, ...)."""


def worktree_path(root: str, task: str) -> Path:
    return Path(root).expanduser().resolve() / WORKTREES_DIR / task


def branch_name(task: str) -> str:
    return f"{BRANCH_PREFIX}{task}"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def is_git_worktree(root: str) -> bool:
    res = _git(Path(root).expanduser(), "rev-parse", "--is-inside-work-tree")
    return res.returncode == 0 and res.stdout.strip() == "true"


def _known(root: Path, path: Path) -> bool:
    res = _git(root, "worktree", "list", "--porcelain")
    return res.returncode == 0 and any(
        line.startswith("worktree ") and Path(line[len("worktree "):]).resolve() == path
        for line in res.stdout.splitlines())


def _exclude(root: Path) -> None:
    """Keep ``.worktrees/`` out of ``git status`` without touching a tracked file."""
    res = _git(root, "rev-parse", "--git-path", "info/exclude")
    if res.returncode != 0:
        return
    exclude = Path(res.stdout.strip())
    if not exclude.is_absolute():
        exclude = root / exclude
    line = f"/{WORKTREES_DIR}/"
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if line not in text.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(text + ("" if not text or text.endswith("\n") else "\n") + line + "\n",
                           encoding="utf-8")


def ensure_worktree(root: str, task: str) -> Path:
    """The task's worktree, made if missing (idempotent). WorktreeError when it cannot be."""
    base = Path(root).expanduser().resolve()
    path = worktree_path(root, task)
    if path.exists() and _known(base, path):
        return path
    if not is_git_worktree(str(base)):
        raise WorktreeError(f"{base} is not a git work tree, so task {task} cannot run in a worktree")
    _exclude(base)
    branch = branch_name(task)
    has_branch = _git(base, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    args = ["worktree", "add", str(path), branch] if has_branch else ["worktree", "add", "-b", branch, str(path), "HEAD"]
    res = _git(base, *args)
    if res.returncode != 0:
        raise WorktreeError(f"git {' '.join(args)}: {res.stderr.strip() or res.stdout.strip()}")
    return path


def task_cwd(root: str, task: str, state: Mapping[str, Any]) -> str:
    """Where ``task``'s items run: its worktree (made if missing) for a worktree task, else root."""
    if state.get("worktree"):
        return str(ensure_worktree(root, task))
    return str(Path(root).expanduser().resolve())


__all__ = ["BRANCH_PREFIX", "WORKTREES_DIR", "WorktreeError", "branch_name", "ensure_worktree",
           "is_git_worktree", "task_cwd", "worktree_path"]
