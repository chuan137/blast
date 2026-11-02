"""Dispatcher: TaskOpen across projects, per-role and per-cwd limits, rescan on finish, shutdown."""
import json
import sys
import threading
import time

import pytest

from blast.agents.dispatch import (
    BILLING_BACKOFF_INITIAL,
    Dispatcher,
    SchedulerAlreadyRunning,
    _BILLING_PHRASES,
    _is_billing_error,
    _parse_reset_seconds,
)
from blast.agents.policy import EXPLORER, REVIEWER, REVIEWER_AUTHOR
from blast.agents.runner import RoleSpec
from blast.dashboard import replay_blackboard
from blast.core import BlastEngine
from blast.core.projects import add_root, init_project, load_project
from fakes import FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731


def _spec(name=EXPLORER, **kw):
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], **kw)


@pytest.fixture
def home(tmp_path):
    for pid in ("alpha", "beta"):
        root = tmp_path / f"repo-{pid}"
        root.mkdir()
        init_project(tmp_path, pid, roots=[str(root)])
    return tmp_path


def _eng(home, pid):
    return bound_engine(str(home), embedder=FakeEmbedder(), project=pid)


class FakeRunner:
    """Stands in for the assignment runner: records calls, blocks until released."""

    def __init__(self, before_run=None):
        self.calls, self.release = [], threading.Event()
        self.lock = threading.Lock()
        self.before_run = before_run

    def __call__(self, home, project, assignment, spec, **kw):
        if self.before_run:
            self.before_run(home, project, assignment, spec)
        with self.lock:
            self.calls.append((project, assignment.task, spec.name, assignment.cwd, assignment))
        self.release.wait(5)
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok"}


def _wait(cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_scan_starts_open_tasks_across_projects_within_limits(home):
    _eng(home, "alpha").declare_task("t_a1", "A1")
    _eng(home, "alpha").declare_task("t_a2", "A2")
    _eng(home, "beta").declare_task("t_b1", "B1")
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, alive=DEAD, auto_only=False).subscribe(_spec(max_running=2, max_per_cwd=1))
    started = d.scan()
    # One per project root (cwd), two in total: t_a2 waits for alpha's slot.
    assert started == [("alpha", "t_a1"), ("beta", "t_b1")]
    assert d.scan() == []  # at capacity
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_scan_starts_distinct_same_stage_steps_in_parallel(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": sid, "role": EXPLORER, "title": sid, "target": sid}
                        for sid in ("a", "b")]}])
    def assert_reserved_before_launch(home, project, assignment, spec):
        if assignment.step_id is None:
            return
        entries = _eng(home, project).get_blackboard_state(assignment.task)["entries"]
        assert any(entry.get("action") == "STEP_START"
                   and entry.get("step") == assignment.step_id
                   and entry.get("plan_entry") == assignment.plan_entry_id for entry in entries)

    runner = FakeRunner(before_run=assert_reserved_before_launch)
    d = Dispatcher(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))

    assert d.scan() == [("alpha", "t1"), ("alpha", "t1")]
    assert set(d.running()) == {("alpha", "t1", "a"), ("alpha", "t1", "b")}
    assert {key[2] for key in d.running()} == {"a", "b"}
    assert _wait(lambda: len(runner.calls) == 2)
    assignments = [call[4] for call in runner.calls]
    assert {assignment.step_id for assignment in assignments} == {"a", "b"}
    assert all(assignment.plan_entry_id for assignment in assignments)
    with pytest.raises(TypeError):
        assignments[0].work["kind"] = "mutated"
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_second_dispatcher_cannot_manage_same_home(home):
    _eng(home, "alpha").declare_task("t_a1", "A1")
    runner = FakeRunner()
    first = Dispatcher(home, runner=runner, auto_only=False).subscribe(_spec())
    second = Dispatcher(home, runner=FakeRunner(), auto_only=False).subscribe(_spec())

    assert first.scan() == [("alpha", "t_a1")]
    with pytest.raises(SchedulerAlreadyRunning):
        second.scan()

    runner.release.set()
    assert _wait(lambda: not first.running())
    first.stop()
    second.stop()


