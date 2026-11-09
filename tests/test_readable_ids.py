"""Readable ids (docs/design/board-messages-events.md).

Every task has a per-project number: new tasks are created as t1, t2, ...; a task created
under a hand-written id carries its number in its TASK_CREATED event. Messages of task tN
are tN.1, tN.2, ... and events tN#1, tN#2, ...: two independent series without gaps."""
import json
import multiprocessing as mp

import pytest

from blast.cli import main, owed_by_transcript
from blast.core import TaskExistsError, new_task_id
from blast.core.common import fold_task_numbers, match_task, next_record_id, record_seq
from blast.dashboard import extend_budget
from fakes import FakeEmbedder, bound_engine

ctx = mp.get_context("spawn")


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


# --------------------------------------------------------------------------- pure helpers

def test_new_task_id_numbers_past_the_highest_number_in_use():
    assert new_task_id([]) == "t1"
    assert new_task_id([1, 7]) == "t8"


def test_record_seq_parses_only_this_tasks_ids_of_one_kind():
    assert record_seq("t3", "t3.12", "msg") == 12
    assert record_seq("t3", "t3#12", "event") == 12
    assert record_seq("t3", "t3#12", "msg") is None
    assert record_seq("t3", "t3.12", "event") is None
    assert record_seq("t3", "t31.2", "msg") is None
    assert record_seq("t3", None, "msg") is None


def test_next_record_id_counts_each_kind_from_one():
    assert next_record_id("t1", [], "msg") == "t1.1"
    assert next_record_id("t1", [], "event") == "t1#1"
    recs = [{"kind": "event", "id": "t1#1"}, {"kind": "msg", "id": "t1.1"}, {"kind": "event", "id": "t1#2"}]
    assert next_record_id("t1", recs, "msg") == "t1.2"
    assert next_record_id("t1", recs, "event") == "t1#3"
    assert next_record_id("t1", [{"kind": "msg", "id": "t1.5"}], "msg") == "t1.6"  # never reuses
    with pytest.raises(ValueError):
        next_record_id("t1", [], "note")


def test_fold_task_numbers_reads_task_created():
    recs = [{"id": "t5#1", "task": "t5", "action": "TASK_CREATED"},
            {"id": "t6#1", "task": "hand", "action": "TASK_CREATED", "number": 6},
            {"id": "t5#9", "task": "t5", "action": "TASK_CREATED"},       # a repeat: first wins
            {"id": "t6#1", "task": "clash", "action": "TASK_CREATED", "number": 6},  # number taken
            {"id": "t5.1", "task": "t5", "action": "PROPOSE"}]
    assert fold_task_numbers(recs) == {"t5": 5, "hand": 6}


def test_match_task_rules():
    tasks = {"hand": {"title": "Rename tasks", "number": 1}, "t2": {"title": "Rename jobs", "number": 2},
             "tags": {"title": "Tag filters", "number": 3}}
    for q in ("hand", "t1", "1", "#1", " #1 "):
        assert match_task(q, tasks) == "hand", q
    assert match_task("tags", tasks) == "tags" and match_task("#3", tasks) == "tags"
    assert match_task("JOBS", tasks) == "t2"
    with pytest.raises(LookupError) as exc:
        match_task("rename", tasks)
    msg = str(exc.value)
    assert "2 tasks match" in msg and "t1 'Rename tasks'" in msg and "t2 'Rename jobs'" in msg
    with pytest.raises(KeyError):
        match_task("#9", tasks)


# --------------------------------------------------------------------------- engine

