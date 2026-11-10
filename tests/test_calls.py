"""Agent calls: submit() returns a Future[Effect]; effects come from the board."""
import threading

import pytest

from blast.agents.calls import AgentCall, Effect, as_completed, gather, run_entries
from blast.agents.policy import EXPLORER
from blast.agents.scheduler import Scheduler
from blast.core.projects import init_project
from test_scheduler import DEAD, FakeRunner, _eng, _plan_task, _spec


@pytest.fixture
def home(tmp_path):
    for pid in ("alpha", "beta"):
        root = tmp_path / f"repo-{pid}"
        root.mkdir()
        init_project(tmp_path, pid, roots=[str(root)])
    return tmp_path


def test_submit_returns_a_call_that_resolves_to_an_effect(home):
    _plan_task(_eng(home, "alpha"), "t_a1")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    call = d.submit("alpha", "t_a1", EXPLORER)
    try:
        assert isinstance(call, AgentCall) and not call.done()
        assert call.key == ("alpha", "t_a1", "a")
        runner.release.set()
        effect = call.result(5)
        assert isinstance(effect, Effect) and effect.ok and effect.outcome == "ok"
        assert effect.name == EXPLORER
    finally:
        runner.release.set()
        d.stop()


def test_submit_returns_none_without_policy_intent_or_capacity(home):
    _plan_task(_eng(home, "alpha"), "t_a1")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert d.submit("alpha", "missing-task", EXPLORER) is None   # nothing to run
        first = d.submit("alpha", "t_a1", EXPLORER)
        assert first is not None
        assert d.submit("alpha", "t_a1", EXPLORER) is None           # slot reserved / already active
        with pytest.raises(KeyError):
            d.submit("alpha", "t_a1", "nobody")
    finally:
        runner.release.set()
        d.stop()


def test_submit_does_not_run_a_role_policy_did_not_choose(home):
    _plan_task(_eng(home, "alpha"), "t_a1", role=EXPLORER)
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec()).subscribe(_spec("reviewer"))
    try:
        assert d.submit("alpha", "t_a1", "reviewer") is None
    finally:
        d.stop()


def test_failed_run_is_an_effect_not_an_exception(home):
    _plan_task(_eng(home, "alpha"), "t_a1")

    def boom(*args, **kwargs):
        raise RuntimeError("runner failed")

    d = Scheduler(home, runner=boom, alive=DEAD).subscribe(_spec())
    try:
        effect = d.submit("alpha", "t_a1", EXPLORER).result(5)
        assert effect.outcome == "error" and not effect.ok
        assert "runner failed" in effect.data["error"]
    finally:
        d.stop()


def test_handler_still_receives_the_result_dict(home):
    _plan_task(_eng(home, "alpha"), "t_a1")
    seen = []
    d = Scheduler(home, runner=lambda *a, **k: {"outcome": "ok", "role": EXPLORER}, alive=DEAD)
    d.subscribe(_spec(), seen.append)
    try:
        call = d.submit("alpha", "t_a1", EXPLORER)
        call.result(5)
        assert seen == [{"outcome": "ok", "role": EXPLORER}]
    finally:
        d.stop()


def test_effect_entries_are_the_messages_written_during_the_run(home):
    eng = _eng(home, "alpha")
    _plan_task(eng, "t_a1")

    def runner(home_, project, assignment, spec, **kw):
        started = eng.claim_run(
            assignment.task, spec.name, lambda t, tasks: {"pid": 1, "session_id": "s"},
            timeout=spec.timeout, author=spec.author, cwd=assignment.cwd, validate=kw["validate"],
            plan_id=assignment.plan_id, step_id=assignment.step_id,
            stage_id=assignment.work.get("stage"), stage_index=assignment.work.get("stage_index"),
            model=assignment.model, step_author=spec.author)
        eng.report_step(assignment.task, assignment.step_id, "Done.", refs=["refs/note.md"],
                        author=spec.author)
        eng.finish_run(assignment.task, started["id"], "ok")
        return {"ran": True, "outcome": "ok", "role": spec.name, "started": started["id"],
                "cost_usd": 0.25}

    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        effect = d.submit("alpha", "t_a1", EXPLORER).result(5)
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
    _plan_task(_eng(home, "alpha"), "t_a1")
    runs = []

    def runner(home_, project, assignment, spec, **kw):
        runs.append(assignment.task)
        return {"ran": True, "outcome": "ok", "role": spec.name, "cost_usd": 1.5}

    d = Scheduler(home, runner=runner, alive=DEAD, budget_usd=1.0).subscribe(_spec())
    try:
        assert d.submit("alpha", "t_a1", EXPLORER).result(5).cost_usd == 1.5
        assert d.spent_usd == 1.5
        assert d.submit("alpha", "t_a1", EXPLORER) is None   # cap reached: deferred, not dropped
        d.budget_usd = 10.0
        assert d.submit("alpha", "t_a1", EXPLORER) is not None
    finally:
        d.stop()
