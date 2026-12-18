"""Declarative Fleet and Role plugin definitions and four-layer loader.

A **Role** is a self-contained directory ``roles/<name>/`` holding ``role.yaml``, its prompt (``prompt.md``,
named by ``prompt.path``) and its skills (``skills/<skill>/SKILL.md``, listed in ``RoleDef.skill_dirs``).
The older flat layouts still load: ``roles/<name>.yaml`` + a prompt file, or a Markdown file with YAML
frontmatter and a prompt body (``roles/<name>.md``). One role in two layouts is a ``FleetError``;
other directories under ``roles/`` are not roles. ``roles/_shared/skills/<skill>/SKILL.md`` is shared:
it is listed first in ``skill_dirs`` of every ``role.yaml`` role of the fleet.
Blast wraps role instructions with ``<identity>``, ``WORKER.md``, and ``PROTOCOL.md``
automatically, so authors never duplicate board protocol rules.

A **Fleet** is one directory bundling ``fleet.yaml`` and ``roles/<role>/role.yaml`` (or ``roles/*.yaml`` / ``roles/*.md``):

    blast/fleets/coding/                 built-in default fleet
    $BLAST_HOME/fleets/<name>/           user-installed global fleets
    <project_root>/.blast/               repo-local fleet.yaml and/or role overrides

Resolution order for a project:
    1. Built-in fleets (``coding`` is the default when ``project.fleet`` is unset)
    2. Global user fleets under ``$BLAST_HOME/fleets/`` (same name overrides built-in)
    3. ``extends`` inheritance chain (cycle-checked)
    4. Repo-local ``<root>/.blast/`` overlays (deepest root last)

Loaded fleets are cached by file path + ``(st_mtime_ns, st_size)`` fingerprints so edits
to fleet, role, referenced prompt, or role skill files take effect on the next run without restarting the server.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import yaml
from jsonschema import Draft202012Validator

from .forms import Field, Template, check_reserved, grouped_fields, merge_shared_fields
from .items import HUMAN_ROLE, RoleTraits, model_allowed

DEFAULT_FLEET = "coding"
BUILTIN_FLEETS_DIR = Path(__file__).resolve().parent.parent / "fleets"
FLEETS_DIR_NAME = "fleets"
LOCAL_OVERLAY_DIR = ".blast"
FLEET_MANIFEST = "fleet.yaml"
ROLES_DIR_NAME = "roles"
ROLE_FILE_NAME = "role.yaml"
SKILLS_DIR_NAME = "skills"

ROLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
FLEET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RESERVED_ROLE_NAMES = frozenset({HUMAN_ROLE, "none"})
ROLE_KINDS = ("worker", "director")
CAPABILITY_PRESETS = ("read-only", "workspace-write", "director", "reviewer", "custom")
EFFORT_LEVELS = ("low", "medium", "high")
ISOLATIONS = ("none", "srt")
PROFILES_DIR_NAME = "profiles"
BUILTIN_PROFILES_DIR = Path(__file__).resolve().parent.parent / PROFILES_DIR_NAME
PROFILE_FIELDS = ("workspace", "scratch", "shell", "network", "board_ops")
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Profile:
    """One permission profile, as its ``profiles/<name>.yaml`` declares it."""
    name: str
    workspace: str                       # ro | rw
    scratch: bool
    shell: bool
    network: Optional[Tuple[str, ...]]   # None inherits the runtime's networking, () is offline
    board_ops: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "workspace": self.workspace, "scratch": self.scratch, "shell": self.shell,
                "network": None if self.network is None else list(self.network), "board_ops": list(self.board_ops)}


def _profile_from_mapping(name: str, raw: Any, where: str) -> Profile:
    if not isinstance(raw, Mapping):
        raise FleetError(f"{where}: a profile must be a mapping of {', '.join(PROFILE_FIELDS)}")
    missing = [f for f in PROFILE_FIELDS if f not in raw]
    unknown = sorted(str(k) for k in raw if k not in PROFILE_FIELDS and k != "name")
    if missing or unknown:
        raise FleetError(f"{where}: profile fields must be exactly {', '.join(PROFILE_FIELDS)}"
                         + (f"; missing {', '.join(missing)}" if missing else "")
                         + (f"; unknown {', '.join(unknown)}" if unknown else ""))
    if raw["workspace"] not in ("ro", "rw"):
        raise FleetError(f"{where}: workspace must be ro or rw, got {raw['workspace']!r}")
    for key in ("scratch", "shell"):
        if not isinstance(raw[key], bool):
            raise FleetError(f"{where}: {key} must be true or false")
    net = raw["network"]
    if net is not None and not (isinstance(net, list) and all(isinstance(v, str) for v in net)):
        raise FleetError(f"{where}: network must be null or a list of destination classes")
    ops = raw["board_ops"]
    if not (isinstance(ops, list) and all(isinstance(v, str) for v in ops)):
        raise FleetError(f"{where}: board_ops must be a list of board verbs")
    return Profile(name, raw["workspace"], raw["scratch"], raw["shell"],
                   None if net is None else tuple(net), tuple(ops))


def _read_profile(path: Path) -> Profile:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise FleetError(f"{path}: invalid profile YAML: {exc}") from exc
    return _profile_from_mapping(path.stem, raw, str(path))


def profile_names(dirs: Sequence[Path] = ()) -> List[str]:
    names: List[str] = []
    for d in (*dirs, BUILTIN_PROFILES_DIR):
        if d.is_dir():
            names += [p.stem for p in sorted(d.glob("*.yaml")) if p.stem not in names]
    return names


def load_profile(name: str, dirs: Sequence[Path] = ()) -> Profile:
    """The profile ``name``: a project or fleet ``profiles/`` directory of ``dirs`` first, then the package's."""
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        for d in (*dirs, BUILTIN_PROFILES_DIR):
            path = d / f"{name}.yaml"
            if path.is_file():
                return _read_profile(path)
    raise FleetError(f"unknown profile {name!r} (known: {', '.join(profile_names(dirs))})")


