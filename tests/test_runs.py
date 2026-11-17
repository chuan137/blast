"""Agent runs on the board: AGENT_STARTED / AGENT_FINISHED and assignment execution."""
import os
import subprocess
import sys
import threading
import time

import pytest

from blast.agents import EXPLORER, REVIEWER
from blast.agents import runner as agent_runner
from blast.agents.limits import DEFAULT_MAX_ATTEMPTS
from blast.agents.runner import LiveRuns, RoleSpec, RunAssignment
from blast.agents.runs import (
    EXPIRY_GRACE,
    active_runs,
    last_session,
    pid_alive,
    reconcile_runs,
    running_keys,
)
from blast.core.common import AGENT_FINISHED, AGENT_STARTED
from blast.core.items import Item, ItemRejected, RoleTraits, item_state
from blast.core.projects import add_root
from blast.core.runs import pair_runs
from blast.harness.scheduler import Scheduler
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

ALIVE = lambda pid: True  # noqa: E731
DEAD = lambda pid: False  # noqa: E731


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _task(engine, tid="t_runs", budget=4):
    engine.declare_task(tid, title="Runs", budget_max_turns=budget)
    return tid


def _item_task(engine, tid="t_runs"):
    """An auto task with one explorer work item ``work``."""
    engine.declare_task(tid, title="Runs", auto=True)
    engine.add_items(tid, [Item("work", "Work", EXPLORER)], roles={EXPLORER: RoleTraits()}, author="human")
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

    fid = engine.finish_run(tid, s["id"], "ok", session_id="s-2", cost_usd=0.12)
    t = _state(engine, tid)
    f = t["entries"][-1]
    assert f["id"] == fid and f["action"] == AGENT_FINISHED
    assert f["started"] == s["id"] and f["session_id"] == "s-2" and f["cost_usd"] == 0.12
    # Idempotent: a second finish returns the first and writes nothing.
    assert engine.finish_run(tid, s["id"], "error") == fid
    assert len(_state(engine, tid)["entries"]) == len(t["entries"])


def test_run_records_do_not_change_turn_state_or_context(engine):
    tid = _task(engine)
    before = _state(engine, tid)
    s = _start(engine, tid)
    engine.finish_run(tid, s["id"], "error")
    after = _state(engine, tid)
    for k in ("current_turn", "turns_used", "awaiting_decider", "halted_by_decider", "status"):
        assert after[k] == before[k]
    ctx = engine.get_task_turn_context(tid)
    assert not any(e.get("action") in (AGENT_STARTED, AGENT_FINISHED) for e in ctx["subsequent_entries"])


def test_runtime_selects_session_from_board_records(engine):
    tid = _task(engine)
    started = _start(engine, tid, cwd="/repo")
    engine.record_turn(tid, action="PROPOSE", summary="Board progress.")
    engine.finish_run(tid, started["id"], "ok")

    assert last_session(_state(engine, tid)["entries"], EXPLORER, "/repo") == ("s-1", 1)


def test_start_run_records_multiple_runs_on_the_same_task(engine):
    tid = _task(engine)
    first = _start(engine, tid, role=REVIEWER)
    second = _start(engine, tid)
    assert first["id"] != second["id"]
    runs = [r for r in _state(engine, tid)["entries"] if r["action"] == AGENT_STARTED]
    assert [r["id"] for r in runs] == [first["id"], second["id"]]


def test_start_run_records_item_runs_and_unvalidated_assignments(engine):
    tid = _item_task(engine)
    a = _start(engine, tid, role=EXPLORER, item="work")
    b = _start(engine, tid, role=EXPLORER, item="other")
    assert (a["item"], b["item"]) == ("work", "other")
    duplicate = _start(engine, tid, role=EXPLORER, item="work")
    unvalidated = _start(engine, tid, role="planner")
    assert duplicate["item"] == "work" and unvalidated["role"] == "planner" and "item" not in unvalidated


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


def test_claim_run_revalidates_and_records_the_item_run(engine):
    tid = _item_task(engine)
    started = engine.claim_run(
        tid, EXPLORER, _launch(), timeout=60, author="claude-explorer", cwd="/repo",
        validate=lambda task_state: True, item="work",
    )
    assert started is not None and started["action"] == AGENT_STARTED and started["item"] == "work"
    assert _state(engine, tid)["entries"][-1]["id"] == started["id"]

    before = engine.blackboard_file.read_bytes()
    launched = []
    rejected = engine.claim_run(
        tid, EXPLORER, lambda task_state, tasks: launched.append(True), timeout=60,
        validate=lambda task_state: False,
    )
    assert rejected is None and launched == []
    assert engine.blackboard_file.read_bytes() == before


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


def test_reconcile_finishes_orphaned_runs_once(engine):
    tid = _item_task(engine)
    started = engine.start_run(tid, EXPLORER, _launch(pid=999999), timeout=60, item="work")
    assert reconcile_runs(engine, tid, alive=DEAD) == 1
    entries = _state(engine, tid)["entries"]
    finished = next(entry for entry in entries if entry.get("started") == started["id"])
    assert finished["action"] == AGENT_FINISHED
    assert finished["outcome"] == "abandoned"
    assert finished["data"]["subtype"] == "orphaned_run"
    assert reconcile_runs(engine, tid, alive=DEAD) == 0


def test_last_session_resumes_only_after_ok_in_same_cwd(engine):
    tid = _task(engine)
    s = _start(engine, tid, cwd="/repo", launch=_launch(session_id="s-1"))
    engine.finish_run(tid, s["id"], "ok")
    entries = _state(engine, tid)["entries"]
    assert last_session(entries, EXPLORER, "/repo") == ("s-1", 1)
    assert last_session(entries, EXPLORER, "/elsewhere") is None
    assert last_session(entries, REVIEWER, "/repo") is None

    s = _start(engine, tid, cwd="/repo", launch=_launch(session_id="s-1"))
    engine.finish_run(tid, s["id"], "ok")
    assert last_session(_state(engine, tid)["entries"], EXPLORER, "/repo") == ("s-1", 2)

    s = _start(engine, tid, cwd="/repo", launch=_launch(session_id="s-1"))
    engine.finish_run(tid, s["id"], "timeout")
    assert last_session(_state(engine, tid)["entries"], EXPLORER, "/repo") is None



def test_last_session_respects_max_age_and_model(engine):
    tid = _task(engine)
    s = _start(engine, tid, cwd="/repo", launch=_launch(session_id="s-1", model="opus"))
    engine.finish_run(tid, s["id"], "ok")
    entries = _state(engine, tid)["entries"]
    done = next(e for e in entries if e["action"] == "AGENT_FINISHED")["timestamp"]
    assert last_session(entries, EXPLORER, "/repo", max_age=300, now=done + 299) == ("s-1", 1)
    assert last_session(entries, EXPLORER, "/repo", max_age=300, now=done + 301) is None
    assert last_session(entries, EXPLORER, "/repo", model="opus") == ("s-1", 1)
    assert last_session(entries, EXPLORER, "/repo", model="sonnet") is None

