"""Agent calls: submit() returns a Future[Effect]; effects come from the board."""
import threading

import pytest

from blast.harness.calls import AgentCall, Effect, as_completed, gather, run_entries
from blast.agents import EXPLORER
from blast.harness.scheduler import Scheduler
from blast.core.projects import init_project
from test_scheduler import DEAD, ROLES, FakeRunner, _eng, _item_task, _spec


@pytest.fixture
def home(tmp_path):
    for pid in ("alpha", "beta"):
        root = tmp_path / f"repo-{pid}"
        root.mkdir()
        init_project(tmp_path, pid, roots=[str(root)])
    return tmp_path


def test_submit_returns_a_call_that_resolves_to_an_effect(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    call = d.submit("alpha", "t_a1", EXPLORER, item="a")
    try:
        assert isinstance(call, AgentCall) and not call.done()
        assert call.key == ("alpha", "t_a1", "a")
        runner.release.set()
        effect = call.result(5)
        assert isinstance(effect, Effect) and effect.ok and effect.outcome == "ok"
        assert effect.name == EXPLORER and effect.item == "a"
    finally:
        runner.release.set()
        d.stop()


def test_submit_says_why_a_run_did_not_start(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    _item_task(_eng(home, "alpha"), "t_a2", "b")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        missing = d.submit("alpha", "missing-task", EXPLORER, item="a").result(1)   # a refusal is a resolved call
        assert missing.outcome == "skipped" and missing.refused and not missing.ok
        assert missing.reason and missing.name == EXPLORER and missing.item == "a"
        no_item = d.submit("alpha", "t_a1", EXPLORER, item="zz").result(1)
        assert no_item.outcome == "skipped" and "no item" in no_item.reason
        first = d.submit("alpha", "t_a1", EXPLORER, item="a")
        assert not first.done()                                            # a real run is still pending
        again = d.submit("alpha", "t_a1", EXPLORER, item="a").result(1)
        assert again.outcome == "skipped" and "not ready" in again.reason   # it is running
        other = d.submit("alpha", "t_a2", EXPLORER, item="b").result(1)    # the one slot is taken
        assert other.outcome == "deferred" and "no capacity" in other.reason
        with pytest.raises(KeyError):
            d.submit("alpha", "t_a1", "nobody")
    finally:
        runner.release.set()
        d.stop()


def test_submit_does_not_run_an_item_with_another_role(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec()).subscribe(_spec("reviewer"))
    try:
        effect = d.submit("alpha", "t_a1", "reviewer", item="a").result(1)
        assert effect.outcome == "skipped" and "reviewer" in effect.reason
    finally:
        d.stop()


def test_submit_is_denied_when_a_gate_refuses_the_item(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a1")
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, agent_roles={"planner"}).subscribe(_spec())
    try:
        effect = d.submit("alpha", "t_a1", EXPLORER, item="a").result(1)
        assert effect.outcome == "denied" and effect.refused
        assert effect.reason == f"no agent for {EXPLORER}"
        blocked = [r for r in eng.get_blackboard_state("t_a1")["entries"] if r.get("action") == "BLOCKED"]
        assert [b["item"] for b in blocked] == ["a"]                       # the denial blocked the item
    finally:
        d.stop()


def test_submit_is_deferred_while_billing_backs_off(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    try:
        d.throttle.observe(billing_error=True, outcome="error")
        effect = d.submit("alpha", "t_a1", EXPLORER, item="a").result(1)
        assert effect.outcome == "deferred" and effect.reason == "billing backoff"
    finally:
        d.stop()


def test_failed_run_is_an_effect_not_an_exception(home):
    _item_task(_eng(home, "alpha"), "t_a1")

    def boom(*args, **kwargs):
        raise RuntimeError("runner failed")

    d = Scheduler(home, runner=boom, alive=DEAD).subscribe(_spec())
    try:
        effect = d.submit("alpha", "t_a1", EXPLORER, item="a").result(5)
        assert effect.outcome == "error" and not effect.ok
        assert "runner failed" in effect.data["error"]
    finally:
        d.stop()


def test_handler_still_receives_the_result_dict(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    seen = []
    d = Scheduler(home, runner=lambda *a, **k: {"outcome": "ok", "role": EXPLORER}, alive=DEAD)
    d.subscribe(_spec(), seen.append)
    try:
        call = d.submit("alpha", "t_a1", EXPLORER, item="a")
        call.result(5)
        assert seen == [{"outcome": "ok", "role": EXPLORER}]
    finally:
        d.stop()


def test_effect_entries_are_the_messages_written_during_the_run(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a1")

    def runner(home_, project, assignment, spec, **kw):
        started = eng.claim_run(
            assignment.task, spec.name, lambda t, tasks: {"pid": 1, "session_id": "s"},
            timeout=spec.timeout, author=spec.author, cwd=assignment.cwd, validate=kw["validate"],
            model=assignment.model, item=assignment.item)
        eng.report_item(assignment.task, assignment.item, "Done.", roles=ROLES, author=spec.author)
        eng.finish_run(assignment.task, started["id"], "ok")
        return {"ran": True, "outcome": "ok", "role": spec.name, "started": started["id"],
                "cost_usd": 0.25}

    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        effect = d.submit("alpha", "t_a1", EXPLORER, item="a").result(5)
        assert effect.cost_usd == 0.25
        assert [rec["action"] for rec in effect.entries] == ["REPORT"]
        board = eng.get_blackboard_state("t_a1")["entries"]
        assert run_entries(board, effect.run_id) == effect.entries     # rebuildable from the board
        assert run_entries(board, "nope") == ()
    finally:
        d.stop()


def test_gather_keeps_order_and_as_completed_yields_finished_calls(home):
    a, b = AgentCall(("p", "a", None)), AgentCall(("p", "b", None))
    threading.Timer(0.05, lambda: b.set_result(Effect.of(2))).start()
    threading.Timer(0.10, lambda: a.set_result(Effect.of(1))).start()
    assert [e.data["value"] for e in gather([a, b])] == [1, 2]
    c, d_ = AgentCall(("p", "c", None)), AgentCall(("p", "d", None))
    d_.set_result(Effect.of("d"))
    threading.Timer(0.05, lambda: c.set_result(Effect.of("c"))).start()
    assert [f.result().data["value"] for f in as_completed([c, d_], 5)] == ["d", "c"]


# -- admission ------------------------------------------------------------------------------

def test_budget_defers_new_runs_until_the_cap_is_raised(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    runs = []

    def runner(home_, project, assignment, spec, **kw):
        runs.append(assignment.task)
        return {"ran": True, "outcome": "ok", "role": spec.name, "cost_usd": 1.5}

    d = Scheduler(home, runner=runner, alive=DEAD, budget_usd=1.0).subscribe(_spec())
    try:
        assert d.submit("alpha", "t_a1", EXPLORER, item="a").result(5).cost_usd == 1.5
        assert d.spent_usd == 1.5
        deferred = d.submit("alpha", "t_a1", EXPLORER, item="a").result(1)   # cap reached: deferred, not dropped
        assert deferred.outcome == "deferred" and "budget" in deferred.reason
        assert d.submit("alpha", "t_a1", EXPLORER).result(1).outcome == "deferred"   # an ad hoc run too
        d.budget_usd = 10.0
        assert d.submit("alpha", "t_a1", EXPLORER, item="a").result(5).ok
    finally:
        d.stop()
