"""blast bb plan / report / block / reply / declare --auto (docs/design/planner.md §0).

Steps are entries on the parent task, not child tasks.
"""
import io
import json

import pytest

from blast.cli import main
from fakes import FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.refs_dir.mkdir(parents=True, exist_ok=True)
    return e


@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_AUTHOR", raising=False)

    def _run(*argv, author=None, step=None, stdin=None):
        if author:
            monkeypatch.setenv("BLAST_AUTHOR", author)
        else:
            monkeypatch.delenv("BLAST_AUTHOR", raising=False)
        if step is not None:
            monkeypatch.setenv("BLAST_STEP", step)
        else:
            monkeypatch.delenv("BLAST_STEP", raising=False)
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def step(sid, **kw):
    return {"id": sid, "role": "explorer", "title": f"Step {sid}", "target": f"Answer {sid}", **kw}


def declare_auto(run, *extra):
    code, out, err = run("bb", "declare", "Pick a cache", "--target", "land one", "--auto", *extra, "--json")
    assert code == 0, err
    return json.loads(out)["task"]


def plan(run, tid, stages, *extra):
    return run("bb", "plan", tid, "--decision", "plan", "--summary", "Go.", "--note", "why",
               "--stages", json.dumps(stages), *extra, author="claude-planner")


def test_declare_auto_and_show_says_plan(run, engine):
    tid = declare_auto(run, "--max-cost", "2")
    assert engine.get_blackboard_state(tid)["max_cost_usd"] == 2.0
    code, out, _ = run("bb", "show", tid)
    assert code == 0 and "auto task: 0 plan(s), spent $0.00 of $2.00" in out and "plan: none yet" in out
    assert "no plan running. Write one: blast bb plan t1" in out
    code, _, err = run("bb", "record", tid, "--kind", "propose", "--summary", "idea")
    assert code == 3 and "planner" in err


def test_plan_writes_no_child_tasks_and_show_follows(run, engine):
    tid = declare_auto(run)
    code, out, err = plan(run, tid, [{"id": "s1", "steps": [step("lru", model="sonnet"), step("compact")]},
                                     {"id": "s2", "steps": [step("check", role="reviewer", inputs=["lru"])]}])
    assert code == 0, err
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["action"] == "PLAN" and rec["refs"] == [f"refs/{rec['entry_id']}-note.md"]
    # No child tasks created
    all_tasks = engine.get_blackboard_state()["tasks"]
    assert list(all_tasks.keys()) == [tid]

    code, out, _ = run("bb", "ls")
    assert "auto, 1 plan(s), $0.00/$5.00" in out and "plan step" not in out

    code, out, _ = run("bb", "show", tid)
    assert "stage s1" in out and "stage s2" in out
    assert "lru" in out and "compact" in out


def test_a_step_reports_on_the_parent(run, engine):
    tid = declare_auto(run)
    code, _, err = plan(run, tid, [{"id": "s1", "steps": [step("a")]},
                                  {"id": "s2", "steps": [step("b", inputs=["a"])]}])
    assert code == 0, err
    pid = engine.get_blackboard_state(tid)["entries"][-1]["entry_id"]
    # report requires --step
    code, _, err = run("bb", "report", tid, "--summary", "Found it.", "--handoff", "the finding",
                       author="claude-explorer")
    assert code == 2 and "requires --step" in err
    engine.start_step(tid, "a", plan_entry_id=pid, stage_id="s1", stage_index=0,
                      role="explorer", model=None)
    # report with no handoff doc
    code, _, err = run("bb", "report", tid, "--step", "a", "--summary", "Found it.", author="claude-explorer")
    assert code == 3 and "needs a handoff doc" in err
    # successful report
    code, out, err = run("bb", "report", tid, "--step", "a", "--summary", "Found it.", "--handoff", "the finding",
                         author="claude-explorer")
    assert code == 0, err
    rep = engine.get_blackboard_state(tid)["entries"][-1]
    assert rep["action"] == "REPORT" and rep["step"] == "a" and rep["author"] == "claude-explorer"
    assert rep["plan_entry"] == pid
    assert (engine.project_dir / f"refs/{rep['entry_id']}-handoff.md").read_text() == "the finding\n"

    # show reflects the report
    code, out, _ = run("bb", "show", tid)
    assert "stage s1" in out and f"report {rep['entry_id']}: Found it." in out

    # report via BLAST_STEP env var
    plan2 = engine.record_plan(tid, "plan", "Retry.", stages=[{"id": "s1", "steps": [step("x")]}],
                                author="claude-planner")
    engine.start_step(tid, "x", plan_entry_id=plan2, stage_id="s1", stage_index=0,
                      role="explorer", model=None)
    code, out, err = run("bb", "report", tid, "--summary", "Done x.", "--handoff", "x result",
                         author="claude-explorer", step="x")
    assert code == 0, err
    rep2 = engine.get_blackboard_state(tid)["entries"][-1]
    assert rep2["action"] == "REPORT" and rep2["step"] == "x"