# -- scheduler and assignment API with real processes -------------------------------

AGENT = """
import json, os, sys
from blast import BlastEngine
eng = BlastEngine(os.environ["BLAST_HOME"], project=os.environ["BLAST_PROJECT"])
eng.record_turn(os.environ["BLAST_TASK"], action="PROPOSE", summary="From the agent.", author="claude-explorer")
eng.decide_turn(os.environ["BLAST_TASK"], verdict="CONTINUE", summary="Go on.")
print(json.dumps({"session_id": sys.argv[1], "total_cost_usd": 0.01}))
"""

NO_PROGRESS_AGENT = """
import json, sys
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


def test_scheduler_round_records_start_finish_and_resumes_session(tmp_path, engine, project_root):
    tid = _item_task(engine)
    out = Scheduler(tmp_path).run_once(TEST_PROJECT, tid, _spec(NO_PROGRESS_AGENT))
    assert out["ran"] and out["outcome"] == "ok", out
    assert out["resumed"] is False and out["cost_usd"] == 0.01
    t = _state(engine, tid)
    acts = [e["action"] for e in t["entries"]]
    assert acts == ["TASK_CREATED", "ITEM", AGENT_STARTED, AGENT_FINISHED]
    assert t["entries"][2]["cwd"] == str(project_root.resolve()) and t["entries"][2]["item"] == "work"

    # A missing REPORT leaves the item retryable; the next run resumes its session.
    out2 = Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, _spec(NO_PROGRESS_AGENT))
    assert out2["outcome"] == "ok" and out2["resumed"] is True
    assert out2["session_id"] == out["session_id"]


def test_scheduler_round_skips_when_not_open(tmp_path, engine, project_root):
    tid = _item_task(engine)
    _start(engine, tid, launch=_launch(pid=os.getpid()), item="work")
    out = Scheduler(tmp_path).run_once(TEST_PROJECT, tid, _spec(AGENT))
    assert not out["ran"] and out["skipped"] == "nothing to do"


def test_process_success_does_not_require_board_progress(tmp_path, engine, project_root):
    tid = _item_task(engine)
    out = Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, _spec("print('{}')"))
    assert out["outcome"] == "ok"


def test_run_executes_given_work_without_writing_scheduler_state(tmp_path, engine, project_root, caplog):
    tid = _item_task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "scheduler-selected"},
                               item="work")
    out = agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec("print('{}')"))
    assert out["ran"] and out["outcome"] == "ok"
    assert "wrote" not in out
    with caplog.at_level("INFO", logger="blast.agents"):
        agent_runner.log_run(out)
    assert "wrote" not in caplog.text
    entries = _state(engine, tid)["entries"]
    assert [e["action"] for e in entries] == ["TASK_CREATED", "ITEM", AGENT_STARTED, AGENT_FINISHED]
    assert entries[2]["item"] == "work"
    assert entries[2]["work"]["kind"] == "scheduler-selected"


@pytest.mark.parametrize(("script", "outcome"), [
    ("print('{}')", "ok"),
    ("import sys; print('{}'); sys.exit(7)", "error"),
    ('print(\'{"is_error": true, "result": "failed"}\')', "error"),
    ("print('not JSON')", "error"),
    ("print('[]')", "error"),
    ("pass", "error"),
])
def test_run_uses_exit_status_and_structured_result(tmp_path, engine, project_root, script, outcome):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    out = agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec(script))
    assert out["outcome"] == outcome
    finished = _state(engine, tid)["entries"][-1]
    assert finished["outcome"] == outcome
    assert finished["data"]["returncode"] == (7 if "sys.exit" in script else 0)


@pytest.mark.parametrize(("resume", "max_rounds", "expected_resume"), [
    (True, 50, True), (False, 50, False), (True, 1, False),
])
def test_run_session_resumption_and_usage(tmp_path, engine, project_root, resume, max_rounds, expected_resume):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"}, model="assigned-model")
    contexts = []
    spec = _spec("""import json, sys
print(json.dumps({"session_id": sys.argv[1], "total_cost_usd": 0.02,
                  "usage": {"input_tokens": 5, "output_tokens": 3},
                  "modelUsage": {"actual-model": {"costUSD": 0.02}}}))
""", resume=resume, max_rounds_per_session=max_rounds)
    command = spec.command
    def capture(ctx):
        contexts.append(ctx)
        return command(ctx)
    spec.command = capture
    first = agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec)
    second = agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec)
    assert second["resumed"] is expected_resume
    assert (first["session_id"] == second["session_id"]) is expected_resume
    assert second["cost_usd"] == 0.02
    assert second["usage"] == {"in": 5, "out": 3}
    assert second["models"] == {"actual-model": 0.02}
    assert contexts[-1].model == second["model"] == "assigned-model"
    finished = _state(engine, tid)["entries"][-1]
    assert finished["cost_usd"] == 0.02 and finished["data"]["usage"] == second["usage"]


def test_run_start_commit_failure_reaps_spawned_process(tmp_path, engine, project_root, monkeypatch):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    procs = []
    def spawn(*args, **kwargs):
        proc = subprocess.Popen(*args, **kwargs)
        procs.append(proc)
        return proc
    def fail_commit(*args, **kwargs):
        raise OSError("start commit failed")
    monkeypatch.setattr(type(engine), "_commit", fail_commit)
    live = LiveRuns()
    with pytest.raises(OSError, match="start commit failed"):
        agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec("import time; time.sleep(60)"),
                         popen=spawn, live=live)
    assert len(procs) == 1 and procs[0].returncode is not None
    assert procs[0].stdout.closed and procs[0].stderr.closed
    assert len(live) == 0
    assert [e["action"] for e in _state(engine, tid)["entries"]] == ["TASK_CREATED"]


@pytest.mark.parametrize("error", [OSError("wait failed"), KeyboardInterrupt()])
def test_run_wait_exception_reaps_and_records_finish(tmp_path, engine, project_root, monkeypatch, error):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    procs = []
    def spawn(*args, **kwargs):
        proc = subprocess.Popen(*args, **kwargs)
        procs.append(proc)
        def fail_wait(*args, **kwargs):
            raise error
        monkeypatch.setattr(proc, "communicate", fail_wait)
        return proc
    live = LiveRuns()
    with pytest.raises(type(error)):
        agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec("import time; time.sleep(60)"),
                         popen=spawn, live=live)
    assert procs[0].returncode is not None and not pid_alive(procs[0].pid)
    assert procs[0].stdout.closed and procs[0].stderr.closed
    assert len(live) == 0
    entries = _state(engine, tid)["entries"]
    assert [e["action"] for e in entries] == ["TASK_CREATED", AGENT_STARTED, AGENT_FINISHED]
    assert entries[-1]["outcome"] == "error" and entries[-1]["data"]["subtype"] == "wait_failed"


def test_run_start_is_committed_before_child_board_writes(tmp_path, engine, project_root, monkeypatch):
    tid = _task(engine)
    ready = tmp_path / "ready"
    commit = type(engine)._commit
    def wait_for_child(f, state, entry):
        if entry["action"] == AGENT_STARTED:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), "child did not reach its board write"
        return commit(f, state, entry)
    monkeypatch.setattr(type(engine), "_commit", staticmethod(wait_for_child))
    script = f"from pathlib import Path; Path({str(ready)!r}).touch()\n" + AGENT
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    out = agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec(script))
    assert out["outcome"] == "ok"
    assert [e["action"] for e in _state(engine, tid)["entries"]] == [
        "TASK_CREATED", AGENT_STARTED, "PROPOSE", "DECIDER_CHECK", AGENT_FINISHED,
    ]


def test_run_normal_exit_kills_stragglers(tmp_path, engine, project_root):
    tid = _task(engine)
    script = """import json, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(json.dumps({"result": str(child.pid)}))
