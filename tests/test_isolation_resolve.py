"""One isolation resolution (t193 gate): the scheduler and the runner both ask ``resolve_isolation``."""
import pytest

from blast.agents import REVIEWER
from blast.core.items import Item
from blast.policy import resolve_isolation
from blast.harness.scheduler import Scheduler
from test_runs import _isolated_run, engine, project_root  # noqa: F401  (fixtures)
from test_scheduler import DEAD, FakeRunner, _eng, _item, _item_task, _spec, _wait, home  # noqa: F401

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


@pytest.mark.unit
@pytest.mark.parametrize("model, sources, history, want", [
    ("codex:m", {}, False, "none"),
    ("codex:m", {"item": "srt"}, False, "srt"),
    ("codex:m", {"role": "srt", "assignment": None}, False, "srt"),
    ("codex:m", {"role": "none"}, False, "none"),
    ("codex:m", {}, True, "srt"),
    ("codex:m", {"item": "none", "role": "srt"}, False, ValueError),
    ("codex:m", {"role": "none", "item": "srt"}, False, ValueError),
    ("codex:m", {"assignment": "none", "role": "srt"}, False, ValueError),
    ("codex:m", {"project": "none"}, True, ValueError),
])
def test_resolution_table(model, sources, history, want):
    if want is ValueError:
        with pytest.raises(ValueError, match=r"none.*srt"):
            resolve_isolation(model, history=history, **sources)
    else:
        assert resolve_isolation(model, history=history, **sources) == want


@pytest.mark.unit
def test_an_explicit_none_survives_the_item_record():
    item = Item("a", "A", REVIEWER, isolation="none")
    assert item.to_fields()["isolation"] == "none"
    assert Item.from_record(item.to_fields()).isolation == "none"
    assert Item.from_record(Item("b", "B", REVIEWER).to_fields()).isolation is None


def _project_role(home, pid, body):
    """The project's own reviewer role file: its isolation declaration (``body`` is YAML lines)."""
    root = home / f"repo-{pid}" / ".blast" / "roles" / "reviewer"
    root.mkdir(parents=True, exist_ok=True)
    (root / "role.yaml").write_text(f"schema: role.blast/v1\nname: reviewer\n{body}")


def test_item_none_beside_a_project_srt_role_is_refused_and_never_reaches_the_runner(home):
    from blast.setup.projects import update_project_settings

    eng = _eng(home, "alpha")
    _item_task(eng, None, _item("review", REVIEWER, isolation="none"))
    update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
    _project_role(home, "alpha", "isolation: srt\n")
    runner = FakeRunner()
    runner.release.set()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(REVIEWER))
    try:
        scheduler.scan()
        assert _wait(lambda: not scheduler.running())
        assert runner.calls == []
    finally:
        scheduler.stop()


def test_runner_and_scheduler_refuse_a_role_none_beside_an_srt_assignment(tmp_path, engine, project_root):
    """The direct assignment asks for srt; the role's explicit none contradicts it."""
    from blast.agents import runner as agent_runner
    from blast.agents.runner import RoleSpec, RunAssignment
    from blast.setup.fleet import builtin_coding_fleet
    from dataclasses import replace
    from fakes import TEST_PROJECT

    role = replace(builtin_coding_fleet().roles[REVIEWER], isolation="none")
    tid = "t44"
    engine.declare_task(tid, title="Review", auto=True)
    engine.add_items(tid, [Item("work", "Review", REVIEWER)], roles=engine.fleet().role_traits(), author="human")
    spec = RoleSpec(name=REVIEWER, author="x", model="codex:m", timeout=30.0,
                    command=lambda ctx: pytest.fail("unexpected launch"))
    engine.pin_task_fleet(tid, replace(engine.fleet(), roles={**engine.fleet().roles, REVIEWER: role}))
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(
        task=tid, cwd=str(project_root.resolve()), work={"kind": "assigned"}, item=None, model="codex:m",
        isolation="srt"), spec)
    assert out["subtype"] == "spawn_failed" and "none" in out["result"] and "srt" in out["result"], out


def test_an_isolated_comment_turn_is_refused_before_launch_with_its_reason(tmp_path, engine, project_root):
    out = _isolated_run(tmp_path, engine, project_root, role=REVIEWER, model="codex:m", item="work",
                        work={"kind": "comment", "entry": {"id": "t44.1"}}, isolation="srt")
    assert out["subtype"] == "spawn_failed" and "comment turn" in out["result"], out


def test_a_contradictory_project_role_stops_a_pinned_task_and_says_why(home):
    """The first run was isolated (the project's role said srt); the role file now says isolation none. The
    single-item start refuses with the reason, and nothing is dispatched."""
    from blast.setup.projects import update_project_settings
    from blast.harness.scheduler import Refusal

    eng = _eng(home, "alpha")
    task = _item_task(eng, None, _item("review", REVIEWER))
    update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
    _project_role(home, "alpha", "isolation: srt\n")
    runner = FakeRunner(outcome="error")
    runner.release.set()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(REVIEWER))
    try:
        assert scheduler.scan() == [("alpha", task)]
        assert _wait(lambda: not scheduler.running())
        _project_role(home, "alpha", "isolation: none\n")
        out = scheduler._submit_item("alpha", task, REVIEWER, "review", str(home / "repo-alpha"))
        assert isinstance(out, Refusal) and out.outcome == "error", out
        assert "cannot load" in out.reason or ("none" in out.reason and "srt" in out.reason), out
        assert len(runner.calls) == 1
    finally:
        scheduler.stop()


def test_a_role_srt_declaration_runs_its_codex_model_isolated(home):
    """The role declares isolation srt; its model is plain codex. The run is isolated, on codex."""
    eng = _eng(home, "alpha")
    _item_task(eng, None, _item("review", REVIEWER))
    _project_role(home, "alpha", "isolation: srt\n")
    runner = FakeRunner()
    runner.release.set()
    spec = _spec(REVIEWER)
    spec.model = "codex:m"
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(spec)
    try:
        scheduler.scan()
        assert _wait(lambda: not scheduler.running())
        assert len(runner.calls) == 1
        assignment = runner.calls[0][-1]
        assert getattr(assignment, "model", None) == "codex:m" and assignment.isolation == "srt", runner.calls
    finally:
        scheduler.stop()
