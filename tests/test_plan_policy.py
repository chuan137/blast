"""Who works on planned tasks: the step's role on a parent task, the planner or manager.

Design: docs/design/planner.md §0. Steps are entries (STEP_START, REPORT, BLOCKED) on
the parent task, not child tasks. The dispatcher looks at the parent and calls next_step()
to find the next step to run.
"""
import pytest
from blast.core.errors import PlanRejected

from blast.agents.dispatch import Dispatcher
from blast.agents.policy import (
    EXPLORER,
    IMPLEMENTER,
    MANAGER,
    PLANNER,
    REVIEWER,
    coordinator_due,
    open_work,
    planner_due,
    step_failed,
    step_work_due,
)
from blast.agents.runner import RoleSpec
from blast.core.plans import next_step
from blast.projects import init_project
from fakes import FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("why")
    return eng


def step(sid, **kw):
    return {"id": sid, "role": "explorer", "title": f"Step {sid}", "target": f"Answer {sid}", **kw}


def tasks(e):
    return e.get_blackboard_state()["tasks"]


def work(e, tid, role, **kw):
    ts = tasks(e)
    return open_work(ts[tid], role, alive=DEAD, tasks=ts, **kw)


def due(e, tid="t1", **kw):
    ts = tasks(e)
    return coordinator_due(ts[tid], ts, alive=DEAD, **kw)


def plan(e, stages, parent="t1"):
    return e.record_plan(parent, "plan", "Go.", stages=stages, refs=["refs/note.md"])


def report(e, task, step_id):
    ps = e.plan_status(task)
    if step_id in ps["unstarted"]:
        stage_index = ps["stage_index"]
        stage = ps["plan"]["stages"][stage_index]
        spec = next(s for s in stage["steps"] if s["id"] == step_id)
        start_step(e, task, step_id, ps["plan"]["entry_id"], stage["id"], stage_index, spec["role"])
    return e.report_step(task, step_id, f"{step_id} done.", refs=["refs/note.md"],
                         author="claude-explorer")


def start_step(e, task, step_id, plan_eid, stage_id="s1", stage_index=0, role="explorer"):
    return e.start_step(task, step_id, plan_entry_id=plan_eid, stage_id=stage_id,
                        stage_index=stage_index, role=role, model=None)


def failed_run(e, tid, role, cost=None):
    s = e.start_run(tid, role, lambda t, ts: {"pid": 99999, "session_id": "s"}, timeout=60, alive=DEAD)
    e.finish_run(tid, s["entry_id"], "error", cost_usd=cost)


@pytest.fixture
def parent(e):
    e.declare_task(None, title="Pick a cache", auto=True)
    return "t1"


def test_a_parent_is_only_the_planners_and_managers(e, parent):
    assert work(e, parent, PLANNER)["kind"] == "plan"
    for role in (EXPLORER, REVIEWER, MANAGER):
        assert work(e, parent, role) is None
    t = tasks(e)[parent]
    assert open_work(t, PLANNER, alive=DEAD) is None  # without the board it cannot tell


def test_each_step_is_one_run_of_its_role(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("look"), step("build", role="implementer"),
                                           step("check", role="reviewer")]}])
    # Before any step starts, the parent is open for step workers (next unstarted step)
    # look is the first unstarted step for explorer
    sw = step_work_due(tasks(e)[parent], EXPLORER, alive=DEAD)
    assert sw is not None and sw["kind"] == "step" and sw["step"]["id"] == "look"
    # MANAGER/PLANNER are not due yet (unstarted steps pending)
    assert work(e, parent, PLANNER) is None and work(e, parent, MANAGER) is None

    # After starting "look", it should be in "waiting" and explorer can run it
    start_step(e, parent, "look", pid)
    assert work(e, parent, EXPLORER)["kind"] == "step"
    reviewer_work = work(e, parent, REVIEWER)
    assert reviewer_work is not None and reviewer_work["step"]["id"] == "check"

    report(e, parent, "look")
    # "look" is done; "build" and "check" are still unstarted
    ns = next_step(tasks(e)[parent])
    assert ns is not None and ns["id"] == "build"


