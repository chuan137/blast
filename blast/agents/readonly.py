"""What holds a ``claude -p`` run to reading: the tools, the allow list, the PreToolUse guard
(buddy_guard.py) and Git's environment. Shared by Buddy's turns and the pipeline's agent stages, and
imports neither.
"""
from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, Mapping

from .buddy_guard import BOARD_READS

GUARD = Path(__file__).with_name("buddy_guard.py")

TOOLS = "Read,Grep,Glob,Bash"
ALLOWED = ["Read", "Grep", "Glob", *(f"Bash(blast bb {op}:*)" for op in BOARD_READS),
           "Bash(blast mem query:*)", "Bash(blast mem stale:*)", "Bash(blast code:*)",
           *(f"Bash(git {pre}{sub}:*)" for pre in ("", "-C * ")
             for sub in ("status", "log", "show", "diff", "worktree", "branch"))]
HOOK_MATCHER = "Bash|Write|Edit|MultiEdit|NotebookEdit"

# over the repository's config, for every git a run makes
GIT_CONFIG = (("core.fsmonitor", "false"), ("core.hooksPath", os.devnull), ("log.showSignature", "false"),
              ("diff.ignoreSubmodules", "all"),
              ("diff.autoRefreshIndex", "false"))  # git diff writes the index despite GIT_OPTIONAL_LOCKS


def guard_settings() -> Dict[str, Any]:
    """The ``--settings`` that puts the guard before every tool that runs a command or writes."""
    guard = f"{shlex.quote(sys.executable)} {shlex.quote(str(GUARD))}"
    return {"hooks": {"PreToolUse": [{"matcher": HOOK_MATCHER, "hooks": [{"type": "command", "command": guard}]}]}}


def git_env(env: Mapping[str, str]) -> Dict[str, str]:
    """``env`` with Git kept from writing: no index refresh, no fsmonitor, no hooks, no external diff."""
    out = {k: v for k, v in env.items() if k != "GIT_EXTERNAL_DIFF"}
    out["GIT_OPTIONAL_LOCKS"] = "0"
    first = int(out.get("GIT_CONFIG_COUNT") or 0)
    for n, (key, value) in enumerate(GIT_CONFIG, first):
        out[f"GIT_CONFIG_KEY_{n}"], out[f"GIT_CONFIG_VALUE_{n}"] = key, value
    out["GIT_CONFIG_COUNT"] = str(first + len(GIT_CONFIG))
    return out