"""
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    out = agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec(script))
    assert out["outcome"] == "ok"
    grandchild = int(out["result"])
    for _ in range(50):
        if not pid_alive(grandchild):
            break
        time.sleep(0.05)
    assert not pid_alive(grandchild)


def test_run_timeout_kills_the_process_group(tmp_path, engine, project_root):
    tid = _item_task(engine)
    pidfile = tmp_path / "grandchild.pid"
    spec = _spec(HANG, str(pidfile), timeout=1.5)
    t0 = time.time()
    out = Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)
    assert out["outcome"] == "timeout" and time.time() - t0 < 20
    grandchild = int(pidfile.read_text())
    for _ in range(50):
        if not pid_alive(grandchild):
            break
        time.sleep(0.05)
    assert not pid_alive(grandchild)
    assert _state(engine, tid)["entries"][-1]["outcome"] == "timeout"


def test_run_spawn_failure_is_recorded_on_the_item(tmp_path, engine, project_root):
    tid = _item_task(engine)
    spec = RoleSpec(name=EXPLORER, author="x", command=lambda ctx: ["/nonexistent/claude"])
    out = Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)
    assert out["subtype"] == "spawn_failed"
    entries = _state(engine, tid)["entries"]
    assert [e["action"] for e in entries] == ["TASK_CREATED", "ITEM", AGENT_STARTED, AGENT_FINISHED]
    assert entries[2]["item"] == "work"


def test_run_abandoned_on_shutdown(tmp_path, engine, project_root):
    tid = _task(engine)
    live = LiveRuns()
    res = {}
    def execute():
        spec = _spec(HANG, str(tmp_path / "p"), timeout=30)
        assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
        res.update(agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec, live=live))
    th = threading.Thread(target=execute)
    th.start()
    for _ in range(100):
        if len(live):
            break
        time.sleep(0.05)
    try:
        assert len(live) == 1
    finally:
        live.abandoning.set()
        live.kill_all()
        th.join(20)
    assert not th.is_alive() and len(live) == 0
    assert res["outcome"] == "abandoned"
    assert _state(engine, tid)["entries"][-1]["outcome"] == "abandoned"


def test_run_shutdown_before_registration(tmp_path, engine, project_root):
    tid = _task(engine)
    live = LiveRuns()
    live.abandoning.set()
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    out = agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec("import time; time.sleep(60)"), live=live)
    assert out["outcome"] == "abandoned" and len(live) == 0


def test_concurrent_assignments_have_distinct_live_keys(tmp_path, engine, project_root):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    live = LiveRuns()
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec("import time; time.sleep(60)"),
                         live=live))) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        for _ in range(100):
            if len(live) == 2:
                break
            time.sleep(0.05)
        assert len(live) == 2
    finally:
        live.abandoning.set()
        live.kill_all()
        for thread in threads:
            thread.join(20)
    assert all(not thread.is_alive() for thread in threads)
    assert len(live) == 0 and len(results) == 2
    assert all(result["outcome"] == "abandoned" for result in results)
    assert len({result["started"] for result in results}) == 2


def test_scheduler_round_needs_a_project_root(tmp_path, engine):
    tid = _task(engine)
    out = Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, _spec(AGENT))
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


# -- runs keyed by work item ------------------------------------------------------------------

def _items_task(engine):
    engine.declare_task(None, title="Items")
    engine.add_items("t1", [Item(key=k, title=k, role=EXPLORER) for k in ("a", "b")],
                     roles={EXPLORER: RoleTraits()})
    return "t1"


def test_claim_run_for_an_item_writes_item_and_no_step_start(engine):
    tid = _items_task(engine)
    started = engine.claim_run(tid, EXPLORER, _launch(), timeout=60, validate=lambda t: True, item="a")
    entries = _state(engine, tid)["entries"]
    assert entries[-1] == started and started["item"] == "a" and "step" not in started
    assert not any(e["action"] == "STEP_START" for e in entries)
    assert [r["started"]["id"] for r in pair_runs(entries, item="a")] == [started["id"]]
    assert pair_runs(entries, item="b") == []


def test_claim_run_refuses_an_unknown_or_finished_item(engine):
    tid = _items_task(engine)
    with pytest.raises(ItemRejected, match="no item"):
        engine.claim_run(tid, EXPLORER, _launch(), timeout=60, validate=lambda t: True, item="ghost")
    engine.block_item(tid, "a", "No access.")
    with pytest.raises(ItemRejected, match="blocked"):
        engine.claim_run(tid, EXPLORER, _launch(), timeout=60, validate=lambda t: True, item="a")


def test_start_run_writes_the_item_key(engine):
    tid = _items_task(engine)
    s = _start(engine, tid, item="b")
    assert s["item"] == "b" and "step" not in s
    assert [e["action"] for e in _state(engine, tid)["entries"]][-1] == AGENT_STARTED


def test_active_runs_and_running_keys_by_item(engine):
    tid = _items_task(engine)
    a = _start(engine, tid, item="a", now=1000.0)
    _start(engine, tid, item="b", now=1000.0)
    _start(engine, tid, now=1000.0)  # a run without an item is not a running key
    entries = _state(engine, tid)["entries"]
    assert [r["started"]["id"] for r in active_runs(entries, now=1001.0, alive=ALIVE, item="a")] == [a["id"]]
    assert running_keys(entries, now=1001.0, alive=ALIVE) == {"a", "b"}
    assert running_keys(entries, now=1001.0, alive=DEAD) == set()
    engine.finish_run(tid, a["id"], "ok")
    assert running_keys(_state(engine, tid)["entries"], now=1001.0, alive=ALIVE) == {"b"}


def test_attempts_for_item_counts_since_retry_and_skips_billing():
    def start(key, i):
        return {"action": "AGENT_STARTED", "role": "implementer", "item": key, "id": f"r{i}"}
    entries = [start("a", 1), start("b", 2), start("a", 3),
               {"action": "AGENT_FINISHED", "started": "r3", "data": {"billing_error": True}}]
    from blast.harness.runs import attempts_for_item
    assert attempts_for_item(entries, "a") == 1
    assert attempts_for_item(entries, "b") == 1
    entries += [{"action": "RETRY", "item": "a"}, start("a", 4)]
    assert attempts_for_item(entries, "a") == 1
    assert attempts_for_item(entries[:4] + [{"action": "RETRY", "item": "a"}], "a") == 0


GIT_AGENT = """
import subprocess
open('a.txt', 'w').write('one\\ntwo\\n')
open('new.txt', 'w').write('fresh\\n')
subprocess.run(['git', 'add', 'a.txt'], check=True)
subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'edit a'], check=True)
open('a.txt', 'a').write('three\\n')
print('{}')
"""


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
                   capture_output=True)


def test_run_records_git_snapshot(tmp_path, engine, project_root):
    from blast.dashboard import replay_blackboard
    _git(project_root, "init", "-q")
    (project_root / "a.txt").write_text("one\n")
    _git(project_root, "add", "a.txt")
    _git(project_root, "commit", "-qm", "init")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project_root, capture_output=True,
                          text=True).stdout.strip()
    tid = _item_task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "x"}, item="work")
    out = agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec(GIT_AGENT))
    assert out["outcome"] == "ok"
    git = _state(engine, tid)["entries"][-1]["data"]["git"]
    assert git["base"] == base and git["head"] != base
    assert [c["subject"] for c in git["commits"]] == ["edit a"]
    files = {f["path"]: f for f in git["files"]}
    assert files["a.txt"]["added"] == 2 and files["new.txt"]["added"] == 1
    assert git["added"] == 3 and "a.txt" in git["stat"]
    diff = (engine.refs_dir.parent / git["diff_ref"]).read_text()
    assert "+three" in diff and "+fresh" in diff
    assert git["diff_ref"] == f"refs/{tid}/work.diff"
    view = replay_blackboard(engine.blackboard_file)
    assert view["tasks"][0]["items"][0]["git"]["diff_ref"] == git["diff_ref"]
    assert view["tasks"][0]["runs"][0]["git"]["added"] == 3


def test_run_in_non_git_cwd_records_no_git(tmp_path, engine, project_root):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    out = agent_runner.run(tmp_path, TEST_PROJECT, assignment, _spec("print('{}')"))
    assert out["outcome"] == "ok"
    assert "git" not in (_state(engine, tid)["entries"][-1].get("data") or {})


def test_answered_ask_restarts_the_item_resuming_its_session_with_the_answer(tmp_path, engine, project_root):
    from blast.agents.prompting import worker_prompt
    tid = _item_task(engine)
    seen = []
    spec = _spec("""import json, sys
