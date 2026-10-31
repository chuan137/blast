"""blast bb plan / report / reply / declare --auto (docs/design/planner.md)."""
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
    assert code == 0 and "auto task: 0 plan(s), spent $0.00 of $2.00" in out and "plan: none yet" in out
    assert "no plan running. Write one: blast bb plan t1" in out
    code, _, err = run("bb", "record", tid, "--kind", "propose", "--summary", "idea")
    assert code == 3 and "only the planner" in err


def test_plan_starts_steps_and_ls_and_show_follow_them(run, engine):
    tid = declare_auto(run)
    code, out, err = plan(run, tid, [{"id": "s1", "steps": [step("lru", model="sonnet"), step("compact")]},
                                     {"id": "s2", "steps": [step("check", role="reviewer", inputs=["lru"])]}])
    assert code == 0, err
    assert "step lru -> t2 (explorer): Step lru" in out and "steps t2, t3 are working" in out
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["action"] == "PLAN" and rec["refs"] == [f"refs/{rec['entry_id']}-note.md"]

    code, out, _ = run("bb", "ls")
    assert "auto, 1 plan(s), $0.00/$5.00" in out and "plan step" in out and "<- t1 lru (explorer)" in out
    code, out, _ = run("bb", "show", "t2")
    assert "plan step lru (s1) of t1, role explorer, model sonnet, read-only" in out
    assert "next: do the step" in out and "blast bb report t2" in out
    code, out, _ = run("bb", "show", tid)
    assert "stage s1 (working):" in out and "stage s2 (not started):" in out


def test_a_step_reports_and_cannot_decide_or_close(run, engine):
    tid = declare_auto(run)
    plan(run, tid, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b", inputs=["a"])]}])
    assert run("bb", "record", "t2", "--kind", "spike", "--summary", "Found it.", author="claude-explorer")[0] == 0
    code, _, err = run("bb", "decide", "t2", "stop", "--summary", "Done.", author="claude-explorer")
    assert code == 3 and "takes no decider checks" in err
    code, _, err = run("bb", "resolve", "t2", "--summary", "Done.", author="claude-explorer")
    assert code == 3 and "only the planner or manager closes it" in err
    code, _, err = run("bb", "report", "t2", "--summary", "Found it.", author="claude-explorer")
    assert code == 3 and "needs a handoff doc" in err
    code, out, err = run("bb", "report", "t2", "--summary", "Found it.", "--handoff", "the finding",
                         author="claude-explorer")
    assert code == 0, err
    assert "the step reported" in out
    rep = engine.get_blackboard_state("t2")["entries"][-1]
    assert rep["action"] == "REPORT" and rep["author"] == "claude-explorer"
    assert (engine.project_dir / f"refs/{rep['entry_id']}-handoff.md").read_text() == "the finding\n"

    code, out, _ = run("bb", "show", tid)
    assert "stage s1 (reported):" in out and f"report {rep['entry_id']}: Found it." in out
    assert "the manager checks them" in out

    code, out, err = run("bb", "plan", tid, "--decision", "next", "--summary", "a holds.", author="claude-manager")
    assert code == 0, err
    code, out, _ = run("bb", "show", tid)
    assert "stage s1 (done):" in out and "resolved" in out and "by claude-manager: Accepted" in out
    assert "stage s2 (working):" in out


def test_refused_plans_exit_3_and_leave_the_board_alone(run, engine):
    tid = declare_auto(run)
    before = engine.blackboard_file.read_bytes()
    code, _, err = run("bb", "plan", tid, "--decision", "plan", "--summary", "No note.",
                       "--stages", json.dumps([{"id": "s1", "steps": [step("a")]}]), author="claude-planner")
    assert code == 3 and "planner note" in err and "next: no plan running" in err
    code, _, err = plan(run, tid, [{"id": "s1", "steps": [step("a", role="wizard")]}])
    assert code == 3 and "is not available" in err
    code, _, err = run("bb", "plan", tid, "--decision", "plan", "--summary", "x", "--note", "n",
                       "--stages", json.dumps([{"id": "s1", "steps": [step("a")]}]), author="claude-explorer")
    assert code == 3 and "cannot write a PLAN" in err
    assert engine.blackboard_file.read_bytes() == before
    assert not list(engine.refs_dir.glob("*")) if engine.refs_dir.exists() else True


def test_escalate_and_the_planner_takes_over(run, engine):
    tid = declare_auto(run)
    plan(run, tid, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    run("bb", "report", "t2", "--summary", "Partly.", "--handoff", "only half", author="claude-explorer")
    code, out, err = run("bb", "plan", tid, "--decision", "escalate", "--summary", "a has no numbers.",
                         author="claude-manager")
    assert code == 0, err
    assert "the manager escalated: a has no numbers." in out
    code, _, err = run("bb", "resolve", "t2", "--status", "ABANDONED", "--summary", "No numbers.",
                       author="claude-planner")
    assert code == 0, err
    code, out, err = plan(run, tid, [{"id": "s1", "steps": [step("a2")]}])
    assert code == 0, err
    assert "step a2 -> t3" in out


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


def test_done_then_resolve(run, engine):
    tid = declare_auto(run)
    code, out, _ = run("bb", "plan", tid, "--decision", "done", "--summary", "Nothing to do.", "--note", "n",
                       author="claude-planner")
    assert code == 0 and f"Close the task: blast bb resolve {tid} --status RESOLVED" in out
    code, _, err = run("bb", "resolve", tid, "--summary", "Nothing to do.", author="claude-planner")
    assert code == 0, err
    assert engine.get_blackboard_state(tid)["status"] == "RESOLVED"
