"""A task's run settings, kept in a file beside the board and not on it.

``<project>/tasks/<task>/settings.json`` holds what a person sets to steer how a task runs:

  run           "draft" (not started yet: nothing runs), "running" (the planner runs it), "paused"
                (nothing new starts; runs in flight finish) or "closed" (the task has ended;
                only RESOLVE_TASK enters it)
  outcome       how a closed task ended: RESOLVED, ABANDONED or BUDGET_LIMITED (kept only while closed)
  max_cost_usd  the cap on what its runs may spend
  max_attempts  runs per item, over each item's own limit
  director      "planner" or "chair": the role that directs the task (absent: the planner); "none":
                a person directs it (a running task runs its ready items and then waits)
  models        {role: model} a role runs on unless its item names one

The board is the record of what happened, the file is the current setting. A change writes the
board record that caused it (copy first), then the file, under one lock; nothing reads the copies
back. Replay lays the file over the task (``apply_settings``). A task without a ``run`` in its
file is a draft (``run: idle`` from older files reads as draft).

This module reads and writes the file and nothing else: it imports nothing from the board.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

RUN_DRAFT, RUN_RUNNING, RUN_PAUSED, RUN_CLOSED = "draft", "running", "paused", "closed"
_LEGACY_RUN = {"idle": RUN_DRAFT}  # older settings files wrote ``run: idle`` for a draft
RUN_STATES = (RUN_DRAFT, RUN_RUNNING, RUN_PAUSED, RUN_CLOSED)
OUTCOMES = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")
PERSON_RUN_STATES = (RUN_DRAFT, RUN_RUNNING, RUN_PAUSED)  # what a person may set
SETTINGS_DIR = "tasks"
SETTINGS_FILE = "settings.json"
DIRECTORS = ("planner", "chair", "none")
TIERS = ("trivial", "standard", "complex")
# Built-in (coding) presets, used when no fleet is given; a fleet declares ``tiers`` or derives them (``FleetDef.tier_presets``).
# A tier is sugar: it expands at write time into ``director`` and ``models``; it is never stored.
TIER_PRESETS = {
    "trivial": {"director": "none", "models": {"implementer": "sonnet"}},
    "standard": {"director": "planner", "models": {}},
    "complex": {"director": "planner", "models": {"explorer": "opus"}},
}
SETTINGS_FIELDS = ("run", "outcome", "max_cost_usd", "max_attempts", "models", "director")
_TASK_RE = re.compile(r"^t[1-9][0-9]*$")
_DIRECTOR_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def settings_path(project_dir: Path, task: str) -> Path:
    """Where ``task``'s settings live: <project>/tasks/<task>/settings.json beside its board."""
    if not isinstance(task, str) or not _TASK_RE.match(task):
        raise ValueError(f"no settings file for task {task!r}")
    return Path(project_dir) / SETTINGS_DIR / task / SETTINGS_FILE


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def clean_settings(raw: Any, *, director_roles: Optional[tuple] = None) -> Dict[str, Any]:
    """The valid known fields of ``raw``; anything else (a hand edit gone wrong) is left out."""
    out: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out
    run = _LEGACY_RUN.get(raw.get("run"), raw.get("run"))
    if run in RUN_STATES:
        out["run"] = run
        if run == RUN_CLOSED and raw.get("outcome") in OUTCOMES:
            out["outcome"] = raw["outcome"]
    if _number(raw.get("max_cost_usd")) and raw["max_cost_usd"] > 0:
        out["max_cost_usd"] = float(raw["max_cost_usd"])
    mx = raw.get("max_attempts")
    if isinstance(mx, int) and not isinstance(mx, bool) and mx >= 1:
        out["max_attempts"] = mx
    allowed_directors = tuple(dict.fromkeys((*director_roles, "none"))) if director_roles else DIRECTORS
    if raw.get("director") in allowed_directors:
        out["director"] = raw["director"]
    models = raw.get("models")
    if isinstance(models, dict):
        out["models"] = {r: m for r, m in models.items() if isinstance(r, str) and r and isinstance(m, str) and m}
    return out


def read_settings(project_dir: Path, task: str, *, director_roles: Optional[tuple] = None) -> Dict[str, Any]:
    """The task's settings; {} when it has no file or the file cannot be read."""
    try:
        with open(settings_path(project_dir, task), "r", encoding="utf-8") as f:
            return clean_settings(json.load(f), director_roles=director_roles)
    except (OSError, ValueError):
        return {}


