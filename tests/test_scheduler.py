"""Scheduler: cross-project scans, capacity limits, rescan on finish, and shutdown."""
import json
import os
import sys
import threading
import time

import pytest

from blast.agents.scheduler import (
    BILLING_BACKOFF_INITIAL,
    BILLING_BACKOFF_MAX,
    Scheduler,
    SchedulerAlreadyRunning,
    _is_billing_error,
)
from blast.agents.decision import EXPLORER, PLANNER, REVIEWER, REVIEWER_AUTHOR, SUPPORTED_ROLES
from blast.agents.decision import Decision, PlannerReason, RunIntent, StepRef
from blast.agents.runner import RoleSpec
from blast.agents.scheduling import Slots, Throttle, fair_order
from blast.dashboard import replay_blackboard
from blast.core import BlastEngine
from blast.core.projects import add_root, init_project, load_project
from fakes import FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731


def _spec(name=EXPLORER, **kw):
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], **kw)


def test_scheduler_rejects_non_callable_alive_checker(tmp_path):
    with pytest.raises(TypeError, match="alive must be callable"):
        Scheduler(tmp_path, alive=False)


def test_scheduler_rejects_non_callable_runner(tmp_path):
    with pytest.raises(TypeError, match="runner must be callable"):
        Scheduler(tmp_path, runner=None)


@pytest.fixture
def home(tmp_path):
    for pid in ("alpha", "beta"):
        root = tmp_path / f"repo-{pid}"
        root.mkdir()
        init_project(tmp_path, pid, roots=[str(root)])
    return tmp_path


def _eng(home, pid):
    return bound_engine(str(home), embedder=FakeEmbedder(), project=pid)


def _plan_task(eng, task, *, title=None, role=EXPLORER, step_id="a"):
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    note = eng.refs_dir / "note.md"
    if not note.exists():
        note.write_text("plan")
    eng.declare_task(task, title=title or task, auto=True)
    eng.record_plan(task, "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": step_id, "role": role, "title": step_id, "target": step_id}]}])