def test_block_step(run, engine):
    tid = declare_auto(run)
    plan(run, tid, [{"id": "s1", "steps": [step("a")]}])
    code, out, err = run("bb", "block", tid, "--step", "a", "--reason", "Failed twice.")
    assert code == 0, err
    blk = engine.get_blackboard_state(tid)["entries"][-1]
    assert blk["action"] == "BLOCKED" and blk["step"] == "a"


def test_refused_plans_exit_3_and_leave_the_board_alone(run, engine):
    tid = declare_auto(run)
    before = engine.blackboard_file.read_bytes()
    code, _, err = plan(run, tid, [{"id": "s1", "steps": [step("a", role="wizard")]}])
    assert code == 3 and "is not available" in err
    code, _, err = run("bb", "plan", tid, "--decision", "plan", "--summary", "x", "--note", "n",
                       "--stages", json.dumps([{"id": "s1", "steps": [step("a")]}]), author="claude-explorer")
    assert code == 3 and "cannot write a PLAN" in err
    assert engine.blackboard_file.read_bytes() == before


def test_next_advances_the_stage(run, engine):
    tid = declare_auto(run)
    plan(run, tid, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    pid = engine.get_blackboard_state(tid)["entries"][-1]["entry_id"]
    engine.start_step(tid, "a", plan_entry_id=pid, stage_id="s1", stage_index=0,
                      role="explorer", model=None)
    run("bb", "report", tid, "--step", "a", "--summary", "Done.", "--handoff", "done", author="claude-explorer")
    code, out, err = run("bb", "plan", tid, "--decision", "next", "--summary", "a holds.", author="claude-manager")
    assert code == 0, err
    code, out, _ = run("bb", "show", tid)
    assert "stage s1" in out and "stage s2" in out


def test_escalate_and_the_planner_takes_over(run, engine):
    tid = declare_auto(run)
    plan(run, tid, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    pid = engine.get_blackboard_state(tid)["entries"][-1]["entry_id"]
    engine.start_step(tid, "a", plan_entry_id=pid, stage_id="s1", stage_index=0,
                      role="explorer", model=None)
    run("bb", "report", tid, "--step", "a", "--summary", "Partly.", "--handoff", "only half",
        author="claude-explorer")
    code, out, err = run("bb", "plan", tid, "--decision", "escalate", "--summary", "a has no numbers.",
                         author="claude-manager")
    assert code == 0, err
    assert "the plan was escalated: a has no numbers." in out
    code, out, err = plan(run, tid, [{"id": "s1", "steps": [step("a2")]}])
    assert code == 0, err


def test_ask_and_reply(run, engine):
    tid = declare_auto(run)
    code, out, err = run("bb", "plan", tid, "--decision", "ask", "--summary", "Need a call.",
                         "--question", "Is a new dependency ok?", "--note", "n", author="claude-planner")
    assert code == 0, err
    assert "waiting for a person to answer" in out
    code, out, _ = run("bb", "show", tid)
    assert "ask by claude-planner - Is a new dependency ok?" in out
    code, out, err = run("bb", "reply", tid, "--summary", "No new dependencies.")
    assert code == 0, err
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["action"] == "HUMAN_REPLY" and rec["author"] == "human"
    assert "a person replied" in out
    code, _, err = run("bb", "reply", tid, "--summary", "Again.")
    assert code == 3 and "no open question" in err


def test_done_closes_the_task(run, engine):
    tid = declare_auto(run)
    code, out, err = run("bb", "plan", tid, "--decision", "done", "--summary", "Nothing to do.",
                         author="claude-planner")
    assert code == 0 and "task closed (RESOLVED)" in out, err
    assert engine.get_blackboard_state(tid)["status"] == "RESOLVED"