def write_settings(project_dir: Path, task: str, settings: Mapping[str, Any], *,
                   director_roles: Optional[tuple] = None) -> None:
    """Replace the task's settings file in one rename: a reader sees the old file or the new."""
    path = settings_path(project_dir, task)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(SETTINGS_FILE + ".tmp")
    tmp.write_text(json.dumps(clean_settings(dict(settings), director_roles=director_roles), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def model_roles(fleet: Any = None) -> Dict[str, tuple]:
    """role -> the models selectable for it: the fleet's roles, or the built-in roles."""
    if fleet is not None:
        return fleet.model_roles()
    from .items import DEFAULT_STEP_ROLES  # the board's role table; imported late, this module stands alone otherwise
    return {**{name: tuple(r.models) for name, r in DEFAULT_STEP_ROLES.items()}, "planner": ("haiku", "sonnet", "opus", "codex")}


def check_role_models(models: Mapping[str, Any], fleet: Any = None) -> Dict[str, str]:
    if not isinstance(models, dict):
        raise ValueError("models must be an object of role -> model")
    from .items import model_allowed  # late, as model_roles: this module stands alone otherwise
    roles, clean = {**model_roles(fleet), "buddy": ("haiku", "sonnet", "opus")}, {}  # buddy: no board role, claude only
    for role, model in models.items():
        if role not in roles:
            raise ValueError(f"unknown role {role!r} (roles: {', '.join(sorted(roles))})")
        if model in (None, ""):
            continue
        if not model_allowed(model, roles[role]):
            raise ValueError(f"role {role!r} runs on {', '.join(roles[role])}, not {model!r}")
        clean[role] = model
    return clean


def expand_tier(tier: Any, *, director_roles: Optional[tuple] = None, fleet: Any = None) -> Dict[str, Any]:
    """``{"director", "models"}`` that ``tier`` stands for, or ValueError for an unknown tier."""
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {', '.join(TIERS)}")
    allowed = tuple(dict.fromkeys((*director_roles, "none"))) if director_roles else DIRECTORS
    preset = fleet.tier_presets()[tier] if fleet is not None and tier in fleet.tier_presets() else TIER_PRESETS[tier]
    if preset["director"] not in allowed:
        raise ValueError(f"tier {tier} needs director {preset['director']!r}, but directors are {', '.join(allowed)}")
    return {"director": preset["director"], "models": check_role_models(preset["models"], fleet)}


def check_changes(changes: Mapping[str, Any], *, director_roles: Optional[tuple] = None, fleet: Any = None) -> Dict[str, Any]:
    """``changes`` checked and normalised, or ValueError saying what is wrong. ``max_attempts`` of None means "back to the default"."""
    allowed_directors = tuple(dict.fromkeys((*director_roles, "none"))) if director_roles else DIRECTORS
    out: Dict[str, Any] = {}
    for k, v in changes.items():
        if k == "run":
            if v == RUN_CLOSED:
                raise ValueError("a task is closed by resolving it (RESOLVE_TASK), not by a setting")
            if v not in PERSON_RUN_STATES:
                raise ValueError(f"run must be one of {', '.join(PERSON_RUN_STATES)}")
            out[k] = v
        elif k == "director":
            if v in (None, ""):
                out[k] = None
            elif v not in allowed_directors:
                raise ValueError(f"director must be one of {', '.join(allowed_directors)}")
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
        elif k == "tier":
            out.update(expand_tier(v, director_roles=director_roles, fleet=fleet))
        elif k == "models":
            raise ValueError("configure role models in project settings")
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
    if out.get("run") != RUN_CLOSED:  # the outcome goes with ``closed``: leaving it removes the outcome
        out.pop("outcome", None)
    return out


def apply_settings(t: Dict[str, Any], settings: Mapping[str, Any]) -> None:
    """Lay the file over a replayed task ``t`` (in place): ``run`` (draft without one) and, while
    closed, ``outcome`` come from the file only; the others replace what the board's copies set."""
    t["run"] = settings.get("run") or RUN_DRAFT
    t["outcome"] = settings.get("outcome") if t["run"] == RUN_CLOSED else None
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
        parts.append({RUN_RUNNING: "run: running", RUN_PAUSED: "run: paused", RUN_DRAFT: "run: not started",
                      RUN_CLOSED: "run: closed"}[run])
    if "director" in diff:
        parts.append("director " + ("none (a person)" if diff["director"] == "none" else diff["director"] or "planner (default)"))
    if "max_cost_usd" in diff:
        parts.append(f"cost cap ${diff['max_cost_usd']:g}")
    if "max_attempts" in diff:
        parts.append("attempts per item " + (str(diff["max_attempts"]) if diff["max_attempts"] else "as each item says"))
    if "models" in diff:
        parts.append("models " + (", ".join(f"{r}={m}" for r, m in sorted(diff["models"].items())) or "defaults"))
    return "; ".join(parts)


__all__ = ["DIRECTORS", "TIERS", "TIER_PRESETS", "expand_tier", "OUTCOMES", "PERSON_RUN_STATES", "RUN_CLOSED", "RUN_DRAFT", "RUN_PAUSED", "RUN_RUNNING", "RUN_STATES", "SETTINGS_FIELDS", "apply_settings",
           "check_changes", "clean_settings", "describe", "model_roles", "merge_settings", "read_settings", "settings_path", "write_settings"]
