"""Flows: the generator driver and task ownership, and compiled flows (``seq``, ``par``, ``retry``
as items; ``when`` / ``switch`` are decided by the ``fixed`` handler, tests/test_fixed.py)."""
import threading
import time

import pytest

from blast.agents import EXPLORER
from blast.harness.scheduler import Scheduler
from blast.core.projects import init_project
from blast.core.items import DEFAULT_MAX_ATTEMPTS, Item
from blast.flows import Ctx, any_of, agent, compile, flow, harness, item, par, register, retry, seq, switch, when
from blast.harness.flowspec import FLOWS, check_flow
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


# -- compiled flows ---------------------------------------------------------------------------

def leaf(key, role=EXPLORER, **kw):
    return item(key, role, f"do {key}", **kw)


A, B, C, D = (leaf(k) for k in "abcd")


def _graph(items):
    return {it.key: it.after for it in items}


def test_seq_par_seq_compiles_to_the_after_graph_with_structural_keys():
    items = compile(seq(A, par(B, C), D))
    assert _graph(items) == {"a": (), "par.1/b": ("a",), "par.1/c": ("a",), "d": ("par.1/b", "par.1/c")}
    assert items[0] == Item(key="a", title="do a", role=EXPLORER)
    assert compile(seq(A, par(B, C), D), prefix="review")[1].key == "review/par.1/b"


def test_nested_containers_get_a_segment_and_par_ends_are_every_arm():
    items = compile(par(seq(A, B), seq(C, par(D, leaf("e")))))
    assert _graph(items) == {"seq.0/a": (), "seq.0/b": ("seq.0/a",), "seq.1/c": (),
                             "seq.1/par.1/d": ("seq.1/c",), "seq.1/par.1/e": ("seq.1/c",)}
    tail = compile(seq(par(seq(A, B), C), D))
    assert _graph(tail)["d"] == ("par.0/seq.0/b", "par.0/c")


def test_the_same_leaf_key_in_different_containers_is_fine():
    items = compile(seq(par(A, B), par(A, B)))
    assert [it.key for it in items] == ["par.0/a", "par.0/b", "par.1/a", "par.1/b"]


def test_compiling_twice_gives_identical_items():
    flow_ = seq(A, retry(par(B, C), 5), D)
    assert compile(flow_) == compile(flow_)
    assert compile(seq(A, retry(par(B, C), 5), D)) == compile(flow_)   # a rebuilt flow too


def test_adding_the_same_flow_twice_writes_nothing_the_second_time(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_f", title="Flow", auto=True)
    roles = Scheduler(home, alive=DEAD).subscribe(_spec()).roles()
    items = compile(seq(A, par(B, C), D))
    assert eng.add_items("t_f", items, roles=roles) == ["a", "par.1/b", "par.1/c", "d"]
    n = len(eng.get_blackboard_state("t_f")["entries"])
    assert eng.add_items("t_f", compile(seq(A, par(B, C), D)), roles=roles) == []
    assert len(eng.get_blackboard_state("t_f")["entries"]) == n


def test_retry_sets_max_attempts_and_the_innermost_setting_wins():
    items = {it.key: it.max_attempts for it in compile(
        retry(seq(A, retry(par(B, leaf("c", max_attempts=1)), 4), D), 2))}
    assert items == {"a": 2, "par.1/b": 4, "par.1/c": 1, "d": 2}
    assert compile(A)[0].max_attempts == DEFAULT_MAX_ATTEMPTS
    with pytest.raises(ValueError, match="positive"):
        retry(A, 0)


def test_duplicate_keys_are_a_compile_error():
    with pytest.raises(ValueError, match="'a'"):
        compile(seq(A, B, A))
    with pytest.raises(ValueError, match="par.1/b"):
        check_flow(seq(A, par(B, B)))


@pytest.mark.parametrize("bad", ["a:b", "a@b", "a/b", "", "with space", ".hidden"])
def test_leaf_keys_and_prefixes_refuse_separators(bad):
    with pytest.raises(ValueError):
        leaf(bad)
    with pytest.raises(ValueError):
        compile(A, prefix=bad)


def test_keys_never_contain_colon_or_at():
    flow_ = seq(A, when(lambda r: True, par(B, C), D), switch(lambda r: "x", {"x": leaf("e")}, leaf("f")))
    keys = check_flow(flow_, prefix="my.flow-1")
    assert keys == ["my.flow-1/a", "my.flow-1/when.1.then/b", "my.flow-1/when.1.then/c",
                    "my.flow-1/when.1.else/d", "my.flow-1/switch.2.x/e", "my.flow-1/switch.2.default/f"]
    assert not any(":" in k or "@" in k for k in keys)


def test_a_branch_point_does_not_compile_statically():
    with pytest.raises(ValueError, match="branch point"):
        compile(seq(A, when(lambda r: True, B)))


def test_constructors_check_their_parts():
    with pytest.raises(ValueError):
        seq()
    with pytest.raises(TypeError):
        par(A, "b")
    with pytest.raises(TypeError):
        when("yes", A)
    with pytest.raises(ValueError, match="reserved"):
        switch(lambda r: "default", {"default": A})
    with pytest.raises(ValueError):
        switch(lambda r: 1, {"x y": A})


def test_register_checks_the_flow_and_refuses_a_second_flow_under_a_name(monkeypatch):
    monkeypatch.setattr("blast.harness.flowspec.FLOWS", {})
    import blast.harness.flowspec as fs
    flow_ = seq(A, B)
    assert register("pair", flow_) is flow_ and register("pair", seq(A, B)) == flow_   # equal: fine
    with pytest.raises(ValueError, match="already registered"):
        register("pair", seq(B, A))
    register("pair", seq(B, A), replace=True)
    assert fs.FLOWS["pair"] == seq(B, A)
    with pytest.raises(ValueError, match="'a'"):
        register("dup", seq(A, A))
    with pytest.raises(ValueError, match="flow name"):
        register("no:colons", A)
    assert "pair" not in FLOWS