class FakeRunner:
    """Stands in for the assignment runner: records calls, blocks until released."""

    def __init__(self, before_run=None):
        self.calls, self.release = [], threading.Event()
        self.lock = threading.Lock()
        self.before_run = before_run

    def __call__(self, home, project, assignment, spec, **kw):
        eng = BlastEngine(str(home), project=project)
        work = assignment.work
        started = eng.claim_run(
            assignment.task, spec.name,
            lambda task_state, tasks: {"pid": os.getpid(), "session_id": f"fake-{assignment.task}"},
            timeout=spec.timeout, author=spec.author, cwd=assignment.cwd,
            validate=kw["validate"], plan_id=assignment.plan_id,
            step_id=assignment.step_id,
            stage_id=work.get("stage") if assignment.step_id else None,
            stage_index=work.get("stage_index") if assignment.step_id else None,
            model=assignment.model, step_author=spec.author,
        )
        if started is None:
            return {"project": project, "task": assignment.task, "role": spec.name,
                    "ran": False, "skipped": "stale assignment"}
        if self.before_run:
            self.before_run(home, project, assignment, spec)
        with self.lock:
            self.calls.append((project, assignment.task, spec.name, assignment.cwd, assignment))
        self.release.wait(5)
        eng.finish_run(assignment.task, started["id"], "ok", session_id=started["session_id"])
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
    _plan_task(_eng(home, "alpha"), "t_a1", title="A1")
    _plan_task(_eng(home, "alpha"), "t_a2", title="A2", step_id="b")
    _plan_task(_eng(home, "beta"), "t_b1", title="B1")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=1))
    started = d.scan()
    # One per project root (cwd), two in total: t_a2 waits for alpha's slot.
    assert started == [("alpha", "t_a1"), ("beta", "t_b1")]
    assert d.scan() == []  # at capacity
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_spawn_failures_are_recorded_and_retry_budget_stops_hot_loop(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    spec = RoleSpec(name=PLANNER, author="claude-planner",
                    command=lambda ctx: ["/nonexistent/claude"], max_attempts=2)
    scheduler = Scheduler(home, interval=0.02, alive=DEAD).subscribe(spec).start()
    try:
        assert _wait(lambda: len([entry for entry in eng.get_blackboard_state("t1")["entries"]
                                 if entry.get("action") == "AGENT_STARTED"]) == 2)
        time.sleep(0.1)
        entries = eng.get_blackboard_state("t1")["entries"]
        starts = [entry for entry in entries if entry.get("action") == "AGENT_STARTED"]
        finishes = [entry for entry in entries if entry.get("action") == "AGENT_FINISHED"]
        assert len(starts) == len(finishes) == 2
        assert all(finish.get("data", {}).get("subtype") == "spawn_failed" for finish in finishes)
    finally:
        scheduler.stop()


def test_scan_starts_distinct_same_stage_steps_in_parallel(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": sid, "role": EXPLORER, "title": sid, "target": sid}
                        for sid in ("a", "b")]}])
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))

    assert d.scan() == [("alpha", "t1"), ("alpha", "t1")]
    assert set(d.running()) == {("alpha", "t1", "a"), ("alpha", "t1", "b")}
    assert {key[2] for key in d.running()} == {"a", "b"}
    assert _wait(lambda: len(runner.calls) == 2)
    assignments = [call[4] for call in runner.calls]
    assert {assignment.step_id for assignment in assignments} == {"a", "b"}
    assert all(assignment.plan_id for assignment in assignments)
    with pytest.raises(TypeError):
        assignments[0].work["kind"] = "mutated"
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_second_dispatcher_cannot_manage_same_home(home):
    _plan_task(_eng(home, "alpha"), "t_a1", title="A1")
    runner = FakeRunner()
    first = Scheduler(home, runner=runner).subscribe(_spec())
    second = Scheduler(home, runner=FakeRunner()).subscribe(_spec())

    assert first.scan() == [("alpha", "t_a1")]
    with pytest.raises(SchedulerAlreadyRunning):
        second.scan()

    runner.release.set()
    assert _wait(lambda: not first.running())
    first.stop()
    second.stop()


def test_run_once_uses_scheduler_for_only_the_requested_task(home):
    _plan_task(_eng(home, "alpha"), "t_a1", title="A1")
    _plan_task(_eng(home, "alpha"), "t_a2", title="A2", step_id="b")
    calls = []

    def run(home, project, assignment, spec, **kwargs):
        calls.append((project, assignment.task, spec.name, assignment.cwd))
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok"}

    result = Scheduler(home, runner=run, alive=DEAD).run_once("alpha", "t_a2", _spec())
    assert result["ran"] and result["outcome"] == "ok"
    assert calls == [("alpha", "t_a2", EXPLORER, str((home / "repo-alpha").resolve()))]


@pytest.mark.parametrize("fails", [False, True])
def test_run_once_releases_scheduler_after_result_or_runner_error(home, fails):
    _plan_task(_eng(home, "alpha"), "t_a1")

    def run(*args, **kwargs):
        if fails:
            raise RuntimeError("runner failed")
        return {"ran": True, "outcome": "ok"}

    scheduler = Scheduler(home, runner=run, alive=DEAD)
    result = scheduler.run_once("alpha", "t_a1", _spec())
    assert result["outcome"] == ("error" if fails else "ok")
    assert scheduler.running() == {}
    assert not scheduler._scheduler_lock.held
    replacement = Scheduler(home, alive=DEAD)
    try:
        assert replacement.scan() == []
    finally:
        replacement.stop()


