"""Declarative permission profiles: ``profiles/<name>.yaml`` files, their loader and the capability labels.
Imports nothing from agents, harness or cli."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

CAPABILITY_PRESETS = ("read-only", "workspace-write", "director", "reviewer", "custom")


class PolicyError(ValueError):
    """An invalid or unknown permission profile (``blast.core.fleet.FleetError`` is this class; the loader re-exports it)."""


PROFILES_DIR_NAME = "profiles"
BUILTIN_PROFILES_DIR = Path(str(files("blast_data"))) / PROFILES_DIR_NAME
PROFILE_FIELDS = ("workspace", "scratch", "shell", "network", "board_ops")
OPTIONAL_PROFILE_FIELDS = ("reads",)  # read-only path classes of an SRT run; the paths live in the project


@dataclass(frozen=True)
class Profile:
    """One permission profile, as its ``profiles/<name>.yaml`` declares it."""
    name: str
    workspace: str                       # ro | rw
    scratch: bool
    shell: bool
    network: Optional[Tuple[str, ...]]   # None inherits the runtime's networking, () is offline
    board_ops: Tuple[str, ...]
    reads: Tuple[str, ...] = ()          # classes of extra read-only paths (``project.sandbox.reads`` holds them)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "workspace": self.workspace, "scratch": self.scratch, "shell": self.shell,
                "network": None if self.network is None else list(self.network), "board_ops": list(self.board_ops),
                **({"reads": list(self.reads)} if self.reads else {})}


def _profile_from_mapping(name: str, raw: Any, where: str) -> Profile:
    if not isinstance(raw, Mapping):
        raise PolicyError(f"{where}: a profile must be a mapping of {', '.join(PROFILE_FIELDS)}")
    missing = [f for f in PROFILE_FIELDS if f not in raw]
    unknown = sorted(str(k) for k in raw if k not in PROFILE_FIELDS + OPTIONAL_PROFILE_FIELDS and k != "name")
    if missing or unknown:
        raise PolicyError(f"{where}: profile fields must be exactly {', '.join(PROFILE_FIELDS)}"
                         + (f"; missing {', '.join(missing)}" if missing else "")
                         + (f"; unknown {', '.join(unknown)}" if unknown else ""))
    if raw["workspace"] not in ("ro", "rw"):
        raise PolicyError(f"{where}: workspace must be ro or rw, got {raw['workspace']!r}")
    for key in ("scratch", "shell"):
        if not isinstance(raw[key], bool):
            raise PolicyError(f"{where}: {key} must be true or false")
    net = raw["network"]
    if net is not None and not (isinstance(net, list) and all(isinstance(v, str) for v in net)):
        raise PolicyError(f"{where}: network must be null or a list of destination classes")
    ops = raw["board_ops"]
    if not (isinstance(ops, list) and all(isinstance(v, str) for v in ops)):
        raise PolicyError(f"{where}: board_ops must be a list of board verbs")
    reads = raw.get("reads", [])
    if not (isinstance(reads, list) and all(isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9_-]*", v) for v in reads)):
        raise PolicyError(f"{where}: reads must be a list of path class names (lowercase letters, digits, - and _)")
    return Profile(name, raw["workspace"], raw["scratch"], raw["shell"],
                   None if net is None else tuple(net), tuple(ops), tuple(dict.fromkeys(reads)))


def _read_profile(path: Path) -> Profile:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PolicyError(f"{path}: invalid profile YAML: {exc}") from exc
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
    raise PolicyError(f"unknown profile {name!r} (known: {', '.join(profile_names(dirs))})")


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
    director = capabilities == "director"
    # the ``director`` label has no file of its own: the planner's profile is the director's
    base = load_profile("planner" if director else capabilities)
    ops = tuple(op for op in base.board_ops if op != "test run")
    if writes and not director and capabilities == "workspace-write":
        ops += ("test run",)
    return replace(base, name=capabilities, workspace="rw" if writes and not director else "ro", board_ops=ops)
