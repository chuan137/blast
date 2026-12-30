"""Which roles each runtime may run under SRT, declared in ``runtimes.yaml`` beside this file.
Also the one mapping of a model name to its runtime. Imports nothing from agents, harness or cli."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Optional, Tuple

import yaml
from jsonschema import Draft202012Validator

from .config import PolicyError
from .engine import resolve, role_profile_name

SHIPPED_PATH = Path(__file__).resolve().with_name("runtimes.yaml")
SCHEMA_PATH = Path(str(files("blast_data"))) / "schemas" / "runtime-sandbox.blast-v1.schema.json"


@dataclass(frozen=True)
class RuntimeSandbox:
    """One runtime's declared SRT capability."""
    srt: str                          # none | read-only | read-write
    profiles: Tuple[str, ...] = ()    # empty: any profile


def _read(path: Path) -> Mapping[str, RuntimeSandbox]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise PolicyError(f"{path}: cannot load the runtime sandbox declaration: {exc}") from exc
    error = next(iter(Draft202012Validator(schema).iter_errors(raw)), None)
    if error is not None:
        location = ".".join(str(part) for part in error.absolute_path) or "<document>"
        raise PolicyError(f"{path}: invalid runtime sandbox declaration at {location}: {error.message}")
    return MappingProxyType({name: RuntimeSandbox(cap["srt"], tuple(cap.get("profiles", ())))
                             for name, cap in raw["runtimes"].items()})


@lru_cache(maxsize=None)
def _shipped() -> Mapping[str, RuntimeSandbox]:
    return _read(SHIPPED_PATH)


def load_runtime_sandbox(path: Optional[Path] = None) -> Mapping[str, RuntimeSandbox]:
    """runtime name -> capability, from the package's declaration (``path``: another file, for tests)."""
    return _shipped() if path is None else _read(Path(path))


def runtime_name_for(model: Optional[str]) -> str:
    """The runtime that runs ``model``: ``codex`` or ``codex-srt`` (each ``:<model>`` too) is codex,
    ``copilot[:<model>]`` is copilot, anything else (or no model) is claude."""
    head = model.partition(":")[0] if isinstance(model, str) else ""
    if head in ("codex", "codex-srt"):
        return "codex"
    return "copilot" if head == "copilot" else "claude"


CLAUDE_FAMILY_ALIASES = frozenset(("haiku", "sonnet", "opus"))
CLAUDE_FULL_RE = re.compile(r"claude-[a-z0-9][a-z0-9._-]*(?:\[[a-z0-9]+\])?")
CUSTOM_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}(?:\[[a-z0-9]+\])?")
_CONTEXT_SUFFIX_RE = re.compile(r"\[[a-z0-9]+\]$")
_BARE_ALIASES = frozenset(("haiku", "sonnet", "opus", "codex", "copilot", "codex-srt"))


def strip_context_suffix(model: str) -> str:
    """Strip a client-side context modifier such as ``[1m]`` to obtain the wire model id."""
    return _CONTEXT_SUFFIX_RE.sub("", model)


def is_claude_full_model(model: Optional[str]) -> bool:
    """Whether ``model`` is an explicit Claude model id (optionally with a ``[1m]`` suffix)."""
    return isinstance(model, str) and bool(CLAUDE_FULL_RE.fullmatch(model))


def is_proxy_model(model: Optional[str]) -> bool:
    """Whether ``model`` is a non-alias custom model id suitable for a loopback Claude proxy."""
    return (isinstance(model, str) and model not in _BARE_ALIASES
            and not model.startswith(("codex:", "copilot:", "codex-srt:"))
            and bool(CUSTOM_MODEL_RE.fullmatch(model)))


def model_refusal(model: Optional[str], *, resolved: Optional[str] = None,
                  has_proxy: bool = False) -> Optional[str]:
    """Why ``model`` cannot be launched under SRT, or None: the gateway needs the model named outright
    or scoped to a Claude family alias (``haiku``/``sonnet``/``opus``).

    When ``resolved`` is supplied (for an alias resolved from project env or local Codex config),
    it is checked instead of the bare alias. When ``has_proxy`` is True, custom non-alias proxy model
    ids (e.g. ``Fable``) are also accepted."""
    target = resolved if resolved is not None else model
    named = (
        target in CLAUDE_FAMILY_ALIASES
        or is_claude_full_model(target)
        or (isinstance(target, str) and target.startswith("codex:")
            and len(target) > len("codex:")
            and bool(CUSTOM_MODEL_RE.fullmatch(target[len("codex:"):])))
        or (has_proxy and is_proxy_model(target))
    )
    return None if named else "SRT needs a full model name (claude-<...> or codex:<model>), not an alias"


def srt_refusal(role, runtime_name: str) -> Optional[str]:
    """Why ``role`` cannot run under SRT on ``runtime_name``, or None when it can. It follows from the
    declaration and the role's profile (with its ``sandbox`` narrowing), not from ``role.isolation``.
    A configuration check: the checks at launch still decide each run."""
    cap = load_runtime_sandbox().get(runtime_name)
    if cap is None:
        raise ValueError(f"unknown runtime {runtime_name!r}")
    if cap.srt == "none":
        return f"runtime {runtime_name} does not support SRT"
    profile = role_profile_name(role)
    if cap.profiles and not {profile, role.name} & set(cap.profiles):
        return f"runtime {runtime_name} runs only {', '.join(cap.profiles)} under SRT, not profile {profile}"
    try:
        policy = resolve(role, profile, "normal", "srt")
    except ValueError as exc:
        return str(exc)
    if policy.code_tool:
        return f"profile {profile} has commit/merge, which the SRT sandbox cannot enforce"
    if policy.workspace_write:
        if cap.srt == "read-only":
            return f"runtime {runtime_name} runs only read-only roles under SRT, and profile {profile} writes"
        if not (policy.general_shell and policy.workspace_read):
            return f"profile {profile} writes without a shell, which the SRT sandbox cannot enforce"
    return None