print(json.dumps({"session_id": sys.argv[1], "total_cost_usd": 0.01}))
""", resume=False)  # the role never resumes on its own
    command = spec.command

    def capture(ctx):
        seen.append((ctx.resume, ctx.session_id, worker_prompt(ctx)))
        return command(ctx)
    spec.command = capture
    first = Scheduler(tmp_path).run_once(TEST_PROJECT, tid, spec)
    assert first["outcome"] == "ok" and seen[0][0] is False
    assert "Use B." not in seen[0][2]

    engine.ask_item(tid, "work", "Use A or B?", author="claude-explorer")
    assert item_state(_state(engine, tid), "work") == "waiting"
    assert Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)["skipped"] == "nothing to do"
    engine.reply_task(tid, "Why B?", item="work")                  # a comment: the item still waits
    assert item_state(_state(engine, tid), "work") == "waiting"
    engine.resolve_item(tid, "work", note="Use B.")                 # Resolve answers it
    assert item_state(_state(engine, tid), "work") == "ready"

    second = Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)
    assert second["outcome"] == "ok" and second["resumed"] is True
    assert second["session_id"] == first["session_id"]
    resume, sid, prompt = seen[1]
    assert resume is True and sid == first["session_id"]
    assert "Use B." in prompt and "resolved your question" in prompt
    started = [e for e in _state(engine, tid)["entries"] if e["action"] == AGENT_STARTED][-1]
    reply = [e for e in _state(engine, tid)["entries"] if e["action"] == "HUMAN_REPLY"][-1]
    assert started["resumed"] is True and started["work"] == {"kind": "item", "reply": reply["id"]}
    from blast.harness.runs import attempts_for_item
    assert attempts_for_item(_state(engine, tid)["entries"], "work") == 1  # the answered run is not a new attempt


def test_reply_resumes_the_session_of_a_failed_run_and_fresh_starts_a_new_one(tmp_path, engine, project_root):
    from blast.agents.prompting import worker_prompt
    tid = _item_task(engine)
    s = _start(engine, tid, cwd=str(project_root.resolve()), item="work")
    engine.finish_run(tid, s["id"], "error")  # the asking run did not end ok
    engine.ask_item(tid, "work", "Which?")
    engine.resolve_item(tid, "work", note="The second.")
    seen = []
    spec = _spec("print('{}')", resume=False)
    spec.command = lambda ctx: (seen.append((ctx.resume, ctx.session_id, worker_prompt(ctx))),
                                [sys.executable, "-c", "print('{}')"])[1]
    Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)
    assert seen[0][:2] == (True, "s-1") and "The second." in seen[0][2] and "Which?" not in seen[0][2]

    engine.reply_task(tid, "Start over.", item="work", fresh=True)
    Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)
    resume, sid, prompt = seen[1]
    assert resume is False and sid != "s-1"
    assert "Start over." in prompt and "new session" in prompt and "The item's payload" in prompt
    started = [e for e in _state(engine, tid)["entries"] if e["action"] == AGENT_STARTED][-1]
    assert started["resumed"] is False and started["work"]["reply"]


def test_reply_turn_fails_fast_when_no_session_can_be_resumed(tmp_path, engine, project_root):
    from blast.harness.runs import attempts_for_item
    tid = _item_task(engine)
    s = _start(engine, tid, cwd="/moved", item="work")  # ran in a directory the item no longer runs in
    engine.finish_run(tid, s["id"], "ok")
    engine.block_item(tid, "work", "stuck", author="claude-explorer")
    engine.reply_task(tid, "Go on.", item="work")
    spawned = []
    spec = _spec("print('{}')")
    spec.command = lambda ctx: spawned.append(ctx) or [sys.executable, "-c", "print('{}')"]
    out = Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)
    assert out["outcome"] == "error" and out["subtype"] == "resume_failed" and not spawned
    assert "fresh" in out["result"]
    t = _state(engine, tid)
    started, finished = t["entries"][-2:]
    assert started["action"] == AGENT_STARTED and started["work"]["reply"] and started["pid"] is None
    assert finished["action"] == AGENT_FINISHED and finished["data"]["subtype"] == "resume_failed"
    assert attempts_for_item(t["entries"], "work") == 1


# -- reply turns end to end (docs/design/item-threads.md) ------------------------------------
# A scripted agent: each run takes the next step from the plan file, writes it to the board as the
# item's agent would, and keeps the sessions it created, so resuming an unknown one fails as
# Claude Code's --resume does.

TURN_AGENT = """
import json, os, sys
from blast import BlastEngine
from blast.core.items import RoleTraits
sid, resume, plan, known = sys.argv[1], sys.argv[2] == "1", sys.argv[3], sys.argv[4]
steps = open(plan).read().split()
open(plan, "w").write(" ".join(steps[1:]))
step = steps[0]
sessions = open(known).read().split() if os.path.exists(known) else []
if resume and sid not in sessions:
    print(f"No conversation found with session ID: {sid}", file=sys.stderr)
    sys.exit(1)
