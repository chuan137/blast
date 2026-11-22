"""Git tree-pair capture of a run's cwd, taken by the harness (never the agent).

``tree(cwd)`` snapshots the working tree (tracked, modified and untracked files, ``.gitignore``
respected) as a git tree object, using a throwaway ``GIT_INDEX_FILE``: the real index, HEAD and
branch are never touched. ``snapshot(cwd, base_tree)`` diffs that tree against a later one.
Everything returns None when cwd is not a git work tree or git fails."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

_TIMEOUT = 20


def _git(cwd: str, *args: str, env_extra: Optional[Dict[str, str]] = None) -> Optional[str]:
    env = {**os.environ, **(env_extra or {})}
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=_TIMEOUT,
                           errors="replace", env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def head(cwd: str) -> Optional[str]:
    out = _git(cwd, "rev-parse", "--verify", "HEAD")
    return out.strip() if out else None


def tree(cwd: str) -> Optional[str]:
    """The working tree of ``cwd`` as a git tree id (``git add -A`` then ``write-tree`` on a throwaway
    index seeded from HEAD), or None when cwd is not a git work tree."""
    try:
        if not _git(cwd, "rev-parse", "--show-toplevel"):
            return None
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
            if head(cwd) and _git(cwd, "read-tree", "HEAD", env_extra=env) is None:
                return None
            if _git(cwd, "add", "-A", env_extra=env) is None:
                return None
            out = _git(cwd, "write-tree", env_extra=env)
        return out.strip() if out and out.strip() else None
    except Exception:
        return None


_STATUS = {"A": "added", "D": "deleted", "R": "renamed", "M": "modified", "T": "modified", "C": "added"}


def _new_path(raw: str) -> str:
    """The new path of a numstat rename entry (``a => b`` or ``dir/{a => b}/x``)."""
    m = re.match(r"^(.*)\{(.*) => (.*)\}(.*)$", raw)
    if m:
        return re.sub(r"//+", "/", m.group(1) + m.group(3) + m.group(4))
    return raw.split(" => ", 1)[1]


def snapshot(cwd: str, base_tree: Optional[str]) -> Optional[Tuple[Dict[str, Any], str]]:
    """What changed in ``cwd`` since ``base_tree``: ``({base_tree, tree, files: [{path, status, added,
    deleted}], added, deleted, stat}, diff_text)``. None when cwd is not git or there is no base."""
    try:
        now = tree(cwd)
        if not now or not base_tree:
            return None
        diff = _git(cwd, "diff", "--no-color", base_tree, now)
        if diff is None:
            return None
        numstat = _git(cwd, "diff", "--numstat", base_tree, now) or ""
        names = _git(cwd, "diff", "--name-status", base_tree, now) or ""
        stat = (_git(cwd, "diff", "--stat", base_tree, now) or "").rstrip()
        status: Dict[str, str] = {}
        for line in names.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                status[parts[-1]] = _STATUS.get(parts[0][:1], "modified")
        files: List[Dict[str, Any]] = []
        for line in numstat.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            a, d, path = parts
            if " => " in path:
                path = _new_path(path)
            files.append({"path": path, "status": status.get(path, "modified"),
                          "added": int(a) if a.isdigit() else 0, "deleted": int(d) if d.isdigit() else 0})
        summary = {"base_tree": base_tree, "tree": now, "files": files,
                   "added": sum(f["added"] for f in files), "deleted": sum(f["deleted"] for f in files),
                   "stat": stat}
        return summary, diff
    except Exception:
        return None


def _ref_part(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]", "_", s).lstrip(".-") or "_"
    return s[:-5] + "_lock" if s.endswith(".lock") else s


def pin_refs(cwd: str, task: str, item: str, base_tree: str, post_tree: str) -> bool:
    """Pin both trees so ``git gc`` keeps them: ``refs/blast/<task>/<item>/pre`` and ``.../post``.
    Item keys are sanitised into valid ref names (``/``, ``@`` and the like become ``_``)."""
    prefix = f"refs/blast/{_ref_part(task)}/{_ref_part(item)}"
    ok = True
    for name, obj in (("pre", base_tree), ("post", post_tree)):
        ok = _git(cwd, "update-ref", f"{prefix}/{name}", obj) is not None and ok
    return ok
