"""Planner-declared test steps freeze their red tests before implementation."""
import json
import subprocess

import pytest

from blast.agents.prompting import frozen_lines, item_work
from blast.core import gittree
from blast.core.items import (
    Item, ItemRejected, RoleTraits, fold, idle, item_state, items_of, ready,
)
from blast.harness.handlers import Wake
from coding_roles import reconcile_idle, reconcile_stops
from fakes import FakeEmbedder, bound_engine

ROLES = {"implementer": RoleTraits(writes=True), "tester": RoleTraits(writes=True, freeze_diff=True), "reviewer": RoleTraits(),
         "human": RoleTraits(), "planner": RoleTraits(directs="planned")}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path / "home"), embedder=FakeEmbedder())
    e.declare_task(None, title="Tester", auto=True)
    return e


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    (d / "a.txt").write_text("0\n")
    return d


def t(e):
    return e.get_blackboard_state("t1")


def fit(e, key):
    return fold(t(e)["entries"] + t(e)["patches"])[key]


def plan(e):
    from tests.test_flow_review import seq, step
    e.add_items("t1", [Item("plan", "Plan", "planner")], roles=ROLES, from_handler=True)
    e.report_item("t1", "plan", "Plan", roles=ROLES, flow=seq(
        {**step("red", "tester"), "input_prompt": "Cap at 10. The 11th call raises."},
        step("impl", "implementer")))


def ready_keys(e):
    return [i.key for i in ready(t(e), director_roles=("planner",))]


def run_tester(e, repo, exit_code, form, write_test=True):
    """The tester's run of ``red``: it adds a test file, has a tests ref of ``exit_code``, reports."""
    key = "red"
    base = gittree.tree(str(repo))
    run = e.start_run("t1", "tester", lambda *_: {"session_id": "s-t", "work": {"kind": "item"},
                                                  **({"base_tree": base} if base else {})},
                      timeout=60, item=key, cwd=str(repo))
    if write_test:
        (repo / "test_cap.py").write_text("def test_cap():\n    assert False\n")
    ref = e.resolve_ref_path("refs/t1/impl_tdd.tests.json")
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(json.dumps({"cmd": "pytest", "exit_code": exit_code}))
    form = {"tests": "pytest: 1 failed\ntests: refs/t1/impl_tdd.tests.json", "red_reason": "cap is missing",
            "criteria": "clear", **form}
    try:
        return e.report_item("t1", key, "tests written", roles=ROLES, form=form)
    finally:
        git = {"files": [{"path": "test_cap.py"}], "diff_ref": "refs/t1/impl_tdd.diff", "added": 2, "deleted": 0}
        e.finish_run("t1", run["id"], "ok", data={"git": git} if write_test else None)


def test_implementer_waits_for_its_tester_and_starts_after_it_passes(engine, repo):
    plan(engine)
    helper = items_of(t(engine)["entries"])["red"]
    # t195 realignment: items dispatched by a planner flow now have parent=planner_key
    assert (helper.role, helper.parent) == ("tester", "plan")
    assert item_state(t(engine), "impl") == "staged" and fit(engine, "impl")["turns"] == 0
    assert ready_keys(engine) == ["red"]
    assert [a for a in item_work(helper, t(engine))["after"]] == []
    assert helper.input_prompt == "Cap at 10. The 11th call raises."
    rid = run_tester(engine, repo, 1, {})
    assert ready_keys(engine) == ["impl"]
    work = item_work(items_of(t(engine)["entries"])["impl"], t(engine))
    (before,) = work["before"]
    assert before["item"] == "red" and before["report"] == rid and before["files"] == ["test_cap.py"]
    text = "\n".join(frozen_lines(work["before"]))
    assert "frozen" in text and "test_cap.py" in text


def test_the_first_prompt_of_the_implementer_carries_the_testers_report(engine, repo, tmp_path):
    from blast.agents import runner as agent_runner
    from blast.agents.prompting import worker_prompt
    from blast.agents.runner import RoleSpec, RunAssignment
    from fakes import TEST_PROJECT
    plan(engine)
    run_tester(engine, repo, 1, {})
    seen = []

    def command(ctx):
        seen.append(worker_prompt(ctx))
        return ["true"]

    work = item_work(items_of(t(engine)["entries"])["impl"], t(engine))
    out = agent_runner.run(tmp_path / "home", TEST_PROJECT, RunAssignment(task="t1", cwd=str(repo), work=work, item="impl"),
                           RoleSpec(name="implementer", author="claude-implementer", command=command, timeout=60),
                           popen=lambda *a, **kw: subprocess.Popen(["echo", "{}"], **kw))
    assert out["outcome"] == "ok" and "<frozen_files>" in seen[0] and "test_cap.py" in seen[0]
    assert "`red` REPORT" in seen[0] and "`blast bb ref refs/t1/red.report.md`" in seen[0]
    assert "tests written" in seen[0] and "cap is missing" not in seen[0]
    from blast import BlastEngine
    report = BlastEngine(str(tmp_path / "home"), project=TEST_PROJECT).refs_dir("t1") / "red.report.md"
    assert "cap is missing" in report.read_text()


def test_unclear_criteria_stop_the_branch_and_wake_the_planner_once(engine, repo):
    plan(engine)
    engine.add_items("t1", [Item("other", "Other", "implementer")], roles=ROLES)
    run_tester(engine, repo, 1, {"criteria": "unclear"}, write_test=False)
    assert item_state(t(engine), "red") == "blocked" and fit(engine, "impl")["turns"] == 0
    assert "impl" not in ready_keys(engine)
    stop = reconcile_stops(t(engine))
    assert stop is not None and stop.why["stops"] == [{"key": "red", "kind": "blocked"}]
    assert engine.wake_director("t1", "planner", stop.why) is not None
    assert engine.wake_director("t1", "planner", stop.why) is None


def test_an_implementer_starts_without_a_tester_unless_enabled(engine):
    engine.add_items("t1", [Item("impl", "Implement", "implementer", next="done")], roles=ROLES)
    assert "red" not in items_of(t(engine)["entries"])
    assert item_state(t(engine), "impl") == "ready" and ready_keys(engine) == ["impl"]


def test_a_report_whose_tests_all_pass_is_refused_unless_the_criteria_are_unclear(engine, repo):
    plan(engine)
    with pytest.raises(ItemRejected, match="nothing is red"):
        run_tester(engine, repo, 0, {})
    assert item_state(t(engine), "impl") == "staged"
    run_tester(engine, repo, 0, {"criteria": "unclear"}, write_test=False)
    assert item_state(t(engine), "red") == "blocked"


@pytest.mark.parametrize("form, expected", [({}, "reviewer"), ({"review": None}, None)])
def test_review_role_default_and_override_survive_snapshot(legacy_coding_fleet, form, expected):
    from blast.core.delegation import field_role
    from blast.setup.fleet import fleet_from_snapshot, make_fleet_snapshot
    from blast.core.forms import prefill_schema

    fleet, _ = fleet_from_snapshot(make_fleet_snapshot(legacy_coding_fleet))
    fields = prefill_schema(fleet.templates()["implementer"].fields, form)
    review = next(f for f in fields if f.name == "review")
    assert review.default == "reviewer" and review.when == "has_diff"
    assert field_role(review) == expected
