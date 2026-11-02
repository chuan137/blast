"""Agent runs on the board: AGENT_STARTED / AGENT_FINISHED, open-for-role policy, run_round."""
import json
import os
import sys
import time
from pathlib import Path

import pytest

from blast.agents.policy import EXPLORER, REVIEWER, REVIEWER_AUTHOR, open_work, orphaned_turn
from blast.agents.runner import LiveRuns, RoleSpec, RunAssignment, run_assignment, run_round
from blast.core.projects import add_root
from blast.core.runs import (
    AGENT_FINISHED,
    AGENT_STARTED,
    EXPIRY_GRACE,
    active_runs,
    attempts_since_progress,
    last_session,
    pid_alive,
)
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

ALIVE = lambda pid: True  # noqa: E731
DEAD = lambda pid: False  # noqa: E731


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _task(engine, tid="t_runs", budget=4):
    engine.declare_task(tid, title="Runs", budget_max_turns=budget)
    return tid


def _launch(pid=4242, session_id="s-1", **extra):
    return lambda t, tasks: {"pid": pid, "session_id": session_id, **extra}


def _start(engine, tid, role=EXPLORER, **kw):
    kw.setdefault("timeout", 60)
    return engine.start_run(tid, role, kw.pop("launch", _launch()), **kw)


def _state(engine, tid):
    return engine.get_blackboard_state(tid)


# -- start_run / finish_run --------------------------------------------------------


def test_start_and_finish_run_are_recorded_and_paired(engine):
    tid = _task(engine)
    s = _start(engine, tid, cwd="/repo", author="claude-explorer")
    assert s["action"] == AGENT_STARTED and s["pid"] == 4242 and s["cwd"] == "/repo"
    assert s["role"] == EXPLORER and s["timeout"] == 60.0

    fid = engine.finish_run(tid, s["entry_id"], "ok", session_id="s-2", cost_usd=0.12)
    t = _state(engine, tid)
    f = t["entries"][-1]
    assert f["entry_id"] == fid and f["action"] == AGENT_FINISHED
    assert f["started_id"] == s["entry_id"] and f["session_id"] == "s-2" and f["cost_usd"] == 0.12
    # Idempotent: a second finish returns the first and writes nothing.
    assert engine.finish_run(tid, s["entry_id"], "error") == fid
    assert len(_state(engine, tid)["entries"]) == len(t["entries"])


def test_run_records_do_not_change_turn_state_or_context(engine):
    tid = _task(engine)
    before = _state(engine, tid)
    s = _start(engine, tid)
    engine.finish_run(tid, s["entry_id"], "error")
    after = _state(engine, tid)
    for k in ("current_turn", "turns_used", "awaiting_decider", "halted_by_decider", "status"):
        assert after[k] == before[k]
    ctx = engine.get_task_turn_context(tid)
    assert not any(e.get("action") in (AGENT_STARTED, AGENT_FINISHED) for e in ctx["subsequent_entries"])


def test_engine_run_queries_keep_run_record_logic_behind_board_api(engine):
    tid = _task(engine)
    started = _start(engine, tid, cwd="/repo")
    engine.record_turn(tid, action="PROPOSE", summary="Board progress.")
    engine.finish_run(tid, started["entry_id"], "ok")

    assert engine.run_made_progress(tid, started["entry_id"])
    assert [entry["action"] for entry in engine.run_entries(tid, started["entry_id"])] == ["PROPOSE"]
    assert engine.last_run_session(tid, EXPLORER, "/repo") == ("s-1", 1)


def test_start_run_records_multiple_runs_on_the_same_task(engine):
    tid = _task(engine)
    first = _start(engine, tid, role=REVIEWER)
    second = _start(engine, tid)
    assert first["entry_id"] != second["entry_id"]
    runs = [r for r in _state(engine, tid)["entries"] if r["action"] == AGENT_STARTED]
    assert [r["entry_id"] for r in runs] == [first["entry_id"], second["entry_id"]]


def test_start_run_records_distinct_plan_steps_and_unvalidated_assignments(engine):
    engine.declare_task(None, title="Auto", auto=True)
    tid = "t1"
    plan_entry = engine.record_plan(tid, "plan", "Go.", author="claude-planner",
                                    stages=[{"id": "s1", "steps": [
                                        {"id": sid, "role": EXPLORER, "title": sid, "target": sid}
                                        for sid in ("a", "b")]}])
    a = _start(engine, tid, role=EXPLORER, plan_entry_id=plan_entry, step_id="a")
    b = _start(engine, tid, role=EXPLORER, plan_entry_id=plan_entry, step_id="b")
    assert (a["step"], b["step"]) == ("a", "b")
    duplicate = _start(engine, tid, role=EXPLORER, plan_entry_id=plan_entry, step_id="a")
    unvalidated = _start(engine, tid, role="planner")
    assert duplicate["step"] == "a" and unvalidated["role"] == "planner"


