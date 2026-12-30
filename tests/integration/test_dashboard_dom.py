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


def _shaped(f):
    """Record fields as the writers store them: a summary written as text is split into {title, points}
    (the CLI's split) and each ref given as shorthand is typed (``parse_ref``, the CLI's boundary)."""
    from blast.core.common import parse_ref, split_summary
    if isinstance(f.get("summary"), str):
        f["summary"] = split_summary(f["summary"])
    if f.get("refs"):
        f["refs"] = [r if isinstance(r, dict) else parse_ref(r) for r in f["refs"]]
    return f


def _with_patches(recs):
    """``recs`` with the ITEM_UPDATED each record's write would have appended right after it (the
    transition table's patches, ``items.Replay``), as a board the engine writes has them."""
    from blast.core.items import Replay
    rep, out = Replay(), []
    for r in recs:
        out.append(r)
        before = len(rep.patches)
        rep.add(r)
        tag = str(r["id"]).replace("#", ".").split(".")[0]
        out += [{"id": f"{tag}#{9000 + before + i}", "task": r["task"], "kind": "event", "action": "ITEM_UPDATED",
                 "timestamp": r.get("timestamp"), "author": "blast", "item": p["item"], "changes": p["changes"],
                 "cause": r["id"]} for i, p in enumerate(rep.patches[before:], 1)]
    return out


def replay_records(recs):
    """The dashboard's replay of ``recs``, written as one board per task under a scratch project
    (tasks/t<n>/board.jsonl). A task name that is not t<n> is renumbered by first appearance."""
    from blast.setup.projects import Project
    from blast.setup.settings import write_settings
    names = {}
    for r in recs:
        names.setdefault(r["task"], f"t{len(names) + 1}" if r["task"] not in {f"t{i}" for i in range(1, 99)} else r["task"])
    with tempfile.TemporaryDirectory() as d:
        project = Project(id="scratch", dir=Path(d))
        for name, tid in names.items():
            project.board_file(tid).parent.mkdir(parents=True, exist_ok=True)
            project.board_file(tid).write_text("".join(json.dumps(r) + "\n" for r in _with_patches(
                [{**r, "task": tid} for r in recs if r["task"] == name])))
            closing = [r for r in recs if r["task"] == name and r.get("action") == "RESOLVE_TASK"]
            if closing:  # the file is the task's state: a RESOLVE_TASK on the board is only its copy
                write_settings(project.dir, tid, {"run": "closed", "outcome": closing[-1].get("outcome", "RESOLVED")})
        state = replay_blackboard(project)
    back = {tid: name for name, tid in names.items()}
    for t in state["tasks"]:  # the pages under test name these tasks by their fixture names
        t["id"] = back[t["id"]]
    return state


