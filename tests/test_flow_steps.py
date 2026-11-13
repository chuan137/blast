"""Harness and agent steps: both resolve to an Effect and combine with gather."""
import pytest

from blast.harness.calls import gather
from blast.agents import EXPLORER
from blast.harness.scheduler import Scheduler
from blast.core.projects import init_project
from blast.flows import Ctx, agent, harness
from test_scheduler import DEAD, FakeRunner, _eng, _item_task, _spec


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "repo-alpha"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    return tmp_path


def _actions(eng, task):
    return [r["action"] for r in eng.get_blackboard_state(task)["entries"] if r["action"] == "HARNESS_STEP"]


def test_agent_and_harness_steps_gather_together(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a1")
    runner = FakeRunner()
    runner.release.set()
    sched = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    try:
        with Ctx(sched, "alpha", "t_a1") as ctx:
            effects = gather([agent(EXPLORER, item="a")(ctx), agent(EXPLORER)(ctx),   # an item, an ad hoc run
                              harness(lambda c: 41 + 1, name="answer")(ctx)])
        assert [e.outcome for e in effects] == ["ok", "ok", "ok"]
        assert effects[2].data["value"] == 42 and effects[2].name == "answer"
    finally:
        sched.stop()


def test_harness_failure_is_an_error_effect_and_is_recorded(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a1")

    def boom(ctx):
        raise ValueError("nope")

    sched = Scheduler(home, alive=DEAD)
    with Ctx(sched, "alpha", "t_a1") as ctx:
        effect = harness(boom, name="check")(ctx).result(5)
    assert effect.outcome == "error" and "ValueError: nope" in effect.data["error"]
    recs = [r for r in eng.get_blackboard_state("t_a1")["entries"] if r["action"] == "HARNESS_STEP"]
    assert len(recs) == 1 and recs[0]["kind"] == "event"
    assert recs[0]["name"] == "check" and recs[0]["outcome"] == "error"


def test_pure_harness_step_is_not_recorded(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a1")
    with Ctx(Scheduler(home, alive=DEAD), "alpha", "t_a1") as ctx:
        assert harness(lambda c: 1, record=False)(ctx).result(5).ok
    assert _actions(eng, "t_a1") == []


def test_agent_step_not_admitted_says_why(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    sched = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec()).subscribe(_spec("reviewer"))
    try:
        with Ctx(sched, "alpha", "t_a1") as ctx:
            effect = agent("reviewer", item="a")(ctx).result(5)   # item a is the explorer's
        assert effect.outcome == "skipped" and not effect.ok and effect.refused
        assert "reviewer" in effect.reason
    finally:
        sched.stop()