def test_unfinished_run_expires_after_timeout_plus_grace(engine):
    tid = _task(engine)
    s = _start(engine, tid, timeout=10, now=1000.0)
    entries = _state(engine, tid)["entries"]
    assert active_runs(entries, now=1000 + 10 + EXPIRY_GRACE - 1, alive=ALIVE)
    assert not active_runs(entries, now=1000 + 10 + EXPIRY_GRACE, alive=ALIVE)
    assert s["host"]  # pid is only trusted on the recording host


def test_run_on_another_host_is_bounded_by_timeout_only(engine):
    tid = _task(engine)
    _start(engine, tid, launch=_launch(host="elsewhere"))
    assert active_runs(_state(engine, tid)["entries"], alive=DEAD)


def test_launch_returning_none_writes_nothing(engine):
    tid = _task(engine)
    n = len(_state(engine, tid)["entries"])
    assert _start(engine, tid, launch=lambda t, tasks: None) is None
    assert len(_state(engine, tid)["entries"]) == n


def test_active_run_status_is_recorded_per_task(engine):
    a, b = _task(engine, "t_a"), _task(engine, "t_b")
    _start(engine, a, cwd="/repo")
    _start(engine, b, cwd="/repo")
    assert len(active_runs(_state(engine, a)["entries"], alive=ALIVE)) == 1
    assert len(active_runs(_state(engine, b)["entries"], alive=ALIVE)) == 1


def test_finish_run_validates(engine):
    tid = _task(engine)
    with pytest.raises(ValueError, match="outcome"):
        engine.finish_run(tid, "b_x", "weird")
    with pytest.raises(ValueError, match="no AGENT_STARTED"):
        engine.finish_run(tid, "b_x", "ok")
    with pytest.raises(ValueError, match="timeout"):
        _start(engine, tid, timeout=0)


def test_pid_alive():
    assert pid_alive(os.getpid())
    assert not pid_alive(None) and not pid_alive(0) and not pid_alive(True)


# -- attempts and sessions ---------------------------------------------------------


def test_attempts_reset_when_a_domain_entry_lands(engine):
    tid = _task(engine)
    for _ in range(2):
        s = _start(engine, tid)
        engine.finish_run(tid, s["entry_id"], "error")
    assert attempts_since_progress(_state(engine, tid)["entries"], EXPLORER) == 2
    assert attempts_since_progress(_state(engine, tid)["entries"], REVIEWER) == 0
    engine.record_turn(tid, action="PROPOSE", summary="An idea.")
    assert attempts_since_progress(_state(engine, tid)["entries"], EXPLORER) == 0


def test_last_session_resumes_only_after_ok_in_same_cwd(engine):
    tid = _task(engine)
    s = _start(engine, tid, cwd="/repo", launch=_launch(session_id="s-1"))
    engine.finish_run(tid, s["entry_id"], "ok")
    entries = _state(engine, tid)["entries"]
    assert last_session(entries, EXPLORER, "/repo") == ("s-1", 1)
    assert last_session(entries, EXPLORER, "/elsewhere") is None
    assert last_session(entries, REVIEWER, "/repo") is None

    s = _start(engine, tid, cwd="/repo", launch=_launch(session_id="s-1"))
    engine.finish_run(tid, s["entry_id"], "ok")
    assert last_session(_state(engine, tid)["entries"], EXPLORER, "/repo") == ("s-1", 2)

    s = _start(engine, tid, cwd="/repo", launch=_launch(session_id="s-1"))
    engine.finish_run(tid, s["entry_id"], "timeout")
    assert last_session(_state(engine, tid)["entries"], EXPLORER, "/repo") is None


# -- open for role -----------------------------------------------------------------


def test_explore_opens_a_fresh_task_and_reviewer_does_not(engine):
    t = _state(engine, _task(engine))
    assert open_work(t, EXPLORER, alive=DEAD) == {"kind": "turn", "entry": None}
    assert open_work(t, REVIEWER, alive=DEAD) is None