def board_state():
    """A replayed board: an item task with agents, reports, a question and a block, and a two-day chat task."""
    DAY = 86400.0
    T0 = 1_760_000_000.0   # an arbitrary day

    def rec(task, tag, n, kind, action, ts, **f):
        sep = '.' if kind == 'msg' else '#'
        return {"id": f"{tag}{sep}{n}", "task": task, "kind": kind, "action": action, "timestamp": ts,
                "author": f.pop("author", "agent"), **_shaped(f)}

    recs = []
    # ---- task 1: an item task with agents, reports, a question, a block, a drop
    P = "t_plan"
    recs += [rec(P, "t1", 1, "event", "TASK_CREATED", T0, author="human", number=1, title="Speed up calc",
                 tags=["auto"], goal="Make add() fast", constraints=["0 failures"])]
    def item(n, key, role="explorer", ts=T0, **f):
        base = {"key": key, "title": f"Do {key}", "role": role, "model": None, "after": [], "max_attempts": 3,
                "final": False, "group": None}
        return rec(P, "t1", n, "msg", "ITEM", ts + n, author="claude-planner", **(base | f))
    recs += [
      item(2, "planner@init", "planner", title="Plan the task"),
      item(3, "audit", title="Audit calc.py", group="measure"),
      item(4, "fix", "implementer", title="Fix add()", after=["audit"]),
      item(5, "q", "human", title="Which API?"),
      item(6, "ok", "implementer", title="Ship it", after=["fix"]),
      item(7, "old", title="Old idea"),
      item(8, "chk", title="Check <perf> & more", after=["fix"], goal="Run pytest", constraints=["0 failures"]),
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
      rec(P, "t1", 18, "msg", "DROP", T0 + 46, author="blast", keys=["old"], summary="superseded"),
      rec(P, "t1", 20, "msg", "BLOCKED", T0 + 48, item="chk", author="claude-explorer", summary="no benchmark"),
      rec(P, "t1", 21, "event", "AGENT_STARTED", T0 + 50, role="implementer", item="fix", pid=3, session_id="sess-3", model="sonnet", author="claude-implementer"),
      rec(P, "t1", 22, "msg", "NOTE", T0 + 55, item="fix", author="claude-implementer", summary="editing calc.py"),
      # chk is retried after its block: the first attempt becomes a collapsed "prior" block
      rec(P, "t1", 30, "msg", "RETRY", T0 + 49, item="chk", author="human", note="try with a benchmark", summary="retry"),
      rec(P, "t1", 31, "event", "AGENT_STARTED", T0 + 52, role="explorer", item="chk", pid=4, session_id="sess-4", model="sonnet", author="claude-explorer"),
      rec(P, "t1", 32, "event", "AGENT_FINISHED", T0 + 58, started="t1#31", outcome="error", cost_usd=0.01, author="claude-explorer"),
      # a run that belongs to no item draws as a card
      rec(P, "t1", 33, "event", "AGENT_STARTED", T0 + 61, role="reviewer", pid=5, session_id="sess-5", model="opus", author="claude-reviewer"),
      rec(P, "t1", 34, "msg", "REPORT", T0 + 62, author="claude-reviewer", refs=["refs/t1.34-review.md"], summary="Looks fine.\n\nOne nit."),
      rec(P, "t1", 35, "event", "AGENT_FINISHED", T0 + 63, started="t1#33", outcome="ok", cost_usd=0.015, author="claude-reviewer"),
      rec(P, "t1", 24, "msg", "CHECKPOINT", T0 + 60, author="claude-planner", summary="Keep going: the fix is in progress."),
    ]
    # ---- task 2: a plain deliberation across two days
    C = "t_chat"
    recs += [rec(C, "t2", 1, "event", "TASK_CREATED", T0 + 100, author="human", number=2, title="Pick a cache")]
    for n, (act, who, text, ts) in enumerate([
        ("CHECKPOINT", "agent-a", "Use an LRU cache.\n\nIt is simple and **fast**; see `cache.py`.", T0 + 110),
        ("CHECKPOINT", "agent-b", "LRU ignores cost. What about [ARC](https://example.com/arc)?", T0 + 120),
        ("CHECKPOINT", "agent-b", "Then ARC, with a size cap of 1_000.", T0 + 125),
        ("CHECKPOINT", "agent-a", "ARC hit rate 91% vs 84%.\n\n- ARC: 91% on the trace\n- LRU: 84%", T0 + DAY + 130),
    ], start=2):
        recs.append(rec(C, "t2", n, "msg", act, ts, author=who, summary=text))
    recs += [
      rec(C, "t2", 7, "event", "TASK_UPDATED", T0 + DAY + 135, author="human", changes={"run": "running"}, reason="Deep spike required"),
      rec(C, "t2", 8, "msg", "CHECKPOINT", T0 + DAY + 140, author="decider", summary="Settled on ARC."),
      rec(C, "t2", 9, "msg", "RESOLVE_TASK", T0 + DAY + 141, author="decider", summary="ARC it is."),
    ]
    state = replay_records(recs)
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
           "STATIC": str(resources.files("blast_data.static")),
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


def test_the_memory_candidates_panel_lists_filters_and_reviews_each_candidate(run):
    assert "STAGING OK" in run("staging_panel.mjs")


def test_shared_field_helpers_preserve_values_and_classify_semantic_choices(run):
    assert "FIELDS OK" in run("fields.mjs")


def test_compact_agent_fields_and_right_panel_accordions_share_the_same_values(run):
    assert "FIELD RENDERING OK" in run("field_rendering.mjs")


