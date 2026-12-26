"""`blast setup claude`: configure the Blast skills, permissions, and BLAST environment for Claude Code.

    blast setup claude                      # install the /blast and /lead skills, permissions, and env
    blast setup claude --user               # install globally in ~/.claude
    blast setup status                      # check whether the skills, permissions, and env are enabled
    blast setup claude --off                # remove the Blast skills, permissions, and env
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from .setup_common import LEGACY_SKILL_NAME, SKILL_NAME, SKILL_SRC, load_settings, save_settings
from .setup_common import project_root as find_project_root

# Skills installed into `.claude/skills/` by `blast setup claude`. Each must have a
# tracked source at `blast/skills/<name>/SKILL.md`.
SKILLS = (SKILL_NAME, "blast-create-fleet", "lead", "align")

# The blast command groups the installed skills declare in their `allowed-tools`
# frontmatter (`blast/skills/{blast,lead,blast-create-fleet}/SKILL.md`): keep this in
# sync so an agent never hits a permission prompt for a command a skill advertises.
# Both forms — the `blast` entry point and `uv run blast` in-repo — are granted.
# Keep each entry scoped to a command group; no bare `blast:*` catch-all.
_BLAST_GROUPS = (
    "bb",          # board reads and writes (the `/blast` and `lead` core)
    "set",         # project/task settings
    "mem query",   # long-term memory reads
    "project",     # project ls/show/init (the `/blast` skill declares the whole group)
    "room",        # project meetings (`blast room`)
    "setup",       # `/blast` discovers `blast setup claude` / `autocompletion`
    "guide",       # `lead` prints the CLI guide
)
# Non-blast grants the skills declare: `lead` drives the merge through git.
_EXTRA = (
    "Bash(git:*)",
    "Bash(uv run pytest:*)",  # historical self-verify grant; kept (additive setup)
)
ALLOW = [
    *(f"Bash({pre}blast {g}:*)" for g in _BLAST_GROUPS for pre in ("", "uv run ")),
    *_EXTRA,
]


def _is_blast_hook(h: Dict[str, Any]) -> bool:
    cmd = str(h.get("command", ""))
    return "blast" in cmd and " hook " in cmd


def _strip_blast_hooks(settings: Dict[str, Any]) -> None:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event in list(hooks.keys()):
        groups = hooks.get(event)
        if isinstance(groups, list):
            for g in groups:
                if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                    g["hooks"] = [h for h in g["hooks"] if not _is_blast_hook(h)]
            groups[:] = [g for g in groups if isinstance(g, dict) and g.get("hooks")]
            if not groups:
                hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks", None)


def merge_settings(settings: Dict[str, Any], exe: Optional[str] = None) -> Dict[str, Any]:
    perms = settings.setdefault("permissions", {})
    allow: List[str] = perms.setdefault("allow", [])
    for rule in ALLOW:
        if rule not in allow:
            allow.append(rule)
    _strip_blast_hooks(settings)
    return settings


def unmerge_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Remove Blast permissions and any legacy Blast hooks from ``settings``."""
    perms = settings.get("permissions")
    if isinstance(perms, dict) and isinstance(perms.get("allow"), list):
        perms["allow"] = [r for r in perms["allow"] if r not in ALLOW]
    _strip_blast_hooks(settings)
    return settings


