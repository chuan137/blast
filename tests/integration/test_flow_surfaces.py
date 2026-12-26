"""One real board per case feeds the CLI, API and dashboard models."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from blast.cli import main
from blast.core.items import Item
from blast.setup.projects import load_project
from blast.dashboard import replay_blackboard
from blast.harness.scheduler import Scheduler
from fakes import TEST_PROJECT
from tests.test_dashboard import call
from tests.test_flow_review import PLANNER, _flow_task, _gate, _submit, _verdict, _add_planner, step, seq, ROLES
from tests.test_flow_review_regress import _write_ref, _patch

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("reuse_coding_fleet")]


@pytest.mark.parametrize("case", ["single", "group", "human"])
def test_flow_surfaces(engine, tmp_path, case, capsys, start_server):
    if not shutil.which("node"):
        pytest.skip("Node is required")
    tid = _flow_task(engine)
    flows = {
        "single": _gate(step("A")),
        "group": _gate(seq(step("A"), step("B")), title="Prevent stale cache reads"),
        "human": {"type": "par", "branches": [_gate(step("A"), key="x"), _gate(step("B"), key="y", max_rounds=1)]},
    }
    _submit(engine, tid, flows[case])

    def work(key, n=1):
        path = key + ".py"
        started = engine.start_run(tid, "explorer", lambda *_: {"pid": os.getpid()}, timeout=60, item=key)
        ref = f"refs/{tid}/{key}"
        _write_ref(engine, ref + ".diff", _patch(path, "all"))
        turn = f"{ref}.turn-{n}.diff"
        _write_ref(engine, turn, _patch(path, str(n)))
        engine.report_item(tid, key, "Done", roles=ROLES, form={"findings": "OK"})
        engine.finish_run(tid, started["id"], "ok", data={"git": {
            "files": [{"path": path}], "added": 1, "deleted": 0, "turn_files": 1,
            "diff_ref": ref + ".diff", "turn_diff_ref": turn,
        }})

    if case == "group":
        engine.add_items(tid, [Item("other", "Other", "explorer")], roles=ROLES)
        work("other")
    work("A")
    if case != "group":
        _verdict(engine, tid, "A/review", "pass")
    if case != "single":
        work("B")
        reviewer = "g/review" if case == "group" else "B/review"
        _verdict(engine, tid, reviewer, "fail", fix_targets=["B"])
        if case == "human":
            _add_planner(engine, tid, "planner@t1#2")
            engine.report_item(tid, "planner@t1#2", "Retry", roles=ROLES, author="claude-planner", retry=["B"])
        work("B", 2)
        _verdict(engine, tid, reviewer, "pass" if case == "group" else "fail")

    if case == "group":
        scheduler = Scheduler(tmp_path).subscribe(load_project(tmp_path, TEST_PROJECT))
        assert scheduler._close_containers(TEST_PROJECT, engine, tid, engine.get_blackboard_state(tid)) == 1
    task = next(t for t in replay_blackboard(load_project(tmp_path, TEST_PROJECT))["tasks"] if t["id"] == tid)
    capsys.readouterr()
    assert main(["bb", "show", tid, "--json"], engine=engine) == 0
    cli = {i["key"]: i for i in json.loads(capsys.readouterr().out)["items"]["items"]}
    assert main(["bb", "show", tid], engine=engine) == 0
    pretty = capsys.readouterr().out
    for item in task["items"]:
        assert cli[item["key"]]["state"] == item["state"]
        assert cli[item["key"]].get("review") == item.get("review")
    root = {"single": "A", "group": "g", "human": "B"}[case]
    assert cli[root]["review"]["rounds"] == (1 if case == "single" else 2)
    for key, row in cli.items():
        line = next(line for line in pretty.splitlines() if f"[{key}]" in line)
        if row.get("parent"):
            assert "↳" in line
        if row.get("review"):
            assert f"{row['review']['rounds']} round" in line
            assert row["review"]["stage"] in line
    if case == "human":
        assert f"blast bb retry {tid}/B --note" in pretty
    script = Path(__file__).parent / "js" / "flow_surfaces.mjs"
    if not (script.parent / "node_modules/jsdom").exists():
        pytest.skip("install jsdom in tests/integration/js")
    env = dict(os.environ, STATIC=str(Path(__file__).resolve().parents[2] / "blast/static"))
    result = subprocess.run(["node", "--import", "./register.mjs", script.name, case, root], cwd=script.parent,
                            input=json.dumps(task), env=env, text=True, stdout=subprocess.PIPE, check=True)
    opened = json.loads(result.stdout)
    assert opened == ([root, root] if case == "group" else [root])
    server = start_server(None, home=tmp_path)
    for source in set(opened):
        code, data = call(server, "GET", f"/api/diff?project={TEST_PROJECT}&task={tid}&item={source}")
        assert code == 200
        assert {file["path"] for file in data["files"]} == ({"A.py", "B.py"} if case == "group" else {root + ".py"})


def test_tdd_group_shows_running_tester_first_and_counts_all_steps(engine, tmp_path):
    """Run the same projection as the dashboard with a real, in-flight TDD sequence."""
    script = Path(__file__).parent / "js" / "tdd_group.mjs"
    if not shutil.which("node") or not (script.parent / "node_modules/jsdom").exists():
        pytest.skip("install node and jsdom in tests/integration/js")
    tid = _flow_task(engine)
    roles = engine.fleet().role_traits()
    work = seq(step("red", "tester"), *(step(k, "implementer") for k in ("core", "wire", "verify")))
    engine.report_item(tid, PLANNER, "Plan", roles=roles, flow=_gate(work, title="Test first"))
    engine.start_run(tid, "tester", lambda *_: {"pid": os.getpid()}, timeout=60, item="red")
    task = next(t for t in replay_blackboard(load_project(tmp_path, TEST_PROJECT))["tasks"] if t["id"] == tid)
    env = dict(os.environ, STATIC=str(Path(__file__).resolve().parents[2] / "blast/static"))
    subprocess.run(["node", "--import", "./register.mjs", script.name], cwd=script.parent, env=env,
                   input=json.dumps(task), text=True, check=True)
