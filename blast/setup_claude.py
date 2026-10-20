"""`blast setup claude`: install the blast-blackboard skill and hooks into Claude Code.

Idempotent: re-run after upgrading blast to refresh the skill and hook commands.

    blast setup claude                       # this project: <git root>/.claude/
    blast setup claude --dir ~/src/other     # another project
    blast setup claude --user                # ~/.claude/ (every project)
    blast setup claude --blast-home ./test_blast_home   # set env.BLAST_HOME in settings.local.json
    blast setup claude --project blast       # also pin BLAST_PROJECT (else it is found from the cwd)
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SKILL_NAME = "blast-blackboard"
SKILL_SRC = Path(__file__).parent / "skills" / SKILL_NAME / "SKILL.md"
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


def blast_executable() -> str:
    """Absolute path of the running `blast` script, so hooks work without PATH tweaks."""
    argv0 = Path(sys.argv[0])
    if argv0.name == "blast" and argv0.exists():
        return str(argv0.resolve())
    found = shutil.which("blast")
    if found:
        return str(Path(found).resolve())
    return f"{shlex.quote(sys.executable)} -m blast.cli"


def _load(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as e:
        raise SystemExit(f"{path} is not valid JSON ({e}); fix it and re-run")
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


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
    start = (start or Path.cwd()).resolve()
    for d in (start, *start.parents):
        if (d / ".git").exists():  # dir, or file for worktrees/submodules
            return d
    return start


def setup_claude(project_dir: Optional[str] = None, user: bool = False,
                 blast_home: Optional[str] = None, project: Optional[str] = None) -> List[str]:
    if user:
        base = Path.home() / ".claude"
    else:
        root = Path(project_dir).expanduser().resolve() if project_dir else project_root()
        base = root / ".claude"
    done = []

    skill_dst = base / "skills" / SKILL_NAME / "SKILL.md"
    skill_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SKILL_SRC, skill_dst)
    done.append(f"skill    {skill_dst}")

    exe = blast_executable()
    settings_path = base / "settings.json"
    _save(settings_path, merge_settings(_load(settings_path), exe))
    done.append(f"hooks    {settings_path}  (SessionStart, Stop, SubagentStop -> {exe} hook ...)")

    env: Dict[str, str] = {}
    if blast_home:
        env["BLAST_HOME"] = str(Path(blast_home).expanduser().resolve())
    if project:
        env["BLAST_PROJECT"] = project
    if env:
        local_path = base / ("settings.json" if user else "settings.local.json")
        local = _load(local_path)
        local.setdefault("env", {}).update(env)
        _save(local_path, local)
        done.append(f"env      {local_path}  " + " ".join(f"{k}={v}" for k, v in env.items()))
    return done
