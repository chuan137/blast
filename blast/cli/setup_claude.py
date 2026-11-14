"""`blast setup claude`: configure BLAST environment variables for Claude Code.

When enabled for a resolved Claude project, `blast wrap` injects the skill,
hooks and permissions per run. `--skill` installs them natively instead, for a plain
`claude` session started without `blast wrap`.

    blast setup claude --blast-home ./test_blast_home
    blast setup claude --project blast
    blast setup claude --skill
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import shutil

from .setup_common import SKILL_NAME, SKILL_SRC, blast_executable, load_settings, save_settings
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
HOOKS = {"Stop": "stop", "SubagentStop": "stop"}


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
    # Wrapped Claude sessions receive startup context through --append-system-prompt.
    # Remove a SessionStart hook left by older Blast versions, but retain other hooks.
    groups = hooks.get("SessionStart", [])
    for group in groups:
        group["hooks"] = [hook for hook in group.get("hooks", []) if not _is_blast_hook(hook)]
    groups[:] = [group for group in groups if group.get("hooks")]
    if not groups:
        hooks.pop("SessionStart", None)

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
                 blast_home: Optional[str] = None, project: Optional[str] = None,
                 skill: bool = False, exe: Optional[str] = None) -> List[str]:
    if user:
        base = Path.home() / ".claude"
    else:
        root = Path(project_dir).expanduser().resolve() if project_dir else project_root()
        base = root / ".claude"
    lines: List[str] = []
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
        lines.append(f"env      {local_path}  " + " ".join(f"{k}={v}" for k, v in env.items()))
    if skill:
        dest = base / "skills" / SKILL_NAME / "SKILL.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SKILL_SRC, dest)
        lines.append(f"skill    {dest}")
        settings_path = base / "settings.json"
        save_settings(settings_path, merge_settings(load_settings(settings_path), exe or blast_executable()))
        lines.append(f"hooks    {settings_path}  permissions + Stop hook")
    return lines
