"""Readable ids (docs/design/board-messages-events.md) and task directories (projects.md §4.2).

A task id is t<n>, claimed by creating tasks/t<n>/ (a declare takes the next number, or --task t<n>
takes that one). Messages of task tN
are tN.1, tN.2, ... and events tN#1, tN#2, ...: two independent series without gaps."""
import json
import os
import multiprocessing as mp

import pytest

from blast.cli import main
from blast.core import TaskExistsError, new_task_id
from blast.core.common import match_task, next_record_id, record_seq
from blast.dashboard import task_config
from fakes import FakeEmbedder, bound_engine

ctx = mp.get_context("spawn")


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


# --------------------------------------------------------------------------- pure helpers

@pytest.mark.unit
def test_new_task_id_claims_the_next_number_with_mkdir(tmp_path):
    assert new_task_id(tmp_path / "tasks") == "t1" and (tmp_path / "tasks" / "t1").is_dir()
    (tmp_path / "tasks" / "t7").mkdir()
    assert new_task_id(tmp_path / "tasks") == "t8"


@pytest.mark.unit
def test_record_seq_parses_only_this_tasks_ids_of_one_kind():
    assert record_seq("t3", "t3.12", "msg") == 12
    assert record_seq("t3", "t3#12", "event") == 12
    assert record_seq("t3", "t3#12", "msg") is None
    assert record_seq("t3", "t3.12", "event") is None
    assert record_seq("t3", "t31.2", "msg") is None
    assert record_seq("t3", None, "msg") is None


@pytest.mark.unit
def test_next_record_id_counts_each_kind_from_one():
    assert next_record_id("t1", [], "msg") == "t1.1"
    assert next_record_id("t1", [], "event") == "t1#1"
    recs = [{"kind": "event", "id": "t1#1"}, {"kind": "msg", "id": "t1.1"}, {"kind": "event", "id": "t1#2"}]
    assert next_record_id("t1", recs, "msg") == "t1.2"
    assert next_record_id("t1", recs, "event") == "t1#3"
    assert next_record_id("t1", [{"kind": "msg", "id": "t1.5"}], "msg") == "t1.6"  # never reuses
    with pytest.raises(ValueError):
        next_record_id("t1", [], "note")


MATCH_TASKS = {"t1": {"title": "Rename tasks", "number": 1},
               "t2": {"title": "Rename jobs", "number": 2},
               "t3": {"title": "Tag filters", "number": 3}}


@pytest.mark.unit
@pytest.mark.parametrize(("query", "expected"), [
    ("t1", "t1"), ("1", "t1"), ("#1", "t1"), (" #1 ", "t1"),
    ("filters", "t3"), ("#3", "t3"), ("JOBS", "t2"),
])
def test_match_task_by_id_number_or_title(query, expected):
    assert match_task(query, MATCH_TASKS) == expected


@pytest.mark.unit
def test_match_task_reports_ambiguous_and_unknown_queries():
    with pytest.raises(LookupError) as exc:
        match_task("rename", MATCH_TASKS)
    msg = str(exc.value)
    assert "2 tasks match" in msg and "t1 'Rename tasks'" in msg and "t2 'Rename jobs'" in msg
    with pytest.raises(KeyError):
        match_task("#9", MATCH_TASKS)


# --------------------------------------------------------------------------- engine

@pytest.mark.feature
def test_message_ids_have_no_gaps_when_events_interleave(engine):
    assert engine.declare_task(None, title="Cache policy", run="running") == "t1#1"
    assert engine.tag_task("t1", add=["perf"]) == "t1#2"
    assert engine.checkpoint_task("t1", "first") == "t1.1"
    assert engine.checkpoint_task("t1", "second") == "t1.2"
    assert engine.set_task_settings("t1", {"run": "paused"}) == "t1#3"
    assert engine.checkpoint_task("t1", "so far") == "t1.3"
    assert engine.tag_task("t1", remove=["perf"]) == "t1#4"
    assert engine.resolve_task("t1", "done") == "t1.4"
    assert engine.declare_task(None, title="Second") == "t2#1"
    t = engine.get_blackboard_state("t1")
    assert [m["id"] for m in t["messages"]] == ["t1.1", "t1.2", "t1.3", "t1.4"]
    assert [e["id"] for e in t["events"]] == ["t1#1", "t1#2", "t1#3", "t1#4"]
    assert [r["id"] for r in t["entries"]] == ["t1#1", "t1#2", "t1.1", "t1.2", "t1#3", "t1.3", "t1#4", "t1.4"]
    assert engine.get_blackboard_state("t2")["number"] == 2


@pytest.mark.feature
def test_task_t_n_claims_a_free_number_and_refuses_a_taken_one(engine):
    eid = engine.declare_task("t5", title="Claimed")
    assert eid == "t5#1"
    assert engine.get_blackboard_state("t5")["number"] == 5
    assert (engine.project_dir / "tasks" / "t5").is_dir()
    assert engine.declare_task("t5", title="x", exist_ok=True) == eid
    with pytest.raises(TaskExistsError):
        engine.declare_task("t5", title="x")
    assert engine.checkpoint_task("t5", "p") == "t5.1"
    assert engine.declare_task(None, title="next") == "t6#1"  # past the highest number
    assert engine.declare_task("t2", title="a gap") == "t2#1"


