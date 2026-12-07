"""Role skill sets: the harness's own Claude skills, one set per role.

    built-in            <fleet>/roles/_shared/skills/<name>/SKILL.md (every role), then
                        <fleet>/roles/<role>/skills/<name>/SKILL.md: the role's ``skill_dirs`` (``RoleDef``;
                        a role extending another lists the base's directories first, a later one wins by name)
    project shared      $BLAST_HOME/projects/<ID>/skills/_shared/<name>/SKILL.md
    project override    $BLAST_HOME/projects/<ID>/skills/<role>/<name>/SKILL.md

Each run merges the directories into one plugin directory (a project skill replaces the built-in one of the
same directory name as a whole) under the run dir, named by a digest of its content, so concurrent
runs never see a half-written or changed plugin. The skills show up as ``blast:<name>``.

Every other skill is switched off (``skill_settings``): Claude Code's bundled ones and the
repository's own ``.claude/skills`` / ``.claude/commands``, which ``--setting-sources project`` loads.

A skill is text only: frontmatter that grants tools or runs hooks is refused (``SkillError``).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml

PLUGIN_NAME = "blast"
SKILL_FILE = "SKILL.md"
# Bundled skills that stay listed under ``disableBundledSkills`` (claude 2.1.334).
RESIDUAL_BUNDLED = ("design", "doctor", "plugin-authoring")
# Frontmatter keys, compared without case, "-" and "_".
FORBIDDEN_KEYS = ("allowedtools", "hooks")


class SkillError(ValueError):
    """A role skill the harness refuses to load."""


def _frontmatter(path: Path) -> Dict[str, Any]:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if not lines or lines[0].rstrip() != "---":
        raise SkillError(f"{path}: a skill starts with YAML frontmatter")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), None)
    if end is None:
        raise SkillError(f"{path}: unterminated frontmatter")
    try:
        data = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as e:
        raise SkillError(f"{path}: bad frontmatter: {e}") from e
    if not isinstance(data, dict):
        raise SkillError(f"{path}: frontmatter is not a mapping")
    return data


def _check(path: Path) -> None:
    bad = [k for k in _frontmatter(path) if str(k).lower().replace("-", "").replace("_", "") in FORBIDDEN_KEYS]
    if bad:
        raise SkillError(f"{path}: frontmatter key(s) {', '.join(map(str, bad))} are not allowed in a role skill")


def role_skills(home: Path, project: str, role: str, skill_dirs: Iterable[str] = ()) -> Dict[str, Path]:
    """name -> skill directory of ``role``: the ``skill_dirs`` in order, replaced or extended by the project's."""
    if not role or Path(role).name != role or role in (".", "..", "_shared"):
        return {}
    found: Dict[str, Path] = {}
    proj = Path(home) / "projects" / project / "skills"
    for root in (*(Path(d) for d in skill_dirs), proj / "_shared", proj / role):
        if root.is_dir():
            found.update({d.name: d for d in sorted(root.iterdir()) if (d / SKILL_FILE).is_file()})
    return found


def _files(skills: Dict[str, Path]) -> List[Tuple[str, Path]]:
    return [(f"{name}/{f.relative_to(d).as_posix()}", f)
            for name, d in sorted(skills.items()) for f in sorted(d.rglob("*")) if f.is_file()]


def role_plugin(home: Path, project: str, task: str, role: str,
                skill_dirs: Iterable[str] = ()) -> Optional[Path]:
    """The merged plugin directory of one run's ``--plugin-dir``, or None when the role has no skill.
    It is written only when ``home`` exists (a real run); the path depends on the skills alone."""
    skills = role_skills(home, project, role, skill_dirs)
    if not skills:
        return None
    digest = hashlib.sha256()
    for name in sorted(skills):
        _check(skills[name] / SKILL_FILE)
    for rel, f in _files(skills):
        data = f.read_bytes()
        digest.update(f"{rel}\0{len(data)}\0".encode() + data)
    parent = Path(home).resolve() / "runs" / project / task / role / "plugin"
    target = parent / digest.hexdigest()[:16]
    if target.is_dir() or not Path(home).is_dir():
        return target
    parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=parent))
    try:
        (tmp / ".claude-plugin").mkdir()
        (tmp / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": PLUGIN_NAME, "version": "0.0.0", "description": f"blast {role} skills"}),
            encoding="utf-8")
        for name, d in skills.items():
            shutil.copytree(d, tmp / "skills" / name)
        try:
            os.rename(tmp, target)
        except OSError:
            if not target.is_dir():  # not a concurrent run that built the same content first
                raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return target


def repo_skill_names(cwd: str) -> Set[str]:
    """The names of the skills and commands in ``.claude`` of ``cwd`` and every directory above it."""
    names: Set[str] = set()
    here = Path(cwd).resolve()
    for d in (here, *here.parents):
        for skill in (d / ".claude" / "skills").glob(f"*/{SKILL_FILE}"):
            names.add(skill.parent.name)
            try:
                name = _frontmatter(skill).get("name")
            except (SkillError, OSError, UnicodeError):
                continue
            if isinstance(name, str) and name:
                names.add(name)
        commands = d / ".claude" / "commands"
        names.update(":".join(c.relative_to(commands).with_suffix("").parts) for c in commands.rglob("*.md"))
    return names


def skill_settings(cwd: str) -> Dict[str, Any]:
    """The ``--settings`` keys that leave only the plugin's skills."""
    off = sorted(set(RESIDUAL_BUNDLED) | repo_skill_names(cwd))
    return {"disableBundledSkills": True, "skillOverrides": {name: "off" for name in off}}


__all__ = ["PLUGIN_NAME", "RESIDUAL_BUNDLED", "SkillError", "repo_skill_names",
           "role_plugin", "role_skills", "skill_settings"]
