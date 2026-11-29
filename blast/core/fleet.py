"""Declarative Fleet and Role plugin definitions and four-layer loader.

A **Role** is one Markdown file with YAML frontmatter (``roles/<name>.md``): metadata
(kind, capabilities, writes, models, limits, structured form fields) plus the role's
prompt instructions body. Blast wraps the body with ``<identity>``, ``WORKER.md``, and
``PROTOCOL.md`` automatically, so authors never duplicate board protocol rules.

A **Fleet** is one directory bundling ``fleet.yaml`` and ``roles/*.md``:

    blast/fleets/coding/                 built-in default fleet
    $BLAST_HOME/fleets/<name>/           user-installed global fleets
    <project_root>/.blast/               repo-local fleet.yaml and/or roles/*.md overrides

Resolution order for a project:
    1. Built-in fleets (``coding`` is the default when ``project.fleet`` is unset)
    2. Global user fleets under ``$BLAST_HOME/fleets/`` (same name overrides built-in)
    3. ``extends`` inheritance chain (cycle-checked)
    4. Repo-local ``<root>/.blast/`` overlays (deepest root last)

Loaded fleets are cached by file path + ``(st_mtime_ns, st_size)`` fingerprints so edits
to ``fleet.yaml`` or ``roles/*.md`` take effect on the next run without restarting the server.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import yaml

from .forms import Field, Template, check_reserved, with_lang
from .items import HUMAN_ROLE, RoleTraits, StepRole, model_allowed

DEFAULT_FLEET = "coding"
BUILTIN_FLEETS_DIR = Path(__file__).resolve().parent.parent / "fleets"
FLEETS_DIR_NAME = "fleets"
LOCAL_OVERLAY_DIR = ".blast"
FLEET_MANIFEST = "fleet.yaml"
ROLES_DIR_NAME = "roles"

ROLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
FLEET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RESERVED_ROLE_NAMES = frozenset({HUMAN_ROLE, "none"})
ROLE_KINDS = ("worker", "director")
CAPABILITY_PRESETS = ("read-only", "workspace-write", "director", "reviewer", "custom")
EFFORT_LEVELS = ("low", "medium", "high")

DEFAULT_READ_MODELS: Tuple[str, ...] = ("haiku", "sonnet", "opus", "codex")
DEFAULT_WRITE_MODELS: Tuple[str, ...] = ("sonnet", "opus")

_KNOWN_ROLE_KEYS = frozenset({
    "name", "extends", "replace", "kind", "can_direct", "plannable", "description", "capabilities",
    "writes", "tools", "allowed", "models", "default_model", "effort", "timeout",
    "max_running", "max_per_cwd", "resume", "resume_within", "directs", "author",
    "form", "prompt_append",
})
_KNOWN_FLEET_KEYS = frozenset({
    "name", "version", "description", "extends", "director", "roles",
    "routing_hints", "replace_routing_hints",
})


class FleetError(ValueError):
    """Invalid fleet manifest, role definition, or fleet reference."""


@dataclass(frozen=True)
class RoleDef:
    """Declarative definition of one agent role, parsed from ``roles/<name>.md``."""
    name: str
    kind: str = "worker"                      # "worker" | "director"
    can_direct: bool = False                  # True for directors and dual roles like chair
    plannable: bool = True                    # False for sub-roles (e.g. discussant) omitted from planner's BLAST_PLAN_ROLES
    description: str = ""
    capabilities: str = "read-only"           # read-only | workspace-write | director | reviewer | custom
    writes: bool = False
    tools: Optional[Tuple[str, ...]] = None
    allowed: Optional[Tuple[str, ...]] = None
    models: Tuple[str, ...] = DEFAULT_READ_MODELS
    default_model: Optional[str] = "sonnet"
    effort: Optional[str] = None
    timeout: float = 900.0
    max_running: int = 2
    max_per_cwd: int = 2
    resume: bool = True
    resume_within: Optional[float] = None
    directs: Optional[str] = None             # "planned" for kind == "director", else None
    author: str = ""
    form_version: int = 1
    form_fields: Tuple[Field, ...] = ()
    prompt: str = ""
    source: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not ROLE_NAME_RE.match(self.name) or self.name in RESERVED_ROLE_NAMES:
            raise FleetError(
                f"invalid role name {self.name!r}: use a-z, 0-9, _ or - starting with a letter "
                f"(reserved: {', '.join(sorted(RESERVED_ROLE_NAMES))})")
        if self.kind not in ROLE_KINDS:
            raise FleetError(f"role {self.name!r}: kind must be one of {', '.join(ROLE_KINDS)}, got {self.kind!r}")
        if self.capabilities not in CAPABILITY_PRESETS:
            raise FleetError(
                f"role {self.name!r}: capabilities must be one of {', '.join(CAPABILITY_PRESETS)}, "
                f"got {self.capabilities!r}")
        if not self.models or not all(isinstance(m, str) and m.strip() for m in self.models):
            raise FleetError(f"role {self.name!r}: models must be a non-empty list of model names")
        if self.default_model is not None and not model_allowed(self.default_model, self.models):
            raise FleetError(
                f"role {self.name!r}: default_model {self.default_model!r} is not allowed by models {list(self.models)!r}")
        if self.effort is not None and self.effort not in EFFORT_LEVELS:
            raise FleetError(f"role {self.name!r}: effort must be one of {', '.join(EFFORT_LEVELS)}, got {self.effort!r}")
        if isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)) or self.timeout <= 0:
            raise FleetError(f"role {self.name!r}: timeout must be a positive number")
        for attr in ("max_running", "max_per_cwd", "form_version"):
            val = getattr(self, attr)
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise FleetError(f"role {self.name!r}: {attr} must be a positive integer")
        if self.resume_within is not None and (
                isinstance(self.resume_within, bool) or not isinstance(self.resume_within, (int, float))
                or self.resume_within < 0):
            raise FleetError(f"role {self.name!r}: resume_within must be a non-negative number")
        if not self.author:
            object.__setattr__(self, "author", f"claude-{self.name}")
        if self.kind == "director":
            if not self.can_direct:
                object.__setattr__(self, "can_direct", True)
            if not self.directs:
                object.__setattr__(self, "directs", "planned")

    @property
    def is_director(self) -> bool:
        return self.kind == "director"

    @property
    def halt_rules(self) -> Dict[str, Tuple[str, ...]]:
        """``{field_name: (halt_val, ...)}`` collected from choice fields carrying ``halt_on``."""
        return {f.name: f.halt_on for f in self.form_fields if f.halt_on}

    def to_template(self) -> Template:
        return Template(self.name, self.form_version, with_lang(self.form_fields))

    def to_step_role(self) -> StepRole:
        return StepRole(models=self.models, writes=self.writes)

    def to_traits(self) -> RoleTraits:
        return RoleTraits(
            directs=self.directs,
            writes=self.writes,
            models=frozenset(self.models) if self.kind == "worker" else None,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "can_direct": self.can_direct,
            "description": self.description,
            "capabilities": self.capabilities,
            "writes": self.writes,
            "models": list(self.models),
            "default_model": self.default_model,
            "effort": self.effort,
            "timeout": self.timeout,
            "max_running": self.max_running,
            "max_per_cwd": self.max_per_cwd,
            "resume": self.resume,
            "resume_within": self.resume_within,
            "author": self.author,
            "form": {
                "id": self.to_template().id,
                "version": self.form_version,
                "fields": [f.to_dict() for f in self.form_fields],
            },
            "halt_rules": {k: list(v) for k, v in self.halt_rules.items()},
            "source": self.source,
        }


@dataclass(frozen=True)
class FleetDef:
    """Resolved fleet of roles, director setting, and planner routing hints."""
    name: str
    version: int = 1
    description: str = ""
    extends: Optional[str] = None
    director: str = "planner"
    roles: Mapping[str, RoleDef] = ()  # type: ignore[assignment]
    routing_hints: str = ""
    sources: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not FLEET_NAME_RE.match(self.name):
            raise FleetError(
                f"invalid fleet name {self.name!r}: use 1-64 chars of a-z 0-9 . _ - starting with a letter or digit")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise FleetError(f"fleet {self.name!r}: version must be a positive integer")
        if not isinstance(self.roles, dict):
            object.__setattr__(self, "roles", dict(self.roles))

    def director_roles(self) -> Tuple[str, ...]:
        """Role names that may direct a task (``kind == 'director'`` or ``can_direct == True``)."""
        out = [name for name, r in self.roles.items() if r.can_direct or r.kind == "director"]
        return tuple(out) if out else ("planner",)

    def worker_roles(self) -> Dict[str, RoleDef]:
        """Roles scheduled as work items (``kind == 'worker'``)."""
        return {name: r for name, r in self.roles.items() if r.kind == "worker"}

    def step_roles(self) -> Dict[str, StepRole]:
        """Worker role -> ``StepRole`` mapping (models and writes)."""
        return {name: r.to_step_role() for name, r in self.roles.items() if r.kind == "worker"}

    def role_traits(self, available: Optional[Iterable[str]] = None) -> Dict[str, RoleTraits]:
        """Role -> ``RoleTraits`` mapping for ``validate_add`` / ``report_item`` / scheduler.

        ``available`` limits worker roles to those named; director roles and ``human`` are always included.
        """
        keep = None if available is None else set(available)
        out: Dict[str, RoleTraits] = {}
        for name, r in self.roles.items():
            if r.kind == "director":
                out[name] = RoleTraits(directs=r.directs or "planned")
            elif keep is None or name in keep:
                out[name] = RoleTraits(writes=r.writes, models=frozenset(r.models))
        out[HUMAN_ROLE] = RoleTraits()
        return out

    def templates(self) -> Dict[str, Template]:
        """Form templates for every role in the fleet plus ``human``."""
        out = {name: r.to_template() for name, r in self.roles.items()}
        out[HUMAN_ROLE] = Template(HUMAN_ROLE, 1, with_lang(()))
        return out

    def model_roles(self) -> Dict[str, Tuple[str, ...]]:
        """Role -> selectable models mapping for settings and dashboard."""
        return {name: r.models for name, r in self.roles.items()}

    def halt_rules(self) -> Dict[str, Tuple[str, ...]]:
        """Merged ``{field_name: (halt_val, ...)}`` across every role in the fleet."""
        merged: Dict[str, List[str]] = {}
        for r in self.roles.values():
            for fname, vals in r.halt_rules.items():
                bucket = merged.setdefault(fname, [])
                for v in vals:
                    if v not in bucket:
                        bucket.append(v)
        return {k: tuple(v) for k, v in merged.items()}

    def role_notes(self) -> Dict[str, str]:
        return {name: r.description for name, r in self.roles.items()}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "extends": self.extends,
            "director": self.director,
            "director_roles": list(self.director_roles()),
            "routing_hints": self.routing_hints,
            "roles": {name: r.to_dict() for name, r in self.roles.items()},
            "sources": list(self.sources),
        }


# -- parsing frontmatter and role/fleet files -------------------------------------------------

_FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def split_frontmatter(text: str, *, source: str = "<memory>") -> Tuple[Dict[str, Any], str]:
    """Split ``---\\nYAML\\n---\\nBODY`` into ``(meta_dict, body_str)``.

    A file without leading ``---`` returns ``({}, text.strip())``.
    """
    m = _FM_RE.match(text)
    if not m:
        if text.startswith("---"):
            raise FleetError(f"{source}: unclosed YAML frontmatter (missing closing '---')")
        return {}, text.strip()
    try:
        loaded = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        raise FleetError(f"{source}: invalid YAML frontmatter: {exc}") from exc
    if loaded is None:
        meta: Dict[str, Any] = {}
    elif isinstance(loaded, dict):
        meta = loaded
    else:
        raise FleetError(f"{source}: YAML frontmatter must be a mapping, got {type(loaded).__name__}")
    body = text[m.end():].strip()
    return meta, body


def _parse_str_tuple(raw: Any, what: str) -> Optional[Tuple[str, ...]]:
    if raw is None:
        return None
    if isinstance(raw, str):
        parts = tuple(p.strip() for p in raw.split(",") if p.strip())
        return parts
    if isinstance(raw, (list, tuple)) and all(isinstance(x, str) and x.strip() for x in raw):
        return tuple(x.strip() for x in raw)
    raise FleetError(f"{what} must be a list of non-empty strings")


def _parse_form(raw: Any, role_name: str, source: str) -> Tuple[int, Tuple[Field, ...]]:
    if raw is None:
        return 1, ()
    version = 1
    if isinstance(raw, list):
        raw_fields = raw
    elif isinstance(raw, dict):
        unknown = sorted(set(raw) - {"version", "fields"})
        if unknown:
            raise FleetError(f"{source}: role {role_name!r}: unknown form keys: {', '.join(unknown)}")
        version = raw.get("version", 1)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise FleetError(f"{source}: role {role_name!r}: form.version must be a positive integer")
        raw_fields = raw.get("fields") or []
    else:
        raise FleetError(f"{source}: role {role_name!r}: form must be a mapping or list of fields")
    if not isinstance(raw_fields, list):
        raise FleetError(f"{source}: role {role_name!r}: form.fields must be a list")
    try:
        check_reserved(raw_fields)
        norm_fields = []
        for rf in raw_fields:
            if isinstance(rf, dict):
                rf = dict(rf)
                for key in ("options", "halt_on"):
                    if isinstance(rf.get(key), (list, tuple)):
                        rf[key] = ["yes" if x is True else "no" if x is False else str(x) for x in rf[key]]
                if isinstance(rf.get("recommended"), bool):
                    rf["recommended"] = "yes" if rf["recommended"] else "no"
            norm_fields.append(rf)
        fields = tuple(Field.from_dict(f) for f in norm_fields)
    except (TypeError, ValueError) as exc:
        raise FleetError(f"{source}: role {role_name!r}: invalid form field: {exc}") from exc
    return version, fields


def parse_role_markdown(text: str, *, default_name: Optional[str] = None,
                        source: str = "<memory>",
                        base: Optional[RoleDef] = None) -> Tuple[RoleDef, Optional[str], bool]:
    """Parse one role Markdown file.

    Returns ``(role_def, extends_role_name, replace_flag)``. When ``base`` is supplied and
    ``replace`` is not True, omitted frontmatter keys inherit from ``base`` and an empty body
    keeps ``base.prompt``.
    """
    meta, body = split_frontmatter(text, source=source)
    unknown = sorted(set(meta) - _KNOWN_ROLE_KEYS)
    if unknown:
        raise FleetError(f"{source}: unknown role metadata keys: {', '.join(unknown)}")

    name = meta.get("name") or default_name
    if not name or not isinstance(name, str):
        raise FleetError(f"{source}: role must specify a 'name' (or be named <role>.md)")

    extends_role = meta.get("extends")
    if extends_role is not None and (not isinstance(extends_role, str) or not extends_role.strip()):
        raise FleetError(f"{source}: role {name!r}: extends must be a non-empty role name")
    do_replace = bool(meta.get("replace", False))
    inherit = None if do_replace else base

    kind = meta["kind"] if "kind" in meta else (inherit.kind if inherit else "worker")
    if kind not in ROLE_KINDS:
        raise FleetError(f"{source}: role {name!r}: kind must be one of {', '.join(ROLE_KINDS)}, got {kind!r}")

    if "capabilities" in meta:
        capabilities = meta["capabilities"]
    elif inherit is not None and "writes" not in meta and "kind" not in meta:
        capabilities = inherit.capabilities
    elif kind == "director":
        capabilities = "director"
    elif meta.get("writes"):
        capabilities = "workspace-write"
    else:
        capabilities = "read-only"

    if "writes" in meta:
        if not isinstance(meta["writes"], bool):
            raise FleetError(f"{source}: role {name!r}: writes must be true or false")
        writes = meta["writes"]
    elif inherit is not None and "capabilities" not in meta:
        writes = inherit.writes
    else:
        writes = capabilities == "workspace-write"

    if "can_direct" in meta:
        if not isinstance(meta["can_direct"], bool):
            raise FleetError(f"{source}: role {name!r}: can_direct must be true or false")
        can_direct = meta["can_direct"]
    elif inherit is not None:
        can_direct = inherit.can_direct or (kind == "director")
    else:
        can_direct = kind == "director"

    if "plannable" in meta:
        if not isinstance(meta["plannable"], bool):
            raise FleetError(f"{source}: role {name!r}: plannable must be true or false")
        plannable = meta["plannable"]
    elif inherit is not None:
        plannable = inherit.plannable
    else:
        plannable = True

    description = str(meta["description"]).strip() if "description" in meta else (inherit.description if inherit else "")
    tools = _parse_str_tuple(meta["tools"], f"{source}: tools") if "tools" in meta else (inherit.tools if inherit else None)
    allowed = _parse_str_tuple(meta["allowed"], f"{source}: allowed") if "allowed" in meta else (inherit.allowed if inherit else None)

    if "models" in meta:
        models = _parse_str_tuple(meta["models"], f"{source}: models") or ()
    elif inherit is not None:
        models = inherit.models
    else:
        models = DEFAULT_WRITE_MODELS if writes else DEFAULT_READ_MODELS

    if "default_model" in meta:
        default_model = meta["default_model"]
    elif inherit is not None and (inherit.default_model is None or model_allowed(inherit.default_model, models)):
        default_model = inherit.default_model
    else:
        default_model = "opus" if kind == "director" else ("sonnet" if "sonnet" in models else models[0])

    effort = meta["effort"] if "effort" in meta else (inherit.effort if inherit else None)
    timeout = float(meta["timeout"]) if "timeout" in meta else (
        inherit.timeout if inherit else (600.0 if kind == "director" else (1800.0 if writes else 900.0)))
    max_running = meta["max_running"] if "max_running" in meta else (
        inherit.max_running if inherit else (1 if (kind == "director" or writes) else 2))
    max_per_cwd = meta["max_per_cwd"] if "max_per_cwd" in meta else (
        inherit.max_per_cwd if inherit else (1 if (kind == "director" or writes) else 2))
    resume = meta["resume"] if "resume" in meta else (inherit.resume if inherit else (not writes))
    if not isinstance(resume, bool):
        raise FleetError(f"{source}: role {name!r}: resume must be true or false")
    resume_within = meta["resume_within"] if "resume_within" in meta else (
        inherit.resume_within if inherit else (3600.0 if kind == "director" else None))
    if resume_within is not None and not isinstance(resume_within, bool):
        resume_within = float(resume_within)

    directs = meta["directs"] if "directs" in meta else (
        ("planned" if kind == "director" else None) if "kind" in meta or inherit is None else inherit.directs)
    author = str(meta["author"]).strip() if "author" in meta and meta["author"] else (
        inherit.author if (inherit is not None and inherit.name == name) else f"claude-{name}")

    if "form" in meta:
        form_version, form_fields = _parse_form(meta["form"], name, source)
    elif inherit is not None:
        form_version, form_fields = inherit.form_version, inherit.form_fields
    else:
        form_version, form_fields = 1, ()

    prompt_append = str(meta.get("prompt_append") or "").strip()
    if body:
        prompt = body
    elif inherit is not None:
        prompt = inherit.prompt
    else:
        prompt = ""
    if prompt_append:
        prompt = f"{prompt}\n\n{prompt_append}".strip() if prompt else prompt_append

    role_def = RoleDef(
        name=name,
        kind=kind,
        can_direct=can_direct,
        plannable=plannable,
        description=description,
        capabilities=capabilities,
        writes=writes,
        tools=tools,
        allowed=allowed,
        models=models,
        default_model=default_model,
        effort=effort,
        timeout=timeout,
        max_running=max_running,
        max_per_cwd=max_per_cwd,
        resume=resume,
        resume_within=resume_within,
        directs=directs,
        author=author,
        form_version=form_version,
        form_fields=form_fields,
        prompt=prompt,
        source=source,
    )
    return role_def, extends_role, do_replace


def _read_fleet_yaml(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise FleetError(f"{path}: invalid fleet.yaml: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise FleetError(f"{path}: fleet.yaml must be a mapping")
    unknown = sorted(set(raw) - _KNOWN_FLEET_KEYS)
    if unknown:
        raise FleetError(f"{path}: unknown fleet.yaml keys: {', '.join(unknown)}")
    return raw


def _read_role_files(directory: Path) -> Dict[str, Tuple[Path, str]]:
    rdir = directory / ROLES_DIR_NAME
    if not rdir.is_dir():
        return {}
    out: Dict[str, Tuple[Path, str]] = {}
    for p in sorted(rdir.glob("*.md")):
        if not p.is_file():
            continue
        out[p.stem] = (p, p.read_text(encoding="utf-8"))
    return out


def _apply_role_files(roles: Dict[str, RoleDef], role_files: Mapping[str, Tuple[Path, str]]) -> Dict[str, RoleDef]:
    """Merge ``role_files`` onto ``roles``, resolving intra-fleet ``extends: <role>`` cleanly."""
    out = dict(roles)
    # First pass: inspect frontmatter for `name` and `extends` so we resolve dependencies in order.
    pending: Dict[str, Tuple[Path, str, Optional[str], bool]] = {}
    for stem, (path, text) in role_files.items():
        meta, _ = split_frontmatter(text, source=str(path))
        name = str(meta.get("name") or stem)
        ext = meta.get("extends")
        do_replace = bool(meta.get("replace", False))
        pending[name] = (path, text, ext if isinstance(ext, str) and ext.strip() else None, do_replace)

    resolving: Set[str] = set()

    def resolve_one(name: str) -> RoleDef:
        if name not in pending:
            if name in out:
                return out[name]
            raise FleetError(f"unknown base role {name!r} in extends")
        if name in resolving:
            raise FleetError(f"role extends cycle involving {name!r}")
        resolving.add(name)
        path, text, ext, do_replace = pending[name]
        base: Optional[RoleDef] = None
        if not do_replace:
            if ext is not None:
                if ext == name:
                    base = roles.get(name)
                else:
                    base = resolve_one(ext)
            elif name in roles:
                base = roles[name]
        role_def, _, _ = parse_role_markdown(text, default_name=path.stem, source=str(path), base=base)
        resolving.remove(name)
        pending.pop(name, None)
        out[role_def.name] = role_def
        return role_def

    for name in list(pending):
        if name in pending:
            resolve_one(name)
    return out


# -- discovery and mtime-fingerprinted cache --------------------------------------------------

def fleet_dirs(home: Optional[Path] = None) -> Dict[str, Path]:
    """Map fleet name -> directory: built-in fleets overlaid by ``$BLAST_HOME/fleets/*``."""
    out: Dict[str, Path] = {}
    for base in (BUILTIN_FLEETS_DIR, (Path(home) / FLEETS_DIR_NAME) if home is not None else None):
        if base is None or not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir() or not FLEET_NAME_RE.match(d.name):
                continue
            if (d / FLEET_MANIFEST).is_file() or (d / ROLES_DIR_NAME).is_dir():
                out[d.name] = d
    return out


def _fingerprint_dirs(dirs: Sequence[Path]) -> Tuple[Tuple[str, int, int], ...]:
    items: List[Tuple[str, int, int]] = []
    for d in dirs:
        manifest = d / FLEET_MANIFEST
        if manifest.is_file():
            st = manifest.stat()
            items.append((str(manifest), st.st_mtime_ns, st.st_size))
        rdir = d / ROLES_DIR_NAME
        if rdir.is_dir():
            for p in sorted(rdir.glob("*.md")):
                if p.is_file():
                    st = p.stat()
                    items.append((str(p), st.st_mtime_ns, st.st_size))
    return tuple(items)


_CACHE_LOCK = threading.Lock()
_FLEET_CACHE: Dict[Tuple[str, str, Tuple[str, ...]], Tuple[Tuple[Tuple[str, int, int], ...], FleetDef]] = {}


def clear_cache() -> None:
    """Clear the in-process fleet cache (useful in tests)."""
    with _CACHE_LOCK:
        _FLEET_CACHE.clear()


def _apply_manifest_and_dir(base: Optional[FleetDef], directory: Path, *,
                            default_name: str, is_overlay: bool = False) -> FleetDef:
    manifest = _read_fleet_yaml(directory / FLEET_MANIFEST)
    role_files = _read_role_files(directory)

    name = str(manifest.get("name") or (base.name if (is_overlay and base) else default_name))
    version = manifest.get("version", base.version if base else 1)
    description = str(manifest["description"]).strip() if "description" in manifest else (base.description if base else "")
    extends = manifest.get("extends") if "extends" in manifest else (base.extends if base else None)
    if extends is not None and not isinstance(extends, str):
        raise FleetError(f"{directory / FLEET_MANIFEST}: extends must be a fleet name")

    roles = _apply_role_files(dict(base.roles) if base else {}, role_files)

    roles_cfg = manifest.get("roles")
    if roles_cfg is not None:
        if not isinstance(roles_cfg, dict):
            raise FleetError(f"{directory / FLEET_MANIFEST}: roles must be a mapping with include/exclude")
        unknown_rc = sorted(set(roles_cfg) - {"include", "exclude"})
        if unknown_rc:
            raise FleetError(f"{directory / FLEET_MANIFEST}: unknown roles keys: {', '.join(unknown_rc)}")
        if "include" in roles_cfg and roles_cfg["include"] is not None:
            inc = _parse_str_tuple(roles_cfg["include"], f"{directory / FLEET_MANIFEST}: roles.include") or ()
            missing = [r for r in inc if r not in roles]
            if missing:
                raise FleetError(f"{directory / FLEET_MANIFEST}: roles.include references unknown roles: {', '.join(missing)}")
            # Preserve include order, keeping any new role files added by overlays unless explicitly excluded
            ordered = {r: roles[r] for r in inc}
            roles = ordered
        if "exclude" in roles_cfg and roles_cfg["exclude"] is not None:
            exc = _parse_str_tuple(roles_cfg["exclude"], f"{directory / FLEET_MANIFEST}: roles.exclude") or ()
            for r in exc:
                roles.pop(r, None)

    if not roles:
        raise FleetError(f"fleet {name!r} has no roles")

    if "director" in manifest and manifest["director"]:
        director = str(manifest["director"]).strip()
    elif base is not None and base.director in roles:
        director = base.director
    else:
        director = next((n for n, r in roles.items() if r.kind == "director" or r.can_direct), next(iter(roles)))

    if director != "none" and director not in roles:
        raise FleetError(f"fleet {name!r}: director {director!r} is not an active role in this fleet")

    hints_raw = str(manifest.get("routing_hints") or "").strip()
    replace_hints = bool(manifest.get("replace_routing_hints", False))
    if replace_hints:
        routing_hints = hints_raw
    elif base and base.routing_hints and hints_raw:
        routing_hints = f"{base.routing_hints}\n\n{hints_raw}"
    else:
        routing_hints = hints_raw or (base.routing_hints if base else "")

    sources = (base.sources if base else ()) + (str(directory),)
    return FleetDef(
        name=name,
        version=version,
        description=description,
        extends=extends,
        director=director,
        roles=roles,
        routing_hints=routing_hints,
        sources=sources,
    )


def _resolve_fleet_chain(name: str, dirs: Mapping[str, Path], stack: Tuple[str, ...] = ()) -> Tuple[FleetDef, List[Path]]:
    if name in stack:
        cycle = " -> ".join((*stack, name))
        raise FleetError(f"fleet extends cycle: {cycle}")
    if name not in dirs:
        known = ", ".join(sorted(dirs)) or "none"
        raise FleetError(f"unknown fleet {name!r} (known: {known})")
    d = dirs[name]
    manifest = _read_fleet_yaml(d / FLEET_MANIFEST)
    parent_name = manifest.get("extends")
    base: Optional[FleetDef] = None
    visited_dirs: List[Path] = []
    if parent_name is not None:
        if not isinstance(parent_name, str) or not parent_name.strip():
            raise FleetError(f"{d / FLEET_MANIFEST}: extends must be a non-empty fleet name")
        base, visited_dirs = _resolve_fleet_chain(parent_name.strip(), dirs, (*stack, name))
    visited_dirs.append(d)
    fleet = _apply_manifest_and_dir(base, d, default_name=name, is_overlay=False)
    return fleet, visited_dirs


def load_fleet(name: str = DEFAULT_FLEET, home: Optional[Path] = None, *,
               overlay_dirs: Sequence[Path] = ()) -> FleetDef:
    """Load and resolve fleet ``name`` from built-in + ``$BLAST_HOME/fleets`` + optional local overlays."""
    home_p = Path(home).expanduser().resolve() if home is not None else None
    dirs = fleet_dirs(home_p)
    overlays = tuple(Path(p).expanduser().resolve() for p in overlay_dirs if Path(p).is_dir())
    cache_key = (name, str(home_p or ""), tuple(str(p) for p in overlays))

    # Candidate directories to fingerprint: all discovered fleet dirs (so parent changes invalidate) + overlays
    fp_dirs = list(dirs.values()) + list(overlays)
    fp = _fingerprint_dirs(fp_dirs)
    with _CACHE_LOCK:
        hit = _FLEET_CACHE.get(cache_key)
        if hit is not None and hit[0] == fp:
            return hit[1]

    fleet, _ = _resolve_fleet_chain(name, dirs)
    for ov in overlays:
        if (ov / FLEET_MANIFEST).is_file() or (ov / ROLES_DIR_NAME).is_dir():
            fleet = _apply_manifest_and_dir(fleet, ov, default_name=fleet.name, is_overlay=True)

    with _CACHE_LOCK:
        _FLEET_CACHE[cache_key] = (fp, fleet)
    return fleet


def builtin_coding_fleet() -> FleetDef:
    """The built-in ``coding`` fleet loaded directly from ``blast/fleets/coding/``."""
    return load_fleet(DEFAULT_FLEET, None)


def list_fleets(home: Optional[Path] = None) -> List[FleetDef]:
    """Every valid fleet discoverable in built-in + ``$BLAST_HOME/fleets/``."""
    dirs = fleet_dirs(home)
    out: List[FleetDef] = []
    for name in sorted(dirs):
        out.append(load_fleet(name, home))
    return out


def project_overlay_dirs(roots: Sequence[str]) -> List[Path]:
    """Existing ``<root>/.blast`` overlay directories ordered shallowest -> deepest so deeper roots win."""
    found: List[Path] = []
    for r in sorted((Path(x).expanduser().resolve() for x in (roots or ())), key=lambda p: (len(p.parts), str(p))):
        cand = r / LOCAL_OVERLAY_DIR
        if cand.is_dir() and ((cand / FLEET_MANIFEST).is_file() or (cand / ROLES_DIR_NAME).is_dir()):
            found.append(cand)
    return found


def load_project_fleet(home: Optional[Path] = None, project_id: Optional[str] = None, *,
                       project: Any = None) -> FleetDef:
    """Resolve the active ``FleetDef`` for a project (falling back to built-in ``coding`` when unbound)."""
    if project is None and home is not None and project_id:
        from .projects import ProjectError, load_project
        try:
            project = load_project(Path(home), project_id)
        except (ProjectError, OSError, ValueError):
            project = None
    fleet_name = (getattr(project, "fleet", None) or DEFAULT_FLEET) if project is not None else DEFAULT_FLEET
    overlays = project_overlay_dirs(getattr(project, "roots", ()) or ()) if project is not None else []
    # Allow a repo-local .blast/fleet.yaml to declare `extends: <other>` even when project.fleet is unset
    if project is not None and not getattr(project, "fleet", None) and overlays:
        for ov in reversed(overlays):
            m = _read_fleet_yaml(ov / FLEET_MANIFEST)
            if isinstance(m.get("extends"), str) and m["extends"].strip():
                fleet_name = m["extends"].strip()
                break
    return load_fleet(fleet_name, home, overlay_dirs=overlays)


def all_known_roles(home: Optional[Path] = None) -> Dict[str, RoleDef]:
    """All roles across built-in fleets, ``$BLAST_HOME/fleets/*``, and registered projects' overlays.

    Used by global configuration (``core/config.py``) so ``$BLAST_HOME/settings.json`` accepts
    per-role overrides for any installed or project-defined role.
    """
    out: Dict[str, RoleDef] = dict(builtin_coding_fleet().roles)
    if home is None:
        return out
    home_p = Path(home)
    for name in sorted(fleet_dirs(home_p)):
        try:
            f = load_fleet(name, home_p)
            for rname, rdef in f.roles.items():
                out.setdefault(rname, rdef)
        except (FleetError, OSError, ValueError):
            continue
    from .projects import list_projects
    for proj in list_projects(home_p):
        try:
            f = load_project_fleet(home_p, project=proj)
            for rname, rdef in f.roles.items():
                out.setdefault(rname, rdef)
        except (FleetError, OSError, ValueError):
            continue
    return out


__all__ = [
    "BUILTIN_FLEETS_DIR",
    "CAPABILITY_PRESETS",
    "DEFAULT_FLEET",
    "DEFAULT_READ_MODELS",
    "DEFAULT_WRITE_MODELS",
    "FLEETS_DIR_NAME",
    "FLEET_MANIFEST",
    "FLEET_NAME_RE",
    "FleetDef",
    "FleetError",
    "LOCAL_OVERLAY_DIR",
    "RESERVED_ROLE_NAMES",
    "ROLES_DIR_NAME",
    "ROLE_KINDS",
    "ROLE_NAME_RE",
    "RoleDef",
    "all_known_roles",
    "builtin_coding_fleet",
    "clear_cache",
    "fleet_dirs",
    "list_fleets",
    "load_fleet",
    "load_project_fleet",
    "parse_role_markdown",
    "project_overlay_dirs",
    "split_frontmatter",
]
