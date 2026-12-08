"""The Backlog view and the sidebar tag filter: the pure column/card/tag rules (lib/backlog.js) run under Node,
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


def test_backlog_columns_cards_and_tag_moves_follow_the_rules():
    """Columns (state before tags), the card's fields, Start, the tag change of a drop, the sidebar tag filter."""
    _run("backlog_model.mjs")


def test_backlog_view_draws_six_columns_and_moves_cards_with_requests():
    """The view in a DOM: columns and counts, Start on unstarted cards, drops that send or refuse a request,
    a failed Start that keeps the card in place, click to open."""
    if not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("jsdom is not installed: run `npm install` in tests/integration/js")
    _run("backlog_view.mjs")


def test_backlog_code_takes_colors_and_role_names_from_shared_tokens():
    """No literal colors and no role names in the Backlog code: those come from the shared CSS tokens and
    the board's role data."""
    files = sorted(set(STATIC.glob("app/**/backlog*.js")) | {STATIC / "app" / "lib" / "backlog.js"})
    files = [f for f in files if f.exists()]
    assert files, "the Backlog code (app/backlog.js or app/lib/backlog.js) is missing"
    for f in files:
        src = f.read_text()
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", src), f"{f.name}: literal hex color"
        assert not re.search(r"\brgba?\(", src), f"{f.name}: literal rgb() color"
        assert not re.search(rf"['\"](?:{ROLES})['\"]", src), f"{f.name}: hard-coded role name"
