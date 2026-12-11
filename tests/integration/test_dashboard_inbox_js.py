"""The Inbox action rows: the pure collect/sort rules (lib/inbox.js) run under Node,
the view runs in jsdom (needs `npm install` in tests/integration/js; without it that test skips)."""
import os
import re
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"
STATIC = Path(str(resources.files("blast").joinpath("static")))
ROLES = "planner|explorer|implementer|reviewer|tester|chair|discussant|engineer"


def _node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def _run(script):
    env = {"PATH": os.environ["PATH"], "STATIC": str(STATIC), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([_node(), "--import", "./register.mjs", script], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr


def test_inbox_rules_collect_four_kinds_and_sort_by_activity():
    _run("inbox_model.mjs")


def test_inbox_action_rows_open_tasks_and_update_checklists():
    if not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("jsdom is not installed: run `npm install` in tests/integration/js")
    _run("inbox_view.mjs")


def test_inbox_code_takes_colors_and_role_names_from_shared_tokens():
    for f in (STATIC / "app" / "inbox.js", STATIC / "app" / "lib" / "inbox.js"):
        src = f.read_text()
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", src), f"{f.name}: literal hex color"
        assert not re.search(r"\brgba?\(", src), f"{f.name}: literal rgb() color"
        assert not re.search(rf"['\"](?:{ROLES})['\"]", src), f"{f.name}: hard-coded role name"
