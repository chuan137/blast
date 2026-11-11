"""Who works on planned tasks: the step's role on a parent task, or the planner.

Design: docs/design/planner.md §0. Steps are entries (STEP_START, REPORT, BLOCKED) on
the parent task, not child tasks. The policy returns typed candidates from board state.
"""
import pytest
from blast.core.errors import PlanRejected

from blast.harness.scheduler import Scheduler
from blast.agents import EXPLORER, IMPLEMENTER, PLANNER, REVIEWER
from blast.harness.decision import (
    DecisionConfig,
    RunIntent,
    decide,
)
from blast.harness.scheduler import _intent_is_active
from blast.agents.runner import RoleSpec
from blast.core.projects import init_project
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


def open_works(t, *, max_attempts=2, now=None, alive=DEAD,
               available_roles=None, retry_limits=None):
    config = DecisionConfig(roles=frozenset(available_roles) if available_roles is not None
                          else DecisionConfig().roles,
                          retry_limits=retry_limits or {}, max_attempts=max_attempts)
    decision = decide(t, config)
    blocks = [intent.to_work() for intent in decision.blocks
              if not _intent_is_active(t, intent, now=now, alive=alive)]
    if blocks:
        return blocks
    return [intent.to_work() for intent in decision.runs
            if not _intent_is_active(t, intent, now=now, alive=alive)]


def work(e, tid, role, **kw):
    works = work_all(e, tid, role, **kw)
    return works[0] if works else None


def work_all(e, tid, role, **kw):
    ts = tasks(e)
    kw.setdefault("alive", DEAD)
    return [w for w in open_works(ts[tid], **kw)
            if w["kind"] != "block" and (w.get("step") or {}).get("role", PLANNER) == role]


def due(e, tid="t1", **kw):
    return work(e, tid, PLANNER, **kw)


def plan(e, stages, parent="t1"):
    return e.record_plan(parent, "plan", "Go.", stages=stages, refs=["refs/note.md"])


def report(e, task, step_id):
    ps = e.plan_status(task)
    if step_id in ps["unstarted"]:
        stage_index = ps["stage_index"]
        stage = ps["plan"]["stages"][stage_index]
        spec = next(s for s in stage["steps"] if s["id"] == step_id)
        start_step(e, task, step_id, ps["plan"]["id"], stage["id"], stage_index, spec["role"])
    return e.report_step(task, step_id, f"{step_id} done.", refs=["refs/note.md"],
                         author="claude-explorer")


def start_step(e, task, step_id, plan_eid, stage_id="s1", stage_index=0, role="explorer"):
    return e.start_step(task, step_id, plan_id=plan_eid, stage_id=stage_id,
                        stage_index=stage_index, role=role, model=None)


def failed_run(e, tid, role, cost=None, *, step_id=None, plan_id=None):
    s = e.start_run(tid, role, lambda t, ts: {"pid": 99999, "session_id": "s"}, timeout=60,
                    step_id=step_id, plan_id=plan_id)
    e.finish_run(tid, s["id"], "error", cost_usd=cost)


def attempt(e, tid, step_id, plan_id, role="explorer"):
    """One try at a step, as the scheduler makes it: STEP_START, then a run of the step that
    fails without a report."""
    start_step(e, tid, step_id, plan_id, role=role)
    failed_run(e, tid, role, step_id=step_id, plan_id=plan_id)


@pytest.fixture
def parent(e):
    e.declare_task(None, title="Pick a cache", auto=True)
    return "t1"


def test_a_parent_is_only_the_planner_and_step_workers(e, parent):
    assert work(e, parent, PLANNER)["kind"] == "plan"
    for role in (EXPLORER, REVIEWER):
        assert work(e, parent, role) is None
    t = tasks(e)[parent]
    assert open_works(t, alive=DEAD)[0]["kind"] == "plan"


def test_each_step_is_one_run_of_its_role(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("look"), step("build", role="implementer"),
                                           step("check", role="reviewer")]}])
    # Before any step starts, the parent is open for step workers (next unstarted step)
    # look is the first unstarted step for explorer
    sw = work(e, parent, EXPLORER)
    assert sw is not None and sw["kind"] == "step" and sw["step"]["id"] == "look"
    # The planner is not due while steps are pending.
    assert work(e, parent, PLANNER) is None

    # After starting "look", it should be in "waiting" and explorer can run it
    start_step(e, parent, "look", pid)
    assert work(e, parent, EXPLORER)["kind"] == "step"
    reviewer_work = work(e, parent, REVIEWER)
    assert reviewer_work is not None and reviewer_work["step"]["id"] == "check"

    report(e, parent, "look")
    # "look" is done; "build" and "check" are still unstarted
    assert work(e, parent, IMPLEMENTER)["step"]["id"] == "build"


