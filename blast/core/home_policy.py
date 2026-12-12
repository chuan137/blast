"""Resolve scheduled agents' BLAST_HOME grants as paths relative to the home."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

from .projects import validate_id, validate_task_dir_name


@dataclass(frozen=True)
class HomePolicy:
    mode: str
    read: Tuple[str, ...]
    write: Tuple[str, ...]


TRUSTED = HomePolicy("trusted", (".",), (".",))
ISOLATED = HomePolicy("isolated", (), ())


def _rule(value, resources, scratch: str) -> HomePolicy:
    rule = {"mode": value} if isinstance(value, str) else value
    if not isinstance(rule, dict) or set(rule) - {"mode", "read", "write"}:
        raise ValueError("expected a blast_home mode or a rule with mode, read and write")
    mode = rule.get("mode")
    if mode != "standard":
        if mode not in ("trusted", "isolated") or len(rule) != 1:
            raise ValueError("expected trusted, standard or isolated; only standard takes read/write grants")
        return TRUSTED if mode == "trusted" else ISOLATED
    read = rule.get("read", ["board", "refs"])
    write = rule.get("write", ["scratch"])
    if not isinstance(read, list) or not all(isinstance(k, str) and k in resources for k in read):
        raise ValueError("standard.read must list resources from board, refs, memory, settings")
    if write not in ([], ["scratch"]):
        raise ValueError("standard.write must be [] or [\"scratch\"]")
    writable = (scratch,) if write else ()
    paths = [path for key in read for path in resources[key]]
    return HomePolicy(mode, tuple(dict.fromkeys(paths + list(writable))), writable)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate sandbox key {key!r}")
        result[key] = value
    return result


def home_policy(home: Path, project: str, task: str, role: str, run_id: str) -> HomePolicy:
    """Missing file preserves legacy access. Invalid policies must never imply trusted access."""
    path = home / "sandbox.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("broken sandbox.json symlink")
        return TRUSTED
    config = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(config, dict) or set(config) != {"blast_home"}:
        raise ValueError("expected a blast_home section")
    section = config["blast_home"]
    if not isinstance(section, dict) or "default" not in section or set(section) - {"default", "roles"}:
        raise ValueError("blast_home requires default and optionally roles")
    roles = section.get("roles", {})
    if not isinstance(roles, dict):
        raise ValueError("blast_home.roles must map role names to rules")
    validate_id(project)
    validate_task_dir_name(task)
    if not run_id.startswith(task + "#") or not run_id[len(task) + 1:].isdigit():
        raise ValueError("expected an event id for the current task")
    root = f"projects/{project}/tasks/{task}"
    scratch = f"runs/{project}/{task}/{run_id}"
    resources = {
        "board": (f"{root}/board.jsonl",),
        "refs": (f"{root}/refs",),
        "memory": ("MEMORY.md", "events.jsonl", "events.vecs.f32"),
        "settings": (f"{root}/settings.json",),
    }
    default = _rule(section["default"], resources, scratch)
    overrides = {name: _rule(rule, resources, scratch) for name, rule in roles.items()}
    return overrides.get(role, default)
