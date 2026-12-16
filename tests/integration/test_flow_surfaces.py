"""One real board per case feeds the CLI, API and dashboard models."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from blast.cli import main
from blast.core.projects import load_project
from blast.dashboard import replay_blackboard
from blast.harness.scheduler import Scheduler
from fakes import TEST_PROJECT
from tests.test_flow_review import _flow_task, _gate, _submit, _verdict, _add_planner, step, seq, ROLES
from tests.test_flow_review_regress import _run, _patch

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("reuse_coding_fleet")]


@pytest.mark.parametrize("case", ["single", "group", "human"])
def test_flow_surfaces(engine, tmp_path, case, capsys):
    if not shutil.which("node"):
        pytest.skip("Node is required")
    tid = _flow_task(engine)
    flows = {
        "single": _gate(step("A")),
        "group": _gate(seq(step("A"), step("B"))),
        "human": {"type": "par", "branches": [_gate(step("A"), key="x"), _gate(step("B"), key="y", max_rounds=1)]},
    }
    _submit(engine, tid, flows[case])

    def work(key, n=1):
        path = key + ".py"
        _run(engine, tid, key, turn=_patch(path, str(n)), turn_no=n, cumulative=_patch(path, "all"),
             files=[path], turn_files=1)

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
    subprocess.run(["node", str(script), case, root], input=json.dumps(task), text=True, check=True)
