"""Live git state of a task's working tree for the dashboard: read-only, no git writes."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from ..agents.gitsnap import _git, head, snapshot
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
                           "base": None, "merged": None, "head": None,
                           "merge_commit": None, "state": None}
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
    if worktree and git_roots:
        res["merge_commit"] = _merge_commit(str(root), branch, base)
        has_branch = _git(str(root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None
        # active: the worktree is there; merged: it is gone and the branch went into the base;
        # removed: gone with its branch kept; absent: never made, or removed with nothing merged
        res["state"] = ("active" if res["exists"] else "merged" if res["merge_commit"]
                        else "removed" if has_branch else "absent")
    return res


def _merge_commit(root: str, branch: str, base) -> "str | None":
    """The commit that merged ``branch`` into ``base``, if known: the first merge on the base's
    first-parent line above the branch tip, else (branch deleted) a merge naming the branch."""
    if not base:
        return None
    if _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None:
        out = (_git(root, "log", "--merges", "--first-parent", "--ancestry-path", "--format=%H",
                    f"{branch}..{base}") or "").split()
        return out[-1] if out else None
    out = (_git(root, "log", base, "--merges", "--first-parent", "-F", f"--grep='{branch}'",
                "-n1", "--format=%H") or "").strip()
    return out or None


def task_worktree_output(roots: List[str], task: str) -> Dict[str, Any]:
    """A worktree task's output for the dashboard: its live state plus what it changed against the
    base (files with line counts and the unified diff), whether the worktree is still there, merged
    or gone. ``content`` is the same as a markdown document for the file viewer."""
    st = task_git_state(roots, task, True)
    root, branch, base, merge = st.get("root"), st["branch"], st.get("base"), st.get("merge_commit")
    files: List[Dict[str, Any]] = []
    diff = ""
    if st["exists"]:
        mb = (_git(st["path"], "merge-base", base, "HEAD") or "").strip() if base else ""
        snap = snapshot(st["path"], mb or None)
        if snap:
            files, diff = snap[0]["files"], snap[1]
    elif root and merge:
        diff = _git(root, "diff", f"{merge}^1", merge) or ""
        files = _numstat(root, f"{merge}^1", merge)
    elif root and base and st["state"] == "removed":
        diff = _git(root, "diff", f"{base}...{branch}") or ""
        files = _numstat(root, f"{base}...{branch}")
    st.update(files=files, diff=diff, added=sum(f["added"] for f in files),
              deleted=sum(f["deleted"] for f in files), filename=f"worktree-{task}.md", lang="markdown")
    st["content"] = _render(st)
    return st


def _numstat(root: str, *rev: str) -> List[Dict[str, Any]]:
    files = []
    for line in (_git(root, "diff", "--numstat", *rev) or "").splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            a, d, path = parts
            files.append({"path": path, "added": int(a) if a.isdigit() else 0,
                          "deleted": int(d) if d.isdigit() else 0})
    return files


def _render(st: Dict[str, Any]) -> str:
    state = st["state"]
    status = {"active": "active", "merged": "merged and removed", "removed": "worktree removed, branch kept",
              "absent": "not created yet, or removed without a merge"}[state]
    lines = [f"# Worktree of {st['task']}", "", f"- path: `{st['path']}`", f"- branch: `{st['branch']}`",
             f"- status: {status}"]
    if st.get("merge_commit"):
        lines.append(f"- merge commit: `{st['merge_commit']}`")
    lines += ["", f"## Changed files ({len(st['files'])}, +{st['added']} −{st['deleted']})", ""]
    lines += [f"- `{f['path']}` +{f['added']} −{f['deleted']}" for f in st["files"]] or ["none"]
    if st["diff"]:
        lines += ["", "## Diff", "", "```diff", st["diff"].rstrip("\n"), "```"]
    return "\n".join(lines) + "\n"