if not resume and step != "crash":
    open(known, "a").write(sid + "\\n")
eng = BlastEngine(os.environ["BLAST_HOME"], project=os.environ["BLAST_PROJECT"])
task, item = os.environ["BLAST_TASK"], os.environ["BLAST_ITEM"]
if step in ("fail", "crash"):
    print("boom", file=sys.stderr)
    sys.exit(1)
if step == "reply-report":  # a person replies while the run is going
    eng.reply_task(task, "and z", item=item)
    step = "report"
if step == "report":
    n = sum(1 for e in eng.get_blackboard_state(task)["entries"] if e["action"] == "REPORT")
    eng.report_item(task, item, f"report {n + 1}", roles={"explorer": RoleTraits()}, author="claude-explorer")
elif step == "blocked":
    eng.block_item(task, item, "which database?", author="claude-explorer")
print(json.dumps({"session_id": sid, "total_cost_usd": 0.01}))
"""


@pytest.fixture
def turns(tmp_path, engine, project_root):
    """(run, seen): ``run(*steps)`` queues the agent's steps and runs the next ready item once;
    ``seen`` holds (resume, session_id, first prompt) per spawned run."""
    from blast.agents.prompting import worker_prompt
    plan, known = tmp_path / "plan", tmp_path / "sessions"
    plan.write_text("")
    seen = []

    def command(ctx):
        seen.append((ctx.resume, ctx.session_id, worker_prompt(ctx)))
        return [sys.executable, "-c", TURN_AGENT, ctx.session_id, "1" if ctx.resume else "0", str(plan), str(known)]

    def env(ctx):
        return {**os.environ, "BLAST_HOME": str(ctx.home), "BLAST_PROJECT": ctx.project, "BLAST_TASK": ctx.task,
                "BLAST_ITEM": ctx.item or ""}

    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=30.0, env=env, command=command, resume=False)

    def run(*steps):
        plan.write_text(" ".join([*plan.read_text().split(), *steps]))
        return Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, "t_runs", spec)
    return run, seen


def _runs(engine, tid):
    return [e for e in _state(engine, tid)["entries"] if e["action"] == AGENT_STARTED]


def test_block_reply_report_follow_up_report_in_one_session(engine, turns):
    from blast.harness.runs import attempts_for_item
    run, seen = turns
    tid = _item_task(engine)
    first = run("blocked")
    assert first["outcome"] == "ok" and item_state(_state(engine, tid), "work") == "blocked"
    sid = first["session_id"]

    r1 = engine.reply_task(tid, "Use @work's notes and [[refs/db.md]]; Postgres.", item="work")
    assert item_state(_state(engine, tid), "work") == "ready"
    second = run("report")
    assert second["resumed"] is True and second["session_id"] == sid
    resume, _, prompt = seen[1]
    assert resume is True and prompt.startswith("A person replied on this item")
    assert "Postgres." in prompt and "`refs/db.md`: read it with `blast bb ref refs/db.md`" in prompt
    assert "`@work`: item `work` has no REPORT yet." in prompt and "blast bb report" in prompt
    assert "The item's payload" not in prompt
    assert item_state(_state(engine, tid), "work") == "done"

    r2 = engine.reply_task(tid, "Also add an index.", item="work")
    assert item_state(_state(engine, tid), "work") == "ready"
    third = run("report")
    assert third["resumed"] is True and third["session_id"] == sid
    assert "Also add an index." in seen[2][2] and "the latest REPORT of `work`" not in seen[2][2]
    t = _state(engine, tid)
    assert item_state(t, "work") == "done"
    reports = [e for e in t["entries"] if e["action"] == "REPORT"]
    assert [r["summary"] for r in reports] == ["report 1", "report 2"]
    assert [r.get("work") for r in _runs(engine, tid)] == [
        {"kind": "item"}, {"kind": "item", "reply": r1}, {"kind": "item", "reply": r2}]
    assert attempts_for_item(t["entries"], "work") == 1


def test_failed_runs_exhaust_restarts_then_a_reply_resumes_the_last_session(engine, turns):
    run, seen = turns
    tid = _item_task(engine)
    outs = [run("fail") for _ in range(DEFAULT_MAX_ATTEMPTS)]  # the role's limit
    assert [o["outcome"] for o in outs] == ["error"] * DEFAULT_MAX_ATTEMPTS
    assert len({o["session_id"] for o in outs}) == DEFAULT_MAX_ATTEMPTS  # each restart is a fresh session
    denied = run()
    assert not denied["ran"]
    t = _state(engine, tid)
    assert item_state(t, "work") == "blocked"
    assert t["entries"][-1]["action"] == "BLOCKED" and "Retries exhausted" in t["entries"][-1]["reason"]

    engine.reply_task(tid, "The port is 8443; carry on.", item="work")
    out = run("report")
    assert out["outcome"] == "ok" and out["resumed"] is True and out["session_id"] == outs[-1]["session_id"]
    assert "The port is 8443" in seen[-1][2] and seen[-1][0] is True
    assert item_state(_state(engine, tid), "work") == "done"


def test_a_resume_that_fails_lands_as_a_failed_run_and_fresh_goes_on(engine, turns):
    run, seen = turns
    tid = _item_task(engine)
    for _ in range(DEFAULT_MAX_ATTEMPTS):
        run("crash")  # no session was ever created
    run()
    assert item_state(_state(engine, tid), "work") == "blocked"
    engine.reply_task(tid, "Try again.", item="work")
    out = run("report")
    assert out["outcome"] == "error" and out["resumed"] is True and "No conversation found" in out["result"]
    run()  # the failed reply turn is the last run: retries are still exhausted
    t = _state(engine, tid)
    assert item_state(t, "work") == "blocked" and t["entries"][-1]["action"] == "BLOCKED"

    engine.reply_task(tid, "Start over.", item="work", fresh=True)
    out = run("report")
    assert out["outcome"] == "ok" and out["resumed"] is False
    assert "Start over." in seen[-1][2] and "The item's payload" in seen[-1][2]
    assert item_state(_state(engine, tid), "work") == "done"


def test_a_reply_queued_during_a_run_starts_a_turn_when_it_ends(engine, turns):
    run, seen = turns
    tid = _item_task(engine)
    first = run("reply-report")
    t = _state(engine, tid)
    assert first["outcome"] == "ok" and item_state(t, "work") == "ready"  # its REPORT did not close the item
    reply = [e for e in t["entries"] if e["action"] == "HUMAN_REPLY"][-1]
    second = run("report")
    assert second["resumed"] is True and second["session_id"] == first["session_id"]
    assert "and z" in seen[1][2]
    assert _runs(engine, tid)[-1]["work"] == {"kind": "item", "reply": reply["id"]}
    assert item_state(_state(engine, tid), "work") == "done"


def test_a_failed_reply_turn_hands_the_reply_to_the_restart(engine, turns):
    from blast.harness.runs import attempts_for_item
    run, seen = turns
    tid = _item_task(engine)
    run("blocked")
    engine.reply_task(tid, "Use SQLite.", item="work")
    out = run("fail")
    assert out["outcome"] == "error" and out["resumed"] is True
    out = run("report")  # an automatic restart: a fresh session, an attempt, with the reply as a note
    assert out["resumed"] is False and "Use SQLite." in seen[-1][2] and "The item's payload" in seen[-1][2]
    t = _state(engine, tid)
    assert "reply" not in _runs(engine, tid)[-1]["work"] and attempts_for_item(t["entries"], "work") == 2
    assert item_state(t, "work") == "done"


def test_old_board_answer_runs_are_not_attempts_and_a_follow_up_resumes(tmp_path, engine, project_root):
    from blast.harness.runs import attempts_for_item
    tid = _item_task(engine)
    cwd = str(project_root.resolve())
    s = _start(engine, tid, cwd=cwd, item="work", launch=_launch(session_id="s-old", work={"kind": "item"}))
    engine.ask_item(tid, "work", "Q?")
    engine.finish_run(tid, s["id"], "ok", session_id="s-old")
    rid = engine.reply_task(tid, "A.", item="work")
    s = _start(engine, tid, cwd=cwd, item="work",
               launch=_launch(session_id="s-old", resumed=True, work={"kind": "item", "answer": rid}))
    engine.report_item(tid, "work", "done", roles={EXPLORER: RoleTraits()})
    engine.finish_run(tid, s["id"], "ok", session_id="s-old")
    t = _state(engine, tid)
    assert attempts_for_item(t["entries"], "work") == 1 and item_state(t, "work") == "done"

    engine.reply_task(tid, "One more thing.", item="work")
    seen = []
    spec = _spec("print('{}')", resume=False)
    spec.command = lambda ctx: seen.append((ctx.resume, ctx.session_id)) or [sys.executable, "-c", "print('{}')"]
    Scheduler(tmp_path, alive=DEAD).run_once(TEST_PROJECT, tid, spec)
    assert seen == [(True, "s-old")]
    assert attempts_for_item(_state(engine, tid)["entries"], "work") == 1


# -- comment turns on questions (docs/design/question-thread-plan.md) ------------------------

PLAN_ROLES = {"planner": RoleTraits(directs="planned"), "human": RoleTraits(), EXPLORER: RoleTraits()}


def _question_task(engine, cwd, session="s-p", outcome="ok"):
    """An auto task whose planner item ``p`` ran in ``cwd`` (session ``session``, ``outcome``) and asked
    question ``q``, with one reply on it."""
    from blast.core.items import comment_work
    tid = "t_q"
    engine.declare_task(tid, title="Questions", auto=True)
    engine.add_items(tid, [Item("p", "Plan", "planner")], roles=PLAN_ROLES, from_handler=True)
    if session:
        s = _start(engine, tid, role="planner", cwd=cwd, item="p", launch=_launch(session_id=session))
        engine.finish_run(tid, s["id"], outcome, session_id=session)
    engine.report_item(tid, "p", "Ask.", roles=PLAN_ROLES, items=[{"key": "q", "title": "Which port?", "role": "human"}])
    engine.reply_task(tid, "9443.", item="q")
    return tid, comment_work(_state(engine, tid), "q")


def _planner(script, seen):
    def command(ctx):
        seen.append(ctx)
        return [sys.executable, "-c", script]
    return RoleSpec(name="planner", author="claude-planner", timeout=30.0, command=command, resume=False)


COMMENT_OK = 'import json; print(json.dumps({"subtype": "success", "is_error": False, "result": "Use 9443.", "session_id": "s-p"}))'


def test_a_comment_turn_resumes_the_asking_items_session_and_is_no_attempt(tmp_path, engine, project_root):
    from blast.harness.runs import attempts_for_item
    cwd = str(project_root.resolve())
    tid, work = _question_task(engine, cwd)
    seen = []
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                           _planner(COMMENT_OK, seen))
    assert out["outcome"] == "ok" and out["resumed"] is True and out["session_id"] == "s-p"
    ctx = seen[0]
    assert ctx.item == "q" and ctx.resume is True and ctx.session_id == "s-p"
    assert ctx.work["kind"] == "comment" and ctx.work["by"] == "p" and ctx.work["question"] == "Which port?"
    assert ctx.work["reply"]["text"] == "9443."
    t = _state(engine, tid)
    started, finished = t["entries"][-2:]
    assert started["item"] == "q" and started["role"] == "planner"
    assert started["work"] == {"kind": "comment", "reply": work["reply"]["reply"]}
    assert finished["data"]["result"] == "Use 9443." and finished["data"]["subtype"] == "success"
    assert "git" not in finished["data"]
    assert item_state(t, "q") == "waiting" and attempts_for_item(t["entries"], "q") == 0


def test_a_comment_turn_resumes_a_failed_asking_run_and_fails_fast_without_one(tmp_path, engine, project_root):
    cwd = str(project_root.resolve())
    tid, work = _question_task(engine, cwd, outcome="error")
    seen = []
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                           _planner(COMMENT_OK, seen))
    assert out["resumed"] is True and seen[0].session_id == "s-p"

    engine2 = bound_engine(str(tmp_path / "other"), embedder=FakeEmbedder())
    add_root(tmp_path / "other", TEST_PROJECT, cwd)
    tid, work = _question_task(engine2, cwd, session=None)
    seen = []
    out = agent_runner.run(tmp_path / "other", TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                           _planner(COMMENT_OK, seen))
    assert out["outcome"] == "error" and out["subtype"] == "resume_failed" and not seen
    finished = _state(engine2, tid)["entries"][-1]
    assert finished["data"]["subtype"] == "resume_failed"


def test_a_fresh_reply_starts_the_comment_turn_in_a_new_session(tmp_path, engine, project_root):
    from blast.core.items import comment_work
    cwd = str(project_root.resolve())
    tid, _ = _question_task(engine, cwd, session=None)
    engine.reply_task(tid, "Start over.", item="q", fresh=True)
    work = comment_work(_state(engine, tid), "q")
    seen = []
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                           _planner(COMMENT_OK, seen))
    assert out["outcome"] == "ok" and seen[0].resume is False and seen[0].session_id != "s-p"


@pytest.mark.parametrize(("result", "code", "outcome"), [
    ({"subtype": "success", "result": "Use 9443."}, 0, "ok"),
    ({"subtype": "success", "result": "Use 9443."}, 1, "error"),
    ({"subtype": "success", "result": "  "}, 0, "error"),
    ({"subtype": "success"}, 0, "error"),
    ({"subtype": "error_max_budget_usd", "result": "Use 9443."}, 0, "error"),
    ({"result": "Use 9443."}, 0, "error"),
    ({"subtype": "success", "is_error": True, "result": "Use 9443."}, 0, "error"),
    ("not JSON", 0, "error"),
])
def test_a_comment_turn_is_ok_only_with_a_successful_non_empty_result(tmp_path, engine, project_root,
                                                                      result, code, outcome):
    import json
    cwd = str(project_root.resolve())
    tid, work = _question_task(engine, cwd)
    text = result if isinstance(result, str) else json.dumps(result)
    script = f"import sys; print({text!r}); sys.exit({code})"
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                           _planner(script, []))
    assert out["outcome"] == outcome
    assert _state(engine, tid)["entries"][-1]["outcome"] == outcome


def test_comment_ok_rule_and_other_runs_keep_theirs():
    assert agent_runner.comment_ok(0, {"subtype": "success", "result": "x"})
    assert not agent_runner.comment_ok(0, {"subtype": "success", "result": ""})
    assert not agent_runner.comment_ok(None, {"subtype": "success", "result": "x"})


def test_last_session_without_an_item_passes_over_comment_turns(engine):
    tid = _task(engine)
    s = _start(engine, tid, role="planner", cwd="/repo", item="p", launch=_launch(session_id="s-p"))
    engine.finish_run(tid, s["id"], "ok", session_id="s-p")
    c = _start(engine, tid, role="planner", cwd="/repo", item="q",
               launch=_launch(session_id="s-new", work={"kind": "comment", "reply": "t1.9"}))
    engine.finish_run(tid, c["id"], "error", session_id="s-new")
    entries = _state(engine, tid)["entries"]
    assert last_session(entries, "planner", "/repo") == ("s-p", 1)               # the role's next run
    assert last_session(entries, "planner", "/repo", item="q", failed=True) is None   # nor an item's
    from blast.agents.runs import last_comment_session
    assert last_comment_session(entries, "planner", "/repo", "q") == ("s-new", 1)


def _persons_question(engine, cwd):
    """A task driven by hand with question ``q`` a person added (no ``by``), hanging under a
    PROPOSE, with one reply."""
    from blast.core.items import comment_work
    tid = "t_pq"
    engine.declare_task(tid, title="By hand", kind="manual")
    pid = engine.record_turn(tid, action="PROPOSE", summary="Findings.", author="claude-explorer")
    engine.add_items(tid, [Item("q", "Which deck?", "human", under=pid)], roles=PLAN_ROLES, author="human")
    engine.reply_task(tid, "The short one?", item="q")
    return tid, pid, comment_work(_state(engine, tid), "q")


def test_a_persons_question_starts_fresh_then_resumes_its_own_session(tmp_path, engine, project_root):
    from blast.core.items import comment_work
    cwd = str(project_root.resolve())
    tid, pid, work = _persons_question(engine, cwd)
    assert work["by"] is None and work["under"] == pid
    seen = []
    first = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                             _planner('import json; print(json.dumps({"subtype": "success", "result": "Short."}))',
                                      seen))
    assert first["outcome"] == "ok" and first["resumed"] is False and seen[0].resume is False
    engine.reply_task(tid, "Why?", item="q")
    work = comment_work(_state(engine, tid), "q")
    fail = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                            _planner("import sys; sys.exit(1)", seen))
    assert fail["outcome"] == "error" and fail["resumed"] is True and seen[1].session_id == seen[0].session_id
    engine.retry_comment_turn(tid, "q")
    second = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                              _planner(COMMENT_OK, seen))
    assert second["resumed"] is True and seen[2].session_id == seen[0].session_id  # a failed turn's session


def test_a_persons_question_does_not_resume_a_turn_that_started_no_process(tmp_path, engine, project_root):
    from blast.agents.runs import last_comment_session
    cwd = str(project_root.resolve())
    tid, _, work = _persons_question(engine, cwd)
    s = engine.claim_run(tid, "planner", lambda t, ts: {"pid": None, "session_id": "never",
                                                        "work": {"kind": "comment", "reply": "x"}},
                         timeout=60, cwd=cwd, validate=lambda t: True, item="q")
    engine.finish_run(tid, s["id"], "error", data={"subtype": "spawn_failed"})
    assert last_comment_session(_state(engine, tid)["entries"], "planner", cwd, "q") is None
    engine.retry_comment_turn(tid, "q")
    seen = []
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"),
                           _planner(COMMENT_OK, seen))
    assert out["resumed"] is False and seen[0].session_id != "never"


# -- comment turns on roots: items that wait for a person ---------------------------------------

def _explorer(script, seen):
    def command(ctx):
        seen.append(ctx)
        return [sys.executable, "-c", script]
    return RoleSpec(name=EXPLORER, author="claude-explorer", timeout=30.0, command=command, resume=False)


def test_a_comment_turn_on_an_asked_item_resumes_its_session_and_a_failed_one_does_not_derail_it(
        tmp_path, engine, project_root):
    from blast.agents.prompting import item_work, worker_prompt
    from blast.core.items import comment_work, items_of
    from blast.harness.runs import attempts_for_item
    cwd = str(project_root.resolve())
    tid = _item_task(engine)
    s = _start(engine, tid, cwd=cwd, item="work", launch=_launch(session_id="s-w"))
    engine.ask_item(tid, "work", "A or B?")
    engine.finish_run(tid, s["id"], "ok", session_id="s-w")
    engine.reply_task(tid, "Why B?", item="work")
    work = comment_work(_state(engine, tid), "work")
    seen = []
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="work"),
                           _explorer(COMMENT_OK, seen))
    assert out["outcome"] == "ok" and seen[0].resume is True and seen[0].session_id == "s-w"
    assert seen[0].work["root"] == "asked" and seen[0].work["question"] == "A or B?"
    t = _state(engine, tid)
    assert item_state(t, "work") == "waiting" and t["entries"][-2]["work"]["kind"] == "comment"

    engine.reply_task(tid, "Start over?", item="work", fresh=True)        # a fresh comment turn that fails
    work = comment_work(_state(engine, tid), "work")
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="work"),
                           _explorer("import sys; sys.exit(1)", seen))
    assert out["outcome"] == "error" and seen[1].resume is False and seen[1].session_id != "s-w"

    engine.resolve_item(tid, "work", note="Use B.")
    t = _state(engine, tid)
    assert item_state(t, "work") == "ready" and attempts_for_item(t["entries"], "work") == 1
    assert last_session(t["entries"], EXPLORER, cwd, item="work", failed=True)[0] == "s-w"
    reply = item_work(items_of(t["entries"])["work"], t)["reply"]
    assert reply["resolve"] and reply["text"] == "Use B." and [c["text"] for c in reply["comments"]] == [
        "Why B?", "Use 9443.", "Start over?"]
    ctx = agent_runner.RunContext(home=tmp_path, project=TEST_PROJECT, task=tid, role=EXPLORER, author="e",
                                  cwd=cwd, work=item_work(items_of(t["entries"])["work"], t), session_id="x",
                                  resume=False, item="work")
    prompt = worker_prompt(ctx)
    assert "The discussion that followed" in prompt and "The resolution" in prompt and "Use B." in prompt


def test_a_comment_turn_on_an_item_with_no_session_starts_fresh_then_resumes_its_own(tmp_path, engine, project_root):
    from blast.core.items import comment_work
    cwd = str(project_root.resolve())
    tid = _item_task(engine)
    engine.ask_item(tid, "work", "Which?")                                  # written by hand: no run
    engine.reply_task(tid, "Hm?", item="work")
    seen = []
    ok = 'import json; print(json.dumps({"subtype": "success", "result": "Fine."}))'
    agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=comment_work(_state(engine, tid), "work"),
                                                           item="work"), _explorer(ok, seen))
    engine.reply_task(tid, "And?", item="work")
    agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=comment_work(_state(engine, tid), "work"),
                                                           item="work"), _explorer(ok, seen))
    assert (seen[0].resume, seen[1].resume) == (False, True) and seen[1].session_id == seen[0].session_id


# -- a comment turn that judges the reply an answer resumes the asked item ---------------------

def _asked_task(engine, cwd):
    """Item ``w`` ran (session ``s-w``) and asked; a person replied (open: the dashboard's default)."""
    tid = "t_a"
    engine.declare_task(tid, title="Asked", auto=True)
    engine.add_items(tid, [Item("w", "Work", "explorer")], roles=PLAN_ROLES, from_handler=True)
    s = _start(engine, tid, role="explorer", cwd=cwd, item="w", launch=_launch(session_id="s-w"))
    engine.finish_run(tid, s["id"], "ok", session_id="s-w")
    engine.ask_item(tid, "w", "Who owns the containers?")
    return tid


def _comment_turn(tmp_path, engine, cwd, tid, text, result):
    from blast.core.items import comment_work
    engine.reply_task(tid, text, item="w")
    work = comment_work(_state(engine, tid), "w")
    script = ("import json; print(json.dumps({'subtype': 'success', 'is_error': False, 'session_id': 's-w', "
              f"'result': {result!r}}}))")
    spec = RoleSpec(name="explorer", author="claude-explorer", timeout=30.0, resume=False,
                    command=lambda ctx: [sys.executable, "-c", script])
    return agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="w"), spec)


