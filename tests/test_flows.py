"""Flows: generator driver, combinators, task ownership, and run_plan."""
import threading
import time

import pytest

from blast.agents.decision import EXPLORER
from blast.agents.scheduler import Scheduler
from blast.core.projects import init_project
from blast.flows import (
    Ctx, any_of, agent, flow, harness, par, retry, run, run_plan, seq, switch, wait, when,
)
from test_scheduler import DEAD, FakeRunner, _eng, _plan_task, _spec


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "repo-alpha"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    return tmp_path


@pytest.fixture
def ctx(home):
    _plan_task(_eng(home, "alpha"), "t_a1")
    sched = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    with Ctx(sched, "alpha", "t_a1") as c:
        yield c
    sched.stop()


def val(v):
    """A step returning ``v``."""
    return harness(lambda c: v, name=f"val{v}", record=False)


# -- driver -----------------------------------------------------------------------------------

def test_flow_sequences_branches_and_returns(ctx):
    @flow
    def f(c):
        a = yield val(1)
        if a.data["value"] == 1:                       # conditions are plain Python
            b = yield val(2)
        else:
            b = yield val(99)
        return a.data["value"] + b.data["value"]

    assert f.run(ctx) == 3


def test_yielded_list_is_gathered_in_order_and_runs_concurrently(ctx):
    started = threading.Barrier(2, timeout=5)

    def slow(v):
        def fn(c):
            started.wait()                              # both must be running at once
            return v
        return harness(fn, name=f"s{v}", record=False)

    @flow
    def f(c):
        effects = yield [slow(1), slow(2)]
        return [e.data["value"] for e in effects]

    assert f.run(ctx) == [1, 2]


def test_any_of_resumes_with_the_first_to_finish(ctx):
    gate = threading.Event()

    @flow
    def f(c):
        first = yield any_of(harness(lambda c: gate.wait(5) and "slow", name="slow", record=False),
                             val("fast"))
        gate.set()
        return first.data["value"]

    assert f.run(ctx) == "fast"


def test_a_step_that_cannot_start_throws_into_the_flow(ctx):
    @flow
    def f(c):
        try:
            yield agent("nobody")                       # not subscribed: submit raises KeyError
        except KeyError:
            return "caught"

    assert f.run(ctx) == "caught"


def test_flow_bug_surfaces_from_result_and_ownership_is_released(ctx):
    @flow
    def f(c):
        yield val(1)
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        f.run(ctx)
    assert not ctx.sched.is_owned("alpha", "t_a1")


def test_a_running_flow_owns_its_task_so_scan_skips_it(home):
    _plan_task(_eng(home, "alpha"), "t_a1")
    runner = FakeRunner()
    sched = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    release = threading.Event()
    seen = {}

    @flow
    def f(c):
        yield harness(lambda c2: release.wait(5), name="hold", record=False)

    try:
        with Ctx(sched, "alpha", "t_a1") as c:
            run = f.start(c)
            deadline = time.time() + 5
            while not sched.is_owned("alpha", "t_a1") and time.time() < deadline:
                time.sleep(0.01)
            seen["owned"] = sched.is_owned("alpha", "t_a1")
            seen["scan"] = sched.scan()                 # policy would start the step; ownership says no
            seen["submit"] = sched.submit("alpha", "t_a1", EXPLORER)   # an explicit call still runs
            release.set()
            run.result(5)
        assert seen["owned"] and seen["scan"] == [] and seen["submit"] is not None
        assert not sched.is_owned("alpha", "t_a1")
    finally:
        runner.release.set()
        release.set()
        sched.stop()


# -- combinators --------------------------------------------------------------------------------

def test_seq_stops_at_the_first_failure(ctx):
    ran = []

    def mark(name, ok=True):
        def fn(c):
            ran.append(name)
            if not ok:
                raise ValueError(name)
        return harness(fn, name=name, record=False)

    effect = seq(mark("a"), mark("b", ok=False), mark("c"))(ctx).result(5)
    assert ran == ["a", "b"] and effect.outcome == "error" and effect.name == "b"
    assert ctx.state["last"] is effect


def test_par_collects_effects_in_order_and_fails_if_any_fails(ctx):
    ok = par(val(1), val(2))(ctx).result(5)
    assert ok.ok and [e.data["value"] for e in ok.data["effects"]] == [1, 2]
    bad = par(val(1), harness(lambda c: 1 / 0, record=False))(ctx).result(5)
    assert bad.outcome == "error"


def test_when_and_switch_choose_a_branch(ctx):
    assert when(lambda c: True, val("yes"), val("no"))(ctx).result(5).data["value"] == "yes"
    assert when(lambda c: False, val("yes"), val("no"))(ctx).result(5).data["value"] == "no"
    assert when(lambda c: False, val("yes"))(ctx).result(5).outcome == "skipped"
    cases = {"a": val("A"), "b": val("B")}
    assert switch(lambda c: "b", cases)(ctx).result(5).data["value"] == "B"
    assert switch(lambda c: "z", cases, default=val("D"))(ctx).result(5).data["value"] == "D"
    assert switch(lambda c: "z", cases)(ctx).result(5).outcome == "skipped"