def test_reviewer_is_due_after_another_authors_proposal(engine):
    tid = _task(engine)
    pid_ = engine.record_turn(tid, action="PROPOSE", summary="An idea.", author="claude-explorer")
    assert open_work(_state(engine, tid), REVIEWER, alive=DEAD) is None  # awaiting decider
    engine.decide_turn(tid, verdict="CONTINUE", summary="Review it.")
    t = _state(engine, tid)
    work = open_work(t, REVIEWER, alive=DEAD)
    assert work["kind"] == "review" and work["entry"]["entry_id"] == pid_
    assert open_work(t, EXPLORER, alive=DEAD) is None
    assert open_work(t, EXPLORER, reviewer_enabled=False, alive=DEAD)["kind"] == "turn"

    engine.record_turn(tid, action="CRITIQUE", links=[{"relation": "reviews", "entry_id": pid_}], critique_type="CHALLENGE",
                       summary="Needs numbers.", author=REVIEWER_AUTHOR)
    engine.decide_turn(tid, verdict="CONTINUE", summary="Measure it.")
    t = _state(engine, tid)
    assert open_work(t, REVIEWER, alive=DEAD) is None
    assert open_work(t, EXPLORER, alive=DEAD)["kind"] == "turn"


def test_no_role_is_open_while_a_run_is_active(engine):
    tid = _task(engine)
    _start(engine, tid)
    assert open_work(_state(engine, tid), EXPLORER, alive=ALIVE) is None


def test_retry_cap_closes_task_for_role_until_board_moves(engine):
    tid = _task(engine)
    for _ in range(2):
        s = _start(engine, tid)
        engine.finish_run(tid, s["entry_id"], "error")
    assert open_work(_state(engine, tid), EXPLORER, alive=DEAD) is None
    assert open_work(_state(engine, tid), EXPLORER, max_attempts=3, alive=DEAD) is not None


def test_orphaned_turn_returns_to_the_role_that_left_it(engine):
    tid = _task(engine)
    s = _start(engine, tid)
    engine.record_turn(tid, action="PROPOSE", summary="An idea.", author="claude-explorer")
    # Still running: not orphaned.
    assert orphaned_turn(_state(engine, tid), alive=ALIVE) is None
    engine.finish_run(tid, s["entry_id"], "error")
    t = _state(engine, tid)
    role, pend = orphaned_turn(t, alive=DEAD)
    assert role == EXPLORER and pend["action"] == "PROPOSE"
    assert open_work(t, EXPLORER, alive=DEAD)["kind"] == "finish"
    assert open_work(t, REVIEWER, alive=DEAD) is None


def test_interactive_turn_is_never_taken_over(engine):
    tid = _task(engine)
    engine.record_turn(tid, action="PROPOSE", summary="Typed by a person.")
    t = _state(engine, tid)
    assert orphaned_turn(t, alive=DEAD) is None
    assert open_work(t, EXPLORER, alive=DEAD) is None


# -- run_round with real processes -------------------------------------------------

AGENT = """
import json, os, sys
from blast import BlastEngine
eng = BlastEngine(os.environ["BLAST_HOME"], project=os.environ["BLAST_PROJECT"])
eng.record_turn(os.environ["BLAST_TASK"], action="PROPOSE", summary="From the agent.", author="claude-explorer")
eng.decide_turn(os.environ["BLAST_TASK"], verdict="CONTINUE", summary="Go on.")
print(json.dumps({"session_id": sys.argv[1], "total_cost_usd": 0.01}))
"""

