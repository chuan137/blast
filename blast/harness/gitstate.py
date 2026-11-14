"""Live git state of a task's working tree for the dashboard: read-only, no git writes."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from ..agents.gitsnap import _git, head
from .worktree import branch_name, worktree_path


def _status_files(cwd: str) -> List[Dict[str, str]]:
    out = _git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all") or ""
    files: List[Dict[str, str]] = []
    parts = out.split("\0")
    i = 0
    while i < len(parts):
        ent = parts[i]
        i += 1
        if len(ent) < 4:
            continue
        code, path = ent[:2], ent[3:]
        if code[0] in "RC":
            i += 1  # the rename/copy source follows as its own field
        files.append({"path": path, "status": code.strip() or "?"})
    return files


def task_git_state(roots: List[str], task: str, worktree: bool) -> Dict[str, Any]:
    """Live git state of a task's working tree, read-only. A worktree task is
    ``<root>/.worktrees/<task>`` on ``blast/<task>``; otherwise the first root's checkout.
    A missing worktree answers exists=False rather than failing."""
    resolved = [Path(r).expanduser().resolve() for r in roots]
    git_roots = [r for r in resolved if r.is_dir() and _git(str(r), "rev-parse", "--show-toplevel")]
    res: Dict[str, Any] = {"task": task, "worktree": worktree, "path": None, "exists": False,
                           "branch": None, "dirty": False, "files": [], "ahead": 0, "behind": 0,
                           "base": None, "merged": None, "head": None}
    if not resolved:
        return res
    root = git_roots[0] if git_roots else resolved[0]
    res["root"] = str(root)
    if not worktree:
        res["path"] = str(root)
        res["exists"] = bool(git_roots)
        if not git_roots:
            return res
        cwd = str(root)
        base = None
        res["branch"] = (_git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
    else:
        branch = branch_name(task)
        res["branch"] = branch
        path = None
        for r in git_roots:
            cand = worktree_path(str(r), task)
            if cand.is_dir():
                root, path = r, cand
                break
        res["path"] = str(path or worktree_path(str(root), task))
        res["root"] = str(root)
        cwd = str(path) if path else None
        if not git_roots:
            return res
        res["exists"] = bool(path and _git(str(path), "rev-parse", "--show-toplevel"))
        if not res["exists"]:
            cwd = None
        base = (_git(str(root), "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
        res["base"] = base
        if base and _git(str(root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None:
            counts = (_git(str(root), "rev-list", "--left-right", "--count", f"{base}...{branch}") or "").split()
            if len(counts) == 2:
                res["behind"], res["ahead"] = int(counts[0]), int(counts[1])
            res["merged"] = _git(str(root), "merge-base", "--is-ancestor", branch, base) is not None
        else:
            res["merged"] = False
    if cwd:
        res["head"] = head(cwd)
        res["files"] = _status_files(cwd)
        res["dirty"] = bool(res["files"])
    return res