def test_candidate_assignments_are_derived_without_board_writes(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1", title="A1")
    scheduler = Scheduler(home).subscribe(_spec())

    candidates = scheduler._candidates(project_id="alpha", task_id="t_a1",
                                        cwd_override=None)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.project == "alpha" and candidate.task == "t_a1"
    assert candidate.spec is not None and candidate.spec.name == EXPLORER
    assert candidate.work["kind"] == "step"
    entries = eng.get_blackboard_state("t_a1")["entries"]
    assert not any(entry["action"] == "STEP_START" for entry in entries)
    scheduler.stop()


def test_non_auto_turns_are_not_scheduler_assignments(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_manual", "Manual")
    calls = []

    def run(home, project, assignment, spec, **kwargs):
        calls.append(assignment)
        return {}

    result = Scheduler(home, runner=run, alive=DEAD).run_once("alpha", "t_manual", _spec())
    assert result["skipped"] == "nothing to do"
    assert calls == []


def test_run_once_rejects_an_existing_scheduler(home):
    _plan_task(_eng(home, "alpha"), "t_a1", title="A1")
    runner = FakeRunner()
    scheduler = Scheduler(home, runner=runner).subscribe(_spec())
    scheduler.scan()
    try:
        with pytest.raises(SchedulerAlreadyRunning):
            Scheduler(home, runner=lambda *args, **kwargs: {}).run_once("alpha", "t_a1", _spec())
    finally:
        runner.release.set()
        assert _wait(lambda: not scheduler.running())
        scheduler.stop()


def test_stale_assignment_is_rejected_before_step_start(home, monkeypatch):
    import blast.agents.scheduler as scheduler_module

    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    real_decide = scheduler_module.decide
    calls = 0

    def stale_after_selection(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_decide(*args, **kwargs) if calls == 1 else Decision()

    monkeypatch.setattr(scheduler_module, "decide", stale_after_selection)
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())

    assert d.scan() == []
    assert runner.calls == []
    entries = eng.get_blackboard_state("t1")["entries"]
    assert not any(entry.get("action") == "STEP_START" for entry in entries)
    d.stop()


def test_unsubscribed_candidate_is_skipped_without_a_block(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_block", role="implementer")
    scheduler = Scheduler(home, alive=DEAD, decision_roles=SUPPORTED_ROLES).subscribe(
        _spec(max_running=0))
    before = eng.blackboard_file.read_bytes()
    try:
        candidates = scheduler._candidates(project_id="alpha", task_id=None, cwd_override=None)
        assert candidates == []
        assert eng.blackboard_file.read_bytes() == before
        assert scheduler.scan() == []
        assert scheduler.running() == {}
        blocks = [e for e in eng.get_blackboard_state("t_block")["entries"] if e["action"] == "BLOCKED"]
        assert blocks == []
    finally:
        scheduler.stop()


def test_unconfigured_step_role_is_blocked(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_block", role="implementer")
    scheduler = Scheduler(home, alive=DEAD).subscribe(_spec())
    try:
        assert scheduler.scan() == []
        blocks = [entry for entry in eng.get_blackboard_state("t_block")["entries"]
                  if entry["action"] == "BLOCKED"]
        assert len(blocks) == 1
        assert blocks[0]["step"] == "a"
        assert blocks[0]["summary"] == "no agent for implementer"
    finally:
        scheduler.stop()


def test_reservations_exclude_planner_and_steps_on_the_same_task(home):
    from blast.agents.scheduler import CandidateAssignment

    scheduler = Scheduler(home)
    spec = _spec(max_running=4, max_per_cwd=4)
    planner = CandidateAssignment(
        "alpha", "t1", "/repo", spec,
        RunIntent("t1", PLANNER, None, None, PlannerReason("plan", None), None))
    step_ref = StepRef("a", "plan-1", "s1", 0, EXPLORER, None, {"id": "a"})
    step = CandidateAssignment(
        "alpha", "t1", "/repo", spec, RunIntent("t1", EXPLORER, None, step_ref, None, None))
    try:
        assert scheduler._reserve(step)
        assert not scheduler._reserve(planner)
        assert not scheduler._reserve(step)
        scheduler._release_reservation(step.key)
        assert scheduler._reserve(planner)
        assert not scheduler._reserve(step)
    finally:
        scheduler._release_reservation(planner.key)
        scheduler.stop()


def test_runner_failure_releases_reservation_and_allows_retry(home):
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

    d = Scheduler(home, runner=fail_then_run, alive=DEAD).subscribe(_spec())
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: not d.running())
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: len(attempts) == 2 and not d.running())
    starts = [entry for entry in eng.get_blackboard_state("t1")["entries"]
              if entry.get("action") == "STEP_START"]
    assert starts == []
    d.stop()


def test_atomic_claim_failure_releases_reservation(home, monkeypatch):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [
                        {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    real_claim = BlastEngine.claim_run

    def reject_claim(*args, **kwargs):
        raise ValueError("the plan changed during reservation")

    monkeypatch.setattr(BlastEngine, "claim_run", reject_claim)
    d = Scheduler(home, alive=DEAD).subscribe(_spec())

    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: not d.running())
    assert d.running() == {}
    assert not any(entry.get("action") == "STEP_START"
                   for entry in eng.get_blackboard_state("t1")["entries"])

    monkeypatch.setattr(BlastEngine, "claim_run", real_claim)
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: not d.running())
    assert any(entry.get("action") == "STEP_START"
               for entry in eng.get_blackboard_state("t1")["entries"])
    assert _wait(lambda: not d.running())
    d.stop()


def test_periodic_rescan_recovers_without_notification(home):
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, interval=0.01)
    d.subscribe(_spec())
    d.start()
    time.sleep(0.08)
    _plan_task(_eng(home, "alpha"), "t_late", title="created without a scheduler notification")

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
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=1, max_per_cwd=1))

    assert d.scan() == [("alpha", "t1")]
    assert len(d.running()) == 1
    assert d.scan() == []
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_finished_run_frees_a_slot_and_triggers_rescan(home):
    _plan_task(_eng(home, "alpha"), "t_a1", title="A1")
    _plan_task(_eng(home, "alpha"), "t_a2", title="A2", step_id="b")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, interval=0.05).subscribe(_spec())
    d.start()
    assert _wait(lambda: len(runner.calls) == 1)
    runner.release.set()
    # FakeRunner writes no REPORT; after retry exhaustion, the scheduler starts t_a2.
    assert _wait(lambda: {c[1] for c in runner.calls} == {"t_a1", "t_a2"})
    d.stop()


