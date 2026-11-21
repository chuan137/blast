"""The dashboard in a real DOM (jsdom): the Preact components, the HTML bridge, and the page as a whole.

Needs Node.js and jsdom: `npm install` in tests/integration/js. Without them these tests skip."""
import json
import os
import shutil
import subprocess
import tempfile
from importlib import resources
from pathlib import Path

import pytest

from blast.dashboard import replay_blackboard

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"


def board_state():
    """A replayed board: an item task with agents, reports, a question and a block, and a two-day chat task."""
    DAY = 86400.0
    T0 = 1_760_000_000.0   # an arbitrary day

    def rec(task, tag, n, kind, action, ts, **f):
        sep = '.' if kind == 'msg' else '#'
        return {"id": f"{tag}{sep}{n}", "task": task, "kind": kind, "action": action, "timestamp": ts,
                "author": f.pop("author", "agent"), **f}

    recs = []
    # ---- task 1: an item task with agents, reports, a question, a block, a drop
    P = "t_plan"
    recs += [rec(P, "t1", 1, "event", "TASK_CREATED", T0, author="human", number=1, title="Speed up calc", budget_max_turns=3,
                 tags=["auto"], target="Make add() fast", success="0 failures")]
    def item(n, key, role="explorer", ts=T0, **f):
        base = {"key": key, "title": f"Do {key}", "role": role, "model": None, "after": [], "max_attempts": 3,
                "final": False, "approve": False, "payload": None, "group": None, "summary": f"Do {key}"}
        return rec(P, "t1", n, "msg", "ITEM", ts + n, author="claude-planner", **(base | f))
    recs += [
      item(2, "planner@init", "planner", title="Plan the task", summary="Plan the task"),
      item(3, "audit", title="Audit calc.py", summary="Audit calc.py", group="measure"),
      item(4, "fix", "implementer", title="Fix add()", after=["audit"], summary="Fix add()"),
      item(5, "q", "human", title="Which API?", summary="Which API?"),
      item(6, "ok", "implementer", title="Ship it", after=["fix"], summary="Ship it"),
      item(7, "old", title="Old idea", summary="Old idea"),
      item(8, "chk", title="Check <perf> & more", after=["fix"], summary="Check", payload={"target": "Run pytest", "success": "0 failures"}),
    ]
    recs += [
      rec(P, "t1", 10, "event", "AGENT_STARTED", T0 + 10, role="planner", item="planner@init", pid=1, session_id="sess-1", model="opus", author="claude-planner"),
      rec(P, "t1", 11, "msg", "REPORT", T0 + 20, item="planner@init", author="claude-planner",
          summary="Explorer audits calc.py, then the implementer fixes add().\n\nWhy: the loop is O(n^2).", items=["audit", "fix", "q", "ok", "old", "chk"]),
      rec(P, "t1", 12, "event", "AGENT_FINISHED", T0 + 21, started="t1#10", outcome="ok", cost_usd=0.031, author="claude-planner",
          data={"usage": {"in": 10, "out": 20}, "models": {"claude-opus-5-5": 0.031}}),
      rec(P, "t1", 13, "event", "AGENT_STARTED", T0 + 30, role="explorer", item="audit", pid=2, session_id="sess-2", model="sonnet", author="claude-explorer"),
      rec(P, "t1", 14, "msg", "NOTE", T0 + 35, item="audit", author="claude-explorer", summary="Reading `calc.py` and **profiling** it."),
      rec(P, "t1", 15, "msg", "REPORT", T0 + 40, item="audit", author="claude-explorer", refs=["refs/t1.15-handoff.md"],
          summary="add() is quadratic: see `calc.py:12` and ~/proj/calc.py.\n\n- first point\n- second point\n\n```py\nfor i in x:\n    pass\n```\n\nDetails & <tags>."),
      rec(P, "t1", 16, "event", "AGENT_FINISHED", T0 + 41, started="t1#13", outcome="ok", cost_usd=0.02, author="claude-explorer",
          data={"models": {"claude-sonnet-5-5": 0.02}}),
      rec(P, "t1", 17, "msg", "COMMENT", T0 + 45, author="a person", summary="nice, thanks"),
      rec(P, "t1", 18, "msg", "DROP", T0 + 46, author="blast", keys=["old"], reason="superseded", summary="dropped old"),
      rec(P, "t1", 19, "msg", "HOLD", T0 + 47, author="blast", reason="lunch", summary="lunch"),
      rec(P, "t1", 20, "msg", "BLOCKED", T0 + 48, item="chk", author="claude-explorer", reason="no benchmark", summary="no benchmark"),
      rec(P, "t1", 21, "event", "AGENT_STARTED", T0 + 50, role="implementer", item="fix", pid=3, session_id="sess-3", model="sonnet", author="claude-implementer"),
      rec(P, "t1", 22, "msg", "NOTE", T0 + 55, item="fix", author="claude-implementer", summary="editing calc.py"),
      rec(P, "t1", 23, "msg", "ASK", T0 + 56, item="q", author="claude-implementer", summary="Use the old API or the new one?"),
      # chk is retried after its block: the first attempt becomes a collapsed "prior" block
      rec(P, "t1", 30, "msg", "RETRY", T0 + 49, item="chk", author="human", note="try with a benchmark", summary="retry"),
      rec(P, "t1", 31, "event", "AGENT_STARTED", T0 + 52, role="explorer", item="chk", pid=4, session_id="sess-4", model="sonnet", author="claude-explorer"),
      rec(P, "t1", 32, "event", "AGENT_FINISHED", T0 + 58, started="t1#31", outcome="error", cost_usd=0.01, author="claude-explorer"),
      # a run that belongs to no item draws as a card
      rec(P, "t1", 33, "event", "AGENT_STARTED", T0 + 61, role="reviewer", pid=5, session_id="sess-5", model="opus", author="claude-reviewer"),
      rec(P, "t1", 34, "msg", "REPORT", T0 + 62, author="claude-reviewer", refs=["refs/t1.34-review.md"], summary="Looks fine.\n\nOne nit."),
      rec(P, "t1", 35, "event", "AGENT_FINISHED", T0 + 63, started="t1#33", outcome="ok", cost_usd=0.015, author="claude-reviewer"),
      rec(P, "t1", 24, "msg", "DECIDER_CHECK", T0 + 60, author="claude-planner", verdict="CONTINUE", summary="Keep going: the fix is in progress."),
    ]
    # ---- task 2: a plain deliberation across two days
    C = "t_chat"
    recs += [rec(C, "t2", 1, "event", "TASK_CREATED", T0 + 100, author="human", number=2, title="Pick a cache", budget_max_turns=3)]
    for n, (act, who, text, ts) in enumerate([
        ("PROPOSE", "agent-a", "Use an LRU cache.\n\nIt is simple and **fast**; see `cache.py`.", T0 + 110),
        ("CRITIQUE", "agent-b", "LRU ignores cost. What about [ARC](https://example.com/arc)?", T0 + 120),
        ("PROPOSE", "agent-b", "Then ARC, with a size cap of 1_000.", T0 + 125),
        ("SPIKE_RESULT", "agent-a", "ARC hit rate 91% vs 84%.\n\n| a | b |\n|---|---|\n| 1 | 2 |", T0 + DAY + 130),
    ], start=2):
        recs.append(rec(C, "t2", n, "msg", act, ts, author=who, summary=text))
    recs += [
      rec(C, "t2", 7, "event", "TASK_UPDATED", T0 + DAY + 135, author="human", changes={"budget_max_turns": 5, "status": "EXPLORING"}, reason="Deep spike required"),
      rec(C, "t2", 8, "msg", "DECIDER_CHECK", T0 + DAY + 140, author="decider", verdict="STOP", summary="Settled on ARC."),
      rec(C, "t2", 9, "msg", "RESOLVE_TASK", T0 + DAY + 141, author="decider", summary="ARC it is."),
    ]
    with tempfile.TemporaryDirectory() as d:
        bb = Path(d) / "blackboard.jsonl"
        bb.write_text("".join(json.dumps(r) + "\n" for r in recs))
        state = replay_blackboard(bb)
    for t in state["tasks"]:  # a git summary on an item, as the server attaches it
        for it in t.get("items") or []:
            if it["key"] == "audit":
                it["git"] = {"files": [{"path": "calc.py", "added": 3, "deleted": 1}], "commits": ["abc fix"],
                             "added": 3, "deleted": 1, "diff_ref": "refs/t1/audit.diff"}
    return state