HANG = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open(sys.argv[1], "w").write(str(child.pid))
time.sleep(60)
"""


def _spec(script, *args, timeout=30.0, **kw):
    def env(ctx):
        return {**os.environ, "BLAST_HOME": str(ctx.home), "BLAST_PROJECT": ctx.project, "BLAST_TASK": ctx.task}
    return RoleSpec(name=EXPLORER, author="claude-explorer", timeout=timeout, env=env,
                    command=lambda ctx: [sys.executable, "-c", script, *(args or (ctx.session_id,))], **kw)


@pytest.fixture
def project_root(tmp_path, engine):
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    return root


def test_run_round_ok_records_start_finish_and_resumes_session(tmp_path, engine, project_root):
    tid = _task(engine)
    out = run_round(tmp_path, TEST_PROJECT, tid, _spec(AGENT))
    assert out["ran"] and out["outcome"] == "ok", out
    assert out["resumed"] is False and out["cost_usd"] == 0.01
    t = _state(engine, tid)
    acts = [e["action"] for e in t["entries"]]
    assert acts == ["DECLARE_TASK", AGENT_STARTED, "PROPOSE", "DECIDER_CHECK", AGENT_FINISHED]
    assert t["entries"][1]["cwd"] == str(project_root.resolve())

    # The task is now the reviewer's; with no reviewer subscribed, explorer takes it and resumes.
    out2 = run_round(tmp_path, TEST_PROJECT, tid, _spec(AGENT), reviewer_enabled=False)
    assert out2["outcome"] == "ok" and out2["resumed"] is True
    assert out2["session_id"] == out["session_id"]


def test_run_round_skips_when_not_open(tmp_path, engine, project_root):
    tid = _task(engine)
    _start(engine, tid, launch=_launch(pid=os.getpid()))
    out = run_round(tmp_path, TEST_PROJECT, tid, _spec(AGENT))
    assert not out["ran"] and out["skipped"] == "nothing to do"


def test_run_round_without_progress_is_an_error(tmp_path, engine, project_root):
    tid = _task(engine)
    out = run_round(tmp_path, TEST_PROJECT, tid, _spec("print('{}')"))
    assert out["outcome"] == "error"


def test_run_assignment_executes_given_work_without_writing_scheduler_state(tmp_path, engine, project_root):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "scheduler-selected"},
                               step_id="chosen-by-scheduler")
    out = run_assignment(tmp_path, TEST_PROJECT, assignment, _spec("print('{}')"))
    assert out["ran"] and out["outcome"] == "ok"
    entries = _state(engine, tid)["entries"]
    assert [e["action"] for e in entries] == ["DECLARE_TASK", AGENT_STARTED, AGENT_FINISHED]
    assert entries[1]["step"] == "chosen-by-scheduler"
    assert entries[1]["work"]["kind"] == "scheduler-selected"


def test_run_round_timeout_kills_the_process_group(tmp_path, engine, project_root):
    tid = _task(engine)
    pidfile = tmp_path / "grandchild.pid"
    t0 = time.time()
    out = run_round(tmp_path, TEST_PROJECT, tid, _spec(HANG, str(pidfile), timeout=1.5))
    assert out["outcome"] == "timeout" and time.time() - t0 < 20
    grandchild = int(pidfile.read_text())
    for _ in range(50):
        if not pid_alive(grandchild):
            break
        time.sleep(0.05)
    assert not pid_alive(grandchild)
    assert _state(engine, tid)["entries"][-1]["outcome"] == "timeout"


def test_run_round_spawn_failure_writes_nothing(tmp_path, engine, project_root):
    tid = _task(engine)
    spec = RoleSpec(name=EXPLORER, author="x", command=lambda ctx: ["/nonexistent/claude"])
    out = run_round(tmp_path, TEST_PROJECT, tid, spec)
    assert out["subtype"] == "spawn_failed"
    assert [e["action"] for e in _state(engine, tid)["entries"]] == ["DECLARE_TASK"]


def test_run_round_abandoned_on_shutdown(tmp_path, engine, project_root):
    import threading

    tid = _task(engine)
    live = LiveRuns()
    res = {}
    th = threading.Thread(target=lambda: res.update(
        run_round(tmp_path, TEST_PROJECT, tid, _spec(HANG, str(tmp_path / "p"), timeout=30), live=live)))
    th.start()
    for _ in range(100):
        if len(live):
            break
        time.sleep(0.05)
    live.abandoning.set()
    live.kill_all()
    th.join(20)
    assert res["outcome"] == "abandoned"


def test_run_round_needs_a_project_root(tmp_path, engine):
    tid = _task(engine)
    out = run_round(tmp_path, TEST_PROJECT, tid, _spec(AGENT))
    assert "no root" in out["skipped"]


def test_usage_keeps_the_token_counts_of_a_result():
    from blast.agents.runner import _usage

    res = {"usage": {"input_tokens": 5, "cache_creation_input_tokens": 1200, "cache_read_input_tokens": 0,
                     "output_tokens": 300, "service_tier": "standard"}}
    assert _usage(res) == {"in": 5, "cache_write": 1200, "cache_read": 0, "out": 300}
    from blast.agents.runner import _models

    assert _models({"modelUsage": {"claude-haiku-5-5": {"costUSD": 0.0123456, "inputTokens": 9}}}) == {
        "claude-haiku-5-5": 0.0123}
    assert _models({}) == {}
    assert _usage({}) == {} and _usage({"usage": "n/a"}) == {}
