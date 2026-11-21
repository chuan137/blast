"""A task's run settings, kept in a file beside the board and not on it.

``<project>/tasks/<task>/settings.json`` holds what a person sets to steer how a task runs:

  run           "idle" (nothing starts), "running" (the planner runs it) or "paused"
                (nothing new starts; runs in flight finish)
  max_cost_usd  the cap on what its runs may spend
  max_attempts  runs per item, over each item's own limit
  director      "planner" or "chair": the role that directs the task (absent: a person does)
  models        {role: model} a role runs on unless its item names one

The board is the record of what happened, the file is the current setting. A change writes the
file and, for the thread, one TASK_UPDATED event (old boards hold TASK_SETTINGS) that nothing reads back. Replay lays
the file over the task (``apply_settings``). A task without a ``run`` in its file keeps the old
mechanism: the ``auto`` tag runs it and an unreleased HOLD pauses it.

This module reads and writes the file and nothing else: it imports nothing from the board.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

RUN_IDLE, RUN_RUNNING, RUN_PAUSED = "idle", "running", "paused"
RUN_STATES = (RUN_IDLE, RUN_RUNNING, RUN_PAUSED)
SETTINGS_DIR = "tasks"
SETTINGS_FILE = "settings.json"
DIRECTORS = ("planner", "chair")
SETTINGS_FIELDS = ("run", "max_cost_usd", "max_attempts", "models", "director")
_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def settings_path(blackboard_file: Path, task: str) -> Path:
    """Where ``task``'s settings live: tasks/<task>/settings.json beside its board."""
    if not isinstance(task, str) or not _TASK_RE.match(task):
        raise ValueError(f"no settings file for task {task!r}")
    return Path(blackboard_file).parent / SETTINGS_DIR / task / SETTINGS_FILE


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def clean_settings(raw: Any) -> Dict[str, Any]:
    """The valid known fields of ``raw``; anything else (a hand edit gone wrong) is left out."""
    out: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out
    if raw.get("run") in RUN_STATES:
        out["run"] = raw["run"]
    if _number(raw.get("max_cost_usd")) and raw["max_cost_usd"] > 0:
        out["max_cost_usd"] = float(raw["max_cost_usd"])
    mx = raw.get("max_attempts")
    if isinstance(mx, int) and not isinstance(mx, bool) and mx >= 1:
        out["max_attempts"] = mx
    if raw.get("director") in DIRECTORS:
        out["director"] = raw["director"]
    models = raw.get("models")
    if isinstance(models, dict):
        out["models"] = {r: m for r, m in models.items() if isinstance(r, str) and r and isinstance(m, str) and m}
    return out


def read_settings(blackboard_file: Path, task: str) -> Dict[str, Any]:
    """The task's settings; {} when it has no file or the file cannot be read."""
    try:
        with open(settings_path(blackboard_file, task), "r", encoding="utf-8") as f:
            return clean_settings(json.load(f))
    except (OSError, ValueError):
        return {}


def write_settings(blackboard_file: Path, task: str, settings: Mapping[str, Any]) -> None:
    """Replace the task's settings file in one rename: a reader sees the old file or the new."""
    path = settings_path(blackboard_file, task)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(SETTINGS_FILE + ".tmp")
    tmp.write_text(json.dumps(clean_settings(dict(settings)), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def model_roles() -> Dict[str, tuple]:
    """role -> the models a task may set for it: the harness roles' own lists, and the planner's."""
    from .items import DEFAULT_STEP_ROLES  # the board's role table; imported late, this module stands alone otherwise
    return {**{name: tuple(r.models) for name, r in DEFAULT_STEP_ROLES.items()}, "planner": ("haiku", "sonnet", "opus")}


def check_changes(changes: Mapping[str, Any]) -> Dict[str, Any]:
    """``changes`` checked and normalised, or ValueError saying what is wrong. ``max_attempts`` and
    ``models`` entries of None/"" mean "back to the default"."""
    out: Dict[str, Any] = {}
    for k, v in changes.items():
        if k == "run":
            if v not in RUN_STATES:
                raise ValueError(f"run must be one of {', '.join(RUN_STATES)}")
            out[k] = v
        elif k == "director":
            if v in (None, "", "none"):
                out[k] = None
            elif v not in DIRECTORS:
                raise ValueError(f"director must be one of {', '.join(DIRECTORS)} (or none)")
            else:
                out[k] = v
        elif k == "max_cost_usd":
            if v is None:
                out[k] = None
            elif not _number(v) or not 0 < v < 1e6:
                raise ValueError("max_cost_usd must be a positive number")
            else:
                out[k] = float(v)
        elif k == "max_attempts":
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 20):
                raise ValueError("max_attempts must be a whole number from 1 to 20 (or none for each item's own)")
            out[k] = v
        elif k == "models":
            if not isinstance(v, dict):
                raise ValueError("models must be an object of role -> model")
            roles, clean = model_roles(), {}
            for role, model in v.items():
                if role not in roles:
                    raise ValueError(f"unknown role {role!r} (roles: {', '.join(sorted(roles))})")
                if model in (None, ""):
                    continue
                if model not in roles[role]:
                    raise ValueError(f"role {role!r} runs on {', '.join(roles[role])}, not {model!r}")
                clean[role] = model
            out[k] = clean
        else:
            raise ValueError(f"unknown setting {k!r} (settings: {', '.join(SETTINGS_FIELDS)})")
    return out


def merge_settings(current: Mapping[str, Any], changes: Mapping[str, Any]) -> Dict[str, Any]:
    """``current`` with ``changes`` on it. A ``None`` removes a field (max_attempts: each item's own)."""
    out = dict(current)
    for k, v in changes.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def apply_settings(t: Dict[str, Any], settings: Mapping[str, Any]) -> None:
    """Lay the file over a replayed task ``t`` (in place): a ``run`` decides ``auto`` and
    ``held``'s answer; the others replace what TASK_CREATED and TASK_UPDATED set."""
    run = settings.get("run")
    if run:
        t["run"] = run
        t["auto"] = run != RUN_IDLE
    for k in ("max_cost_usd", "max_attempts"):
        if k in settings:
            t[k] = settings[k]
    if "director" in settings:
        t["director"] = settings["director"]
    if "models" in settings:
        t["models"] = dict(settings["models"])


def describe(diff: Mapping[str, Any]) -> str:
    """One line for the thread: what a change did."""
    parts = []
    run = diff.get("run")
    if run:
        parts.append({RUN_RUNNING: "run: running", RUN_PAUSED: "run: paused", RUN_IDLE: "run: not started"}[run])
    if "director" in diff:
        parts.append("director " + (diff["director"] or "none (a person)"))
    if "max_cost_usd" in diff:
        parts.append(f"cost cap ${diff['max_cost_usd']:g}")
    if "max_attempts" in diff:
        parts.append("attempts per item " + (str(diff["max_attempts"]) if diff["max_attempts"] else "as each item says"))
    if "models" in diff:
        parts.append("models " + (", ".join(f"{r}={m}" for r, m in sorted(diff["models"].items())) or "defaults"))
    return "; ".join(parts)


__all__ = ["DIRECTORS", "RUN_IDLE", "RUN_PAUSED", "RUN_RUNNING", "RUN_STATES", "SETTINGS_FIELDS", "apply_settings",
           "check_changes", "clean_settings", "describe", "model_roles", "merge_settings", "read_settings", "settings_path", "write_settings"]
