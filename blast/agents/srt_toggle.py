"""The Settings page's SRT column: what each role may isolate, and the one line of the project's ``.blast``
role file that says so. The role file stays the only declaration; nothing else is stored."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..setup import config
from ..setup.fleet import (LOCAL_OVERLAY_DIR, ROLES_DIR_NAME, ROLE_FILE_NAME, FleetError, load_fleet,
                          load_project_fleet, project_overlay_dirs)
from ..setup.projects import Project
from ..policy.runtime_sandbox import load_runtime_sandbox, model_refusal, runtime_name_for, srt_refusal
from .model_catalog import project_claude_proxy, project_model_catalog, resolve_srt_model

_LINE = re.compile(r"^isolation[ \t]*:.*(?:\n|\Z)", re.M)


def _global_models(home: Path, roles) -> Dict[str, Optional[str]]:
    values = config.values(config.read_config(home), home=home)
    return {name: values.get(f"roles.{name}.model") or role.default_model for name, role in roles.items()}


def _declarable(home: Path, fleet: Any) -> set:
    """Roles a project may isolate: the reviewer, and every role it overrides rather than defines.

    ``fleet`` is the project's resolved fleet; its ``extends`` names the base fleet that defines those roles.
    Use that, not ``fleet.name`` — a project fleet is named after the project and isn't globally registered,
    so loading it by name would raise ``unknown fleet``."""
    base_name = fleet.extends or fleet.name
    return {"reviewer", *load_fleet(base_name, home).roles}


def srt_view(home: Path, project: Project) -> Dict[str, Any]:
    """role -> ``enabled``, ``reason`` (why it can never be declared), ``default_model`` (what runs without a
    project override) and ``runtimes`` (runtime -> why the role cannot run SRT on it, or None)."""
    fleet = load_project_fleet(home, project=project)
    declarable = _declarable(home, fleet)
    defaults = _global_models(home, fleet.roles)
    out: Dict[str, Any] = {}
    for name, role in fleet.roles.items():
        runtimes = {rt: srt_refusal(role, rt) for rt in load_runtime_sandbox() if rt != "external"}
        allowed_rts = {runtime_name_for(m) for m in role.models}
        usable_rts = {rt: runtimes[rt] for rt in allowed_rts if rt in runtimes}
        reason = None
        if not project.roots:
            reason = "the project has no repository root"
        elif name not in declarable:
            reason = "only the reviewer or an override of a fleet role may declare SRT"
        elif not usable_rts or all(usable_rts.values()):
            reason = next(iter(usable_rts.values()), None) or runtimes.get("codex") or runtimes["claude"]
        srt_runtimes = [] if reason else sorted(rt for rt, err in usable_rts.items() if err is None)
        out[name] = {"enabled": role.isolation == "srt", "reason": reason,
                     "default_model": defaults[name], "runtimes": runtimes,
                     "srt_runtimes": srt_runtimes}
    return {"roles": out, "catalog": project_model_catalog(home, project)}


def _role_file(project: Project, role: str) -> Path:
    """The role file to edit: the winning overlay's existing one, else a new one in the deepest overlay."""
    overlays = project_overlay_dirs(project.roots)
    for overlay in reversed(overlays):
        roles = overlay / ROLES_DIR_NAME
        for path in (roles / role / ROLE_FILE_NAME, roles / f"{role}.yaml", roles / f"{role}.md"):
            if path.is_file():
                return path
    deepest = max((Path(r).expanduser().resolve() for r in project.roots), key=lambda p: (len(p.parts), str(p)))
    return (overlays[-1] if overlays else deepest / LOCAL_OVERLAY_DIR) / ROLES_DIR_NAME / role / ROLE_FILE_NAME


def _stub(role: str) -> str:
    return f"schema: role.blast/v1\nname: {role}\n"


def _with_isolation(text: str, value: Optional[str], markdown: bool) -> str:
    """``text`` with its top-level ``isolation`` line set to ``value`` (None: removed); all else is kept."""
    line = f"isolation: {value}\n" if value else ""
    head, tail = text, ""
    if markdown:
        match = re.match(r"(---\n.*?\n)(---[ \t]*(?:\n.*)?\Z)", text, re.S)
        if match is None:
            raise ValueError("the role file has no frontmatter to edit")
        head, tail = match.group(1), match.group(2)
    if _LINE.search(head):
        return _LINE.sub(line, head, count=1) + tail
    if head and not head.endswith("\n"):
        head += "\n"
    return head + line + tail


def apply_srt(home: Path, project: Project, changes: Mapping[str, Any],
              models: Mapping[str, Optional[str]]) -> List[Tuple[Path, Optional[str]]]:
    """Declare or withdraw SRT for ``changes`` (role -> bool), checked against the model each role would
    run with ``models`` (the project overrides being saved). Returns what ``restore`` undoes; a refused
    change raises ``ValueError`` with no file changed."""
    if not isinstance(changes, Mapping) or not all(isinstance(v, bool) for v in changes.values()):
        raise ValueError("srt must map roles to true or false")
    view = srt_view(home, project)["roles"]
    overrides = {**project.models, **models}
    has_proxy = project_claude_proxy(project.env) is not None
    for role, enable in changes.items():
        if role not in view:
            raise ValueError(f"unknown role {role!r}")
        if not project.roots:
            raise ValueError("the project has no repository root to hold .blast")
        if enable:
            model = overrides.get(role) or view[role]["default_model"]
            resolved = resolve_srt_model(model, project.env)
            refusal = (view[role]["reason"]
                       or view[role]["runtimes"].get(runtime_name_for(resolved or model))
                       or model_refusal(model, resolved=resolved, has_proxy=has_proxy))
            if refusal:
                raise ValueError(f"role {role!r} cannot use SRT with model {model!r}: {refusal}")
    undo: List[Tuple[Path, Optional[str]]] = []
    try:
        for role, enable in changes.items():
            path = _role_file(project, role)
            before = path.read_text(encoding="utf-8") if path.is_file() else None
            undo.append((path, before))
            _write(path, before, role, "srt" if enable else None)
            if not enable and load_project_fleet(home, project=project).roles[role].isolation == "srt":
                _write(path, path.read_text(encoding="utf-8") if path.is_file() else None, role, "none")
        load_project_fleet(home, project=project)  # the result must still load
    except (OSError, FleetError, ValueError) as exc:
        restore(undo)
        raise ValueError(str(exc)) from exc
    return undo


def _write(path: Path, before: Optional[str], role: str, value: Optional[str]) -> None:
    if before is None and value is None:
        return
    text = _with_isolation(before if before is not None else _stub(role), value, path.suffix == ".md")
    if text == _stub(role):  # nothing left to override
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def restore(undo: List[Tuple[Path, Optional[str]]]) -> None:
    for path, before in reversed(undo):
        if before is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(before, encoding="utf-8")
