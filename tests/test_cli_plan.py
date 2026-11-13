"""blast bb plan / block / reply / declare --auto (docs/design/planner.md §0): the legacy plan
path, kept until T8 of docs/design/work-items-implementation.md deletes it.

Steps are entries on the parent task, not child tasks. A plan step's REPORT is written through
the engine here: ``blast bb report`` ends work items (tests/test_cli.py).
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

    def _run(*argv, author=None, stdin=None):
        if author:
            monkeypatch.setenv("BLAST_AUTHOR", author)
        else:
            monkeypatch.delenv("BLAST_AUTHOR", raising=False)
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
    # The plan block is gone from show (work items, T7): an auto task shows its items.
    assert code == 0 and "items (kind planned, approve none): spent $0.00 of $2.00" in out and "(no items yet)" in out
    assert "next: auto task with no items yet" in out
    code, _, err = run("bb", "record", tid, "--kind", "propose", "--summary", "idea")
    assert code == 3 and "planner" in err


def test_plan_writes_no_child_tasks_and_show_follows(run, engine):
    tid = declare_auto(run)
    code, out, err = plan(run, tid, [{"id": "s1", "steps": [step("lru", model="sonnet"), step("compact")]},
                                     {"id": "s2", "steps": [step("check", role="reviewer", inputs=["lru"])]}])
    assert code == 0, err
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["action"] == "PLAN" and rec["refs"] == [f"refs/{rec['id']}-note.md"]
    # No child tasks created
    all_tasks = engine.get_blackboard_state()["tasks"]
    assert list(all_tasks.keys()) == [tid]

    code, out, _ = run("bb", "ls")
    assert "no items, $0.00/$5.00" in out and "plan step" not in out   # ls shows items, not plans

    code, out, _ = run("bb", "show", tid)
    assert "stage s1" not in out and "PLAN" in out   # the PLAN record still shows as an entry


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
    pid = engine.get_blackboard_state(tid)["entries"][-1]["id"]
    engine.start_step(tid, "a", plan_id=pid, stage_id="s1", stage_index=0,
                      role="explorer", model=None)
    engine.report_step(tid, "a", "Done.", refs=["refs/done.md"], author="claude-explorer")
    code, out, err = run("bb", "plan", tid, "--decision", "next", "--summary", "a holds.", author="claude-manager")
    assert code == 0, err
    code, out, _ = run("bb", "show", tid)
    assert code == 0 and "[next] a holds." in out


def test_escalate_and_the_planner_takes_over(run, engine):
    tid = declare_auto(run)
    plan(run, tid, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    pid = engine.get_blackboard_state(tid)["entries"][-1]["id"]
    engine.start_step(tid, "a", plan_id=pid, stage_id="s1", stage_index=0,
                      role="explorer", model=None)
    engine.report_step(tid, "a", "Partly.", refs=["refs/half.md"], author="claude-explorer")
    code, out, err = run("bb", "plan", tid, "--decision", "escalate", "--summary", "a has no numbers.",
                         author="claude-manager")
    assert code == 0, err
    code, out, err = plan(run, tid, [{"id": "s1", "steps": [step("a2")]}])
    assert code == 0, err


def test_ask_and_reply(run, engine):
    tid = declare_auto(run)
    code, out, err = run("bb", "plan", tid, "--decision", "ask", "--summary", "Need a call.",
                         "--question", "Is a new dependency ok?", "--note", "n", author="claude-planner")
    assert code == 0, err
    code, out, _ = run("bb", "show", tid)
    assert code == 0 and "[ask] Need a call." in out
    code, out, err = run("bb", "reply", tid, "--summary", "No new dependencies.")
    assert code == 0, err
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["action"] == "HUMAN_REPLY" and rec["author"] == "human"
    code, _, err = run("bb", "reply", tid, "--summary", "Again.")
    assert code == 3 and "no open question" in err


def test_done_closes_the_task(run, engine):
    tid = declare_auto(run)
    code, out, err = run("bb", "plan", tid, "--decision", "done", "--summary", "Nothing to do.",
                         author="claude-planner")
    assert code == 0 and "task closed (RESOLVED)" in out, err
    assert engine.get_blackboard_state(tid)["status"] == "RESOLVED"