def test_the_html_bridge_draws_what_innerhtml_would_and_keeps_state(run):
    assert "BRIDGE OK" in run("bridge.mjs")


def test_the_page_draws_its_threads_through_the_bridge_and_keeps_what_the_reader_did(run):
    assert "PAGE OK" in run("page.mjs")


def test_the_url_names_the_task_and_item_and_follows_back_and_forward(run):
    assert "ROUTE OK" in run("route.mjs")


def test_what_content_opens_in_the_right_panel_is_a_history_step_of_its_own(run):
    assert "PANEL OK" in run("panel_history.mjs")


def test_folds_survive_a_reload_and_a_bad_store_gives_the_defaults():
    """store.expand hydrates from localStorage 'blast-panels', saves what is set, caps the entries, and a
    missing, throwing or corrupt store falls back to the defaults (a stub storage; no jsdom needed)."""
    exe = shutil.which("node")
    if not exe:
        pytest.skip("node is not installed")
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static"))}
    res = subprocess.run([exe, "--import", "./register.mjs", "panel_store.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PANELS OK" in res.stdout


def test_a_questions_thread_draws_comments_the_working_line_and_retry(node):
    from test_dashboard_js import _question_task
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TASK": json.dumps(_question_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "question_thread.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "QUESTION OK" in res.stdout


def test_an_open_human_item_is_one_form_card_with_four_field_types(node):
    from test_dashboard_js_cards import _card_task
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TASK": json.dumps(_card_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "question_card.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "CARD OK" in res.stdout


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
                     "author": "claude-implementer", **_shaped(kw)})
    start("t1#1", 1, "a", 1000, "sid123456789"); msg("t1.2", 2, 1010, "REPORT", "a", summary="Phase 0 is done: all gone."); finish("t1#3", 3, 1020, "t1#1")
    start("t1#4", 4, "retry", 1100, "s-r1"); finish("t1#5", 5, 1110, "t1#4", outcome="error", sid="s-r1")
    start("t1#6", 6, "retry", 1120, "s-r2"); msg("t1.7", 7, 1125, "REPORT", "retry", summary="Second try worked."); finish("t1#8", 8, 1130, "t1#6", sid="s-r2")
    start("t1#9", 9, "blk", 1200, "s-b"); msg("t1.10", 10, 1205, "BLOCKED", "blk", summary="no benchmark"); finish("t1#11", 11, 1210, "t1#9", sid="s-b")
    start("t1#12", 12, "run", 1300, "s-run")
    items = [
        item("a", "done", title="Phase 0: first", after=["init"], template="implementer@1", added_at=900, turns=1, cost_usd=0.5, next_chosen="review",
             goal="Do the first phase.", constraints=["tests pass"],
             refs=[{"type": "file", "value": "docs/design/projects.md", "relation": "spec"}, {"type": "task", "value": "t46"}],
             form={"fields": [{"name": "verdict", "type": "choice", "display": "chip", "fill": "output"}], "values": {"verdict": "pass", "summary": "x", "findings": "### Key findings\n- **Root cause** — missing check.\n  - Evidence: `blast/core/forms.py:124`."}}),
        item("init", "done"), item("review", "waiting"),
        item("retry", "done", turns=2), item("blk", "blocked", turns=1), item("wait", "waiting", after=["init"]),
        item("drop", "dropped"), item("run", "running", turns=1), item("start", "ready"),
        item("hq", "waiting", role="human", waits_for="answer", by="a"),
    ]
    return {"id": "t1", "run": "running", "files": [], "events": events, "turns": [{"entries": msgs}], "items": items}


def test_the_item_thread_opens_with_one_item_card_whose_output_covers_every_state(node):
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TASK": json.dumps(_item_card_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "item_card.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ITEMCARD OK" in res.stdout


def test_the_main_timeline_draws_a_human_item_inline_and_every_title_opens_its_thread(node):
    from test_dashboard_js_cards import _card_task
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TASK": json.dumps(_card_task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "story_block.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "STORY OK" in res.stdout