def profile_capabilities(profile: Profile) -> str:
    """The capabilities label a profile stands for (``RoleDef.capabilities``, ``SandboxPolicy.profile``)."""
    if profile.name in CAPABILITY_PRESETS:  # an old preset's own name is its label
        return profile.name
    if "commit" in profile.board_ops:
        return "director"
    if profile.workspace == "rw":
        return "workspace-write"
    if not profile.shell and "ask" not in profile.board_ops:
        return "reviewer"
    return "read-only"


def legacy_profile(capabilities: str, writes: bool) -> Profile:
    """The profile that the old ``capabilities`` + ``writes`` pair stands for."""
    base = load_profile(capabilities)
    director = capabilities == "director"
    ops = tuple(op for op in base.board_ops if op != "test run")
    if writes and not director and capabilities == "workspace-write":
        ops += ("test run",)
    return replace(base, name=capabilities, workspace="rw" if writes and not director else "ro", board_ops=ops)


# SandboxPolicy fields an inline ``sandbox:`` block may narrow.
SANDBOX_NARROWING = ("workspace_read", "workspace_write", "general_shell", "scratch_write", "code_tool",
                     "network", "board_ops", "memory_ops")

DEFAULT_READ_MODELS: Tuple[str, ...] = ("haiku", "sonnet", "opus", "codex")
DEFAULT_WRITE_MODELS: Tuple[str, ...] = ("sonnet", "opus")

_KNOWN_ROLE_KEYS = frozenset({
    "name", "extends", "replace", "kind", "can_direct", "plannable", "description", "capabilities",
    "writes", "tools", "allowed", "models", "default_model", "effort", "timeout",
    "max_running", "max_per_cwd", "warm_start", "resume", "resume_within", "directs", "author",
    "form", "yields_to", "profile", "sandbox", "isolation", "freeze_diff", "label", "verdict_field", "extra_instructions",
})
_KNOWN_FLEET_KEYS = frozenset({
    "schema", "name", "version", "description", "extends", "director", "roles",
    "schema_version", "shared_fields", "close_mode",
})

_SCHEMA_FILES = {
    "fleet.blast/v1": "fleet.blast-v1.schema.json",
    "role.blast/v1": "role.blast-v1.schema.json",
}


class FleetError(ValueError):
    """Invalid fleet manifest, role definition, or fleet reference."""


@dataclass(frozen=True)
class RoleDef:
    """Resolved definition of one agent role."""
    name: str
    kind: str = "worker"                      # "worker" | "director"
    can_direct: bool = False                  # True for directors and dual roles like chair
    plannable: bool = True                    # False for sub-roles (e.g. discussant) omitted from planner's BLAST_PLAN_ROLES
    description: str = ""
    capabilities: str = "read-only"           # read-only | workspace-write | director | reviewer | custom
    writes: bool = False
    profile: Optional[str] = None             # a profile file's name; it decides capabilities and writes
    profile_spec: Optional[Profile] = None    # that profile's content; None: built from capabilities and writes
    sandbox: Tuple[Tuple[str, Any], ...] = () # inline narrowing of the profile, (field, value) pairs
    isolation: Optional[str] = None           # None: undeclared; none | srt: declared, apart from the model
    tools: Optional[Tuple[str, ...]] = None
    allowed: Optional[Tuple[str, ...]] = None
    models: Tuple[str, ...] = DEFAULT_READ_MODELS
    default_model: Optional[str] = "sonnet"
    effort: Optional[str] = None
    timeout: float = 900.0
    max_running: int = 2
    max_per_cwd: int = 2
    warm_start: bool = True
    resume_within: Optional[float] = None
    directs: Optional[str] = None             # "planned" for kind == "director", else None
    author: str = ""
    freeze_diff: bool = False                 # its recorded diff's files are frozen for the later writers of its container
    label: str = ""                           # display name for a UI; empty: the role name
    verdict_field: str = ""                   # the form field holding its verdict; empty: its first ``halt_on`` field
    form_version: int = 1
    form_fields: Tuple[Field, ...] = ()
    prompt: str = ""
    source: Optional[str] = None
    # the role directories' ``skills/`` folders (absolute), base role's first; see ``blast.agents.skills``
    skill_dirs: Tuple[str, ...] = ()

    # roles its ``yield`` children may have; parsing defaults it to (itself, human). None only for a
    # snapshot pinned before the field: any role, as then
    yields_to: Optional[Tuple[str, ...]] = None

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
        if self.isolation is not None and self.isolation not in ISOLATIONS:
            raise FleetError(f"role {self.name!r}: isolation must be one of {', '.join(ISOLATIONS)}, "
                             f"got {self.isolation!r}")
        if self.profile is not None and self.profile_spec is None:
            load_profile(self.profile)  # raises FleetError for an unknown name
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
    def display_name(self) -> str:
        return self.label or self.name

    @property
    def verdict(self) -> str:
        """The form field that carries the role's verdict (declared, else its first ``halt_on`` field), or ""."""
        return self.verdict_field or next(iter(self.halt_rules), "")

    @property
    def is_director(self) -> bool:
        return self.kind == "director"

    @property
    def halt_rules(self) -> Dict[str, Tuple[str, ...]]:
        """``{field_name: (halt_val, ...)}`` collected from choice fields carrying ``halt_on``."""
        return {f.name: f.halt_on for f in self.form_fields if f.halt_on}

    @property
    def prompt_hash(self) -> str:
        """SHA-256 of the fully resolved prompt text."""
        return hashlib.sha256(self.prompt.encode("utf-8")).hexdigest()

    def to_template(self) -> Template:
        return Template(self.name, self.form_version, self.form_fields)

    def to_traits(self) -> RoleTraits:
        return RoleTraits(
            directs=self.directs,
            writes=self.writes,
            models=frozenset(self.models) if self.kind == "worker" else None,
            yields_to=self.yields_to,
            freeze_diff=self.freeze_diff,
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
            "warm_start": self.warm_start,
            "resume_within": self.resume_within,
            "author": self.author,
            "freeze_diff": self.freeze_diff,
            "label": self.display_name,
            "verdict_field": self.verdict,
            "yields_to": list(self.yields_to) if self.yields_to is not None else None,
            "form": {
                "id": self.to_template().id,
                "version": self.form_version,
                "fields": grouped_fields(self.form_fields),
            },
            "halt_rules": {k: list(v) for k, v in self.halt_rules.items()},
            "source": self.source,
            "skill_dirs": list(self.skill_dirs),
        }


