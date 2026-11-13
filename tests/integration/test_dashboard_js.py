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


def _vars(html, *names):
    return "".join(re.search(rf"    var {n} = .*?;\n", html).group(0) for n in names)


STORY_STUBS = """
const renderLead = s => '<p>' + escapeHtml(s) + '</p>', cleanLead = s => s, fmtFull = String, ICON_PLUS = '';
const splitSummary = s => ({head: String(s).split('\\n')[0]}), fmtClock = ts => '@' + ts;
const renderFileLink = f => '<a>' + escapeHtml(f.path) + '</a>', eventRow = o => o.label + '|' + o.headHtml;
"""


def test_dashboard_tells_an_item_task_as_a_story():
    """One block per item, in the order its work started; planned items follow, in board order;
    ITEM and REPORT records never show twice; DROP is one quiet line."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "itemStateLabel", "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock",
        "renderQuietRow", "planNext")
    item = lambda key, title, role, state, **kw: {"key": key, "title": title, "role": role, "model": None,
                                                 "after": [], "group": None, "final": False, "state": state,
                                                 "waits_for": None, "result": None, **kw}
    msg = lambda n, ts, action, author, **kw: {"id": f"t1.{n}", "seq": n, "timestamp": ts, "action": action,
                                               "author": author, "kind": "msg", **kw}
    task = {"status": "EXPLORING", "held": None, "idle": None, "events": [], "items": [
        item("planner@init", "Plan the task", "planner", "done"),
        item("audit", "Audit calc.py", "explorer", "done"),
        item("fix", "Fix add()", "implementer", "running", after=["audit"]),
        item("old", "Old idea", "explorer", "dropped"),
        item("check", "Re-run tests", "explorer", "waiting", after=["fix"]),
        item("ok", "Ship it", "implementer", "waiting", waits_for="approval")],
      "runs": [
        {"item": "planner@init", "role": "planner", "author": "claude-planner", "started": "t1#1",
         "started_at": 10, "finished_at": 20, "cost_usd": 0.03, "outcome": "ok", "active": False},
        {"item": "audit", "role": "explorer", "author": "claude-explorer", "started": "t1#2",
         "started_at": 30, "finished_at": 40, "cost_usd": 0.02, "outcome": "ok", "active": False},
        {"item": "fix", "role": "implementer", "author": "claude-implementer", "started": "t1#3",
         "started_at": 50, "active": True}],
      "turns": [{"entries": [
        msg(1, 5, "ITEM", "blast", key="planner@init", summary="Plan the task"),
        msg(2, 19, "REPORT", "claude-planner", item="planner@init", summary="Explorer audits calc.py\n\nwhy",
            items=["audit", "fix", "old", "check", "ok"]),
        msg(3, 19.5, "ITEM", "claude-planner", key="audit", summary="Audit calc.py"),
        msg(4, 39, "REPORT", "claude-explorer", item="audit", summary="add() subtracts <b>", refs=["refs/t4.4-handoff.md"]),
        msg(5, 42, "COMMENT", "a person", summary="nice"),
        msg(6, 45, "DROP", "blast", keys=["old"], reason="superseded"),
        msg(7, 55, "NOTE", "claude-implementer", summary="editing calc.py"),
      ]}]}
    script += f"""
const t = {json.dumps(task)};
const s = storyItems(t);
const blocks = {{}};
s.past.concat(s.future).forEach(b => {{ if (b.kind === 'block') blocks[b.it.key] = renderStoryBlock(t, b); }});
console.log(JSON.stringify({{
  past: s.past.map(x => x.kind === 'block' ? x.it.key : x.kind + ':' + x.e.action),
  future: s.future.map(b => b.it.key), blocks: blocks,
  drop: renderQuietRow(t, s.past.find(x => x.kind === 'quiet').e), next: planNext(t)}}));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["past"] == ["planner@init", "audit", "entry:COMMENT", "quiet:DROP", "fix"]
    assert res["future"] == ["check", "ok"] and "old" not in res["blocks"]
    b = res["blocks"]
    assert "sb-done" in b["planner@init"] and "Explorer audits calc.py" in b["planner@init"] and "why" not in b["planner@init"]
    assert "sb-done" in b["audit"] and "add() subtracts &lt;b&gt;" in b["audit"] and "refs/t4.4-handoff.md" in b["audit"]
    assert "@30 · 10s · $0.020" in b["audit"] and "Audit calc.py" in b["audit"]
    assert "sb-running" in b["fix"] and "editing calc.py" in b["fix"] and "working" in b["fix"]
    assert "sb-planned" in b["check"] and "after fix" in b["check"]
    assert "sb-you" in b["ok"] and "needs your approval" in b["ok"]
    assert "dropped <b>Old idea</b>" in res["drop"] and "superseded" in res["drop"]
    assert res["next"] == "you approve or reject <b>ok</b>"
