"""The dashboard reads the director and labels from the server's fleet metadata, not from role names.

A custom fleet whose director is ``lead`` must group, identify and label its work as the coding fleet's
``planner`` is grouped today. A snapshot with no fleet metadata keeps the planner + chair fallback, which
lives only in app/lib/legacy-fields.js. Needs Node.js; without it the Node cases skip."""
import json
import os
import re
import shutil
import subprocess
from importlib import resources

import pytest

pytestmark = pytest.mark.integration

STATIC = resources.files("blast").joinpath("static")
LIB = STATIC.joinpath("app", "lib", "index.js")
PRELUDE = (f"import * as L from {json.dumps(LIB.as_uri() if hasattr(LIB, 'as_uri') else 'file://' + str(LIB))};\n"
           "Object.assign(globalThis, L);\n")


def _run(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run([node, "--input-type=module", "-e", PRELUDE + script],
                         env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _item(key, role, state, **kw):
    return {"key": key, "title": key, "role": role, "model": None, "after": [], "group": None, "final": False,
            "state": state, "waits_for": None, "result": None, "ask": None, "resolved": None, "attempts": 0,
            "turns": 0, "cost_usd": 0.0, "parent": None, **kw}


def _lead_task():
    """A custom fleet: director ``lead`` (its persistent item, key = role), yielded ``scout1`` and a
    worker ``build1``; the server names the director in ``director`` and ``director_roles``."""
    return {"id": "t1", "run": "running", "held": None, "idle": None, "events": [], "turns": [], "runs": [],
            "director": "lead", "director_roles": ["lead"], "items": [
                _item("lead", "lead", "done"),
                _item("scout1", "scout", "done", parent="lead"),
                _item("build1", "builder", "running", after=["scout1"]),
            ]}


def _legacy_task():
    """A snapshot from before the fleet metadata: no director fields, the coding fleet's roles."""
    return {"id": "t0", "run": "running", "held": None, "idle": None, "events": [], "turns": [], "runs": [],
            "items": [_item("planner", "planner", "done"), _item("audit", "explorer", "done", after=[])]}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_task_names_its_director_from_the_fleet_metadata():
    out = _run(f"const task = {json.dumps(_lead_task())};\n"
               "console.log(JSON.stringify({director: directorOf(task)}));\n")
    assert out == {"director": "lead"}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_work_items_of_a_custom_fleet_leave_its_director_out():
    out = _run(f"const task = {json.dumps(_lead_task())};\n"
               "console.log(JSON.stringify({work: workItemsOf(task).map(i => i.key)}));\n")
    assert out == {"work": ["scout1", "build1"]}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_custom_director_thread_holds_only_its_own_records():
    """A director never swallows the cards it yielded: its thread is its own item alone."""
    out = _run(f"const task = {json.dumps(_lead_task())};\n"
               "console.log(JSON.stringify({keys: branchThread(task, 'lead').items.map(i => i.key)}));\n")
    assert out == {"keys": ["lead"]}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_worker_thread_under_a_custom_fleet_keeps_its_steps():
    task = _lead_task()
    task["items"].append(_item("feat", "builder", "done"))
    task["items"].append(_item("check", "scout", "done", parent="feat"))
    out = _run(f"const task = {json.dumps(task)};\n"
               "console.log(JSON.stringify({keys: branchThread(task, 'feat').items.map(i => i.key)}));\n")
    assert out == {"keys": ["feat", "check"]}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_snapshot_without_fleet_metadata_keeps_planner_and_chair():
    """Legacy fallback (legacy-fields.js): with no director fields the planner is still the director, so its
    item is not work and its thread takes no yielded cards."""
    task = _legacy_task()
    task["items"].append(_item("chair", "chair", "done"))
    task["items"].append(_item("cut", "explorer", "done", parent="chair"))
    out = _run(f"const task = {json.dumps(task)};\n"
               "console.log(JSON.stringify({work: workItemsOf(task).map(i => i.key), "
               "chair: branchThread(task, 'chair').items.map(i => i.key)}));\n")
    assert "planner" not in out["work"] and "audit" in out["work"]
    assert out["chair"] == ["chair"]


def test_fleet_module_exports_the_metadata_helpers():
    lib = STATIC.joinpath("app", "lib")
    fleet = lib.joinpath("fleet.js")
    assert fleet.is_file(), "static/app/lib/fleet.js is missing"
    src = fleet.read_text(encoding="utf-8")
    for name in ("isDirector", "directorOf", "label"):
        assert re.search(rf"export (function|const) {name}\b", src), f"fleet.js must export {name}"
    assert "./fleet.js" in lib.joinpath("index.js").read_text(encoding="utf-8")


def test_no_quoted_director_or_role_name_outside_the_legacy_table():
    """Role names are data from the fleet. The only quoted planner / chair / reviewer literals left in the
    page are the legacy fallback (legacy-fields.js); fleet.js may name legacy-fields.js and nothing else."""
    hits = []
    pat = re.compile(r"""['"](planner|chair|reviewer)['"]""")
    for path in STATIC.joinpath("app").rglob("*.js"):
        rel = path.relative_to(STATIC).as_posix()
        if rel.endswith("app/lib/legacy-fields.js"):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if rel.endswith("app/lib/fleet.js") and "legacy" in line:
                continue
            if pat.search(line):
                hits.append(f"{rel}:{n}: {line.strip()}")
    html = STATIC.joinpath("dashboard.html").read_text(encoding="utf-8")
    for n, line in enumerate(html.splitlines(), 1):
        if pat.search(line):
            hits.append(f"dashboard.html:{n}: {line.strip()}")
    assert not hits, "quoted role names outside legacy-fields.js:\n" + "\n".join(hits)