def test_message_ids_have_no_gaps_when_events_interleave(engine):
    assert engine.declare_task(None, title="Cache policy", budget_max_turns=1) == "t1#1"
    assert engine.tag_task("t1", add=["perf"]) == "t1#2"
    assert engine.record_turn("t1", "PROPOSE", "LRU") == "t1.1"
    assert engine.decide_turn("t1", "CONTINUE", "more") == "t1.2"  # forced STOP by budget
    assert engine.extend_task_budget("t1", 1, author="human") == "t1#3"
    assert engine.checkpoint_task("t1", "so far") == "t1.3"
    assert engine.tag_task("t1", remove=["perf"]) == "t1#4"
    assert engine.resolve_task("t1", "done") == "t1.4"
    assert engine.declare_task(None, title="Second") == "t2#1"
    t = engine.get_blackboard_state("t1")
    assert [m["id"] for m in t["messages"]] == ["t1.1", "t1.2", "t1.3", "t1.4"]
    assert [e["id"] for e in t["events"]] == ["t1#1", "t1#2", "t1#3", "t1#4"]
    assert [r["id"] for r in t["entries"]] == ["t1#1", "t1#2", "t1.1", "t1.2", "t1#3", "t1.3", "t1#4", "t1.4"]
    assert engine.get_blackboard_state("t2")["number"] == 2


def test_hand_written_task_ids_get_a_number_in_their_creation(engine):
    eid = engine.declare_task("t_alpha1", title="Hand-written")
    assert eid == "t1#1"
    created = engine.get_blackboard_state()["entries"][eid]
    assert created["action"] == "TASK_CREATED" and created["number"] == 1
    assert engine.get_blackboard_state("t_alpha1")["number"] == 1
    assert engine.declare_task("t_alpha1", title="x", exist_ok=True) == eid
    with pytest.raises(TaskExistsError):
        engine.declare_task("t_alpha1", title="x")
    assert engine.record_turn("t_alpha1", "PROPOSE", "p") == "t1.1"  # ids use the number
    assert engine.declare_task(None, title="next") == "t2#1"


@pytest.mark.parametrize("bad", ["a.b", "a#b", "x:y", "a/b", "12", "#3", " ", "t 1"])
def test_hand_written_task_ids_are_validated(engine, bad):
    with pytest.raises(ValueError):
        engine.declare_task(bad, title="bad")


def test_resolve_ref_finds_messages_and_events(engine, tmp_path):
    engine.declare_task(None, title="x")
    engine.record_turn("t1", "PROPOSE", "p")
    assert engine.resolve_ref("t1.1")["record"]["action"] == "PROPOSE"
    assert engine.resolve_ref("#1.1")["id"] == "t1.1"
    assert engine.resolve_ref("t1#1")["record"]["action"] == "TASK_CREATED"
    assert engine.resolve_ref("t1.2") is None and engine.resolve_ref("t1#5") is None
    pid = engine.project_id
    assert engine.resolve_ref(f"{pid}:t1.1")["project"] == pid


def test_find_task_by_id_number_or_title(engine):
    engine.declare_task(None, title="Rename topics to tasks")    # t1
    engine.declare_task(None, title="Rename the queue to jobs")  # t2
    engine.declare_task("tags", title="Tag filters")              # number 3
    for q in ("t2", "2", "#2", "queue"):
        assert engine.find_task(q) == "t2", q
    for q in ("tags", "t3", "#3"):
        assert engine.find_task(q) == "tags", q
    with pytest.raises(LookupError) as exc:
        engine.find_task("rename")
    assert "t1 'Rename topics to tasks'" in str(exc.value) and "t2 'Rename the queue to jobs'" in str(exc.value)
    with pytest.raises(LookupError, match="unknown task"):
        engine.find_task("nothing like it")


# --------------------------------------------------------------------------- concurrency

def _extend_worker(root, project, task, n):
    eng = bound_engine(root, embedder=FakeEmbedder(), project=project)
    for _ in range(n):
        eng.extend_task_budget(task, 1, author="human")


def _checkpoint_worker(root, project, task, n):
    eng = bound_engine(root, embedder=FakeEmbedder(), project=project)
    for _ in range(n):
        eng.checkpoint_task(task, "note")


def _declare_worker(root, project, n):
    eng = bound_engine(root, embedder=FakeEmbedder(), project=project)
    for i in range(n):
        eng.declare_task(None, title=f"task {i}")