def test_step_policy_allows_other_steps_while_one_step_run_is_active(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    e.start_run(parent, EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"},
                timeout=60, plan_id=pid, step_id="a")
    ts = tasks(e)
    assert open_works(ts[parent], alive=lambda pid: True)[0]["step"]["id"] == "b"
    assert work_all(e, parent, PLANNER, alive=lambda pid: True) == []


def test_open_works_returns_all_runnable_steps_for_a_role(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b"), step("c", role="reviewer")]}])
    assert [work["step"]["id"] for work in work_all(e, parent, EXPLORER)] == ["a", "b"]

    e.start_run(parent, EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"},
                timeout=60, plan_id=pid, step_id="a")
    assert [work["step"]["id"] for work in work_all(
        e, parent, EXPLORER, alive=lambda pid: True,
    )] == ["b"]


def test_a_step_whose_runs_fail_without_a_report_waits_for_other_steps(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    attempt(e, parent, "a", pid)
    assert due(e) is None  # one retry left (one attempt so far)
    attempt(e, parent, "a", pid)  # second attempt
    ts = tasks(e)
    blocks = open_works(ts[parent], alive=DEAD)
    assert [(w["kind"], w["step"]["id"]) for w in blocks] == [("block", "a")]
    # b is still unstarted: wait for all stage steps to be started first
    assert due(e) is None
    report(e, parent, "b")  # b reports (started implicitly by having a REPORT)
    # Actually b needs a REPORT but no STEP_START -- let me start and report it
    # actually we need to start b first to get it reported
    # redo: let's just check with b done


def test_a_step_whose_runs_fail_without_a_report_goes_to_the_planner(e, parent):
    """After retries are exhausted, the planner decides what to do next."""
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    attempt(e, parent, "a", pid)
    attempt(e, parent, "a", pid)
    ts = tasks(e)
    assert open_works(ts[parent], alive=DEAD)[0]["kind"] == "block"
    # Block it — then the planner should be due
    e.block_step(parent, "a", "Failed twice.")
    assert due(e)["kind"] == "failed"


def test_a_failed_stage_is_handled_by_the_planner(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    attempt(e, parent, "a", pid)
    attempt(e, parent, "a", pid)
    e.block_step(parent, "a", "Failed twice.")
    assert due(e)["kind"] == "failed"


def test_a_full_stage_goes_to_the_planner_when_the_plan_goes_on(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}, {"id": "s2", "steps": [step("c", inputs=["a"])]}])
    report(e, parent, "a")
    assert due(e) is None  # b still unstarted
    report(e, parent, "b")
    assert due(e)["kind"] == "stage_done"
    assert work(e, parent, PLANNER)["kind"] == "stage_done"
    assert due(e)["kind"] == "stage_done"


def test_legacy_manager_decisions_still_advance_or_escalate(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("c", inputs=["a"])]},
                   {"id": "s3", "steps": [step("d")]}])
    report(e, parent, "a")
    e.record_plan(parent, "next", "a delivered.", author="claude-manager")
    assert due(e) is None  # stage 2 / c unstarted: wait for dispatcher to start it
    report(e, parent, "c")
    e.record_plan(parent, "escalate", "c gives no numbers.", author="claude-manager")
    assert due(e)["kind"] == "escalated" and due(e)["entry"]["decision"] == "escalate"


def test_the_last_stage_goes_to_the_planner(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, parent, "a")
    assert due(e)["kind"] == "stage_done"