@pytest.fixture(scope="module")
def node():
    exe = shutil.which("node")
    if not exe:
        pytest.skip("node is not installed")
    if not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("jsdom is not installed: run `npm install` in tests/integration/js")
    return exe


@pytest.fixture(scope="module")
def run(node, tmp_path_factory):
    state = tmp_path_factory.mktemp("dom") / "state.json"
    state.write_text(json.dumps(board_state()))
    env = {"PATH": os.environ["PATH"], "STATE": str(state),
           "STATIC": str(resources.files("blast").joinpath("static")),
           "GOLDEN": str(JS / "golden"),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}  # dates in the markup depend on both
    if os.environ.get("UPDATE_GOLDEN"):   # rewrite golden/*.json from the drawn thread; review the diff
        env["UPDATE_GOLDEN"] = os.environ["UPDATE_GOLDEN"]

    def go(script):
        res = subprocess.run([node, "--import", "./register.mjs", script], cwd=JS, env=env,
                             capture_output=True, text=True, timeout=120)
        assert res.returncode == 0, res.stdout + res.stderr
        return res.stdout
    return go


def test_the_list_views_draw_their_rows_and_reuse_nodes_on_refresh(run):
    assert "ALL OK" in run("components.mjs")


def test_the_settings_page_shows_sources_saves_on_change_and_resets(run):
    assert "SETTINGS OK" in run("settings_page.mjs")


