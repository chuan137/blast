"""The working tree of a directory as a git tree id, read by the harness and the engine (never the
agent). A throwaway ``GIT_INDEX_FILE``: the real index, HEAD and branch are never touched."""
from __future__ import annotations

import os
import subprocess
import tempfile
from typing import Dict, Optional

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
