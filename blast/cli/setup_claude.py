"""`blast setup claude`: install the blast-blackboard skill and hooks into Claude Code.

Idempotent: re-run after upgrading blast to refresh the skill and hook commands.

    blast setup claude                       # this project: <git root>/.claude/
    blast setup claude --dir ~/src/other     # another project
    blast setup claude --user                # ~/.claude/ (every project)
    blast setup claude --blast-home ./test_blast_home   # set env.BLAST_HOME in settings.local.json
    blast setup claude --project blast       # also pin BLAST_PROJECT (else it is found from the cwd)
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from .setup_common import blast_executable, install_skill, load_settings, save_settings
from .setup_common import project_root as find_project_root

ALLOW = [
    "Bash(blast bb:*)",
    "Bash(blast mem query:*)",
    "Bash(blast project ls:*)",
    "Bash(blast project show:*)",
    "Bash(uv run blast bb:*)",
    "Bash(uv run blast mem query:*)",
    "Bash(uv run blast project ls:*)",
    "Bash(uv run blast project show:*)",
]
HOOKS = {"SessionStart": "session-start", "Stop": "stop", "SubagentStop": "stop"}


def _is_blast_hook(h: Dict[str, Any]) -> bool:
    cmd = str(h.get("command", ""))
    return "blast" in cmd and " hook " in cmd


def merge_settings(settings: Dict[str, Any], exe: str) -> Dict[str, Any]:
    perms = settings.setdefault("permissions", {})
    allow: List[str] = perms.setdefault("allow", [])
    for rule in ALLOW:
        if rule not in allow:
            allow.append(rule)

    hooks = settings.setdefault("hooks", {})
    for event, sub in HOOKS.items():
        groups: List[Dict[str, Any]] = hooks.setdefault(event, [])
        for g in groups:  # drop stale blast hooks, keep everything else
            g["hooks"] = [h for h in g.get("hooks", []) if not _is_blast_hook(h)]
        groups[:] = [g for g in groups if g.get("hooks")]
        command = f'{exe} hook {sub} 2>> "$HOME/.blast-hook.log"'
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 30}]})
    return settings


def project_root(start: Optional[Path] = None) -> Path:
    """$CLAUDE_PROJECT_DIR, else the enclosing git work tree, else the start dir (cwd)."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return find_project_root(start)


def setup_claude(project_dir: Optional[str] = None, user: bool = False,
                 blast_home: Optional[str] = None, project: Optional[str] = None) -> List[str]:
    if user:
        base = Path.home() / ".claude"
    else:
        root = Path(project_dir).expanduser().resolve() if project_dir else project_root()
        base = root / ".claude"
    done = [install_skill(base)]

    exe = blast_executable()
    settings_path = base / "settings.json"
    save_settings(settings_path, merge_settings(load_settings(settings_path), exe))
    done.append(f"hooks    {settings_path}  (SessionStart, Stop, SubagentStop -> {exe} hook ...)")

    env: Dict[str, str] = {}
    if blast_home:
        env["BLAST_HOME"] = str(Path(blast_home).expanduser().resolve())
    if project:
        env["BLAST_PROJECT"] = project
    if env:
        local_path = base / ("settings.json" if user else "settings.local.json")
        local = load_settings(local_path)
        local.setdefault("env", {}).update(env)
        save_settings(local_path, local)
        done.append(f"env      {local_path}  " + " ".join(f"{k}={v}" for k, v in env.items()))
    return done