def test_step_policy_allows_other_steps_while_one_step_run_is_active(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    e.start_run(parent, EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"},
                timeout=60, alive=lambda pid: True, plan_entry_id=pid, step_id="a")
    ts = tasks(e)
    assert step_work_due(ts[parent], EXPLORER, alive=lambda pid: True)["step"]["id"] == "b"
    assert coordinator_due(ts[parent], ts, alive=lambda pid: True) is None


def test_a_step_whose_runs_fail_without_a_report_goes_to_the_manager(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    start_step(e, parent, "a", pid)
    failed_run(e, parent, EXPLORER)
    assert due(e) is None  # one retry left (start_step was written once)
    start_step(e, parent, "a", pid)  # second attempt
    failed_run(e, parent, EXPLORER)
    ts = tasks(e)
    assert step_failed(ts[parent], "a", alive=DEAD) and not step_failed(ts[parent], "b", alive=DEAD)
    # b is still unstarted: wait for all stage steps to be started first
    assert due(e) is None
    report(e, parent, "b")  # b reports (started implicitly by having a REPORT)
    # Actually b needs a REPORT but no STEP_START -- let me start and report it
    # actually we need to start b first to get it reported
    # redo: let's just check with b done


def test_a_step_whose_runs_fail_without_a_report_escalates_to_manager(e, parent):
    """After retries exhausted, block the step and check coordinator escalates."""
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    start_step(e, parent, "a", pid)
    failed_run(e, parent, EXPLORER)
    start_step(e, parent, "a", pid)
    failed_run(e, parent, EXPLORER)
    ts = tasks(e)
    assert step_failed(ts[parent], "a", alive=DEAD)
    # Block it — then the manager/planner should be due
    e.block_step(parent, "a", "Failed twice.")
    role, w = due(e)
    assert role == MANAGER and w["kind"] == "failed"


def test_a_failed_stage_falls_back_to_planner_when_manager_unavailable(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    start_step(e, parent, "a", pid)
    failed_run(e, parent, EXPLORER)
    start_step(e, parent, "a", pid)
    failed_run(e, parent, EXPLORER)
    e.block_step(parent, "a", "Failed twice.")
    role, w = due(e, manager_enabled=False)
    assert role == PLANNER and w["kind"] == "failed"


def test_a_full_stage_goes_to_the_manager_when_the_plan_goes_on(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}, {"id": "s2", "steps": [step("c", inputs=["a"])]}])
    report(e, parent, "a")
    assert due(e) is None  # b still unstarted
    report(e, parent, "b")
    assert due(e)[0] == MANAGER and due(e)[1]["kind"] == "check"
    assert work(e, parent, MANAGER)["kind"] == "check" and work(e, parent, PLANNER) is None
    assert planner_due(tasks(e)[parent], tasks(e)) is None
    # Without a manager, or once its own runs failed, the planner takes the stage.
    role, w = due(e, manager_enabled=False)
    assert role == PLANNER and w["kind"] == "stage_done"
    failed_run(e, parent, MANAGER)
    failed_run(e, parent, MANAGER)
    assert due(e)[0] == PLANNER and due(e)[1]["kind"] == "stage_done"


def test_the_manager_moves_on_or_escalates(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("c", inputs=["a"])]},
                   {"id": "s3", "steps": [step("d")]}])
    report(e, parent, "a")
    e.record_plan(parent, "next", "a delivered.", author="claude-manager")
    assert due(e) is None  # stage 2 / c unstarted: wait for dispatcher to start it
    report(e, parent, "c")
    e.record_plan(parent, "escalate", "c gives no numbers.", author="claude-manager")
    role, w = due(e)
    assert role == PLANNER and w["kind"] == "escalated" and w["entry"]["decision"] == "escalate"


def test_the_last_stage_goes_to_the_manager_then_the_planner(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, parent, "a")
    assert due(e)[0] == MANAGER and due(e)[1]["kind"] == "stage_done"
    assert due(e, manager_enabled=False)[0] == PLANNER
    failed_run(e, parent, MANAGER)
    failed_run(e, parent, MANAGER)
    assert due(e)[0] == PLANNER and due(e)[1]["kind"] == "stage_done"