def result_state():
    """Three resolved item tasks for the Result card (docs/design/step-outputs-and-diff.md, Result card):
    t_close (a planner --close with a reviewed diff), t_docs (a person resolved a research task: no diff,
    a handoff and findings), t_bare (resolved with nothing but its words)."""
    T0 = 1_760_000_000.0
    recs = []

    def rec(task, n, kind, action, ts, **f):
        return {"id": f"{task}{'.' if kind == 'msg' else '#'}{n}", "task": task, "kind": kind, "action": action,
                "timestamp": T0 + ts, "author": f.pop("author", "agent"), **_shaped(f)}

    def item(task, n, key, role, **f):
        base = {"key": key, "title": f.pop("title", f"Do {key}"), "role": role, "model": None, "after": [], "max_attempts": 3,
                "final": False, "group": None}
        return rec(task, n, "msg", "ITEM", n, author="claude-planner", **(base | f))

    def ran(task, n, key, role, ts, git=None, said=()):   # a run with what it wrote (its REPORT at ts + 3)
        data = {"git": git} if git else {}
        return [rec(task, n, "event", "AGENT_STARTED", ts, role=role, item=key, pid=n, author=f"claude-{role}"), *said,
                rec(task, n + 1, "event", "AGENT_FINISHED", ts + 5, started=f"{task}#{n}", outcome="ok", author=f"claude-{role}", data=data)]

    C = "t_close"
    recs += [rec(C, 1, "event", "TASK_CREATED", 0, author="human", number=1, title="Swap the cache", tags=["auto"], worktree=True),
             item(C, 3, "impl", "implementer", title="Swap to LRU"),
             item(C, 4, "rev", "reviewer", title="Review the swap", after=["impl"]),
             item(C, 5, "planner@close", "planner", title="Close", after=["rev"])]
    recs += ran(C, 10, "impl", "implementer", 10, {"files": [{"path": "blast/cache.py", "status": "modified", "added": 30, "deleted": 5},
                                                            {"path": "tests/test_cache.py", "status": "added", "added": 12, "deleted": 0}],
                                                  "added": 42, "deleted": 5, "diff_ref": "refs/t_close/impl.diff"},
               [rec(C, 12, "msg", "REPORT", 13, item="impl", author="claude-implementer", summary="LRU fits the cap.",
                    refs=["refs/t_close.12-handoff.md"])])
    recs += ran(C, 20, "rev", "reviewer", 20, None, [rec(C, 22, "msg", "REPORT", 23, item="rev", author="claude-reviewer",
                                                         summary="Pass: holds.", form={"verdict": "pass"})])
    recs += ran(C, 30, "planner@close", "planner", 30, None, [
        rec(C, 32, "msg", "REPORT", 33, item="planner@close", author="claude-planner", close="RESOLVED",
            summary="Tree-pair diffs for every step; the cache now fits.", refs=["refs/t_close.32-handoff.md"]),
        rec(C, 33, "msg", "RESOLVE_TASK", 33.5, author="claude-planner", outcome="RESOLVED",
            summary="Tree-pair diffs for every step; the cache now fits.", refs=[{"type": "record", "value": "t_close.32"}])])

    # The same close, requested by a person and read by the persistent planner.
    conversation = json.loads(json.dumps(recs).replace("t_close", "t_request").replace("planner@close", "planner"))
    start = next(i for i, r in enumerate(conversation) if r["id"] == "t_request#30")
    request = rec("t_request", 29, "msg", "HUMAN_REPLY", 29, item="planner", author="human",
                  summary="Close this task as RESOLVED", card=True)
    conversation[start]["work"] = {"from": [request["id"]]}
    earlier = ran("t_request", 24, "planner", "planner", 24, said=[
        rec("t_request", 26, "msg", "REPORT", 27, item="planner", author="claude-planner", summary="Prior round.")])
    conversation[start:start] = [*earlier, request]
    recs.extend(conversation)

    D = "t_docs"
    recs += [rec(D, 1, "event", "TASK_CREATED", 100, author="human", number=2, title="Survey caches", tags=["auto"]),
             item(D, 2, "scan", "explorer", title="Survey cache options")]
    recs += ran(D, 10, "scan", "explorer", 110, {"files": [], "added": 0, "deleted": 0}, [
        rec(D, 12, "msg", "REPORT", 113, item="scan", author="claude-explorer", summary="ARC beats LRU on hit rate.",
            refs=["refs/t_docs.12-handoff.md"], form={"findings": "ARC 91% vs LRU 84% on the trace", "recommendation": "proceed"})])
    recs += [rec(D, 13, "msg", "RESOLVE_TASK", 120, author="human", outcome="RESOLVED", summary="Go with ARC; the survey settles it.")]

    B = "t_bare"
    recs += [rec(B, 1, "event", "TASK_CREATED", 200, author="human", number=3, title="Nothing to do", tags=["auto"]),
             item(B, 2, "look", "planner", title="Plan")]
    recs += ran(B, 10, "look", "planner", 210, None, [rec(B, 12, "msg", "REPORT", 213, item="look", author="claude-planner",
                                                          summary="Nothing needed.")])
    recs += [rec(B, 13, "msg", "RESOLVE_TASK", 220, author="blast", outcome="RESOLVED", summary="Already done upstream.")]
    state = replay_records(recs)
    forms = {"rev": {"verdict": "pass"}, "scan": {"findings": "ARC 91% vs LRU 84% on the trace", "recommendation": "proceed"}}
    for t in state["tasks"]:   # as the server attaches each item's latest run git summary and its form's values
        for it in t.get("items") or []:
            if it["key"] == "impl":
                it["git"] = recs[[r.get("id") for r in recs].index("t_close#11")]["data"]["git"]
            if it["key"] in forms:
                it["output_form"]["values"] = forms[it["key"]]
    return state