def test_the_stage_waits_for_a_run_to_end(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    alive = lambda pid: True  # noqa: E731
    e.start_run(parent, EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"}, timeout=600)
    report(e, parent, "a")  # REPORT is on the board, the run has not finished
    ts = tasks(e)
    assert open_works(ts[parent], alive=alive) == []
    started = [r for r in ts[parent]["entries"] if r["action"] == "AGENT_STARTED"][-1]
    e.finish_run(parent, started["id"], "ok", cost_usd=0.1)
    assert due(e)["kind"] == "stage_done"


def test_the_planners_done_closes_the_task_and_leaves_nobody_due(e, parent):
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, parent, "a")
    e.record_plan(parent, "done", "Met.", author="claude-planner")
    assert e.get_blackboard_state(parent)["status"] == "RESOLVED"
    assert due(e) is None


def test_legacy_manager_cannot_close_a_plan_that_goes_on_or_give_up_within_budget(e, parent):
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
    assert due(e)["kind"] == "reply"


def test_the_planners_done_closes_the_task(e, parent):
    e.record_plan(parent, "done", "Nothing to do.")
    assert due(e) is None


def test_the_cost_cap_stops_new_steps(e):
    e.declare_task(None, title="Cheap", auto=True, max_cost_usd=1.0)
    pid = plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    # simulate an expensive run on the parent
    start_step(e, "t1", "a", pid)
    s = e.start_run("t1", EXPLORER, lambda t, ts: {"pid": 1, "session_id": "x"}, timeout=60)
    e.finish_run("t1", s["id"], "ok", cost_usd=1.5)
    # over budget: over_budget check triggers; b is still unstarted but budget spent
    assert due(e)["kind"] == "over_budget"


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
    assert open_works(ts[parent], alive=DEAD)[0]["kind"] == "step"
    # Removing auto tag from parent pauses everything
    e.tag_task(parent, remove=["auto"], author="human")
    ts = tasks(e)
    assert open_works(ts[parent], alive=DEAD) == []


def test_hand_driven_tasks_are_not_scheduled(e):
    e.declare_task(None, title="By hand")
    assert work_all(e, "t1", EXPLORER) == []
    e.record_turn("t1", "PROPOSE", "Idea.", author="claude-explorer")
    e.decide_turn("t1", "CONTINUE", "Review it.", author="claude-explorer")
    for role in (PLANNER, EXPLORER, IMPLEMENTER, REVIEWER):
        assert work_all(e, "t1", role) == []


def test_a_person_can_hand_an_existing_task_to_the_planner(e):
    e.declare_task(None, title="Started by hand")
    e.tag_task("t1", add=["auto"], author="human")
    assert work(e, "t1", PLANNER)["kind"] == "plan"


def test_scheduling_does_not_read_turn_state(e, parent):
    t = tasks(e)[parent]
    for key in ("turns_used", "budget_max_turns", "awaiting_decider",
                "halted_by_decider", "last_decider_check", "turns_map"):
        t.pop(key, None)
    assert open_works(t, alive=DEAD)[0]["kind"] == "plan"
    plan(e, [{"steps": [step("a")]}])
    t["entries"] = tasks(e)[parent]["entries"]
    assert open_works(t, alive=DEAD)[0]["step"]["id"] == "a"


def test_only_available_roles_receive_work(e, parent):
    assert work_all(e, parent, PLANNER, available_roles={EXPLORER}) == []
    plan(e, [{"steps": [step("a")]}])
    assert work_all(e, parent, EXPLORER, available_roles={PLANNER}) == []
    assert work(e, parent, EXPLORER, available_roles={EXPLORER})["step"]["id"] == "a"


def test_retries_precede_unstarted_steps_and_stop_at_the_limit(e, parent):
    pid = plan(e, [{"steps": [step("a"), step("b")]}])
    attempt(e, parent, "b", pid)
    assert [w["step"]["id"] for w in work_all(e, parent, EXPLORER)] == ["b", "a"]
    attempt(e, parent, "b", pid)
    assert work_all(e, parent, EXPLORER) == []
    assert open_works(tasks(e)[parent], alive=DEAD)[0]["kind"] == "block"
    assert [w["step"]["id"] for w in work_all(e, parent, EXPLORER, max_attempts=3)] == ["b", "a"]
    e.block_step(parent, "b", "Retries exhausted.")
    assert [w["step"]["id"] for w in work_all(e, parent, EXPLORER)] == ["a"]


def test_closed_tasks_have_no_work(e, parent):
    e.record_plan(parent, "done", "Nothing to do.")
    for role in (PLANNER, EXPLORER, IMPLEMENTER, REVIEWER):
        assert work_all(e, parent, role) == []


def test_all_roles_query_returns_candidates_without_writing_board(e, parent):
    plan(e, [{"steps": [step("a"), step("b", role=REVIEWER)]}])
    before = e.blackboard_file.read_bytes()
    works = open_works(tasks(e)[parent], alive=DEAD, available_roles={EXPLORER, REVIEWER})
    assert {w["step"]["id"] for w in works} == {"a", "b"}
    assert e.blackboard_file.read_bytes() == before


def test_policy_returns_typed_intents_without_runtime_checks(e, parent):
    plan_id = plan(e, [{"steps": [step("a")]}])
    start_step(e, parent, "a", plan_id)
    e.start_run(parent, EXPLORER,
                lambda task, all_tasks: {"pid": 999999, "session_id": "running"},
                timeout=60, plan_id=plan_id, step_id="a")
    decision = decide(tasks(e)[parent], DecisionConfig())
    assert not decision.blocks
    assert len(decision.runs) == 1
    assert isinstance(decision.runs[0], RunIntent)
    assert decision.runs[0].step is not None
    assert decision.runs[0].step.step_id == "a"


def test_block_candidates_use_each_roles_retry_limit(e, parent):
    pid = plan(e, [{"steps": [step("a")]}])
    attempt(e, parent, "a", pid)
    attempt(e, parent, "a", pid)
    t = tasks(e)[parent]
    assert open_works(t, alive=DEAD, retry_limits={EXPLORER: 3})[0]["kind"] == "step"
    block = open_works(t, alive=DEAD, retry_limits={EXPLORER: 2})[0]
    assert block["kind"] == "block" and block["plan"] == pid
    assert block["step"]["id"] == "a" and "Retries exhausted" in block["reason"]


def test_missing_role_is_a_policy_block_candidate(e, parent):
    plan(e, [{"steps": [step("a", role=IMPLEMENTER)]}])
    block = open_works(tasks(e)[parent], alive=DEAD, available_roles={EXPLORER})[0]
    assert block["kind"] == "block" and block["reason"] == "no agent for implementer"


def test_active_step_is_not_blocked_at_retry_limit(e, parent):
    pid = plan(e, [{"steps": [step("a")]}])
    for _ in range(2):
        started = e.start_run(parent, EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"},
                              timeout=60, plan_id=pid, step_id="a")
        e.finish_run(parent, started["id"], "error")
    e.start_run(parent, EXPLORER, lambda t, ts: {"pid": 4242, "session_id": "s"},
                timeout=60, plan_id=pid, step_id="a")
    assert open_works(tasks(e)[parent], alive=lambda pid: True) == []


def test_single_query_returns_all_roles(e, parent):
    plan(e, [{"steps": [step("a"), step("b", role=REVIEWER)]}])
    t = tasks(e)[parent]
    all_work = open_works(t, alive=DEAD)
    assert [(w["kind"], w["step"]["role"]) for w in all_work] == [
        ("step", EXPLORER), ("step", REVIEWER)]


def test_question_pauses_steps_until_planner_handles_the_reply(e, parent):
    plan(e, [{"steps": [step("a")]}])
    e.record_plan(parent, "ask", "Need input.", question="Proceed?")
    assert open_works(tasks(e)[parent], alive=DEAD) == []
    assert work_all(e, parent, EXPLORER) == []
    e.reply_task(parent, "Yes.")
    works = open_works(tasks(e)[parent], alive=DEAD)
    assert len(works) == 1 and works[0]["kind"] == "reply"
    assert work_all(e, parent, EXPLORER) == []


def test_spent_budget_returns_planner_work_instead_of_steps(e, parent):
    plan(e, [{"steps": [step("a")]}])
    t = tasks(e)[parent]
    t["max_cost_usd"] = 0
    works = open_works(t, alive=DEAD)
    assert len(works) == 1 and works[0]["kind"] == "over_budget"
    assert all(w["kind"] != "step" for w in works)


class _Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, home, project, assignment, spec, **kw):
        self.calls.append((assignment.task, spec.name))
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": False}


def _spec(name):
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], max_running=4)


def _scan(home, names):
    runner = _Runner()
    d = Scheduler(home, runner=runner, alive=DEAD)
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
    roles = (PLANNER, EXPLORER, IMPLEMENTER, REVIEWER)
    assert _scan(tmp_path, roles) == [("t1", PLANNER)]  # t2 has no auto tag: never touched

    eng.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], stages=[
        {"id": "s1", "steps": [step("build", role="implementer")]}, {"id": "s2", "steps": [step("check")]}])
    # Next unstarted step is "build" (implementer): dispatcher should start it on t1
    assert _scan(tmp_path, roles) == [("t1", IMPLEMENTER)]
    eng.start_step("t1", "build", plan_id=eng.plan_status("t1")["plan"]["id"],
                   stage_id="s1", stage_index=0, role=IMPLEMENTER, model=None)
    eng.report_step("t1", "build", "Built.", refs=["refs/note.md"], author="claude-implementer")
    assert _scan(tmp_path, roles) == [("t1", PLANNER)]
    assert _scan(tmp_path, (PLANNER, EXPLORER)) == [("t1", PLANNER)]