def project_root(start: Optional[Path] = None) -> Path:
    """$CLAUDE_PROJECT_DIR, else the enclosing git work tree, else the start dir (cwd)."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return find_project_root(start)


def _base_dir(project_dir: Optional[str] = None, user: bool = False) -> Path:
    if user:
        return Path.home() / ".claude"
    root = Path(project_dir).expanduser().resolve() if project_dir else project_root()
    return root / ".claude"


def setup_claude(project_dir: Optional[str] = None, user: bool = False,
                 blast_home: Optional[str] = None, project: Optional[str] = None,
                 skill: bool = True, exe: Optional[str] = None) -> List[str]:
    base = _base_dir(project_dir, user)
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
        legacy_dir = base / "skills" / LEGACY_SKILL_NAME
        if legacy_dir.exists():
            shutil.rmtree(legacy_dir, ignore_errors=True)
        for name in SKILLS:
            src = SKILL_SRC.parent.parent / name / "SKILL.md"
            dest = base / "skills" / name / "SKILL.md"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.resolve() != src.resolve():
                shutil.copyfile(src, dest)
            lines.append(f"skill    {dest}  (/{name})")
        settings_path = base / "settings.json"
        save_settings(settings_path, merge_settings(load_settings(settings_path), exe))
        lines.append(f"perms    {settings_path}  blast commands allowed")
    return lines


def uninstall_claude(project_dir: Optional[str] = None, user: bool = False) -> List[str]:
    """Remove `/blast` skill, permissions, legacy hooks, and BLAST_* env from `.claude` (or `~/.claude`)."""
    base = _base_dir(project_dir, user)
    lines: List[str] = []
    for name in (*SKILLS, LEGACY_SKILL_NAME):
        skill_dir = base / "skills" / name
        if skill_dir.exists():
            shutil.rmtree(skill_dir, ignore_errors=True)
            lines.append(f"skill    removed {skill_dir}")
    settings_path = base / "settings.json"
    if settings_path.exists():
        settings = unmerge_settings(load_settings(settings_path))
        if user and isinstance(settings.get("env"), dict):
            for k in ("BLAST_HOME", "BLAST_PROJECT"):
                settings["env"].pop(k, None)
            if not settings["env"]:
                settings.pop("env", None)
        save_settings(settings_path, settings)
        lines.append(f"perms    removed from {settings_path}")
    if not user:
        local_path = base / "settings.local.json"
        if local_path.exists():
            local = load_settings(local_path)
            if isinstance(local.get("env"), dict):
                for k in ("BLAST_HOME", "BLAST_PROJECT"):
                    local["env"].pop(k, None)
                if not local["env"]:
                    local.pop("env", None)
                save_settings(local_path, local)
                lines.append(f"env      removed BLAST_* from {local_path}")
    if not lines:
        lines.append(f"off      nothing installed in {base}")
    return lines


def status_claude(project_dir: Optional[str] = None, user: bool = False,
                  blast_home: Optional[str] = None, project: Optional[str] = None) -> List[str]:
    """Human-readable status of `/blast` skill, permissions, environment, and LTM capture."""
    base = _base_dir(project_dir, user)
    user_base = Path.home() / ".claude"
    skill_path = base / "skills" / SKILL_NAME / "SKILL.md"
    user_skill_path = user_base / "skills" / SKILL_NAME / "SKILL.md"
    if skill_path.is_file():
        skill_state = f"enabled  ({skill_path})"
    elif not user and user_skill_path.is_file():
        skill_state = f"enabled  ({user_skill_path}, user-level)"
    else:
        flag = " --user" if user else ""
        skill_state = f"disabled (run `blast setup claude{flag}` to install /blast)"

    settings_path = base / "settings.json"
    settings = load_settings(settings_path) if settings_path.is_file() else {}
    allow = (settings.get("permissions") or {}).get("allow") or []
    has_perms = any(r in allow for r in ALLOW)
    perms_state = f"enabled  ({settings_path})" if has_perms else "disabled"

    local_path = base / ("settings.json" if user else "settings.local.json")
    local_env = (load_settings(local_path).get("env") or {}) if local_path.is_file() else {}
    env_pairs = [f"{k}={local_env[k]}" for k in ("BLAST_HOME", "BLAST_PROJECT") if k in local_env]
    env_state = " ".join(env_pairs) if env_pairs else "not pinned (uses default ~/.blast and cwd project)"

    session_id = os.environ.get("BLAST_SESSION_ID")
    ltm_state = f"active   (session {session_id})" if session_id else "inactive (run `blast wrap -- claude` to capture turns for LTM)"

    return [
        f"project  {project or 'none'} ({blast_home or '~/.blast'})",
        f"/blast   {skill_state}",
        f"perms    {perms_state}",
        f"env      {env_state}",
        f"ltm      {ltm_state}",
    ]
