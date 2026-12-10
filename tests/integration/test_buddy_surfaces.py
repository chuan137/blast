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
from blast.agents import buddy
from blast.agents.traits import default_role_traits
from blast.cli import main
from blast.core.projects import init_project

from conftest import FakeEmbedder

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"


def _claude(cmd, cwd, env, timeout, cancel):
    sid = cmd[cmd.index("--resume" if "--resume" in cmd else "--session-id") + 1]
    return json.dumps({"result": "STUB-ANSWER", "session_id": sid, "total_cost_usd": 0}), "", 0


def test_cli_workspace_and_inbox_show_the_same_ticks(tmp_path, start_server, capsys):
    node = shutil.which("node")
    if not node or not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("needs node and `npm install` in tests/integration/js")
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

    def page(step):
        env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
               "URL": srv.url, "STEP": step, "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
        res = subprocess.run([node, "--import", "./register.mjs", "surfaces.mjs"], cwd=JS, env=env,
                             capture_output=True, text=True, timeout=120)
        assert res.returncode == 0 and "SURFACES OK" in res.stdout, res.stdout + res.stderr

    def boxes():
        out = cli("show", "t1/human-todos")
        return {i: f"[x] Step {i}" in out for i in "abcd" if f"] Step {i}" in out}

    cli("check", "t1/human-todos", "d")
    page("tick")
    assert boxes() == {"a": True, "b": True, "c": False, "d": True}
    page("finish")
    assert boxes() == {"a": True, "b": True, "c": True, "d": True}
    assert "state done" in cli("show", "t1/human-todos")