def test_every_resolved_task_ends_with_the_same_commit_style_result_card(node, tmp_path):
    state = tmp_path / "result.json"
    state.write_text(json.dumps(result_state()))
    env = {"PATH": os.environ["PATH"], "STATE": str(state), "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "result_card.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RESULT OK" in res.stdout


def test_a_question_card_shows_background_clickable_options_and_other(node):
    task = {"id": "t1", "run": "running", "files": [], "events": [], "turns": [{"entries": [
        {"id": "t1.1", "seq": 1, "timestamp": 1010.0, "kind": "msg", "action": "ITEM", "author": "claude-planner",
         "key": "q", "title": "Env semantics", "role": "human"}]}],
        "items": [{"key": "q", "title": "Env semantics", "role": "human", "state": "waiting", "stored": "open",
                   "waits_for": "answer", "after": [], "ask": None, "resolved": None, "attempts": 0, "turns": 0,
                   "cost_usd": 0.0, "parent": None, "next": "done", "yields": 0,
                   "form": {"values": {}, "fields": [{
                       "name": "env", "type": "choice", "label": "Does project env override the shell?",
                       "background": "runner inherits os.environ (runner.py:12)", "options": ["fill_gaps", "override"],
                       "option_notes": {"fill_gaps": "keep the shell's values"}, "recommended": "fill_gaps",
                       "allow_other": True, "required": True, "fill": "input"}]}}]}
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TASK": json.dumps(task), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "question_options.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "OPTIONS OK" in res.stdout


@pytest.mark.parametrize("script,ok", [("checklist_card.mjs", "CHECKLIST OK"), ("buddy_workspace.mjs", "BUDDY OK"),
                                       ("workspace_page.mjs", "WORKSPACE OK")])
def test_the_buddy_workspace_ticks_checklists_and_asks_buddy(node, script, ok):
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", script], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert ok in res.stdout


def test_the_file_panel_shows_images_and_offers_binaries_for_download(run):
    assert "ATTACHMENT PANEL OK" in run("attachment_panel.mjs")


def test_a_file_ref_field_uploads_and_fills_in_the_path(run):
    assert "ATTACHMENT CARD OK" in run("attachment_card.mjs")


def test_right_drawer_behavior_click_item_opens_close_hides(node):
    """Clicking a work item (StoryBlock) opens the Conversation tab, not the drill-down drawer.
    Close button (×) returns to timeline view."""
    env = {"PATH": os.environ["PATH"], "STATE": str(JS.parent / "state.json"),
           "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}

    # Create test state file for right_drawer.mjs
    import tempfile
    import json
    state = board_state()
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump(state, f)
        state_file = f.name

    try:
        env["STATE"] = state_file
        res = subprocess.run([node, "--import", "./register.mjs", "right_drawer.mjs"], cwd=JS, env=env,
                             capture_output=True, text=True, timeout=120)
        assert res.returncode == 0, res.stdout + res.stderr
        assert "RIGHT DRAWER OK" in res.stdout
    finally:
        import os as os_module
        try:
            os_module.unlink(state_file)
        except:
            pass



def test_center_tabs_switch_views_and_default_to_lead_aligned(node):
    """The three top tabs (Lead 对齐, 执行看板, 审计) show/hide their corresponding views,
    with Lead 对齐 selected by default. Bottom dock has no recipient buttons, only a single
    'Message Lead agent...' entry point."""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "center_tabs.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "CENTER TABS OK" in res.stdout


def test_thread_panel_opens_on_message_click_and_shows_runs_tabs_and_composer(node):
    """右侧线程面板：点主线消息打开，按时间列 agent run 卡片，每卡含角色/轮数/费用；
    点 .run-detail-toggle 展开含成本的详情；顶部页签切换对话/文件/改动；回复框
    显示 composerModel reason（不可回复时）；手机宽度退化整页子线程。"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "thread_panel.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    # Test will fail (red) until #thread-panel is implemented
    assert "THREAD PANEL TESTS" in res.stdout or res.returncode != 0


def test_execution_board_renders_task_items_sorted_by_status_and_opens_thread_panel(node):
    """执行看板：切到『执行看板』tab → #view-backlog 渲染当前任务的线程行 .board-row[data-item]，
    按状态排列（进行中在最上）。每行含状态标记+标题+回复数。点一行 → 打开右侧 #thread-panel。"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "board.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "BOARD OK" in res.stdout


def test_execution_board_renders_task_items_sorted_by_status_and_opens_thread_panel(node):
    """执行看板：切到『执行看板』tab → #view-backlog 渲染当前任务的线程行 .board-row[data-item]，
    按状态排列（进行中在最上）。每行含状态标记+标题+回复数。点一行 → 打开右侧 #thread-panel。"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "board.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "BOARD OK" in res.stdout


def test_top_actions_remove_status_bar_move_operations_to_title(node):
    """验收2: 顶部状态条移除、"恢复"等操作移到标题栏右侧。
    - (a) #task-conclusion 内无 .conclusion-row 状态条
    - (b) 状态缩成 #task-status-pill 标题旁
    - (c) "恢复" 操作在 #center-bar 右侧，不在 .conclusion 内
    - BuddyHint (.bd-hint) 必须保留"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "top_actions.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "TOP ACTIONS TESTS COMPLETE" in res.stdout


def test_package_lock_json_must_not_exist():
    """验收3: 误提交的空 package-lock.json 文件必须删除。
    tests/integration/package-lock.json 不应存在（或应为正确的锁文件，不是空的）。"""
    # package-lock.json 应该在 tests/integration/ 目录（即 JS.parent）
    package_lock_path = JS.parent / "package-lock.json"
    # 直接检查文件是否存在
    # 现状文件存在 → 本测试会失败（RED）
    assert not package_lock_path.exists(), \
        f"tests/integration/package-lock.json should not exist (it's an empty miscommit), but found at {package_lock_path}"


def test_audit_findings_render_on_tab_with_unread_badge_and_clear_on_open(node):
    """审计：切到『审计』tab → #view-audit 渲染当前任务的 buddy_findings，
    新的在上。Tab 显示未读角标 [data-unread]，打开后角标清零，已读记录存 localStorage。"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "audit_findings.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "AUDIT FINDINGS TESTS COMPLETE" in res.stdout


def test_budget_high_finding_renders_add_budget_buttons(node):
    """budget_high finding: +$5/+$10 按钮渲染，「交给 Lead 处理」不出现，
    点击 +$5 → onBudget(cap+5)，自定义输入 + 回车触发 onBudget，banner 显示「预算告警」。"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "budget_finding.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "BUDGET FINDING TESTS COMPLETE" in res.stdout


def test_budget_limited_task_raises_its_cap_from_the_title_bar(node):
    """BUDGET_LIMITED 关闭任务的标题栏：+$5 与自定义上限只发 max_cost_usd（不带 state）；
    值 <= 0 不发请求；请求进行中再次点击不重复发送；未提交的输入在刷新后仍在；
    RESOLVED 与 running 任务不显示加额控件；Resume 保留。"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "budget_closed.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "BUDGET CLOSED TESTS COMPLETE" in res.stdout


def test_four_conclusions_and_title_bar_actions(node):
    """四条新的验收红灯测试 (A/B/C/D)：
    A - 状态文字可见：task 有 conclusion 时，title 旁 #task-status-text 应显示、非被隐藏
    B - paused 任务标题栏有恢复按钮：#center-bar 内应有 [data-act="resume"] 按钮
    C - 可合并任务标题栏有合并按钮：#center-bar 内应有 [data-act="merge"] 按钮
    D - 标题栏与 Tab 间无其他可见行：#task-conclusion 内无 .conclusion-row，BuddyHint 保留"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "conclusion_four_tests.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "FOUR TESTS COMPLETE" in res.stdout


def test_red3_c_merge_button_via_changesCardModel(node):
    """验收C 真红测试：合并按钮需依赖真实的 changesCardModel，而非 task.canMerge

    构造：worktree + CHANGES[task.id].total，让 changesCardModel 产出 canMerge=true
    断言：#center-bar 内应有可见合并按钮（[data-act="merge"] 或含"合并"文字）
    现状：用真实结构数据（不直造 task.canMerge）时，实现应从 CHANGES 读取状态"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "red3_c_merge_button.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RED3 TEST C COMPLETE" in res.stdout


def test_red3_d_empty_conclusion_visibility(node):
    """验收D 真红测试：空状态条应不可见

    构造：完成任务有 timeline_status，但无 buddy_hint
    断言：#task-conclusion 为 :empty（无可见子节点），或 display:none
    现状：空的 section.conclusion 仍渲染，占用 22px 空间 → 实现应返回 null 或移除"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "red3_d_empty_conclusion.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RED3 TEST D COMPLETE" in res.stdout


def test_red3_fix3_grouped_items_sorting(node):
    """验收fix3 真红测试：分组项排序

    测试 storyItems 函数，构造：
    - 一个分组/容器项（无 run，有子步骤）
    - 其子步骤已有 started run
    - 断言：分组项进入 story.past，按子步骤首个 run 的 started_at 排序

    现状：storyItems:521 仅对 isThreadRoot 触发 threadStart，普通分组容器落入 future"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "red3_fix3_grouped_items.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RED3 FIX3: Grouped item test completed" in res.stdout


def test_right_tabs_conversation_sibling_no_fullscreen_overlay(node):
    """右侧面板重构：对话作为平级 Tab（非全屏遮盖）并修复返回时间线空白

    验收契约：
    1. #right-tabs 内含「对话」平级 Tab，与「时间线/文件/改动」并列（.rt-tab 按钮）
    2. 切到「对话」Tab 时 #inspector-bar 与 #right-tabs 仍可见，无 display:none 全屏遮盖；body 不用 thread-open
    3. 复现并锁定空白 bug：打开对话后点「×」关闭或切到「时间线」，#right-timeline 无 .hidden 残留且渲染出内容
    4. thread-panel.js 内不再有「← 返回时间线」返回按钮
    5. 对话内点击文件行→切到「文件」Tab；点击改动行→切到「改动」Tab
    6. 点击主线卡片 → 右面板打开并切到「对话」Tab 渲染线程"""
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "right_tabs_conversation_sibling.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    # Test will fail (red) until conversation tab as sibling is implemented
    assert "RIGHT TABS CONVERSATION SIBLING TESTS" in res.stdout or res.returncode != 0


def restore_state():
    """Two tasks for the Conversation tab's restore rules (right_tabs_conversation_restore.mjs).

    t_restore: items alpha and beta, each with a file artifact (REPORT refs) and a run; alpha also has
    git changes. t_other: an item with the same key (alpha) and no artifacts."""
    T0 = 1_760_000_000.0

    def rec(task, tag, n, kind, action, ts, **f):
        sep = "." if kind == "msg" else "#"
        return {"id": f"{tag}{sep}{n}", "task": task, "kind": kind, "action": action, "timestamp": ts,
                "author": f.pop("author", "agent"), **_shaped(f)}

    recs = []
    A = "t_restore"
    base = {"role": "explorer", "model": None, "after": [], "max_attempts": 3, "final": False, "group": None}
    recs += [rec(A, "t1", 1, "event", "TASK_CREATED", T0, author="human", number=1, title="Restore conversation",
                 tags=["auto"], goal="Keep the conversation", constraints=[])]
    recs += [rec(A, "t1", 2, "msg", "ITEM", T0 + 2, author="claude-planner", key="alpha", title="Alpha item", **base),
             rec(A, "t1", 3, "msg", "ITEM", T0 + 3, author="claude-planner", key="beta", title="Beta item", **base)]
    recs += [
        rec(A, "t1", 10, "event", "AGENT_STARTED", T0 + 10, role="explorer", item="alpha", pid=1, session_id="s-1", model="sonnet", author="claude-explorer"),
        rec(A, "t1", 11, "msg", "REPORT", T0 + 20, item="alpha", author="claude-explorer", refs=["out/alpha.md"], summary="Alpha written."),
        rec(A, "t1", 12, "event", "AGENT_FINISHED", T0 + 21, started="t1#10", outcome="ok", cost_usd=0.01, author="claude-explorer"),
        rec(A, "t1", 13, "event", "AGENT_STARTED", T0 + 30, role="explorer", item="beta", pid=2, session_id="s-2", model="sonnet", author="claude-explorer"),
        rec(A, "t1", 14, "msg", "REPORT", T0 + 40, item="beta", author="claude-explorer", refs=["out/beta.md"], summary="Beta written."),
        rec(A, "t1", 15, "event", "AGENT_FINISHED", T0 + 41, started="t1#13", outcome="ok", cost_usd=0.01, author="claude-explorer"),
    ]
    B = "t_other"
    recs += [rec(B, "t2", 1, "event", "TASK_CREATED", T0 + 100, author="human", number=2, title="Other task",
                 tags=["auto"], goal="Another task", constraints=[]),
             rec(B, "t2", 2, "msg", "ITEM", T0 + 102, author="claude-planner", key="alpha", title="Other alpha", **base)]
    state = replay_records(recs)
    for t in state["tasks"]:  # a git summary on an item, as the server attaches it
        for it in t.get("items") or []:
            if t["id"] == A and it["key"] == "alpha":
                it["git"] = {"files": [{"path": "src/alpha.js", "added": 2, "deleted": 1}], "commits": [],
                             "added": 2, "deleted": 1, "diff_ref": "refs/t_restore/alpha.diff"}
    return state


def test_conversation_restore_returns_to_the_last_conversation_across_tabs_refresh_and_tasks(node):
    """「再点对话回到刚才那条」：对话 Tab 回到最近打开的那条对话

    1. 打开 A，切到时间线/文件/改动后再点「对话」：回到 A，「对话」Tab is-active，#thread-panel 可见有内容，#right-timeline 隐藏
    2. 先开 A 再开 B，切走后点「对话」：显示 B
    3. 切走后刷新（renderActiveView）：仍停在所选 Tab；停在对话时刷新：仍显示该对话
    4. 点「×」后再点「对话」：不恢复 A，时间线可见有内容
    5. 在对话内点文件行或改动行：切到对应 Tab，刷新后仍保持；再点「对话」回到 A
    6. 从 A 换到有同名 item key 的任务后点「对话」：不自动打开任何对话，面板不空白"""
    state = tempfile.mkstemp(suffix=".json")
    os.close(state[0])
    Path(state[1]).write_text(json.dumps(restore_state()))
    try:
        env = {"PATH": os.environ["PATH"], "STATE": state[1], "STATIC": str(resources.files("blast_data.static")),
               "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
        res = subprocess.run([node, "--import", "./register.mjs", "right_tabs_conversation_restore.mjs"], cwd=JS,
                             env=env, capture_output=True, text=True, timeout=300)
    finally:
        os.unlink(state[1])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RIGHT TABS CONVERSATION RESTORE TESTS" in res.stdout

