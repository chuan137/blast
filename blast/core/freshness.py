"""Git provenance and stale-memory lookup."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


_PATH = re.compile(r"(?<![\w.-])(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9_-]+")
_COMMIT = re.compile(r"^[0-9a-fA-F]{40,64}$")
_GIT_TIMEOUT = 5


def _git(path: str, *args: str) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "-C", path, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def git_root(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    return _git(path, "rev-parse", "--show-toplevel")


def memory_source(path: Optional[str], *, observed_at: Any = None, task: Optional[str] = None,
                  item: Optional[str] = None) -> Dict[str, str]:
    """Return available repo provenance; historical turns anchor to their timestamp, not today's HEAD."""
    source = {}
    if task:
        source["task"] = task
    if item:
        source["item"] = item
    root = git_root(path)
    if root is None:
        return source
    if observed_at is None:
        commit = _git(root, "rev-parse", "HEAD")
    else:
        try:
            timestamp = float(observed_at)
        except (TypeError, ValueError):
            timestamp = None
        commit = _git(root, "rev-list", "-1", f"--before=@{timestamp}", "HEAD") if timestamp is not None else None
    source["repo"] = root
    if commit:
        source["commit"] = commit
    return source


def _paths_in(summary: str) -> List[str]:
    return list(dict.fromkeys(_PATH.findall(summary)))


def _base_commit(record: Dict[str, Any], root: str) -> Optional[str]:
    payload = record.get("payload") or {}
    source = payload.get("source") or {}
    if source.get("commit") and _COMMIT.fullmatch(str(source["commit"])):
        return str(source["commit"])
    timestamp = record.get("timestamp")
    try:
        timestamp = float(timestamp)
    except (TypeError, ValueError):
        return None
    return _git(root, "rev-list", "-1", f"--before=@{timestamp}", "HEAD")


def _legacy_root(record: Dict[str, Any], project: Any) -> Optional[str]:
    repo = record.get("repo")
    roots = getattr(project, "roots", []) if project else []
    for candidate in roots:
        root = git_root(str(candidate))
        if root and (not repo or Path(root).name == repo):
            return root
    return None


def find_stale_memories(records: Iterable[Dict[str, Any]], project: Any = None) -> List[Dict[str, Any]]:
    """List active memories whose named files changed after their recorded commit."""
    out = []
    for record in records:
        payload = record.get("payload") or {}
        source = payload.get("source") or {}
        root = source.get("repo") or _legacy_root(record, project)
        if not root:
            continue
        commit = _base_commit(record, root)
        if not commit:
            continue
        paths = []
        for path in _paths_in(str(record.get("summary") or "")):
            if _git(root, "cat-file", "-e", f"{commit}:{path}") is not None:
                paths.append(path)
        if not paths:
            continue
        changed = _git(root, "diff", "--name-only", commit, "HEAD", "--", *paths)
        changed_paths = [line for line in (changed or "").splitlines() if line]
        if changed_paths:
            out.append({
                "id": record.get("id"),
                "timestamp": record.get("timestamp"),
                "task": source.get("task") or record.get("task_id"),
                "repo": root,
                "commit": commit,
                "changed_paths": changed_paths,
                "summary": record.get("summary", ""),
            })
    return out


def records_for_repo(records: Sequence[Dict[str, Any]], filter_repo: Any) -> List[Dict[str, Any]]:
    from .memory import MemoryMixin

    return [record for record in records if MemoryMixin._repo_matches(record.get("repo"), filter_repo)]
