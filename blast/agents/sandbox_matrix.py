"""The read-only role x model sandbox matrix, the one source of ``blast set --show-sandbox`` and
``GET /api/projects/sandbox``. It decides nothing itself: ``srt_refusal`` says what SRT cannot run,
``collect.mode`` and the runtime adapter say how a run is captured. It shows capability, so an alias
model is not refused here for needing a full model ID at launch (``isolation.prepare``).

A cell's ``learning`` is whether its run produces memory input. While every LTM input is off, that is
the proxy or native capture of a run that is not isolated. Once any input is on, for whichever
project, the pipeline reads session transcripts only (``Pipeline._reads``): then a cell produces only
if its role's own input is on for this project, capture is not off and the transcript scanner reads
its runtime, isolated or not."""
from __future__ import annotations

import os
from pathlib import Path
from typing import AbstractSet, Any, Dict, Mapping, Optional, Set

from ..setup.fleet import FleetDef, load_project_fleet
from ..core.items import model_allowed
from ..setup.projects import Project
from ..pipeline.runner import input_switches
from ..pipeline.skill import INPUTS, SkillError, load_skill
from ..policy.runtime_sandbox import runtime_name_for, srt_refusal
from . import collect
from .runtimes import runtime_for

SCANNED = ("claude", "codex")  # the runtimes whose session transcripts ``blast.extract.scan`` reads


def _learns(model: str, capture: str) -> bool:
    """Whether a non-isolated run of ``model`` publishes learning turns (``runner._spawn``)."""
    rt = runtime_for(model)
    if capture == collect.PROXY:
        return rt.wraps_capture
    # native: only a runtime whose output the runner can stream; a JSON-printing command is asked
    return capture == collect.NATIVE and rt.streaming(["--output-format", "json", "--json"]) is not None


def sandbox_matrix(fleet: FleetDef, env: Mapping[str, str],
                   open_inputs: Optional[AbstractSet[str]] = None) -> Dict[str, Any]:
    """``{"fleet", "models", "roles": [{"role", "cells"}]}``: one cell per role and model of the fleet.
    ``env`` is the host environment of a run; ``sandbox`` is on, off or unsupported. ``open_inputs``
    is None while every LTM input is off, else the inputs on for the project (maybe none of them)."""
    capture = collect.mode(env)
    models = list(dict.fromkeys(model for role in fleet.roles.values() for model in role.models))
    rows = []
    for name, role in fleet.roles.items():
        isolated = role.isolation == "srt"
        cells = []
        for model in models:
            runtime = runtime_name_for(model)
            reason = srt_refusal(role, runtime)
            if open_inputs is not None:  # a fleet role is never lead input, whatever it is called (``runner._input_of``)
                learning = name != "lead" and name in open_inputs and capture != collect.OFF and runtime in SCANNED
            else:
                learning = not isolated and _learns(model, capture)
            cells.append({"model": model, "runtime": runtime, "allowed": model_allowed(model, role.models),
                          "sandbox": "unsupported" if reason is not None else "on" if isolated else "off",
                          "learning": learning, "reason": reason})
        rows.append({"role": name, "cells": cells})
    return {"fleet": fleet.name, "models": models, "roles": rows}


def _switches(home: Path) -> Dict[str, Set[str]]:
    """The pipeline's own reading of the switches; a skill that cannot be read leaves all inputs off."""
    try:
        return input_switches(load_skill("ltm", home=home), home)
    except SkillError:
        return {}


def project_inputs(home: Path, project: Project) -> Dict[str, bool]:
    """Each LTM input -> whether it is on for ``project``."""
    switches = _switches(home)
    return {kind: project.id in switches.get(kind, ()) for kind in INPUTS}


def project_sandbox_matrix(home: Path, project: Project) -> Dict[str, Any]:
    """The matrix of the project's active fleet, captured as its runs are: the caller's environment,
    then the project's."""
    switches = _switches(home)
    open_inputs = {kind for kind, projects in switches.items() if project.id in projects} if switches else None
    return sandbox_matrix(load_project_fleet(home, project=project), {**os.environ, **project.env}, open_inputs)