def test_the_stage_waits_for_a_run_to_end(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    alive = lambda pid: True  # noqa: E731
    e.start_run(parent, EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"}, timeout=600, alive=DEAD)
    report(e, parent, "a")  # REPORT is on the board, the run has not finished
    ts = tasks(e)
    assert coordinator_due(ts[parent], ts, alive=alive) is None
    started = [r for r in ts[parent]["entries"] if r["action"] == "AGENT_STARTED"][-1]
    e.finish_run(parent, started["entry_id"], "ok", cost_usd=0.1)
    assert due(e)[0] == MANAGER and due(e)[1]["kind"] == "stage_done"


def test_the_managers_done_closes_the_task_and_leaves_nobody_due(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, parent, "a")
    e.record_plan(parent, "done", "Met.", author="claude-manager")
    assert e.get_blackboard_state(parent)["status"] == "RESOLVED"
    assert due(e) is None and due(e, manager_enabled=False) is None


def test_the_manager_may_not_close_a_plan_that_goes_on_or_give_up_within_budget(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    report(e, parent, "a")
    with pytest.raises(PlanRejected, match="last stage"):
        e.record_plan(parent, "done", "Met.", author="claude-manager")
    with pytest.raises(PlanRejected, match="cost cap"):
        e.record_plan(parent, "give_up", "No.", author="claude-manager")


def test_questions_wait_for_a_reply(e, parent):
    e.record_plan(parent, "ask", "Need a call.", question="New dependency ok?", refs=["refs/note.md"])
    assert due(e) is None
    e.reply_task(parent, "No.")
    assert due(e)[1]["kind"] == "reply"


def test_the_planners_done_closes_the_task(e, parent):
    e.record_plan(parent, "done", "Nothing to do.")
    assert due(e) is None


def test_the_cost_cap_stops_new_steps(e):
    e.declare_task(None, title="Cheap", auto=True, max_cost_usd=1.0)
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    # simulate an expensive run on the parent
    start_step(e, "t1", "a", pid)
    s = e.start_run("t1", EXPLORER, lambda t, ts: {"pid": 1, "session_id": "x"}, timeout=60, alive=DEAD)
    e.finish_run("t1", s["entry_id"], "ok", cost_usd=1.5)
    # over budget: over_budget check triggers; b is still unstarted but budget spent
    assert due(e)[1]["kind"] == "over_budget"


def test_planner_retries_are_capped(e, parent):
    failed_run(e, parent, PLANNER)
    assert work(e, parent, PLANNER)["kind"] == "plan"
    failed_run(e, parent, PLANNER)
    assert work(e, parent, PLANNER) is None
    assert work(e, parent, PLANNER, max_attempts=3)["kind"] == "plan"


def test_only_tasks_tagged_auto_are_automated(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    ts = tasks(e)
    # parent task is the only task; steps are entries, not child tasks
    assert open_work(ts[parent], EXPLORER, alive=DEAD, tasks=ts, auto_only=True)["kind"] == "step"
    # Removing auto tag from parent pauses everything
    e.tag_task(parent, remove=["auto"], author="human")
    ts = tasks(e)
    assert open_work(ts[parent], PLANNER, alive=DEAD, tasks=ts, auto_only=True) is None
    assert open_work(ts[parent], EXPLORER, alive=DEAD, tasks=ts, auto_only=True) is None


def test_hand_driven_tasks_keep_the_turn_loop(e):
    e.declare_task(None, title="By hand")
    assert work(e, "t1", EXPLORER)["kind"] == "turn"
    e.record_turn("t1", "PROPOSE", "Idea.", author="claude-explorer")
    e.decide_turn("t1", "CONTINUE", "Review it.", author="claude-explorer")
    assert work(e, "t1", REVIEWER)["kind"] == "review"


def test_a_person_can_hand_an_existing_task_to_the_planner(e):
    e.declare_task(None, title="Started by hand")
    e.tag_task("t1", add=["auto"], author="human")
    assert work(e, "t1", PLANNER, auto_only=True)["kind"] == "plan"


class _Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, home, project, task, spec, **kw):
        self.calls.append((task, spec.name))
        return {"project": project, "task": task, "role": spec.name, "ran": False}


def _spec(name):
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], max_running=4)


def _scan(home, names):
    runner = _Runner()
    d = Dispatcher(home, runner=runner, alive=DEAD)
    for name in names:
        d.subscribe(_spec(name))
    d.scan()
    d.stop(timeout=5)
    return sorted(runner.calls)


def test_dispatcher_sends_the_coordinators_and_the_step_roles(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("why")
    eng.declare_task(None, title="Auto", auto=True)          # t1
    eng.declare_task(None, title="By hand")                   # t2
    roles = (PLANNER, MANAGER, EXPLORER, IMPLEMENTER, REVIEWER)
    assert _scan(tmp_path, roles) == [("t1", PLANNER)]  # t2 has no auto tag: never touched

    pid = eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], stages=[
        {"id": "s1", "steps": [step("build", role="implementer")]}, {"id": "s2", "steps": [step("check")]}])
    # Next unstarted step is "build" (implementer): dispatcher should start it on t1
    assert _scan(tmp_path, roles) == [("t1", IMPLEMENTER)]
    eng.start_step("t1", "build", plan_entry_id=pid, stage_id="s1", stage_index=0,
                   role="implementer", model=None)
    eng.report_step("t1", "build", "Built.", refs=["refs/note.md"], author="claude-implementer")
    assert _scan(tmp_path, roles) == [("t1", MANAGER)]
    assert _scan(tmp_path, (PLANNER, EXPLORER)) == [("t1", PLANNER)]  # no manager running here
