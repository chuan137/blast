"""Who works on planned tasks: the planner on auto parents, the step's role on children.

Design: docs/design/planner.md §4.
"""
import pytest

from blast.agents.dispatch import Dispatcher
from blast.agents.policy import (
    EXPLORER,
    IMPLEMENTER,
    PLANNER,
    REVIEWER,
    child_stuck,
    open_work,
    planner_due,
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


def plan(e, stages, parent="t1"):
    return e.record_plan(parent, "plan", "Go.", stages=stages, refs=["refs/note.md"])


def handoff(e, child, status="RESOLVED"):
    (e.refs_dir / f"{child}.md").write_text("handoff")
    refs = [f"refs/{child}.md"] if status == "RESOLVED" else []
    e.resolve_task(child, f"{child} done.", status=status, refs=refs, author="agent")


def failed_run(e, tid, role, cost=None):
    s = e.start_run(tid, role, lambda t, ts: {"pid": 99999, "session_id": "s"}, timeout=60, alive=DEAD)
    e.finish_run(tid, s["entry_id"], "error", cost_usd=cost)


@pytest.fixture
def parent(e):
    e.declare_task(None, title="Pick a cache", auto=True)
    return "t1"


def test_a_parent_is_only_the_planners(e, parent):
    w = work(e, parent, PLANNER)
    assert w["kind"] == "plan" and w["entry"] is None
    assert work(e, parent, EXPLORER) is None and work(e, parent, REVIEWER) is None
    t = tasks(e)[parent]
    assert open_work(t, PLANNER, alive=DEAD) is None  # without the board it cannot tell


def test_children_go_to_the_steps_role(e, parent):
    plan(e, [{"id": "s1", "steps": [step("look"), step("build", role="implementer")]}])
    assert work(e, parent, PLANNER) is None  # its children are working
    assert work(e, "t2", EXPLORER)["kind"] == "turn" and work(e, "t2", IMPLEMENTER) is None
    assert work(e, "t3", IMPLEMENTER)["kind"] == "turn" and work(e, "t3", EXPLORER) is None
    assert work(e, "t2", PLANNER) is None


def test_the_reviewer_only_comes_when_the_step_asked(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a"), step("b", review=False)]}])
    for child in ("t2", "t3"):
        e.record_turn(child, "SPIKE_RESULT", "Measured.", author="claude-explorer")
        e.decide_turn(child, "CONTINUE", "More to do.", author="claude-explorer")
    assert work(e, "t2", REVIEWER)["kind"] == "review" and work(e, "t2", EXPLORER) is None
    assert work(e, "t3", REVIEWER) is None and work(e, "t3", EXPLORER)["kind"] == "turn"


def test_a_step_whose_runs_keep_failing_is_stuck(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    failed_run(e, "t2", EXPLORER)
    assert planner_due(tasks(e)[parent], tasks(e), alive=DEAD) is None  # one retry left
    failed_run(e, "t2", EXPLORER)
    assert work(e, "t2", EXPLORER) is None
    ts = tasks(e)
    assert child_stuck(ts["t2"], alive=DEAD) and not child_stuck(ts["t3"], alive=DEAD)
    w = work(e, parent, PLANNER)
    assert w["kind"] == "stuck" and w["stuck"] == ["t2"]


def test_a_step_out_of_turns_is_stuck(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a", budget_turns=1, review=False)]}])
    e.record_turn("t2", "SPIKE_RESULT", "Measured.", author="claude-explorer")
    e.decide_turn("t2", "CONTINUE", "Needs more.", author="claude-explorer")
    assert work(e, parent, PLANNER)["kind"] == "stuck"


def test_stage_ends_hand_back_unless_they_continue(e, parent):
    plan(e, [{"id": "s1", "then": "continue", "steps": [step("a")]},
             {"id": "s2", "then": "replan", "steps": [step("b", inputs=["a"])]}])
    handoff(e, "t2")  # hands over to s2 by itself
    assert work(e, parent, PLANNER) is None and work(e, "t3", EXPLORER)["kind"] == "turn"
    handoff(e, "t3")
    assert work(e, parent, PLANNER)["kind"] == "replan"


def test_an_abandoned_step_hands_back(e, parent):
    plan(e, [{"id": "s1", "then": "continue", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    handoff(e, "t2", status="ABANDONED")
    assert work(e, parent, PLANNER)["kind"] == "replan"


def test_questions_wait_for_a_reply(e, parent):
    e.record_plan(parent, "ask", "Need a call.", question="New dependency ok?", refs=["refs/note.md"])
    assert work(e, parent, PLANNER) is None
    e.reply_task(parent, "No.")
    assert work(e, parent, PLANNER)["kind"] == "reply"


def test_done_without_a_resolve_brings_the_planner_back(e, parent):
    e.record_plan(parent, "done", "Nothing to do.", refs=["refs/note.md"])
    assert work(e, parent, PLANNER)["kind"] == "finish"
    e.resolve_task(parent, "Nothing to do.", author="claude-planner")
    assert work(e, parent, PLANNER) is None


def test_the_cost_cap_stops_children_and_calls_the_planner(e):
    e.declare_task(None, title="Cheap", auto=True, max_cost_usd=1.0)
    plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    failed_run(e, "t2", EXPLORER, cost=1.5)
    assert work(e, "t3", EXPLORER) is None  # untouched step, but the parent is out of money
    assert work(e, "t1", PLANNER)["kind"] == "over_budget"


def test_planner_retries_are_capped(e, parent):
    failed_run(e, parent, PLANNER)
    assert work(e, parent, PLANNER)["kind"] == "plan"
    failed_run(e, parent, PLANNER)
    assert work(e, parent, PLANNER) is None
    assert work(e, parent, PLANNER, max_attempts=3)["kind"] == "plan"


class _Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, home, project, task, spec, **kw):
        self.calls.append((task, spec.name))
        return {"project": project, "task": task, "role": spec.name, "ran": False}


def _spec(name):
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], max_running=4)


def test_dispatcher_sends_the_planner_and_the_step_roles(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="alpha")
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("why")
    eng.declare_task(None, title="Auto", auto=True)          # t1
    eng.declare_task(None, title="By hand")                   # t2

    runner = _Runner()
    d = Dispatcher(tmp_path, runner=runner, alive=DEAD)
    for name in (PLANNER, EXPLORER, IMPLEMENTER):
        d.subscribe(_spec(name))
    d.scan()
    d.stop(timeout=5)
    assert sorted(runner.calls) == [("t1", PLANNER)]  # t2 has no auto tag: never touched

    eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"],
                    stages=[{"id": "s1", "steps": [step("build", role="implementer")]}])   # t3
    runner = _Runner()
    d = Dispatcher(tmp_path, runner=runner, alive=DEAD)
    for name in (PLANNER, EXPLORER, IMPLEMENTER):
        d.subscribe(_spec(name))
    d.scan()
    d.stop(timeout=5)
    assert sorted(runner.calls) == [("t3", IMPLEMENTER)]


def test_only_tasks_tagged_auto_are_automated(e, parent):
    plan(e, [{"id": "s1", "steps": [step("a"), step("by-hand", auto=False)]}])
    ts = tasks(e)
    assert ts["t2"]["tags"] == ["auto"] and ts["t3"]["tags"] == []
    assert open_work(ts["t2"], EXPLORER, alive=DEAD, tasks=ts, auto_only=True)["kind"] == "turn"
    assert open_work(ts["t3"], EXPLORER, alive=DEAD, tasks=ts, auto_only=True) is None
    assert open_work(ts["t3"], EXPLORER, alive=DEAD, tasks=ts)["kind"] == "turn"  # a round by hand may
    assert not child_stuck(ts["t3"], alive=DEAD)  # it waits for a person, it is not stuck

    e.tag_task("t2", remove=["auto"], author="human")  # pause
    ts = tasks(e)
    assert open_work(ts["t2"], EXPLORER, alive=DEAD, tasks=ts, auto_only=True) is None
    assert planner_due(ts[parent], ts, alive=DEAD) is None
    e.tag_task(parent, remove=["auto"], author="human")  # the parent too: no longer the planner's
    ts = tasks(e)
    assert open_work(ts[parent], PLANNER, alive=DEAD, tasks=ts, auto_only=True) is None
    e.tag_task(parent, add=["auto"], author="human")
    e.tag_task("t2", add=["auto"], author="human")  # resume
    ts = tasks(e)
    assert open_work(ts["t2"], EXPLORER, alive=DEAD, tasks=ts, auto_only=True)["kind"] == "turn"


def test_a_person_can_hand_an_existing_task_to_the_planner(e):
    e.declare_task(None, title="Started by hand")
    e.tag_task("t1", add=["auto"], author="human")
    assert work(e, "t1", PLANNER, auto_only=True)["kind"] == "plan"
