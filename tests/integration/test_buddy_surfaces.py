"""One checklist, three surfaces (docs/design/buddy-ui-plan.md Phase 3): `bb check`/`bb show`, the Task Buddy
Workspace and the "Waiting for you" inbox, over a real server on a throwaway home. Buddy's model is a stub."""
import json
import os
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import pytest

from blast import BlastEngine
from blast.agents import buddy, buddy_pipeline
from blast.agents.traits import default_role_traits
from blast.cli import main
from blast.core.items import items_of
from blast.core.items.view import item_work
from blast.setup.projects import init_project

from conftest import FakeEmbedder

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"


def _claude(cmd, cwd, env, timeout, cancel):
    sid = cmd[cmd.index("--resume" if "--resume" in cmd else "--session-id") + 1]
    return json.dumps({"result": "STUB-ANSWER", "session_id": sid, "total_cost_usd": 0}), "", 0


def _node_or_skip():
    node = shutil.which("node")
    if not node or not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("needs node and `npm install` in tests/integration/js")
    return node


def _page(node, srv, step):
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "URL": srv.url, "STEP": step, "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "surfaces.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0 and "SURFACES OK" in res.stdout, res.stdout + res.stderr


def test_cli_workspace_and_inbox_show_the_same_ticks(tmp_path, start_server, capsys):
    node = _node_or_skip()
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(str(home), project="p")
    eng.declare_task("t1", "Release")
    eng.upsert_human_todos("t1", "To-dos", [{"id": i, "text": f"Step {i}"} for i in "abcd"], roles=default_role_traits())
    srv = start_server(FakeEmbedder("m"), home=home)
    srv.buddy = buddy.BuddyRunner(home, run=_claude)

    def cli(*args):
        capsys.readouterr()
        assert main(["bb", *args], engine=eng) == 0
        return capsys.readouterr().out

    def boxes():
        out = cli("show", "t1/human-todos")
        return {i: f"[x] Step {i}" in out for i in "abcd" if f"] Step {i}" in out}

    cli("check", "t1/human-todos", "d")
    _page(node, srv, "tick")
    assert boxes() == {"a": True, "b": True, "c": False, "d": True}
    _page(node, srv, "finish")
    assert boxes() == {"a": True, "b": True, "c": True, "d": True}
    assert "state done" in cli("show", "t1/human-todos")


def _claude_finds(cmd, cwd, env, timeout, cancel):
    sid = cmd[cmd.index("--resume" if "--resume" in cmd else "--session-id") + 1]
    if not any("post_merge" in c for c in cmd):  # only the look at the merged documents finds something
        return _claude(cmd, cwd, env, timeout, cancel)
    reply = ("The document was left behind.\n"
             '<buddy_finding>{"severity": "problem", "title": "Doc lags behind"}</buddy_finding>\n'
             '<buddy_actions>[{"type": "dispatch", "label": "fix", "message": "fix it"},'
             '{"type": "task", "label": "sync", "title": "Update bar.md", "goal": "as built"}]</buddy_actions>')
    return json.dumps({"result": reply, "session_id": sid, "total_cost_usd": 0}), "", 0


def test_a_post_merge_finding_is_the_same_on_cli_workspace_and_inbox(tmp_path, start_server, capsys):
    node = _node_or_skip()
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    (repo / "docs" / "design").mkdir(parents=True)
    (repo / "docs" / "design" / "bar.md").write_text("# Bar\n\n**[TODO]**\n")
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(str(home), project="p")
    eng.declare_task("t1", "Build bar", refs=[{"type": "file", "value": "docs/design/bar.md", "relation": "spec"}])
    srv = start_server(FakeEmbedder("m"), home=home)
    srv.buddy = buddy.BuddyRunner(home, run=_claude_finds)
    pipeline = buddy_pipeline.BuddyPipeline(srv.buddy, buddy_pipeline.RulesBuddyGate())
    pipeline.scanner.baseline(eng.project, "t1", startup=False)
    eng.resolve_task("t1", "done", author="human")
    pipeline.scan(eng.project)
    pipeline.consume()
    pipeline.retry_deferred()

    def findings():
        capsys.readouterr()
        assert main(["buddy", "status", "--json"], engine=eng) == 0
        rows = json.loads(capsys.readouterr().out)["tasks"]
        return {r["task"]: [f["title"] for f in r["findings"]] for r in rows}

    assert findings()["t1"] == ["Doc lags behind"]
    _page(node, srv, "finding")
    assert findings() == {"t1": ["Doc lags behind"]}


def test_a_dispatched_proposal_reaches_the_planner_with_its_refs(tmp_path, start_server):
    node = _node_or_skip()
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(str(home), project="p")
    eng.declare_task("t1", "Release")
    buddy.append_buddy_turn(eng.project, "t1", {"kind": "chat", "question": "What needs fixing?", "answer": "drift", "proposals": [
        {"type": "dispatch", "label": "fix", "message": "Fix the drift", "refs": ["spec:docs/design/bar.md"]}]})
    _page(node, start_server(FakeEmbedder("m"), home=home), "dispatch")

    state = eng.get_blackboard_state()["tasks"]["t1"]
    turn = items_of(state["entries"])["planner@1"]
    ref = {"type": "file", "value": "docs/design/bar.md", "relation": "spec"}
    assert turn.why["kind"] == "message" and list(turn.refs) == [ref]
    assert item_work(turn, state)["reply"]["refs"] == [ref]  # what the planner's next run is given


def test_the_phone_home_dismisses_a_finding(tmp_path, start_server):
    node = _node_or_skip()
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(str(home), project="p")
    eng.declare_task("t1", "Release")
    buddy.append_buddy_turn(eng.project, "t1", {"kind": "inspect", "answer": "drift",
                                                "finding": {"severity": "warn", "title": "Doc lags behind"}})
    _page(node, start_server(FakeEmbedder("m"), home=home), "phone")
    assert [f["title"] for f in buddy.open_findings(eng.project, "t1")] == ["Doc lags behind"]