@dataclass(frozen=True)
class FleetDef:
    """Resolved fleet of roles and director settings."""
    name: str
    version: int = 1
    description: str = ""
    extends: Optional[str] = None
    director: str = "planner"
    roles: Mapping[str, RoleDef] = ()  # type: ignore[assignment]
    sources: Tuple[str, ...] = ()
    shared_fields: Tuple[Field, ...] = ()     # appended to every agent role's form, never to ``human``'s
    close_mode: str = "director"              # how a UI closes an open task: "director" (it writes the summary) or "direct"

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not FLEET_NAME_RE.match(self.name):
            raise FleetError(
                f"invalid fleet name {self.name!r}: use 1-64 chars of a-z 0-9 . _ - starting with a letter or digit")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise FleetError(f"fleet {self.name!r}: version must be a positive integer")
        if not isinstance(self.roles, dict):
            object.__setattr__(self, "roles", dict(self.roles))
        for name, template in self.templates().items():
            names = {f.name for f in template.fields}
            for f in template.fields:
                if f.matches is not None and f.matches not in names:
                    raise FleetError(f"fleet {self.name!r}: role {name!r}: field {f.name!r} matches "
                                     f"unknown field {f.matches!r}")
                if f.summary_of is not None and f.summary_of not in names:
                    raise FleetError(f"fleet {self.name!r}: role {name!r}: field {f.name!r} summary_of "
                                     f"unknown field {f.summary_of!r}")

    def director_roles(self) -> Tuple[str, ...]:
        """Role names that may direct a task (``kind == 'director'`` or ``can_direct == True``)."""
        out = [name for name, r in self.roles.items() if r.can_direct or r.kind == "director"]
        return tuple(out) if out else ("planner",)

    def worker_roles(self) -> Dict[str, RoleDef]:
        """Roles scheduled as work items (``kind == 'worker'``)."""
        return {name: r for name, r in self.roles.items() if r.kind == "worker"}

    def role_traits(self, available: Optional[Iterable[str]] = None) -> Dict[str, RoleTraits]:
        """Role -> ``RoleTraits`` mapping for ``validate_add`` / ``report_item`` / scheduler.

        ``available`` limits worker roles to those named; director roles and ``human`` are always included.
        """
        keep = None if available is None else set(available)
        out: Dict[str, RoleTraits] = {}
        for name, r in self.roles.items():
            if r.kind == "director":
                out[name] = RoleTraits(directs=r.directs or "planned", yields_to=r.yields_to)
            elif keep is None or name in keep:
                out[name] = RoleTraits(writes=r.writes, models=frozenset(r.models), yields_to=r.yields_to,
                                       freeze_diff=r.freeze_diff)
        out[HUMAN_ROLE] = RoleTraits()
        return out

    def templates(self) -> Dict[str, Template]:
        """Form templates for every role in the fleet plus ``human``."""
        out = {name: Template(name, r.form_version, merge_shared_fields(r.form_fields, self.shared_fields))
               for name, r in self.roles.items()}
        out[HUMAN_ROLE] = Template(HUMAN_ROLE, 1, ())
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
            "roles": {name: r.to_dict() for name, r in self.roles.items()},
            "sources": list(self.sources),
            "shared_fields": grouped_fields(self.shared_fields),
            "close_mode": self.close_mode,
        }


TASK_FLEET_SNAPSHOT_SCHEMA = "task-fleet.blast/v1"


def _snapshot_role(role: RoleDef) -> Dict[str, Any]:
    out = {
        "name": role.name,
        "kind": role.kind,
        "can_direct": role.can_direct,
        "plannable": role.plannable,
        "description": role.description,
        "capabilities": role.capabilities,
        "writes": role.writes,
        "tools": list(role.tools) if role.tools is not None else None,
        "allowed": list(role.allowed) if role.allowed is not None else None,
        "models": list(role.models),
        "default_model": role.default_model,
        "effort": role.effort,
        "timeout": role.timeout,
        "max_running": role.max_running,
        "max_per_cwd": role.max_per_cwd,
        "warm_start": role.warm_start,
        "resume_within": role.resume_within,
        "directs": role.directs,
        "freeze_diff": role.freeze_diff,
        "author": role.author,
        "form_version": role.form_version,
        "form_fields": [field.to_dict() for field in role.form_fields],
        "prompt": role.prompt,
        "prompt_hash": role.prompt_hash,
        "source": role.source,
        "skill_dirs": list(role.skill_dirs),
    }
    if role.yields_to is not None:  # absent keeps an older snapshot's digest
        out["yields_to"] = list(role.yields_to)
    if role.label:
        out["label"] = role.label
    if role.verdict_field:
        out["verdict_field"] = role.verdict_field
    if role.sandbox:  # the profile itself is resolved into capabilities and writes; these two are extra
        out["sandbox"] = {k: list(v) if isinstance(v, tuple) else v for k, v in role.sandbox}
    if role.isolation is not None:
        out["isolation"] = role.isolation
    # a profile the capabilities and writes cannot rebuild (a project's own file) travels with the snapshot
    if role.profile_spec is not None and role.profile_spec.to_dict() != legacy_profile(
            role.capabilities, role.writes).to_dict() | {"name": role.profile_spec.name}:
        out["profile_spec"] = role.profile_spec.to_dict()
    return out


def make_fleet_snapshot(fleet: FleetDef) -> Dict[str, Any]:
    """Return a JSON-serializable, self-verifying resolved snapshot of ``fleet``."""
    data = {
        "name": fleet.name,
        "version": fleet.version,
        "description": fleet.description,
        "extends": fleet.extends,
        "director": fleet.director,
        "sources": list(fleet.sources),
        "shared_fields": [f.to_dict() for f in fleet.shared_fields],
        "roles": {name: _snapshot_role(role) for name, role in fleet.roles.items()},
    }
    if fleet.close_mode != "director":
        data["close_mode"] = fleet.close_mode
    digest = make_fleet_snapshot_data_digest(data)
    return {"schema": TASK_FLEET_SNAPSHOT_SCHEMA, "digest": digest, "fleet": data}