def test_run_once_uses_scheduler_for_only_the_requested_task(home):
    _eng(home, "alpha").declare_task("t_a1", "A1")
    _eng(home, "alpha").declare_task("t_a2", "A2")
    calls = []

    def run(home, project, assignment, spec, **kwargs):
        calls.append((project, assignment.task, spec.name, assignment.cwd))
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok"}

    result = Dispatcher(home, runner=run, alive=DEAD).run_once("alpha", "t_a2", _spec())
    assert result["ran"] and result["outcome"] == "ok"
    assert calls == [("alpha", "t_a2", EXPLORER, str((home / "repo-alpha").resolve()))]


def test_run_once_rejects_an_existing_scheduler(home):
    _eng(home, "alpha").declare_task("t_a1", "A1")
    runner = FakeRunner()
    scheduler = Dispatcher(home, runner=runner, auto_only=False).subscribe(_spec())
    scheduler.scan()
    try:
        with pytest.raises(SchedulerAlreadyRunning):
            Dispatcher(home, runner=lambda *args, **kwargs: {}).run_once("alpha", "t_a1", _spec())
    finally:
        runner.release.set()
        assert _wait(lambda: not scheduler.running())
        scheduler.stop()


def test_stale_assignment_is_rejected_before_step_start(home, monkeypatch):
    import blast.agents.dispatch as dispatch_module

    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    real_open_work = dispatch_module.open_work
    calls = 0

    def stale_after_selection(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_open_work(*args, **kwargs) if calls == 1 else None

    monkeypatch.setattr(dispatch_module, "open_work", stale_after_selection)
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, alive=DEAD).subscribe(_spec())

    assert d.scan() == []
    assert runner.calls == []
    entries = eng.get_blackboard_state("t1")["entries"]
    assert not any(entry.get("action") == "STEP_START" for entry in entries)
    d.stop()


def test_launch_failure_releases_reservation_and_allows_retry(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    attempts = []

    def fail_then_run(home, project, assignment, spec, **kwargs):
        attempts.append(assignment)
        if len(attempts) == 1:
            return {"project": project, "task": assignment.task, "role": spec.name,
                    "ran": False, "outcome": "error", "subtype": "spawn_failed",
                    "result": "could not spawn"}
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok"}

    d = Dispatcher(home, runner=fail_then_run, alive=DEAD).subscribe(_spec())
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: not d.running())
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: len(attempts) == 2 and not d.running())
    starts = [entry for entry in eng.get_blackboard_state("t1")["entries"]
              if entry.get("action") == "STEP_START"]
    assert len(starts) == 2
    d.stop()


def test_step_start_failure_releases_reservation(home, monkeypatch):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    real_start_step = BlastEngine.start_step

    def reject_start(*args, **kwargs):
        raise ValueError("the plan changed during reservation")

    monkeypatch.setattr(BlastEngine, "start_step", reject_start)
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, alive=DEAD).subscribe(_spec())

    assert d.scan() == []
    assert d.running() == {}
    assert runner.calls == []
    assert not any(entry.get("action") == "STEP_START"
                   for entry in eng.get_blackboard_state("t1")["entries"])

    monkeypatch.setattr(BlastEngine, "start_step", real_start_step)
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: len(runner.calls) == 1)
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_periodic_rescan_recovers_without_notification(home, monkeypatch):
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, auto_only=False, interval=0.01, rescan_secs=0.05)
    monkeypatch.setattr(d, "_stamps", lambda: {})
    d.subscribe(_spec())
    d.start()
    time.sleep(0.08)
    _eng(home, "alpha").declare_task("t_late", "created without a scheduler notification")

    assert _wait(lambda: any(call[1] == "t_late" for call in runner.calls))
    runner.release.set()
    d.stop()


def test_scan_queues_parallel_steps_when_role_has_one_slot(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": sid, "role": EXPLORER, "title": sid, "target": sid}
                        for sid in ("a", "b")]}])
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=1, max_per_cwd=1))

    assert d.scan() == [("alpha", "t1")]
    assert len(d.running()) == 1
    assert d.scan() == []
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_finished_run_frees_a_slot_and_triggers_rescan(home):
    _eng(home, "alpha").declare_task("t_a1", "A1")
    _eng(home, "alpha").declare_task("t_a2", "A2")
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, alive=DEAD, interval=0.05, auto_only=False).subscribe(_spec())
    d.start()
    assert _wait(lambda: len(runner.calls) == 1)
    runner.release.set()
    # FakeRunner writes nothing, so t_a1 stays open too; both get picked up again.
    assert _wait(lambda: {c[1] for c in runner.calls} == {"t_a1", "t_a2"})
    d.stop()