def test_the_html_bridge_draws_what_innerhtml_would_and_keeps_state(run):
    assert "BRIDGE OK" in run("bridge.mjs")


def test_the_page_draws_its_threads_through_the_bridge_and_keeps_what_the_reader_did(run):
    assert "PAGE OK" in run("page.mjs")


def test_the_url_names_the_task_and_item_and_follows_back_and_forward(run):
    assert "ROUTE OK" in run("route.mjs")


def test_a_questions_thread_draws_comments_the_working_line_and_retry(node):
    from test_dashboard_js import _question_task
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "TASK": json.dumps(_question_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "question_thread.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "QUESTION OK" in res.stdout


def test_an_open_human_item_is_one_form_card_with_four_field_types(node):
    from test_dashboard_js import _card_task
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "TASK": json.dumps(_card_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "question_card.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "CARD OK" in res.stdout


def test_a_thread_root_draws_its_ask_as_a_comment_and_the_resolved_line(node):
    from test_dashboard_js import _root_task
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "OPEN": json.dumps(_root_task()), "DONE": json.dumps(_root_task("approve")), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "root_thread.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ROOT OK" in res.stdout


def _item_card_task():
    def item(key, state, role="implementer", **kw):
        base = {"key": key, "title": key, "role": role, "state": state, "stored": state, "waits_for": None, "after": [],
                "ask": None, "resolved": None, "attempts": 0, "turns": 0, "cost_usd": 0.0, "parent": None, "next": None,
                "next_chosen": None, "yields": 0, "form": None}
        base.update(kw)
        return base
    msgs, events = [], []
    def start(i, seq, key, ts, sid):
        events.append({"id": i, "seq": seq, "timestamp": ts, "kind": "event", "action": "AGENT_STARTED", "item": key,
                       "role": "implementer", "author": "claude-implementer", "session_id": sid, "model": "sonnet-5-5"})
    def finish(i, seq, ts, started, outcome="ok", sid="sid123456789", cost=0.5):
        events.append({"id": i, "seq": seq, "timestamp": ts, "kind": "event", "action": "AGENT_FINISHED", "started": started,
                       "outcome": outcome, "session_id": sid, "cost_usd": cost, "data": {"models": {"sonnet-5-5": {}}}})
    def msg(i, seq, ts, action, key, **kw):
        msgs.append({"id": i, "seq": seq, "timestamp": ts, "kind": "msg", "action": action, "item": key,
                     "author": "claude-implementer", **kw})
    start("t1#1", 1, "a", 1000, "sid123456789"); msg("t1.2", 2, 1010, "REPORT", "a", summary="Phase 0 is done: all gone."); finish("t1#3", 3, 1020, "t1#1")
    start("t1#4", 4, "retry", 1100, "s-r1"); finish("t1#5", 5, 1110, "t1#4", outcome="error", sid="s-r1")
    start("t1#6", 6, "retry", 1120, "s-r2"); msg("t1.7", 7, 1125, "REPORT", "retry", summary="Second try worked."); finish("t1#8", 8, 1130, "t1#6", sid="s-r2")
    start("t1#9", 9, "blk", 1200, "s-b"); msg("t1.10", 10, 1205, "BLOCKED", "blk", reason="no benchmark", summary="no benchmark"); finish("t1#11", 11, 1210, "t1#9", sid="s-b")
    start("t1#12", 12, "run", 1300, "s-run")
    items = [
        item("a", "done", title="Phase 0: first", after=["init"], template="implementer@1", added_at=900, turns=1, cost_usd=0.5, next_chosen="review",
             payload={"target": "Do the first phase.", "success": "tests pass"},
             form={"fields": [], "values": {"verdict": "pass", "summary": "x", "findings": "### Key findings\n- **Root cause** — missing check.\n  - Evidence: `blast/core/forms.py:124`."}}),
        item("init", "done"), item("review", "waiting"),
        item("retry", "done", turns=2), item("blk", "blocked", turns=1), item("wait", "waiting", after=["init"]),
        item("drop", "dropped"), item("run", "running", turns=1), item("start", "ready"),
        item("hq", "waiting", role="human", waits_for="answer", by="a"),
        item("appr", "waiting", waits_for="approval"),
    ]
    return {"id": "t1", "status": "EXPLORING", "files": [], "events": events, "turns": [{"entries": msgs}], "items": items}


def test_the_item_thread_opens_with_one_item_card_whose_output_covers_every_state(node):
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "TASK": json.dumps(_item_card_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "item_card.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ITEMCARD OK" in res.stdout


def test_the_main_timeline_draws_a_human_item_inline_and_every_title_opens_its_thread(node):
    from test_dashboard_js import _card_task
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "TASK": json.dumps(_card_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "story_block.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "STORY OK" in res.stdout
