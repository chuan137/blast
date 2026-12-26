"""The read-only role x model sandbox matrix, the one source of ``blast set --show-sandbox`` and
``GET /api/projects/sandbox``. It decides nothing itself: ``srt_refusal`` says what SRT cannot run,
``collect.mode`` and the runtime adapter say how a run is captured. It shows capability, so an alias
model is not refused here for needing a full model ID at launch (``isolation.prepare``)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Mapping

from ..setup.fleet import FleetDef, load_project_fleet
from ..core.items import model_allowed
from ..setup.projects import Project
from ..policy.runtime_sandbox import runtime_name_for, srt_refusal
from . import collect
from .runtimes import runtime_for


def _learns(model: str, capture: str) -> bool:
    """Whether a non-isolated run of ``model`` publishes learning turns (``runner._spawn``)."""
    rt = runtime_for(model)
    if capture == collect.PROXY:
        return rt.wraps_capture
    # native: only a runtime whose output the runner can stream; a JSON-printing command is asked
    return capture == collect.NATIVE and rt.streaming(["--output-format", "json", "--json"]) is not None


def sandbox_matrix(fleet: FleetDef, env: Mapping[str, str]) -> Dict[str, Any]:
    """``{"fleet", "models", "roles": [{"role", "cells"}]}``: one cell per role and model of the fleet.
    ``env`` is the host environment of a run; ``sandbox`` is on, off or unsupported."""
    capture = collect.mode(env)
    models = list(dict.fromkeys(model for role in fleet.roles.values() for model in role.models))
    rows = []
    for name, role in fleet.roles.items():
        isolated = role.isolation == "srt"
        cells = []
        for model in models:
            runtime = runtime_name_for(model)
            reason = srt_refusal(role, runtime)
            cells.append({"model": model, "runtime": runtime, "allowed": model_allowed(model, role.models),
                          "sandbox": "unsupported" if reason is not None else "on" if isolated else "off",
                          "learning": not isolated and _learns(model, capture), "reason": reason})
        rows.append({"role": name, "cells": cells})
    return {"fleet": fleet.name, "models": models, "roles": rows}


def project_sandbox_matrix(home: Path, project: Project) -> Dict[str, Any]:
    """The matrix of the project's active fleet, captured as its runs are: the caller's environment,
    then the project's."""
    return sandbox_matrix(load_project_fleet(home, project=project), {**os.environ, **project.env})