def test_reviewer_and_explore_split_the_work(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_new", "fresh")
    eng.declare_task("t_rev", "needs review")
    eng.record_turn("t_rev", "PROPOSE", "idea", author="architect")
    eng.decide_turn("t_rev", "CONTINUE", "review it", author="architect")
    runner = FakeRunner()
    d = (Dispatcher(home, runner=runner, alive=DEAD, auto_only=False)
         .subscribe(_spec(REVIEWER)).subscribe(_spec(EXPLORER)))
    d.scan()
    roles = {c[1]: c[2] for c in runner.calls}
    assert roles == {"t_new": EXPLORER, "t_rev": REVIEWER}
    runner.release.set()
    d.stop()


def test_project_without_root_is_skipped(tmp_path):
    init_project(tmp_path, "noroot", roots=[])
    _eng(tmp_path, "noroot").declare_task("t_x", "X")
    runner = FakeRunner()
    d = Dispatcher(tmp_path, runner=runner, auto_only=False).subscribe(_spec())
    assert d.scan() == []


def test_exhausted_step_retries_write_blocked_once_with_last_output(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    plan_id = eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], author="claude-planner",
                              stages=[{"id": "s1", "steps": [
                                  {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    with open(eng.blackboard_file, "a", encoding="utf-8") as board:
        for attempt in range(2):
            run_id = f"t1.{3 + attempt * 3}"
            board.write(json.dumps({"entry_id": run_id, "task": "t1", "action": "AGENT_STARTED",
                                    "role": EXPLORER, "author": "claude-explorer", "pid": 999999,
                                    "timestamp": time.time()}) + "\n")
            board.write(json.dumps({"entry_id": f"t1.{4 + attempt * 3}", "task": "t1", "action": "STEP_START",
                                    "author": "claude-explorer", "plan_entry": plan_id, "step": "a",
                                    "stage": "s1", "stage_index": 0, "role": EXPLORER,
                                    "timestamp": time.time()}) + "\n")
            board.write(json.dumps({"entry_id": f"t1.{5 + attempt * 3}", "task": "t1",
                                    "action": "AGENT_FINISHED", "started_id": run_id, "role": EXPLORER,
                                    "outcome": "error", "data": {"result": f"failure output {attempt}"},
                                    "timestamp": time.time()}) + "\n")

    d = Dispatcher(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    assert d.scan() == []
    assert d.scan() == []

    entries = eng.get_blackboard_state("t1")["entries"]
    blocked = [entry for entry in entries if entry.get("action") == "BLOCKED"]
    assert len(blocked) == 1
    assert blocked[0]["author"] == "blast" and blocked[0]["plan_entry"] == plan_id
    assert blocked[0]["step"] == "a" and "failure output 1" in blocked[0]["summary"]
    d.stop()


def test_exhausted_run_is_blocked_if_step_start_was_not_written(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    plan_id = eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], author="claude-planner",
                              stages=[{"id": "s1", "steps": [
                                  {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    with open(eng.blackboard_file, "a", encoding="utf-8") as board:
        for attempt in range(2):
            run_id = f"t1.{2 + attempt * 2}"
            board.write(json.dumps({"entry_id": run_id, "task": "t1", "action": "AGENT_STARTED",
                                    "role": EXPLORER, "author": "claude-explorer", "step": "a",
                                    "plan_entry": plan_id, "pid": 999999, "timestamp": time.time()}) + "\n")
            board.write(json.dumps({"entry_id": f"t1.{3 + attempt * 2}", "task": "t1",
                                    "action": "AGENT_FINISHED", "started_id": run_id, "role": EXPLORER,
                                    "outcome": "error", "data": {"result": f"failure output {attempt}"},
                                    "timestamp": time.time()}) + "\n")

    d = Dispatcher(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    assert d.scan() == []

    blocked = [entry for entry in eng.get_blackboard_state("t1")["entries"]
               if entry.get("action") == "BLOCKED"]
    assert len(blocked) == 1 and blocked[0]["step"] == "a"
    assert blocked[0]["plan_entry"] == plan_id and "failure output 1" in blocked[0]["summary"]
    d.stop()


def test_missing_step_role_writes_blocked_instead_of_ask(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    plan_id = eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], author="claude-planner",
                              stages=[{"id": "s1", "steps": [
                                  {"id": "a", "role": "implementer", "title": "A", "target": "A"}]}])

    d = Dispatcher(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    assert d.scan() == []

    entries = eng.get_blackboard_state("t1")["entries"]
    blocked = [entry for entry in entries if entry.get("action") == "BLOCKED"]
    assert len(blocked) == 1
    assert blocked[0]["author"] == "blast" and blocked[0]["plan_entry"] == plan_id
    assert blocked[0]["step"] == "a" and blocked[0]["summary"] == "no agent for implementer"
    assert not any(entry.get("action") == "PLAN" and entry.get("decision") == "ask" for entry in entries)
    d.stop()


HANG = "import time; time.sleep(60)"


def test_stop_kills_live_runs_and_records_abandoned(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=60,
                    command=lambda ctx: [sys.executable, "-c", HANG])
    d = Dispatcher(home, auto_only=False).subscribe(spec)
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop()
    assert time.time() - t0 < 10
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert [r["outcome"] for r in t["runs"]] == ["abandoned"] and t["active_run"] is None
    assert all(e["action"] == "DECLARE_TASK" for tn in t["turns"] for e in tn["entries"])


def test_dashboard_shows_active_run(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")
    import os
    eng.start_run("t_a1", REVIEWER, lambda t, tasks: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                  author=REVIEWER_AUTHOR)
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert t["active_run"]["role"] == REVIEWER and t["active_run"]["pid"] == os.getpid()
    assert t["total_entries"] == 1  # the run record is not a card


def test_billing_error_detection():
    assert _is_billing_error({"outcome": "error", "result": "Your account has run out of credits."})
    assert _is_billing_error({"outcome": "error", "result": "Insufficient credits to complete request."})
    assert not _is_billing_error({"outcome": "error", "result": "exit code 1"})
    assert not _is_billing_error({"outcome": "ok", "result": "Your account has run out of credits."})
def test_parse_reset_seconds():
    from datetime import datetime, timedelta
    # Build a time string 30 minutes from now in 12-hour format.
    future = datetime.now() + timedelta(minutes=30)
    hour12 = future.hour % 12 or 12
    ampm = "pm" if future.hour >= 12 else "am"
    text = f"You've hit your 5-hour limit · resets {hour12}:{future.minute:02d}{ampm} (Europe/Berlin)"
    secs = _parse_reset_seconds(text)
    assert secs is not None
    assert 25 * 60 < secs < 35 * 60  # roughly 30 minutes

    assert _parse_reset_seconds("no time here") is None
    assert _parse_reset_seconds("") is None


def test_billing_backoff_pauses_scan(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")

    calls = []

    def runner(home, project, assignment, spec, **kw):
        calls.append((project, assignment.task))
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                "outcome": "error", "result": "Your account has run out of credits.",
                "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}

    d = Dispatcher(home, interval=0.05, runner=runner, alive=DEAD, auto_only=False)
    d.subscribe(_spec())
    d.start()
    assert _wait(lambda: len(calls) >= 1)
    d.stop()

    # After a billing error the backoff is set; a second scan must not start another run.
    assert d._billing_backoff_until > time.monotonic()
    assert len(calls) == 1  # only one attempt, not retried immediately
    assert d._billing_backoff == BILLING_BACKOFF_INITIAL * 2  # doubled for next time


def test_billing_backoff_retries_after_expiry(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")

    attempt = 0
    first_done = threading.Event()

    def runner(home, project, assignment, spec, **kw):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            out = {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                   "outcome": "error", "result": "Your account has run out of credits.",
                   "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}
            first_done.set()
            return out
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                "outcome": "ok", "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}

    d = Dispatcher(home, interval=0.05, runner=runner, alive=DEAD, auto_only=False)
    d.subscribe(_spec())
    d.start()
    # Wait for the first billing error, then expire the backoff so the next scan retries.
    assert first_done.wait(5)
    assert _wait(lambda: d._billing_backoff_until > 0)
    d._billing_backoff_until = time.monotonic() - 1  # expire it now
    d.poke()  # wake the dispatcher so it rescans immediately
    assert _wait(lambda: attempt >= 2)
    d.stop()
    assert d._billing_backoff == BILLING_BACKOFF_INITIAL  # reset after ok run
