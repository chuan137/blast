"""Who works on planned tasks: the step's role on a step, the planner or manager on the parent.

Design: docs/design/planner.md §4.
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
)
from blast.agents.runner import RoleSpec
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


def report(e, child):
    return e.report_step(child, f"{child} done.", refs=["refs/note.md"], author="claude-explorer")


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
    plan(e, [{"id": "s1", "steps": [step("look"), step("build", role="implementer"),
                                     step("check", role="reviewer")]}])
    assert work(e, parent, PLANNER) is None and work(e, parent, MANAGER) is None  # steps are working
    assert work(e, "t2", EXPLORER)["kind"] == "step" and work(e, "t2", REVIEWER) is None
    assert work(e, "t3", IMPLEMENTER)["kind"] == "step" and work(e, "t3", EXPLORER) is None
    assert work(e, "t4", REVIEWER)["kind"] == "step" and work(e, "t4", EXPLORER) is None
    e.record_turn("t2", "SPIKE_RESULT", "Measured.", author="claude-explorer")
    assert work(e, "t2", EXPLORER)["kind"] == "step"  # still due until it reports
    report(e, "t2")
    assert work(e, "t2", EXPLORER) is None and work(e, "t2", REVIEWER) is None  # nothing automatic after


def test_a_step_whose_runs_fail_without_a_report_goes_to_the_manager(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    failed_run(e, "t2", EXPLORER)
    assert due(e) is None  # one retry left
    failed_run(e, "t2", EXPLORER)
    ts = tasks(e)
    assert step_failed(ts["t2"], alive=DEAD) and not step_failed(ts["t3"], alive=DEAD)
    assert due(e) is None  # t3 still working: wait for the stage to settle
    report(e, "t3")
    role, w = due(e)
    assert role == MANAGER and w["kind"] == "failed" and w["failed"] == ["t2"]


def test_a_failed_stage_falls_back_to_planner_when_manager_unavailable(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    failed_run(e, "t2", EXPLORER)
    failed_run(e, "t2", EXPLORER)
    report(e, "t3")
    role, w = due(e, manager_enabled=False)
    assert role == PLANNER and w["kind"] == "failed" and w["failed"] == ["t2"]


def test_a_full_stage_goes_to_the_manager_when_the_plan_goes_on(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}, {"id": "s2", "steps": [step("c", inputs=["a"])]}])
    report(e, "t2")
    assert due(e) is None
    report(e, "t3")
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
    plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("c", inputs=["a"])]},
             {"id": "s3", "steps": [step("d")]}])
    report(e, "t2")
    e.record_plan(parent, "next", "a delivered.", author="claude-manager")
    assert due(e) is None and work(e, "t3", EXPLORER)["kind"] == "step"
    report(e, "t3")
    e.record_plan(parent, "escalate", "c gives no numbers.", author="claude-manager")
    role, w = due(e)
    assert role == PLANNER and w["kind"] == "escalated" and w["entry"]["decision"] == "escalate"


def test_the_last_stage_goes_to_the_manager_then_the_planner(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t2")
    assert due(e)[0] == MANAGER and due(e)[1]["kind"] == "stage_done"
    assert due(e, manager_enabled=False)[0] == PLANNER
    failed_run(e, parent, MANAGER)
    failed_run(e, parent, MANAGER)
    assert due(e)[0] == PLANNER and due(e)[1]["kind"] == "stage_done"


def test_the_stage_waits_for_a_reported_steps_run_to_end(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    alive = lambda pid: True  # noqa: E731
    e.start_run("t2", EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"}, timeout=600, alive=DEAD)
    report(e, "t2")  # REPORT is on the board, the run has not finished
    ts = tasks(e)
    assert coordinator_due(ts[parent], ts, alive=alive) is None
    started = [r for r in ts["t2"]["entries"] if r["action"] == "AGENT_STARTED"][-1]
    e.finish_run("t2", started["entry_id"], "ok", cost_usd=0.1)
    assert due(e)[0] == MANAGER and due(e)[1]["kind"] == "stage_done"


def test_the_manager_closes_a_plan_the_planner_wrote_done_or_gave_up(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t2")
    e.record_plan(parent, "done", "Met.", author="claude-manager")  # no planner note needed
    assert due(e)[0] == MANAGER and due(e)[1]["kind"] == "finish"
    assert due(e, manager_enabled=False)[0] == PLANNER


def test_the_manager_may_not_close_a_plan_that_goes_on_or_give_up_within_budget(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    report(e, "t2")
    with pytest.raises(PlanRejected, match="last stage"):
        e.record_plan(parent, "done", "Met.", author="claude-manager")
    with pytest.raises(PlanRejected, match="cost cap"):
        e.record_plan(parent, "give_up", "No.", author="claude-manager")


def test_questions_wait_for_a_reply(e, parent):
    e.record_plan(parent, "ask", "Need a call.", question="New dependency ok?", refs=["refs/note.md"])
    assert due(e) is None
    e.reply_task(parent, "No.")
    assert due(e)[1]["kind"] == "reply"


def test_done_without_a_resolve_brings_the_planner_back(e, parent):
    e.record_plan(parent, "done", "Nothing to do.", refs=["refs/note.md"])
    assert due(e)[1]["kind"] == "finish"
    e.resolve_task(parent, "Nothing to do.", author="claude-planner")
    assert due(e) is None


def test_the_cost_cap_stops_steps_and_calls_the_planner(e):
    e.declare_task(None, title="Cheap", auto=True, max_cost_usd=1.0)
    plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    failed_run(e, "t2", EXPLORER, cost=1.5)
    assert work(e, "t3", EXPLORER) is None  # untouched step, but the parent is out of money
    assert due(e)[1]["kind"] == "over_budget"


def test_planner_retries_are_capped(e, parent):
    failed_run(e, parent, PLANNER)
    assert work(e, parent, PLANNER)["kind"] == "plan"
    failed_run(e, parent, PLANNER)
    assert work(e, parent, PLANNER) is None
    assert work(e, parent, PLANNER, max_attempts=3)["kind"] == "plan"


def test_only_tasks_tagged_auto_are_automated(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a"), step("by-hand", auto=False)]}])
    ts = tasks(e)
    assert ts["t2"]["tags"] == ["auto"] and ts["t3"]["tags"] == []
    assert open_work(ts["t2"], EXPLORER, alive=DEAD, tasks=ts, auto_only=True)["kind"] == "step"
    assert open_work(ts["t3"], EXPLORER, alive=DEAD, tasks=ts, auto_only=True) is None
    assert open_work(ts["t3"], EXPLORER, alive=DEAD, tasks=ts)["kind"] == "step"  # a round by hand may
    failed_run(e, "t3", EXPLORER)
    failed_run(e, "t3", EXPLORER)
    assert not step_failed(tasks(e)["t3"], alive=DEAD)  # it waits for a person, it does not fail

    e.tag_task("t2", remove=["auto"], author="human")  # pause
    ts = tasks(e)
    assert open_work(ts["t2"], EXPLORER, alive=DEAD, tasks=ts, auto_only=True) is None
    e.tag_task(parent, remove=["auto"], author="human")  # the parent too: no longer the planner's
    ts = tasks(e)
    assert open_work(ts[parent], PLANNER, alive=DEAD, tasks=ts, auto_only=True) is None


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

    eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], stages=[
        {"id": "s1", "steps": [step("build", role="implementer")]}, {"id": "s2", "steps": [step("check")]}])  # t3
    assert _scan(tmp_path, roles) == [("t3", IMPLEMENTER)]
    eng.report_step("t3", "Built.", refs=["refs/note.md"], author="claude-implementer")
    assert _scan(tmp_path, roles) == [("t1", MANAGER)]
    assert _scan(tmp_path, (PLANNER, EXPLORER)) == [("t1", PLANNER)]  # no manager running here
