"""Dashboard behavior exercised with a real Node.js runtime."""
import json
import re
import shutil
import subprocess

import pytest

from blast.dashboard import ui_html

pytestmark = pytest.mark.integration


def test_dashboard_search_box_matches_like_the_cli():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    fn = re.search(r"function taskMatchesSearch\(t, search\) \{.*?\n    \}\n", html, re.S).group(0)
    tasks = [{"id": "hand", "number": 1, "title": "Rename topics to tasks"},
             {"id": "t2", "number": 2, "title": "Rename the queue to jobs"}]
    script = fn + f"""
const tasks = {json.dumps(tasks)};
const out = {{}};
for (const q of ["1", "#1", "t1", "2", "#2", "t2", "hand", "rename", "queue jobs", "#9"]) {{
  out[q] = tasks.filter(t => taskMatchesSearch(t, q.toLowerCase())).map(t => t.id);
}}
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["1"] == res["#1"] == res["t1"] == ["hand"]
    assert res["2"] == res["#2"] == res["t2"] == ["t2"]
    assert res["hand"] == ["hand"]
    assert res["rename"] == ["hand", "t2"] and res["queue jobs"] == ["t2"] and res["#9"] == []


def _functions(html, *names):
    return "".join(re.search(rf"    function {n}\(.*?\n    \}}\n", html, re.S).group(0) for n in names)


def test_dashboard_lists_items_by_state_and_what_waits_for_a_person_first():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + _functions(
        html, "itemsOf", "countItems", "itemStateKey", "itemStateLabel", "renderItemsPanel", "planNext")
    task = {"status": "EXPLORING", "runs": [], "held": None, "idle": None, "waiting_on_person": ["ok"], "items": [
        {"key": "lru", "title": "Measure LRU", "role": "explorer", "after": [], "group": "measure",
         "state": "done", "waits_for": None, "result": "12 MB"},
        {"key": "ok", "title": "Approve the switch", "role": "implementer", "after": ["lru"], "group": None,
         "state": "waiting", "waits_for": "approval", "result": None},
        {"key": "x", "title": "Try <x>", "role": "explorer", "after": [], "group": "measure",
         "state": "blocked", "waits_for": None, "result": "no bench"}]}
    script += f"""
const t = {json.dumps(task)};
console.log(JSON.stringify({{panel: renderItemsPanel(t), next: planNext(t),
  held: planNext(Object.assign({{}}, t, {{held: "lunch"}})), none: renderItemsPanel({{items: []}})}}));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    panel = res["panel"]
    assert panel.index("Waiting for you") < panel.index("<b>ok</b>") < panel.index("measure") < panel.index("<b>lru</b>")
    assert 'data-s="you">needs approval' in panel and 'data-s="blocked">blocked' in panel
    assert "after lru" in panel and "report: 12 MB" in panel and "blocked: no bench" in panel and "Try &lt;x&gt;" in panel
    assert res["next"] == "you approve or reject <b>ok</b>" and res["held"].startswith("held:") and res["none"] == ""