def _run(target, args_list):
    procs = [ctx.Process(target=target, args=args) for args in args_list]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0


def test_concurrent_writers_get_gapless_unique_ids(engine, tmp_path):
    procs, per = 4, 6
    engine.declare_task(None, title="shared")
    root, pid = str(tmp_path), engine.project_id
    _run(_extend_worker, [(root, pid, "t1", per) for _ in range(procs)])
    _run(_checkpoint_worker, [(root, pid, "t1", per) for _ in range(procs)])
    _run(_declare_worker, [(root, pid, 3) for _ in range(procs)])

    state = engine.get_blackboard_state()
    t = state["tasks"]["t1"]
    assert [e["id"] for e in t["events"]] == [f"t1#{i}" for i in range(1, procs * per + 2)]
    assert [m["id"] for m in t["messages"]] == [f"t1.{i}" for i in range(1, procs * per + 1)]
    assert sorted(state["tasks"], key=lambda k: int(k[1:])) == [f"t{i}" for i in range(1, procs * 3 + 2)]


# --------------------------------------------------------------------------- CLI, hooks, dashboard

@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_AUTHOR", raising=False)

    def _run(*argv):
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def test_cli_number_command_has_nothing_to_do(run, engine):
    engine.declare_task("hand", title="Hand-written")
    code, out, _ = run("bb", "number")
    assert code == 0 and "already numbered" in out
    code, out, _ = run("bb", "ls")
    assert out.startswith("t1  hand") and "Hand-written" in out


def test_cli_declares_numbered_tasks_and_finds_them(run, engine, tmp_path):
    engine.declare_task("hand", title="Hand-written cache task")
    engine.record_turn("hand", "PROPOSE", "LRU")
    code, out, _ = run("bb", "declare", "Readable ids", "--target", "t", "--json")
    assert code == 0 and json.loads(out)["task"] == "t2" and json.loads(out)["id"] == "t2#1"

    for query in ("t2", "#2", "2", "readable"):
        code, out, _ = run("bb", "show", query)
        assert code == 0 and out.startswith("# t2: Readable ids\n"), query
    for query in ("hand", "t1", "#1", "1", "cache"):
        code, out, _ = run("bb", "show", query)
        assert code == 0 and out.startswith("# t1: Hand-written cache task (hand)"), query

    report = tmp_path / "r.md"
    report.write_text("evidence")
    code, out, _ = run("bb", "record", "#2", "--kind", "spike", "--summary", "measured",
                       "--link", "tests=t1.1", "--attach", str(report))
    assert code == 0 and "recorded t2.1 " in out
    rec = engine.resolve_ref("t2.1")["record"]
    assert rec["refs"] == ["refs/t2.1.md"] and rec["links"] == [{"relation": "tests", "id": "t1.1"}]
    code, out, _ = run("bb", "ref", "refs/t2.1.md")
    assert code == 0 and "evidence" in out
    code, out, _ = run("bb", "decide", "2", "continue", "--summary", "next")
    assert code == 0 and "recorded t2.2 " in out

    code, _, err = run("bb", "declare", "bad", "--task", "a.b")
    assert code == 2 and "task id" in err


def test_cli_ambiguous_title_lists_candidates(run, engine):
    engine.declare_task(None, title="Rename tasks")
    engine.declare_task(None, title="Rename jobs")
    code, _, err = run("bb", "show", "rename")
    assert code == 2 and "t1 'Rename tasks'" in err and "t2 'Rename jobs'" in err