def test_reviewer_and_explore_split_the_work(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_new", title="fresh")
    _plan_task(eng, "t_rev", title="needs review", role=REVIEWER, step_id="review")
    runner = FakeRunner()
    d = (Scheduler(home, runner=runner, alive=DEAD)
         .subscribe(_spec(REVIEWER)).subscribe(_spec(EXPLORER)))
    d.scan()
    assert _wait(lambda: len(runner.calls) == 2)
    roles = {c[1]: c[2] for c in runner.calls}
    assert roles == {"t_new": EXPLORER, "t_rev": REVIEWER}
    runner.release.set()
    d.stop()


def test_project_without_root_is_skipped(tmp_path):
    init_project(tmp_path, "noroot", roots=[])
    _eng(tmp_path, "noroot").declare_task("t_x", "X")
    runner = FakeRunner()
    d = Scheduler(tmp_path, runner=runner).subscribe(_spec())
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
            run_id = f"t1#{3 + attempt * 3}"
            board.write(json.dumps({"id": run_id, "task": "t1", "kind": "event", "action": "AGENT_STARTED",
                                    "role": EXPLORER, "author": "claude-explorer", "pid": 999999,
                                    "step": "a", "plan": plan_id,
                                    "timestamp": time.time()}) + "\n")
            board.write(json.dumps({"id": f"t1#{4 + attempt * 3}", "task": "t1", "kind": "event", "action": "STEP_START",
                                    "author": "claude-explorer", "plan": plan_id, "step": "a",
                                    "stage": "s1", "stage_index": 0, "role": EXPLORER,
                                    "timestamp": time.time()}) + "\n")
            board.write(json.dumps({"id": f"t1#{5 + attempt * 3}", "task": "t1",
                                    "kind": "event", "action": "AGENT_FINISHED", "started": run_id, "role": EXPLORER,
                                    "outcome": "error", "data": {"result": f"failure output {attempt}"},
                                    "timestamp": time.time()}) + "\n")

    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    assert d.scan() == []
    assert d.scan() == []

    entries = eng.get_blackboard_state("t1")["entries"]
    blocked = [entry for entry in entries if entry.get("action") == "BLOCKED"]
    assert len(blocked) == 1
    assert blocked[0]["author"] == "blast" and blocked[0]["plan"] == plan_id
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
            run_id = f"t1#{2 + attempt * 2}"
            board.write(json.dumps({"id": run_id, "task": "t1", "kind": "event", "action": "AGENT_STARTED",
                                    "role": EXPLORER, "author": "claude-explorer", "step": "a",
                                    "plan": plan_id, "pid": 999999, "timestamp": time.time()}) + "\n")
            board.write(json.dumps({"id": f"t1#{3 + attempt * 2}", "task": "t1",
                                    "kind": "event", "action": "AGENT_FINISHED", "started": run_id, "role": EXPLORER,
                                    "outcome": "error", "data": {"result": f"failure output {attempt}"},
                                    "timestamp": time.time()}) + "\n")

    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    assert d.scan() == []

    blocked = [entry for entry in eng.get_blackboard_state("t1")["entries"]
               if entry.get("action") == "BLOCKED"]
    assert len(blocked) == 1 and blocked[0]["step"] == "a"
    assert blocked[0]["plan"] == plan_id and "failure output 1" in blocked[0]["summary"]
    d.stop()


def test_run_once_skips_another_configured_role_without_blocking_it(home):
    eng = _eng(home, "alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("plan")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], author="claude-planner",
                    stages=[{"id": "s1", "steps": [
                                  {"id": "a", "role": REVIEWER, "title": "A", "target": "A"},
                                  {"id": "b", "role": EXPLORER, "title": "B", "target": "B"}]}])

    def runner(home, project, assignment, spec, **kw):
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": False, "outcome": "error"}

    result = Scheduler(home, runner=runner, alive=DEAD).run_once(
        "alpha", "t1", _spec(EXPLORER))
    assert result["role"] == EXPLORER and result["outcome"] == "error"
    entries = eng.get_blackboard_state("t1")["entries"]
    blocked = [entry for entry in entries if entry.get("action") == "BLOCKED"]
    assert blocked == []
    started = [entry for entry in entries if entry.get("action") == "STEP_START"]
    assert started == []
    assert not any(entry.get("action") == "PLAN" and entry.get("decision") == "ask" for entry in entries)


def test_stale_block_transition_is_not_recorded(home, monkeypatch):
    import blast.agents.scheduler as scheduler_module

    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    eng.record_plan("t1", "plan", "Go.", stages=[{"steps": [
        {"id": "a", "role": "implementer", "title": "A", "target": "A"}]}])
    real_decide = scheduler_module.decide
    calls = 0

    def stale_after_selection(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_decide(*args, **kwargs) if calls == 1 else Decision()

    monkeypatch.setattr(scheduler_module, "decide", stale_after_selection)
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    try:
        assert d.scan() == []
        assert not any(e["action"] == "BLOCKED"
                       for e in eng.get_blackboard_state("t1")["entries"])
    finally:
        d.stop()


HANG = "import time; time.sleep(60)"


def test_stop_kills_live_runs_and_records_abandoned(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1", title="A1")
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=60,
                    command=lambda ctx: [sys.executable, "-c", HANG])
    d = Scheduler(home).subscribe(spec)
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop()
    assert time.time() - t0 < 10
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert [r["outcome"] for r in t["runs"]] == ["abandoned"] and t["active_run"] is None
    assert any(event["action"] == "STEP_START" for event in t["events"])


def test_dashboard_shows_active_run(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")
    import os
    eng.start_run("t_a1", REVIEWER, lambda t, tasks: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                  author=REVIEWER_AUTHOR)
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert t["active_run"]["role"] == REVIEWER and t["active_run"]["pid"] == os.getpid()
    assert t["total_entries"] == 0  # events (the creation, the run) are not cards
    assert [e["action"] for e in t["events"]] == ["TASK_CREATED", "AGENT_STARTED"]


def test_billing_error_detection():
    assert _is_billing_error({"outcome": "error", "billing_error": True})
    assert not _is_billing_error({"outcome": "error", "billing_error": False})
    assert not _is_billing_error({"outcome": "error", "result": "Your account has run out of credits."})


def test_billing_backoff_pauses_scan(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1", title="A1")

    calls = []

    def runner(home, project, assignment, spec, **kw):
        calls.append((project, assignment.task))
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                "outcome": "error", "billing_error": True,
                "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}

    d = Scheduler(home, interval=0.05, runner=runner, alive=DEAD)
    d.subscribe(_spec())
    d.start()
    assert _wait(lambda: len(calls) >= 1)
    d.stop()

    # After a billing error the backoff is set; a second scan must not start another run.
    assert not d.throttle.is_open()
    assert len(calls) == 1  # only one attempt, not retried immediately
    assert d.throttle.snapshot()[0] == BILLING_BACKOFF_INITIAL * 2


def test_billing_backoff_retries_after_expiry(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1", title="A1")

    attempt = 0
    first_done = threading.Event()

    def runner(home, project, assignment, spec, **kw):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            out = {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                   "outcome": "error", "billing_error": True,
                   "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}
            first_done.set()
            return out
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                "outcome": "ok", "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}

    throttle = Throttle(initial=0.02, maximum=0.04)
    d = Scheduler(home, interval=0.01, runner=runner, alive=DEAD, throttle=throttle)
    d.subscribe(_spec())
    d.start()
    assert first_done.wait(5)
    assert _wait(lambda: attempt >= 2)
    d.stop()
    assert d.throttle.snapshot()[0] == throttle.initial  # reset after ok run


def test_billing_backoff_caps_delay_and_does_not_parse_reset_text(home):
    _plan_task(_eng(home, "alpha"), "t_a1")

    def run(*args, **kwargs):
        return {"outcome": "error", "billing_error": True,
                "result": "Insufficient credits; resets 99:99pm (Unknown/Timezone)"}

    d = Scheduler(home, runner=run, alive=DEAD,
                   throttle=Throttle(initial=BILLING_BACKOFF_MAX)).subscribe(_spec())
    before = time.monotonic()
    try:
        assert d.scan() == [("alpha", "t_a1")]
        assert _wait(lambda: not d.running())
        until = d.throttle.snapshot()[1]
        assert before + BILLING_BACKOFF_MAX <= until <= time.monotonic() + BILLING_BACKOFF_MAX
        assert d.throttle.snapshot()[0] == BILLING_BACKOFF_MAX
    finally:
        d.stop()


def test_stop_waits_for_completion_handler_and_then_releases_lock(home):
    _plan_task(_eng(home, "alpha"), "t_a1")
    entered, release = threading.Event(), threading.Event()

    def handler(out):
        entered.set()
        release.wait(5)

    d = Scheduler(home, runner=lambda *args, **kw: {"outcome": "ok"}, alive=DEAD)
    d.subscribe(_spec(), handler)
    replacement = Scheduler(home)
    try:
        d.scan()
        assert entered.wait(5)
        d.stop(timeout=0)
        assert d.running()
        with pytest.raises(SchedulerAlreadyRunning):
            replacement.scan()
        release.set()
        d.stop()
        assert not d.running()
        assert replacement.scan() == []
    finally:
        release.set()
        d.stop()
        replacement.stop()
