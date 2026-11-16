"""A task's run settings, kept in a file beside the board and not on it.

``<project>/tasks/<task>/settings.json`` holds what a person sets to steer how a task runs:

  run           "idle" (nothing starts), "running" (the planner runs it) or "paused"
                (nothing new starts; runs in flight finish)
  max_cost_usd  the cap on what its runs may spend
  max_attempts  runs per item, over each item's own limit
  models        {role: model} a role runs on unless its item names one

The board is the record of what happened, the file is the current setting. A change writes the
file and, for the thread, one informational TASK_SETTINGS event that nothing reads back. Replay lays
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
SETTINGS_FIELDS = ("run", "max_cost_usd", "max_attempts", "models")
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
    if "models" in settings:
        t["models"] = dict(settings["models"])


def describe(diff: Mapping[str, Any]) -> str:
    """One line for the thread: what a change did."""
    parts = []
    run = diff.get("run")
    if run:
        parts.append({RUN_RUNNING: "run: running", RUN_PAUSED: "run: paused", RUN_IDLE: "run: not started"}[run])
    if "max_cost_usd" in diff:
        parts.append(f"cost cap ${diff['max_cost_usd']:g}")
    if "max_attempts" in diff:
        parts.append("attempts per item " + (str(diff["max_attempts"]) if diff["max_attempts"] else "as each item says"))
    if "models" in diff:
        parts.append("models " + (", ".join(f"{r}={m}" for r, m in sorted(diff["models"].items())) or "defaults"))
    return "; ".join(parts)


__all__ = ["RUN_IDLE", "RUN_PAUSED", "RUN_RUNNING", "RUN_STATES", "SETTINGS_FIELDS", "apply_settings",
           "clean_settings", "describe", "merge_settings", "read_settings", "settings_path", "write_settings"]