def test_stop_hook_does_not_confuse_prefix_ids(engine):
    engine.declare_task(None, title="x", budget_max_turns=20)
    for _ in range(11):
        engine.checkpoint_task("t1", "note")
    eid = engine.record_turn("t1", "PROPOSE", "p")
    assert eid == "t1.12"
    assert owed_by_transcript(engine, "recorded t1.1 T1 PROPOSE ...") == []
    assert len(owed_by_transcript(engine, "recorded t1.12  T1 PROPOSE ...")) == 1
    assert len(owed_by_transcript(engine, "The worker recorded t1.12.")) == 1  # end of a sentence
    assert len(owed_by_transcript(engine, "recorded t1.12\n")) == 1
    assert owed_by_transcript(engine, "recorded t1.123 T1 ...") == []
    assert owed_by_transcript(engine, "recorded t1.12.5 T1 ...") == []  # a longer id, not t1.12


def test_a_tag_change_that_changes_nothing_writes_nothing(engine):
    engine.declare_task(None, title="x", tags=["a"])
    before = engine.blackboard_file.read_text()
    with pytest.raises(ValueError):
        engine.tag_task("t_nope", add=["x"])
    assert engine.tag_task("t1", remove=["absent"]) is None
    assert engine.tag_task("t1", add=["a"]) is None
    assert engine.blackboard_file.read_text() == before


def test_cli_tag_accepts_numbers_and_titles(run, engine):
    engine.declare_task("hand", title="Hand-written")
    code, out, _ = run("bb", "tag", "#1", "--add", "mine")
    assert code == 0 and "recorded t1#2 " in out
    code, out, _ = run("bb", "tag", "hand-written", "--add", "other")
    assert code == 0 and "recorded t1#3 " in out
    code, out, _ = run("bb", "ls", "--tag", "mine")
    assert code == 0 and "t1  hand" in out and "[mine, other]" in out


def test_dashboard_actions_number_records_under_the_lock(engine):
    engine.declare_task("hand", title="x")
    engine.checkpoint_task("hand", "first")
    assert extend_budget(engine.blackboard_file, "hand", 1)["id"] == "t1#2"
    engine.declare_task(None, title="y")
    assert extend_budget(engine.blackboard_file, "t2", 2)["id"] == "t2#2"
    assert engine.checkpoint_task("hand", "cp") == "t1.2"  # the engine sees the dashboard's writes
    assert engine.get_blackboard_state("t2")["budget_max_turns"] == 5


def _http(srv, path, body=None):
    import urllib.error
    import urllib.request

    from blast import embeddings
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(srv.url + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_dashboard_search_box_matches_like_the_cli():
    """Runs the page's taskMatchesSearch in node (skipped without node)."""
    import re
    import shutil
    import subprocess

    from blast.dashboard import ui_html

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


def test_dashboard_routes_find_tasks_like_the_cli(start_server, engine, tmp_path):
    engine.declare_task("hand", title="Hand cache")  # t1
    engine.declare_task(None, title="Rename tasks")  # t2
    engine.declare_task(None, title="Rename jobs")   # t3
    srv = start_server(None, home=tmp_path)
    pid = engine.project_id
    for q in ("hand", "t1", "1", "#1", "hand cache"):
        code, res = _http(srv, "/api/tasks/extend-budget", {"project": pid, "task": q})
        assert code == 200 and res["entry"]["task"] == "hand", (q, res)
    code, res = _http(srv, "/api/tasks/extend-budget", {"project": pid, "task": "#3"})
    assert code == 200 and res["entry"]["task"] == "t3" and res["entry"]["id"] == "t3#2"

    before = engine.blackboard_file.read_text()
    code, res = _http(srv, "/api/tasks/resolve", {"project": pid, "task": "rename"})
    assert code == 400 and "t2 'Rename tasks'" in res["error"] and "t3 'Rename jobs'" in res["error"]
    code, res = _http(srv, "/api/tasks/resolve", {"project": pid, "task": "#9"})
    assert code == 404
    assert engine.blackboard_file.read_text() == before  # refusals write nothing

    code, state = _http(srv, f"/api/state?project={pid}")
    shown = {t["id"]: (t["number"], t["label"]) for t in state["tasks"]}
    assert shown == {"hand": (1, "t1"), "t2": (2, "t2"), "t3": (3, "t3")}