def test_a_question_back_gets_an_answer_and_the_item_keeps_waiting(tmp_path, engine, project_root):
    from blast.core.items import is_asked
    cwd = str(project_root.resolve())
    tid = _asked_task(engine, cwd)
    out = _comment_turn(tmp_path, engine, cwd, tid, "why is .env root-owned?", "The installer ran as root.")
    assert out["outcome"] == "ok"
    t = _state(engine, tid)
    assert is_asked(t["entries"], "w") and item_state(t, "w") == "waiting"
    assert not any(e.get("resolve") for e in t["entries"])


def test_an_answering_reply_resumes_the_item_without_a_resolve(tmp_path, engine, project_root):
    from blast.core.items import is_asked
    cwd = str(project_root.resolve())
    tid = _asked_task(engine, cwd)
    _comment_turn(tmp_path, engine, cwd, tid, "why is .env root-owned?", "The installer ran as root.")
    _comment_turn(tmp_path, engine, cwd, tid, "go with recommendations",
                  "Understood.\n<resolution>Use compose, as recommended.</resolution>")
    t = _state(engine, tid)
    resolved = [e for e in t["entries"] if e.get("resolve")]
    assert len(resolved) == 1 and resolved[0]["text"] == "Use compose, as recommended."
    assert resolved[0]["via"] == "explorer" and resolved[0]["action"] == "HUMAN_REPLY"
    assert not is_asked(t["entries"], "w") and item_state(t, "w") == "ready"


def test_a_resolution_on_an_item_that_is_not_asked_changes_nothing(tmp_path, engine, project_root):
    cwd = str(project_root.resolve())
    tid, work = _question_task(engine, cwd)  # a `human` item: only a person resolves it
    spec = RoleSpec(name="planner", author="claude-planner", timeout=30.0, resume=False,
                    command=lambda ctx: [sys.executable, "-c", COMMENT_OK.replace("Use 9443.", "<resolution>ok</resolution>")])
    agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=cwd, work=work, item="q"), spec)
    assert not any(e.get("resolve") or e.get("action") == "RESOLVE" for e in _state(engine, tid)["entries"])
