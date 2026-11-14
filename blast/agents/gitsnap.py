"""Git snapshot of a run's cwd, taken by the harness (never the agent) when the run finishes.

``head(cwd)`` is read before the run starts and becomes the base; ``snapshot(cwd, base)`` returns
summary fields plus the full diff text, or None when cwd is not a git work tree or git fails."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_TIMEOUT = 20


def _git(cwd: str, *args: str, env_extra: Optional[Dict[str, str]] = None) -> Optional[str]:
    import os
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


def snapshot(cwd: str, base: Optional[str]) -> Optional[Tuple[Dict[str, Any], str]]:
    try:
        top = _git(cwd, "rev-parse", "--show-toplevel")
        if not top:
            return None
        now = head(cwd)
        base = base or now
        if not base:
            return None
        branch = (_git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
        commits: List[Dict[str, str]] = []
        if now and now != base:
            for line in (_git(cwd, "log", "--format=%H%x09%s", f"{base}..{now}") or "").splitlines():
                sha, _, subject = line.partition("\t")
                commits.append({"sha": sha, "subject": subject})
        # Include untracked files without touching the real index: intent-to-add on a temporary index.
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            idx = os.path.join(tmp, "index")
            gitdir = (_git(cwd, "rev-parse", "--git-path", "index") or "").strip()
            gitdir = gitdir if os.path.isabs(gitdir) else os.path.join(cwd, gitdir)
            if os.path.exists(gitdir):
                import shutil
                shutil.copyfile(gitdir, idx)
            env = {"GIT_INDEX_FILE": idx}
            untracked = (_git(cwd, "ls-files", "--others", "--exclude-standard", "-z", env_extra=env) or "")
            names = [n for n in untracked.split("\0") if n]
            if names:
                subprocess.run(["git", "add", "-N", "--", *names], cwd=cwd, capture_output=True,
                               timeout=_TIMEOUT, env={**os.environ, **env})
            diff = _git(cwd, "diff", base, env_extra=env) or ""
            numstat = _git(cwd, "diff", "--numstat", base, env_extra=env) or ""
            stat = (_git(cwd, "diff", "--stat", base, env_extra=env) or "").rstrip()
        files = []
        for line in numstat.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            a, d, path = parts
            files.append({"path": path, "added": int(a) if a.isdigit() else 0,
                          "deleted": int(d) if d.isdigit() else 0})
        summary = {"worktree": str(Path(top.strip())), "cwd": cwd, "branch": branch, "base": base,
                   "head": now, "commits": commits, "files": files,
                   "added": sum(f["added"] for f in files), "deleted": sum(f["deleted"] for f in files),
                   "stat": stat}
        return summary, diff
    except Exception:
        return None

