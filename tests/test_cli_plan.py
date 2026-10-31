"""blast bb plan / reply / declare --auto / resolve --attach (docs/design/planner.md)."""
import io
import json

import pytest

from blast.cli import main
from fakes import FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_AUTHOR", raising=False)

    def _run(*argv, stdin=None):
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


@pytest.fixture
def files(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    (d / "note.md").write_text("why this plan")
    (d / "handoff.md").write_text("what I found")
    return d


def stages_file(files, stages):
    p = files / "stages.json"
    p.write_text(json.dumps(stages))
    return f"@{p}"


def step(sid, **kw):
    return {"id": sid, "role": "explorer", "title": f"Step {sid}", "target": f"Answer {sid}", **kw}


def declare_auto(run, *extra):
    code, out, err = run("bb", "declare", "Pick a cache", "--target", "land one", "--auto", *extra, "--json")
    assert code == 0, err
    return json.loads(out)["task"]


def test_declare_auto_and_show_says_plan(run, engine):
    tid = declare_auto(run, "--max-cost", "2")
    assert engine.get_blackboard_state(tid)["max_cost_usd"] == 2.0
    code, out, _ = run("bb", "show", tid)
    assert code == 0 and "auto task: 0 plan(s), spent $0.00 of $2.00" in out and "plan: none yet" in out
    assert "no plan yet. Write one: blast bb plan t1" in out
    code, _, err = run("bb", "record", tid, "--kind", "propose", "--summary", "idea")
    assert code == 3 and "only the planner" in err
    code, _, err = run("bb", "declare", "x", "--max-cost", "1")
    assert code == 2 and "only applies to auto" in err


def test_plan_starts_steps_and_ls_shows_them(run, engine, files):
    tid = declare_auto(run)
    stages = stages_file(files, [{"id": "s1", "steps": [step("lru", model="sonnet"), step("compact")]}])
    code, out, err = run("bb", "plan", tid, "--decision", "plan", "--stages", stages,
                         "--summary", "Measure both.", "--attach", str(files / "note.md"))
    assert code == 0, err
    assert "step lru -> t2 (explorer): Step lru" in out and "step compact -> t3" in out
    assert "steps t2, t3 are running" in out
    plan_rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert plan_rec["action"] == "PLAN" and plan_rec["refs"] == [f"refs/{plan_rec['entry_id']}.md"]
    assert (engine.refs_dir / f"{plan_rec['entry_id']}.md").read_text() == "why this plan"

    code, out, _ = run("bb", "ls")
    assert "auto, 1 plan(s), $0.00/$5.00" in out and "<- t1 lru (explorer)" in out

    code, out, _ = run("bb", "show", "t2")
    assert "plan step lru (s1) of t1, role explorer, model sonnet, read-only" in out


def test_plan_json_reports_started_children(run, files):
    tid = declare_auto(run)
    stages = json.dumps({"stages": [{"id": "s1", "steps": [step("a")]}]})  # a whole plan document works too
    code, out, _ = run("bb", "plan", tid, "--decision", "plan", "--stages", stages, "--summary", "Go.",
                       "--attach", str(files / "note.md"), "--json")
    assert code == 0 and json.loads(out)["started"] == ["t2"]


def test_refused_plans_exit_3_and_leave_the_board_alone(run, engine, files):
    tid = declare_auto(run)
    before = engine.blackboard_file.read_bytes()
    code, _, err = run("bb", "plan", tid, "--decision", "plan", "--summary", "No note.",
                       "--stages", stages_file(files, [{"id": "s1", "steps": [step("a")]}]))
    assert code == 3 and "planner note" in err and "next: no plan yet" in err
    code, _, err = run("bb", "plan", tid, "--decision", "plan", "--summary", "Bad role.",
                       "--attach", str(files / "note.md"),
                       "--stages", stages_file(files, [{"id": "s1", "steps": [step("a", role="wizard")]}]))
    assert code == 3 and "is not available" in err
    assert engine.blackboard_file.read_bytes() == before
    assert not any(engine.refs_dir.glob("*")) if engine.refs_dir.exists() else True


def test_steps_resolve_with_a_handoff_and_hand_over(run, engine, files):
    tid = declare_auto(run)
    run("bb", "plan", tid, "--decision", "plan", "--summary", "Measure, then build.",
        "--attach", str(files / "note.md"), "--stages", stages_file(files, [
            {"id": "s1", "then": "continue", "steps": [step("lru")]},
            {"id": "s2", "steps": [step("build", role="implementer", inputs=["lru"])]}]))
    code, out, _ = run("bb", "show", "t2")
    assert "plan step lru" in out
    code, _, err = run("bb", "resolve", "t2", "--summary", "LRU fits.", "--author", "claude-explorer")
    assert code == 3 and "handoff doc" in err and "blast bb resolve --attach FILE" in err
    code, out, err = run("bb", "resolve", "t2", "--summary", "LRU fits.", "--author", "claude-explorer",
                         "--attach", str(files / "handoff.md"))
    assert code == 0, err
    assert "next stage started: t3 (build)" in out
    res = engine.get_blackboard_state("t2")["entries"][-1]
    assert engine.get_blackboard_state("t3")["entries"][0]["refs"] == [res["entry_id"], f"refs/{res['entry_id']}.md"]

    code, out, _ = run("bb", "show", tid)
    assert "stage s1 (done, then continue):" in out and "stage s2 (running, then replan):" in out
    assert f"(handoff: refs/{res['entry_id']}.md)" in out
    assert "steps t3 are running" in out


def test_ask_and_reply(run, engine, files):
    tid = declare_auto(run)
    code, out, err = run("bb", "plan", tid, "--decision", "ask", "--summary", "Need a call.",
                         "--question", "Is a new dependency ok?", "--attach", str(files / "note.md"))
    assert code == 0, err
    assert "waiting for a person to answer" in out
    code, out, _ = run("bb", "show", tid)
    assert "ask - Is a new dependency ok?" in out
    code, out, err = run("bb", "reply", tid, "--summary", "No new dependencies.")
    assert code == 0, err
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["action"] == "HUMAN_REPLY" and rec["author"] == "human"
    assert "a person replied" in out
    code, _, err = run("bb", "reply", tid, "--summary", "Again.")
    assert code == 3 and "no open question" in err


def test_done_then_resolve(run, engine, files):
    tid = declare_auto(run)
    code, out, _ = run("bb", "plan", tid, "--decision", "done", "--summary", "Nothing to do.",
                       "--attach", str(files / "note.md"))
    assert code == 0 and f"Close the task: blast bb resolve {tid} --status RESOLVED" in out
    code, _, err = run("bb", "resolve", tid, "--summary", "Nothing to do.", "--author", "claude-planner")
    assert code == 0, err
    assert engine.get_blackboard_state(tid)["status"] == "RESOLVED"