def _snapshot_warm_start(name: str, value: Mapping[str, Any]) -> bool:
    """``warm_start`` of a snapshot role; snapshots written before the rename hold ``resume``."""
    if "warm_start" in value and "resume" in value:
        raise FleetError(f"task fleet snapshot role {name!r} has both warm_start and resume")
    return value["warm_start"] if "warm_start" in value else value["resume"]


def _snapshot_profile(value: Mapping[str, Any]) -> Optional[Profile]:
    raw = value.get("profile_spec")
    if not raw:
        return None
    return _profile_from_mapping(str(raw.get("name")), raw, f"snapshot role {value.get('name')!r}")


def fleet_from_snapshot(snapshot: Mapping[str, Any]) -> Tuple[FleetDef, str]:
    """Validate and restore a resolved fleet snapshot, returning its fleet and digest."""
    if not isinstance(snapshot, Mapping):
        raise FleetError("task fleet snapshot must be an object")
    if snapshot.get("schema") != TASK_FLEET_SNAPSHOT_SCHEMA:
        raise FleetError(f"unsupported task fleet snapshot schema {snapshot.get('schema')!r}")
    raw = snapshot.get("fleet")
    if not isinstance(raw, dict):
        raise FleetError("task fleet snapshot must contain a fleet object")
    expected = make_fleet_snapshot_data_digest(raw)
    if snapshot.get("digest") != expected:
        raise FleetError("task fleet snapshot digest does not match its contents")
    raw_roles = raw.get("roles")
    if not isinstance(raw_roles, dict):
        raise FleetError("task fleet snapshot roles must be an object")
    roles: Dict[str, RoleDef] = {}
    loaded: Optional[FleetDef] = None  # for a snapshot older than ``skill_dirs``
    for name, value in raw_roles.items():
        if not isinstance(value, dict) or value.get("name") != name:
            raise FleetError(f"task fleet snapshot has an invalid role {name!r}")
        prompt = value.get("prompt")
        if not isinstance(prompt, str) or value.get("prompt_hash") != hashlib.sha256(prompt.encode("utf-8")).hexdigest():
            raise FleetError(f"task fleet snapshot role {name!r} has an invalid prompt hash")
        # Older pinned tasks kept director instructions at fleet level. Verify the
        # original hash above before folding them into the restored role prompt.
        if value.get("kind") == "director" and raw.get("routing_hints"):
            prompt += "\n\n" + raw["routing_hints"]
        form_fields = value.get("form_fields")
        if not isinstance(form_fields, list):
            raise FleetError(f"task fleet snapshot role {name!r} has invalid form fields")
        if "skill_dirs" in value:
            skill_dirs = tuple(value["skill_dirs"]) if isinstance(value["skill_dirs"], list) else ()
        else:
            if loaded is None:
                try:
                    loaded = load_fleet(raw["name"]) if isinstance(raw.get("name"), str) else builtin_coding_fleet()
                except FleetError:
                    loaded = builtin_coding_fleet()
            same = loaded.roles.get(name) or builtin_coding_fleet().roles.get(name)
            skill_dirs = same.skill_dirs if same is not None else ()
        try:
            roles[name] = RoleDef(
                name=name,
                kind=value["kind"],
                can_direct=value["can_direct"],
                plannable=value["plannable"],
                description=value["description"],
                capabilities=value["capabilities"],
                writes=value["writes"],
                profile_spec=_snapshot_profile(value),
                profile=value["profile_spec"]["name"] if value.get("profile_spec") else None,
                tools=tuple(value["tools"]) if value.get("tools") is not None else None,
                allowed=tuple(value["allowed"]) if value.get("allowed") is not None else None,
                models=tuple(value["models"]),
                default_model=value.get("default_model"),
                effort=value.get("effort"),
                timeout=value["timeout"],
                max_running=value["max_running"],
                max_per_cwd=value["max_per_cwd"],
                warm_start=_snapshot_warm_start(name, value),
                resume_within=value.get("resume_within"),
                yields_to=tuple(value["yields_to"]) if value.get("yields_to") is not None else None,
                directs=value.get("directs"),
                freeze_diff=bool(value.get("freeze_diff", False)),
                label=value.get("label", ""),
                verdict_field=value.get("verdict_field", ""),
                author=value["author"],
                form_version=value["form_version"],
                form_fields=tuple(Field.from_dict(field) for field in form_fields),
                prompt=prompt,
                source=value.get("source"),
                skill_dirs=skill_dirs,
                sandbox=_sandbox_pairs(value.get("sandbox")),
                isolation=value.get("isolation"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise FleetError(f"task fleet snapshot role {name!r} is invalid: {exc}") from exc
    try:
        # a snapshot pinned before shared_fields existed: its items may still carry a prefilled ``lang``
        shared = (tuple(Field.from_dict(f) for f in raw["shared_fields"]) if "shared_fields" in raw
                  else (Field("lang", fill="input"),))
        fleet = FleetDef(
            shared_fields=shared,
            name=raw["name"],
            version=raw["version"],
            description=raw["description"],
            extends=raw.get("extends"),
            director=raw["director"],
            roles=roles,
            sources=tuple(raw["sources"]),
            close_mode=raw.get("close_mode", "director"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise FleetError(f"task fleet snapshot is invalid: {exc}") from exc
    return fleet, expected


def make_fleet_snapshot_data_digest(data: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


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
    schema_version = 1
    if isinstance(raw, list):
        raw_fields = raw
    elif isinstance(raw, dict):
        unknown = sorted(set(raw) - {"version", "fields", "schema_version"})
        if unknown:
            raise FleetError(f"{source}: role {role_name!r}: unknown form keys: {', '.join(unknown)}")
        schema_version = raw.get("schema_version", 1)
        if type(schema_version) is not int or schema_version not in (1, 2):
            raise FleetError(f"{source}: unknown form schema version {schema_version}")
        version = raw.get("version", 1)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise FleetError(f"{source}: role {role_name!r}: form.version must be a positive integer")
        raw_fields = raw.get("fields", [])
    else:
        raise FleetError(f"{source}: role {role_name!r}: form must be a mapping or list of fields")
    try:
        raw_fields = _expand_field_groups(raw_fields, f"{source}: role {role_name!r}: form.fields")
    except ValueError as exc:
        raise FleetError(str(exc)) from exc
    try:
        check_reserved(raw_fields)
        norm_fields = []
        for rf in raw_fields:
            if isinstance(rf, dict):
                rf = dict(rf)
                for key in ("options", "halt_on"):
                    if isinstance(rf.get(key), (list, tuple)):
                        if schema_version == 1:
                            rf[key] = ["yes" if x is True else "no" if x is False else str(x) for x in rf[key]]
                        else:
                            rf[key] = ["yes" if x is True else "no" if x is False else x for x in rf[key]]
                if isinstance(rf.get("recommended"), bool):
                    rf["recommended"] = "yes" if rf["recommended"] else "no"
                if isinstance(rf.get("tones"), dict):
                    rf["tones"] = {"yes" if k is True else "no" if k is False else str(k): v
                                   for k, v in rf["tones"].items()}
            norm_fields.append(rf)
        fields = tuple(Field.from_dict(f, schema_version=schema_version) for f in norm_fields)
    except (TypeError, ValueError) as exc:
        raise FleetError(f"{source}: role {role_name!r}: invalid form field: {exc}") from exc
    return version, fields


def _expand_field_groups(raw: Any, where: str) -> List[Any]:
    """Flatten ``fields: {input: [...], output: [...]}`` and assign its category internally."""
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a list or an input/output mapping")
    unknown = sorted(set(raw) - {"input", "output"})
    if unknown:
        raise ValueError(f"{where} has unknown groups: {', '.join(unknown)}")
    fields: List[Any] = []
    for group in ("input", "output"):
        entries = raw.get(group, [])
        if not isinstance(entries, list):
            raise ValueError(f"{where}.{group} must be a list of fields")
        for field in entries:
            if not isinstance(field, dict):
                raise ValueError(f"{where}.{group} entries must be field mappings")
            if "fill" in field:
                raise ValueError(f"{where}.{group}: field {field.get('name')!r} must not define fill")
            fields.append({**field, "fill": group})
    return fields


def _merge_fleet_shared(base: Tuple[Field, ...], raw: Any, source: Path, schema_version: int = 1) -> Tuple[Field, ...]:
    """``base``'s shared fields with a manifest's ``shared_fields`` laid over them by name."""
    if raw is None:
        return base
    try:
        fields = _expand_field_groups(raw, f"{source}: shared_fields")
        if not all(isinstance(f, dict) for f in fields):
            raise ValueError("shared_fields entries must be field mappings")
        check_reserved(fields)
        own = [Field.from_dict(f, schema_version=schema_version) for f in fields]
    except (TypeError, ValueError) as exc:
        raise FleetError(f"{source}: invalid shared field: {exc}") from exc
    by_name = {f.name: f for f in base}
    by_name.update((f.name, f) for f in own)
    return tuple(by_name.values())


@lru_cache(maxsize=None)
def _schema_validator(schema_id: str) -> Draft202012Validator:
    filename = _SCHEMA_FILES.get(schema_id)
    if filename is None:
        raise FleetError(f"unsupported schema {schema_id!r}")
    path = Path(__file__).resolve().parent.parent / "schemas" / filename
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FleetError(f"{path}: cannot load schema {schema_id!r}: {exc}") from exc
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _validate_document_schema(raw: Mapping[str, Any], schema_id: str, source: Path) -> None:
    if schema_id not in _SCHEMA_FILES:
        raise FleetError(f"{source}: unsupported schema {schema_id!r}")
    validator = _schema_validator(schema_id)
    error = next(iter(validator.iter_errors(raw)), None)
    if error is not None:
        location = ".".join(str(part) for part in error.absolute_path) or "<document>"
        raise FleetError(f"{source}: invalid {schema_id} at {location}: {error.message}")


def parse_role_markdown(text: str, *, default_name: Optional[str] = None,
                        source: str = "<memory>",
                        base: Optional[RoleDef] = None,
                        skill_dirs: Tuple[str, ...] = (),
                        project_override: bool = False,
                        profile_dirs: Sequence[Path] = ()) -> Tuple[RoleDef, Optional[str], bool]:
    """Parse one role Markdown file. ``project_override``: a project's ``.blast`` overlay, the only
    source that may declare ``codex-srt`` for a role other than the reviewer.

    Returns ``(role_def, extends_role_name, replace_flag)``. When ``base`` is supplied and
    ``replace`` is not True, omitted frontmatter keys inherit from ``base`` and an empty body
    keeps ``base.prompt``. ``skill_dirs`` are this file's own skill directories, added after the
    inherited ones.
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

    profile = None
    profile_spec: Optional[Profile] = None
    if "profile" in meta:
        profile = meta["profile"]
        if not isinstance(profile, str):
            raise FleetError(f"{source}: role {name!r}: unknown profile {profile!r}")
        try:
            profile_spec = load_profile(profile, profile_dirs)
        except FleetError as exc:
            raise FleetError(f"{source}: role {name!r}: {exc}") from exc
    elif "capabilities" in meta or "writes" in meta:
        _log.warning("role %r (%s): capabilities/writes are deprecated (弃用); declare `profile:` instead",
                     name, source)
    if profile_spec is not None:  # the profile decides; a capabilities or writes beside it must say the same
        capabilities = profile_capabilities(profile_spec)
        profile_writes = profile_spec.workspace == "rw"
        if "capabilities" in meta and meta["capabilities"] != capabilities:
            raise FleetError(f"{source}: role {name!r}: profile {profile!r} is {capabilities!r} but "
                             f"capabilities says {meta['capabilities']!r}")
        if "writes" in meta and meta["writes"] != profile_writes:
            raise FleetError(f"{source}: role {name!r}: profile {profile!r} sets writes {profile_writes} but "
                             f"writes says {meta['writes']!r}")
    elif "capabilities" in meta:
        capabilities = meta["capabilities"]
    elif inherit is not None and "writes" not in meta and "kind" not in meta:
        capabilities = inherit.capabilities
    elif kind == "director":
        capabilities = "director"
    elif meta.get("writes"):
        capabilities = "workspace-write"
    else:
        capabilities = "read-only"

    if "profile" in meta:
        writes = profile_writes
    elif "writes" in meta:
        if not isinstance(meta["writes"], bool):
            raise FleetError(f"{source}: role {name!r}: writes must be true or false")
        writes = meta["writes"]
    elif inherit is not None and "capabilities" not in meta:
        writes = inherit.writes
    else:
        writes = capabilities == "workspace-write"

    if profile_spec is None:
        if (inherit is not None and inherit.profile_spec is not None and "capabilities" not in meta
                and "writes" not in meta and capabilities == inherit.capabilities and writes == inherit.writes):
            profile, profile_spec = inherit.profile, inherit.profile_spec
        else:
            profile_spec = legacy_profile(capabilities, writes)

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
    # codex-srt (and isolation: srt) is the reviewer's, or a project's explicit declaration over a built-in role
    may_isolate = name == "reviewer" or (project_override and base is not None)
    srt_models = [m for m in models if m.partition(":")[0] == "codex-srt"]
    may_models = name == "reviewer" or (project_override and "models" in meta and base is not None)
    if srt_models and not may_models:
        if "models" in meta:  # declared here: refuse; only an inherited list is dropped
            raise FleetError(f"{source}: role {name!r} may not use {srt_models[0]!r}: codex-srt is the "
                             "reviewer's, or a project override's")
        models = tuple(m for m in models if m.partition(":")[0] != "codex-srt")
        srt_models = []
    if "isolation" in meta:
        isolation = meta["isolation"]
        if isolation not in ISOLATIONS:
            raise FleetError(f"{source}: role {name!r}: isolation must be one of {', '.join(ISOLATIONS)}, "
                             f"got {isolation!r}")
        if isolation == "none" and "models" in meta and srt_models:
            raise FleetError(f"{source}: role {name!r}: model {srt_models[0]!r} (codex-srt) conflicts with "
                             "isolation: none")
        if isolation == "srt" and not may_isolate:
            raise FleetError(f"{source}: role {name!r} cannot declare isolation: srt; only the reviewer, or a "
                             "project override, may")
    else:
        isolation = inherit.isolation if inherit else None
        if isolation == "srt" and not may_isolate:
            isolation = None
    if "sandbox" in meta:
        sandbox = _narrowing(meta["sandbox"], profile_spec, name, source)
    else:
        sandbox = inherit.sandbox if inherit and "profile" not in meta else ()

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
    if "resume" in meta and "warm_start" in meta:
        raise FleetError(f"{source}: role {name!r}: set warm_start or its old name resume, not both")
    warm_key = "warm_start" if "warm_start" in meta else "resume"  # ``resume`` is the old name
    warm_start = meta[warm_key] if warm_key in meta else (inherit.warm_start if inherit else (not writes))
    if not isinstance(warm_start, bool):
        raise FleetError(f"{source}: role {name!r}: warm_start must be true or false")
    resume_within = meta["resume_within"] if "resume_within" in meta else (
        inherit.resume_within if inherit else (3600.0 if kind == "director" and name != "planner" else None))
    if resume_within is not None and not isinstance(resume_within, bool):
        resume_within = float(resume_within)

    directs = meta["directs"] if "directs" in meta else (
        ("planned" if kind == "director" else None) if "kind" in meta or inherit is None else inherit.directs)
    author = str(meta["author"]).strip() if "author" in meta and meta["author"] else (
        inherit.author if (inherit is not None and inherit.name == name) else f"claude-{name}")

    freeze_diff = meta["freeze_diff"] if "freeze_diff" in meta else (inherit.freeze_diff if inherit else False)
    if not isinstance(freeze_diff, bool):
        raise FleetError(f"{source}: role {name!r}: freeze_diff must be true or false")

    label = str(meta["label"]).strip() if "label" in meta and meta["label"] else (inherit.label if inherit else "")
    verdict_field = (str(meta["verdict_field"]).strip() if "verdict_field" in meta and meta["verdict_field"]
                     else (inherit.verdict_field if inherit else ""))

    if "yields_to" in meta:
        yields_to = _parse_str_tuple(meta["yields_to"], f"{source}: yields_to") or ()
    elif inherit is not None and inherit.yields_to not in (None, (inherit.name, HUMAN_ROLE)):
        yields_to = inherit.yields_to
    else:
        yields_to = (name, HUMAN_ROLE)

    if "form" in meta:
        form_version, form_fields = _parse_form(meta["form"], name, source)
    elif inherit is not None:
        form_version, form_fields = inherit.form_version, inherit.form_fields
    else:
        form_version, form_fields = 1, ()

    if body:
        prompt = body
    elif inherit is not None:
        prompt = inherit.prompt
    else:
        prompt = ""

    extra = meta.get("extra_instructions", "")
    if not isinstance(extra, str):
        raise FleetError(f"{source}: role {name!r}: extra_instructions must be a string")
    if extra.strip():
        prompt = "\n\n".join(filter(None, (prompt, extra.strip())))

    role_def = RoleDef(
        name=name,
        kind=kind,
        can_direct=can_direct,
        plannable=plannable,
        description=description,
        capabilities=capabilities,
        writes=writes,
        profile=profile,
        profile_spec=profile_spec,
        sandbox=sandbox,
        isolation=isolation,
        tools=tools,
        allowed=allowed,
        models=models,
        default_model=default_model,
        effort=effort,
        timeout=timeout,
        max_running=max_running,
        max_per_cwd=max_per_cwd,
        warm_start=warm_start,
        resume_within=resume_within,
        yields_to=yields_to,
        directs=directs,
        freeze_diff=freeze_diff,
        label=label,
        verdict_field=verdict_field,
        author=author,
        form_version=form_version,
        form_fields=form_fields,
        prompt=prompt,
        source=source,
        skill_dirs=((inherit.skill_dirs if inherit else ()) + tuple(
            d for d in skill_dirs if not inherit or d not in inherit.skill_dirs)),
    )
    return role_def, extends_role, do_replace


def _sandbox_pairs(raw: Any) -> Tuple[Tuple[str, Any], ...]:
    if not raw:
        return ()
    if not isinstance(raw, Mapping):
        raise FleetError("sandbox must be a mapping")
    return tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in raw.items())


def _narrowing(raw: Any, profile: Profile, name: str, source: str):
    """An inline ``sandbox:`` block: SandboxPolicy field names, each one only narrowing the profile's grant."""
    from .sandbox import SandboxPolicy  # sandbox imports this module

    where = f"{source}: role {name!r}: sandbox"
    if not isinstance(raw, Mapping):
        raise FleetError(f"{where} must be a mapping")
    base = SandboxPolicy.from_profile(profile)
    out = []
    for key, value in raw.items():
        if key not in SANDBOX_NARROWING:
            raise FleetError(f"{where}: {key!r} is not a field it may narrow ({', '.join(SANDBOX_NARROWING)})")
        have = getattr(base, key)
        if isinstance(have, bool):
            ok = isinstance(value, bool) and (not value or have)
        elif key == "network":
            ok = value is None or (isinstance(value, list) and all(isinstance(v, str) for v in value)
                                   and (have is None or set(value) <= set(have)))
        else:
            ok = isinstance(value, list) and all(isinstance(v, str) for v in value) and set(value) <= set(have)
        if not ok:
            raise FleetError(f"{where}: {key} {value!r} would widen or misuse the profile's {have!r}")
        out.append((key, tuple(value) if isinstance(value, list) else value))
    return tuple(out)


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
    raw.pop("tiers", None)  # removed key: manifests that still carry it load, and it is ignored
    if "schema" in raw:
        schema_id = raw.get("schema")
        if not isinstance(schema_id, str):
            raise FleetError(f"{path}: schema must be a string")
        _validate_document_schema(raw, schema_id, path)
        return raw
    unknown = sorted(set(raw) - _KNOWN_FLEET_KEYS)
    if unknown:
        raise FleetError(f"{path}: unknown fleet.yaml keys: {', '.join(unknown)}")
    return raw


def _role_stem(path: Path) -> str:
    """The role name a file stands for: ``roles/<role>/role.yaml`` -> the directory, else the file stem."""
    return path.parent.name if path.name == ROLE_FILE_NAME else path.stem


def _read_role_yaml(path: Path, text: str) -> Dict[str, Any]:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise FleetError(f"{path}: invalid role YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise FleetError(f"{path}: role YAML must be a mapping")
    schema_id = raw.get("schema")
    if not isinstance(schema_id, str):
        raise FleetError(f"{path}: schema must be a string")
    _validate_document_schema(raw, schema_id, path)
    name = raw["name"]
    stem = _role_stem(path)
    if name != stem:
        what = "its directory" if path.name == ROLE_FILE_NAME else "its filename"
        raise FleetError(f"{path}: role name {name!r} must match {what} {stem!r}")
    return raw


def _read_role_files(directory: Path) -> Dict[str, Tuple[Path, str]]:
    rdir = directory / ROLES_DIR_NAME
    if not rdir.is_dir():
        return {}
    out: Dict[str, Tuple[Path, str]] = {}
    candidates = [p for suffix in (".md", ".yaml") for p in sorted(rdir.glob(f"*{suffix}")) if p.is_file()]
    # roles/<role>/role.yaml; other directories (``_shared``, ...) are not roles
    candidates += [d / ROLE_FILE_NAME for d in sorted(rdir.iterdir())
                   if d.is_dir() and ROLE_NAME_RE.match(d.name) and (d / ROLE_FILE_NAME).is_file()]
    for p in candidates:
        stem = _role_stem(p)
        if stem in out:
            previous = out[stem][0]
            where = lambda q: f"{q.parent.name}/{q.name}" if q.name == ROLE_FILE_NAME else q.name  # noqa: E731
            raise FleetError(f"{p}: role {stem!r} is defined in both {where(previous)} and {where(p)}")
        out[stem] = (p, p.read_text(encoding="utf-8"))
    return out


def _profile_dirs(path: Path) -> Tuple[Path, ...]:
    """The ``profiles/`` directory beside the ``roles/`` directory that holds the role file ``path``."""
    roles_dir = path.parent.parent if path.name == ROLE_FILE_NAME else path.parent
    return (roles_dir.parent / PROFILES_DIR_NAME,)


def _own_skill_dirs(path: Path) -> Tuple[str, ...]:
    """``roles/_shared/skills`` (every role of the fleet) then ``roles/<role>/skills`` of a role directory's
    ``role.yaml``, each when it exists."""
    if path.name != ROLE_FILE_NAME:
        return ()
    dirs = (path.parent.parent / "_shared" / SKILLS_DIR_NAME, path.parent / SKILLS_DIR_NAME)
    return tuple(str(d.resolve()) for d in dirs if d.is_dir())


def _parse_role_yaml(path: Path, text: str, base: Optional[RoleDef], project_override: bool = False) -> Tuple[RoleDef, Optional[str], bool]:
    raw = _read_role_yaml(path, text)
    prompt_spec = raw.get("prompt")
    if prompt_spec is None:
        if base is None or not base.prompt.strip():
            raise FleetError(f"{path}: role {raw['name']!r} requires prompt.path when no prompt is inherited")
        prompt = ""
    else:
        prompt_path = Path(prompt_spec["path"])
        if prompt_path.is_absolute():
            raise FleetError(f"{path}: role {raw['name']!r}: prompt.path must be relative to the role file")
        target = (path.parent / prompt_path).resolve()
        try:
            prompt = target.read_text(encoding="utf-8")
        except OSError as exc:
            raise FleetError(f"{path}: role {raw['name']!r}: cannot read prompt {prompt_spec['path']!r}: {exc}") from exc
        prompt = prompt.strip()
        if not prompt:
            raise FleetError(f"{path}: role {raw['name']!r}: prompt {prompt_spec['path']!r} is empty")
    meta = {key: value for key, value in raw.items() if key not in {"schema", "prompt"}}
    frontmatter = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
    normalized = f"---\n{frontmatter}---\n{prompt}\n"
    return parse_role_markdown(normalized, default_name=_role_stem(path), source=str(path), base=base,
                               skill_dirs=_own_skill_dirs(path), project_override=project_override,
                               profile_dirs=_profile_dirs(path))


def _apply_role_files(roles: Dict[str, RoleDef], role_files: Mapping[str, Tuple[Path, str]],
                      project_override: bool = False) -> Dict[str, RoleDef]:
    """Merge ``role_files`` onto ``roles``, resolving intra-fleet ``extends: <role>`` cleanly."""
    out = dict(roles)
    # First pass: inspect frontmatter for `name` and `extends` so we resolve dependencies in order.
    pending: Dict[str, Tuple[Path, str, Optional[str], bool]] = {}
    for stem, (path, text) in role_files.items():
        meta = split_frontmatter(text, source=str(path))[0] if path.suffix == ".md" else _read_role_yaml(path, text)
        name = str(meta.get("name") or stem)
        ext = meta.get("extends")
        do_replace = bool(meta.get("replace", False))
        if name in pending:
            previous = pending[name][0]
            raise FleetError(f"{path}: role {name!r} is defined in both {previous.name} and {path.name}")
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
        if path.suffix == ".yaml":
            role_def, _, _ = _parse_role_yaml(path, text, base, project_override)
        else:
            role_def, _, _ = parse_role_markdown(text, default_name=_role_stem(path), source=str(path), base=base,
                                                   project_override=project_override,
                                                   profile_dirs=_profile_dirs(path))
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


@lru_cache(maxsize=128)
def _referenced_prompt_path(role_yaml: str) -> Optional[str]:
    """Cache only the declared path. Its location and file metadata depend on the caller."""
    raw = yaml.safe_load(role_yaml)
    prompt = raw.get("prompt") if isinstance(raw, dict) else None
    path = prompt.get("path") if isinstance(prompt, dict) else None
    return path if isinstance(path, str) else None


def _fingerprint_dirs(dirs: Sequence[Path]) -> Tuple[Tuple[str, int, int], ...]:
    items: List[Tuple[str, int, int]] = []
    for d in dirs:
        manifest = d / FLEET_MANIFEST
        if manifest.is_file():
            st = manifest.stat()
            items.append((str(manifest), st.st_mtime_ns, st.st_size))
        pdir = d / PROFILES_DIR_NAME
        if pdir.is_dir():
            for p in sorted(pdir.glob("*.yaml")):
                st = p.stat()
                items.append((str(p), st.st_mtime_ns, st.st_size))
        rdir = d / ROLES_DIR_NAME
        if rdir.is_dir():
            files = [p for p in (*rdir.glob("*.md"), *rdir.glob("*.yaml")) if p.is_file()]
            for sub in sorted(rdir.iterdir()):
                if sub.is_dir():  # a role directory: role.yaml, its prompt and every skill file
                    files += [p for p in sorted(sub.rglob("*"))
                              if p.is_file() and (p.parent == sub or p.relative_to(sub).parts[0] == SKILLS_DIR_NAME)]
            for p in sorted(files):
                st = p.stat()
                items.append((str(p), st.st_mtime_ns, st.st_size))
                if p.suffix == ".yaml" and (p.parent == rdir or p.name == ROLE_FILE_NAME):
                    try:
                        prompt_path = _referenced_prompt_path(p.read_text(encoding="utf-8"))
                        target = (p.parent / prompt_path).resolve() if prompt_path is not None else None
                        if target is not None and target.is_file() and target not in files:
                            prompt_stat = target.stat()
                            items.append((str(target), prompt_stat.st_mtime_ns, prompt_stat.st_size))
                    except (OSError, yaml.YAMLError, AttributeError):
                        continue
    return tuple(items)


_CACHE_LOCK = threading.Lock()
_FLEET_CACHE: Dict[Tuple[str, str, Tuple[str, ...]], Tuple[Tuple[Tuple[str, int, int], ...], FleetDef]] = {}


def clear_cache() -> None:
    """Clear the in-process fleet cache (useful in tests)."""
    with _CACHE_LOCK:
        _FLEET_CACHE.clear()
        _referenced_prompt_path.cache_clear()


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

    roles = _apply_role_files(dict(base.roles) if base else {}, role_files, project_override=is_overlay)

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

    close_mode = str(manifest["close_mode"]).strip() if "close_mode" in manifest else (base.close_mode if base else "director")
    if close_mode not in ("director", "direct"):
        raise FleetError(f"{directory / FLEET_MANIFEST}: close_mode must be 'director' or 'direct'")
    sources = (base.sources if base else ()) + (str(directory),)
    return FleetDef(
        name=name,
        version=version,
        description=description,
        extends=extends,
        director=director,
        roles=roles,
        sources=sources,
        shared_fields=_merge_fleet_shared(base.shared_fields if base else (), manifest.get("shared_fields"),
                                          directory / FLEET_MANIFEST, manifest.get("schema_version", 1)),
        close_mode=close_mode,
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
    if home is not None and project_id:
        from .projects import ProjectError, load_project
        try:
            project = load_project(Path(home), project_id)
        except (ProjectError, OSError, ValueError):
            pass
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
    "TASK_FLEET_SNAPSHOT_SCHEMA",
    "all_known_roles",
    "builtin_coding_fleet",
    "clear_cache",
    "fleet_from_snapshot",
    "fleet_dirs",
    "list_fleets",
    "load_fleet",
    "load_project_fleet",
    "make_fleet_snapshot",
    "make_fleet_snapshot_data_digest",
    "parse_role_markdown",
    "project_overlay_dirs",
    "split_frontmatter",
]
