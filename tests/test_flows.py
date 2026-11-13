"""Flows: generator driver, combinators and task ownership."""
import threading
import time

import pytest

from blast.agents import EXPLORER
from blast.harness.scheduler import Scheduler
from blast.core.projects import init_project
from blast.flows import Ctx, any_of, agent, flow, harness, par, retry, seq, switch, when
from test_scheduler import DEAD, FakeRunner, _eng, _item_task, _spec


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "repo-alpha"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    return tmp_path


@pytest.fixture
def ctx(home):
    _item_task(_eng(home, "alpha"), "t_a1")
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
    _item_task(_eng(home, "alpha"), "t_a1")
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
            seen["scan"] = sched.scan()                 # the scan would start item a; ownership says no
            seen["submit"] = sched.submit("alpha", "t_a1", EXPLORER, item="a")   # an explicit call still runs
            release.set()
            run.result(5)
        assert seen["owned"] and seen["scan"] == [] and seen["submit"].key == ("alpha", "t_a1", "a")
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