def test_retry_repeats_until_ok_or_attempts_run_out(ctx):
    calls = []

    def flaky(c):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("flaky")
        return "fine"

    step = harness(flaky, name="flaky", record=False)
    assert retry(step, times=2)(ctx).result(5).data["value"] == "fine" and len(calls) == 3
    calls.clear()
    assert retry(harness(lambda c: calls.append(1) or 1 / 0, record=False), times=1)(ctx).result(5).outcome == "error"
    assert len(calls) == 2


def test_combinators_nest_inside_a_flow(ctx):
    @flow
    def f(c):
        e = yield seq(par(val(1), val(2)), when(lambda c2: c2.state["last"].ok, val("after")))
        return e.data["value"]

    assert f.run(ctx) == "after"


# -- run_plan ---------------------------------------------------------------------------------

def _reporting_runner(eng):
    def runner(home, project, assignment, spec, **kw):
        started = eng.claim_run(
            assignment.task, spec.name, lambda t, ts: {"pid": 1, "session_id": "s"},
            timeout=spec.timeout, author=spec.author, cwd=assignment.cwd, validate=kw["validate"],
            plan_id=assignment.plan_id, step_id=assignment.step_id,
            stage_id=assignment.work.get("stage"), stage_index=assignment.work.get("stage_index"),
            model=assignment.model, step_author=spec.author)
        if started is None:
            return {"ran": False, "skipped": "stale assignment", "role": spec.name}
        eng.report_step(assignment.task, assignment.step_id, "Done.", refs=["refs/note.md"], author=spec.author)
        eng.finish_run(assignment.task, started["id"], "ok")
        return {"ran": True, "outcome": "ok", "role": spec.name, "started": started["id"], "cost_usd": 0.1}
    return runner


def test_run_plan_drives_steps_until_policy_has_nothing_left(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1")
    sched = Scheduler(home, runner=_reporting_runner(eng), alive=DEAD).subscribe(_spec())
    try:
        with Ctx(sched, "alpha", "t_a1") as ctx:
            result = run_plan.run(ctx, poll=0.01)
        assert result.ok and result.cost_usd == pytest.approx(0.1)
        actions = [r["action"] for r in eng.get_blackboard_state("t_a1")["entries"]]
        assert actions.count("REPORT") == 1 and actions.count("AGENT_FINISHED") == 1
    finally:
        sched.stop()


def test_run_plan_stalls_when_nothing_is_admitted(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1")
    sched = Scheduler(home, runner=_reporting_runner(eng), alive=DEAD, budget_usd=0.0).subscribe(_spec())
    try:
        with Ctx(sched, "alpha", "t_a1") as ctx:
            result = run_plan.run(ctx, poll=0.01, patience=3)
        assert result.outcome == "skipped" and "stalled" in result.data["skipped"]
    finally:
        sched.stop()


def test_run_step_runs_exactly_the_intent_and_a_stale_one_is_skipped(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1")
    sched = Scheduler(home, runner=_reporting_runner(eng), alive=DEAD).subscribe(_spec())
    try:
        with Ctx(sched, "alpha", "t_a1") as ctx:
            intent = sched.decision_for("alpha", "t_a1").runs[0]
            assert run(intent)(ctx).result(5).ok
            stale = run(intent)(ctx).result(5)          # the board has moved past this intent
        assert stale.outcome == "skipped" and stale.reason == "stale assignment"
    finally:
        sched.stop()


def test_run_step_is_deferred_by_a_guard_and_never_selects_again(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1")
    sched = Scheduler(home, runner=_reporting_runner(eng), alive=DEAD, budget_usd=0.0).subscribe(_spec())
    try:
        with Ctx(sched, "alpha", "t_a1") as ctx:
            effect = run(sched.decision_for("alpha", "t_a1").runs[0])(ctx).result(5)
        assert effect.outcome == "deferred" and "budget" in effect.reason
    finally:
        sched.stop()


def test_run_plan_reads_the_board_every_round_so_a_replan_is_picked_up(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1")
    ran = []
    inner = _reporting_runner(eng)

    def runner(home_, project, assignment, spec, **kw):
        ran.append((assignment.plan_id, assignment.step_id))
        out = inner(home_, project, assignment, spec, **kw)
        if len(ran) == 1:       # while the first plan runs, the planner replaces it with a longer one
            eng.record_plan("t_a1", "plan", "Add b.", author="claude-planner", refs=["refs/note.md"],
                            stages=[{"id": "s1", "steps": [
                                {"id": "a", "role": EXPLORER, "title": "a", "target": "a"},
                                {"id": "b", "role": EXPLORER, "title": "b", "target": "b"}]}])
        return out

    sched = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        with Ctx(sched, "alpha", "t_a1") as ctx:
            result = run_plan.run(ctx, poll=0.01)
        assert result.ok
        (old_plan, _), (new_plan, again), (same_plan, inserted) = ran
        # The inserted step ran once, in the new plan. A revision is a new plan id, so progress
        # does not carry over: the step that already finished under the old plan ran again.
        assert old_plan != new_plan == same_plan and (again, inserted) == ("a", "b")
    finally:
        sched.stop()