@pytest.mark.feature
def test_a_hand_written_task_id_is_refused_and_claims_nothing(engine):
    invalid_ids = [
        "a.b", "a#b", "x:y", "a/b", "12", "#3", " ", "t 1", "hand", "t_alpha1", "t0", "t01",
        "T1", "../t1", "t1/x",
    ]
    for bad in invalid_ids:
        with pytest.raises(ValueError):
            engine.declare_task(bad, title="bad")
        assert not list((engine.project_dir / "tasks").iterdir()), bad


@pytest.mark.feature
def test_two_racing_declares_get_two_numbers(tmp_path):
    root = str(tmp_path)
    bound_engine(root, embedder=FakeEmbedder())  # registers the project
    pid = bound_engine(root, embedder=FakeEmbedder()).project_id
    _run(_declare_worker, [(root, pid, 8) for _ in range(6)])
    eng = bound_engine(root, embedder=FakeEmbedder(), project=pid)
    tasks = eng.get_blackboard_state()["tasks"]
    assert sorted(tasks, key=lambda k: int(k[1:])) == [f"t{i}" for i in range(1, 49)]  # no number twice, none skipped
    assert all(tasks[t]["created_id"] == f"{t}#1" for t in tasks)


@pytest.mark.feature
def test_writes_on_two_tasks_do_not_wait_on_each_other(engine):
    import fcntl
    import threading

    engine.declare_task(None, title="one")
    engine.declare_task(None, title="two")
    done = threading.Event()

    def write_t2():
        engine.checkpoint_task("t2", "while t1's board is locked")
        done.set()

    with open(engine.board_file("t1"), "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # a writer is in the middle of a write on t1
        try:
            th = threading.Thread(target=write_t2)
            th.start()
            assert done.wait(5), "a write on t2 waited for t1's board lock"
            blocked = threading.Event()
            th1 = threading.Thread(target=lambda: (engine.checkpoint_task("t1", "x"), blocked.set()))
            th1.start()
            assert not blocked.wait(0.3)  # the same task's writer does wait
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
    th1.join(5)
    th.join(5)
    assert blocked.is_set()


@pytest.mark.feature
def test_refs_resolve_into_the_tasks_directory_and_traversal_is_refused(engine):
    engine.declare_task(None, title="one")
    engine.declare_task(None, title="two")
    f = engine.refs_dir("t2") / "note.md"
    f.parent.mkdir(parents=True)
    f.write_text("hi")
    assert engine.resolve_ref_path("refs/t2/note.md") == f.resolve()
    assert engine.resolve_ref("refs/t2/note.md")["content"] == "hi"
    assert engine.resolve_ref("refs/t1/note.md") is None  # t1 has no such file
    (engine.project_dir / "project-secret").write_text("no")
    for bad in ("refs/t2/../../project-secret", "refs/t2/../../../tasks/t1/board.jsonl", "refs/t2/../note.md",
                "refs/note.md", "refs/../x", "tasks/t2/refs/note.md", "t2/refs/note.md", "project.json",
                "refs/t2", "refs/hand/note.md", "/etc/passwd"):
        with pytest.raises(ValueError):
            engine.resolve_ref(bad)


@pytest.mark.feature
def test_resolve_ref_finds_messages_and_events(engine, tmp_path):
    engine.declare_task(None, title="x")
    engine.checkpoint_task("t1", "p")
    assert engine.resolve_ref("t1.1")["record"]["action"] == "CHECKPOINT"
    assert engine.resolve_ref("#1.1")["id"] == "t1.1"
    assert engine.resolve_ref("t1#1")["record"]["action"] == "TASK_CREATED"
    assert engine.resolve_ref("t1.2") is None and engine.resolve_ref("t1#5") is None
    pid = engine.project_id
    assert engine.resolve_ref(f"{pid}:t1.1")["project"] == pid


@pytest.mark.feature
def test_find_task_by_id_number_or_title(engine):
    engine.declare_task(None, title="Rename topics to tasks")    # t1
    engine.declare_task(None, title="Rename the queue to jobs")  # t2
    engine.declare_task("t3", title="Tag filters")
    for q in ("t2", "2", "#2", "queue"):
        assert engine.find_task(q) == "t2", q
    for q in ("filters", "t3", "#3"):
        assert engine.find_task(q) == "t3", q
    with pytest.raises(LookupError) as exc:
        engine.find_task("rename")
    assert "t1 'Rename topics to tasks'" in str(exc.value) and "t2 'Rename the queue to jobs'" in str(exc.value)
    with pytest.raises(LookupError, match="unknown task"):
        engine.find_task("nothing like it")


# --------------------------------------------------------------------------- concurrency

def _extend_worker(root, project, task, n):
    eng = bound_engine(root, embedder=FakeEmbedder(), project=project)
    for i in range(n):  # each a settings change of its own: one TASK_UPDATED per call
        eng.set_task_settings(task, {"max_cost_usd": float(os.getpid()) + i / 100})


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


@pytest.mark.feature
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


@pytest.mark.feature
def test_cli_ls_shows_a_task_by_its_number(run, engine):
    engine.declare_task("t1", title="Claimed")
    code, out, _ = run("bb", "ls")
    assert out.startswith("t1  ") and "Claimed" in out


@pytest.mark.feature
def test_cli_declares_numbered_tasks_and_finds_them(run, engine):
    engine.declare_task("t1", title="Written cache task")
    engine.checkpoint_task("t1", "LRU")
    code, out, _ = run("bb", "declare", "Readable ids", "--goal", "t", "--json")
    assert code == 0 and json.loads(out)["task"] == "t2" and json.loads(out)["id"] == "t2#1"

    code, out, _ = run("bb", "show", "2")
    assert code == 0 and out.startswith("# t2: Readable ids\n")
    code, out, _ = run("bb", "show", "cache")
    assert code == 0 and out.startswith("# t1: Written cache task\n")

    code, out, _ = run("bb", "checkpoint", "#2", "--summary", "measured")
    assert code == 0 and "recorded t2.1 " in out
    assert engine.resolve_ref("t2.1")["record"]["action"] == "CHECKPOINT"

    code, _, err = run("bb", "declare", "bad", "--task", "a.b")
    assert code == 2 and "task id" in err
    code, _, err = run("bb", "declare", "bad", "--task", "t1")  # taken
    assert code == 2 and "already declared" in err
    code, out, _ = run("bb", "declare", "Free", "--task", "t9", "--json")
    assert code == 0 and json.loads(out)["task"] == "t9"


@pytest.mark.feature
def test_cli_ambiguous_title_lists_candidates(run, engine):
    engine.declare_task(None, title="Rename tasks")
    engine.declare_task(None, title="Rename jobs")
    code, _, err = run("bb", "show", "rename")
    assert code == 2 and "t1 'Rename tasks'" in err and "t2 'Rename jobs'" in err


@pytest.mark.feature
def test_a_tag_change_that_changes_nothing_writes_nothing(engine):
    engine.declare_task(None, title="x", tags=["a"])
    before = engine.board_file("t1").read_text()
    with pytest.raises(ValueError):
        engine.tag_task("t_nope", add=["x"])
    assert engine.tag_task("t1", remove=["absent"]) is None
    assert engine.tag_task("t1", add=["a"]) is None
    assert engine.board_file("t1").read_text() == before


@pytest.mark.feature
def test_cli_tag_accepts_numbers_and_titles(run, engine):
    engine.declare_task(None, title="Hand-written")
    code, out, _ = run("bb", "set", "#1", "--tag", "mine")
    assert code == 0 and "recorded t1#2 " in out
    code, out, _ = run("bb", "set", "hand-written", "--tag", "other")
    assert code == 0 and "recorded t1#3 " in out
    code, out, _ = run("bb", "ls", "--tag", "mine")
    assert code == 0 and "t1  " in out and "[mine, other]" in out


@pytest.mark.feature
def test_dashboard_actions_number_records_under_the_lock(engine):
    engine.declare_task(None, title="x")
    engine.checkpoint_task("t1", "first")
    assert task_config(engine.project, "t1", add_tags=["a"])["id"] == "t1#2"
    engine.declare_task(None, title="y")
    assert task_config(engine.project, "t2", add_tags=["b"])["id"] == "t2#2"
    assert engine.checkpoint_task("t1", "cp") == "t1.2"  # the engine sees the dashboard's writes
    assert "b" in engine.get_blackboard_state("t2")["tags"]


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


@pytest.mark.feature
def test_dashboard_routes_find_tasks_like_the_cli(start_server, engine, tmp_path):
    engine.declare_task(None, title="Hand cache")  # t1
    engine.declare_task(None, title="Rename tasks")  # t2
    engine.declare_task(None, title="Rename jobs")   # t3
    srv = start_server(None, home=tmp_path)
    pid = engine.project_id
    for q in ("t1", "1", "#1", "hand cache"):
        code, res = _http(srv, "/api/tasks/config", {"project": pid, "task": q, "add_tags": ["x" + q.replace(" ", "")]})
        assert code == 200 and res["entry"]["task"] == "t1", (q, res)
    code, res = _http(srv, "/api/tasks/config", {"project": pid, "task": "#3", "add_tags": ["y"]})
    assert code == 200 and res["entry"]["task"] == "t3" and res["entry"]["id"] == "t3#2"

    before = engine.board_file("t1").read_text()
    code, res = _http(srv, "/api/tasks/resolve", {"project": pid, "task": "rename"})
    assert code == 400 and "t2 'Rename tasks'" in res["error"] and "t3 'Rename jobs'" in res["error"]
    code, res = _http(srv, "/api/tasks/resolve", {"project": pid, "task": "#9"})
    assert code == 404
    assert engine.board_file("t1").read_text() == before  # refusals write nothing

    code, state = _http(srv, f"/api/state?project={pid}")
    shown = {t["id"]: (t["number"], t["label"]) for t in state["tasks"]}
    assert shown == {"t1": (1, "t1"), "t2": (2, "t2"), "t3": (3, "t3")}
