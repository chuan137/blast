"""The tester (t112 part C2): an implementer's ``tdd`` role field (phase: before, on_halt: stop) delegates
``<scope>/tdd`` before its first run; the tester's tests must be red; unclear criteria stop the branch."""
import json
import subprocess

import pytest

from blast.agents.prompting import frozen_lines, item_work
from blast.core import gittree
from blast.core.items import (
    Item, ItemRejected, RoleTraits, fold, idle, item_state, items_of, ready,
)
from blast.harness.handlers import Wake
from coding_roles import on_idle, on_route_stop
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


def add(e, *items):
    e.add_items("t1", list(items), roles=ROLES)


def impl(key="impl", **kw):
    return Item(key=key, title=f"do {key}", role="implementer", goal="cap at 10",
                constraints=("11th call raises",), **kw)


def ready_keys(e):
    return [i.key for i in ready(t(e), director_roles=("planner",))]


def run_tester(e, repo, exit_code, form, write_test=True):
    """The tester's run of ``impl/tdd``: it adds a test file, has a tests ref of ``exit_code``, reports."""
    key = "impl/tdd"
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
    add(engine, impl(form={"tdd": "tester"}, next="done"))
    helper = items_of(t(engine)["entries"])["impl/tdd"]
    assert (helper.role, helper.parent) == ("tester", "impl")
    assert item_state(t(engine), "impl") == "waiting" and fit(engine, "impl")["turns"] == 0
    assert ready_keys(engine) == ["impl/tdd"]
    assert [a for a in item_work(helper, t(engine))["after"]] == []
    assert helper.input_prompt == "do impl\n\ncap at 10\n\n- 11th call raises"
    rid = run_tester(engine, repo, 1, {})
    assert ready_keys(engine) == ["impl"]
    work = item_work(items_of(t(engine)["entries"])["impl"], t(engine))
    (before,) = work["before"]
    assert before["item"] == "impl/tdd" and before["report"] == rid and before["files"] == ["test_cap.py"]
    text = "\n".join(frozen_lines(work["before"]))
    assert "frozen" in text and "test_cap.py" in text


def test_the_first_prompt_of_the_implementer_carries_the_testers_report(engine, repo, tmp_path):
    from blast.agents import runner as agent_runner
    from blast.agents.prompting import worker_prompt
    from blast.agents.runner import RoleSpec, RunAssignment
    from fakes import TEST_PROJECT
    add(engine, impl(form={"tdd": "tester"}, next="done"))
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
    assert "`impl/tdd` REPORT" in seen[0] and "`blast bb ref refs/t1/impl+tdd.report.md`" in seen[0]
    assert "tests written" in seen[0] and "cap is missing" not in seen[0]
    from blast import BlastEngine
    report = BlastEngine(str(tmp_path / "home"), project=TEST_PROJECT).refs_dir("t1") / "impl+tdd.report.md"
    assert "cap is missing" in report.read_text()


def test_unclear_criteria_stop_the_branch_and_wake_the_planner_once(engine, repo):
    add(engine, impl(form={"tdd": "tester"}, next="done"),
        impl("other", form={"tdd": "tester"}, next="done"))
    run_tester(engine, repo, 1, {"criteria": "unclear"}, write_test=False)
    assert item_state(t(engine), "impl") == "blocked" and fit(engine, "impl")["turns"] == 0
    assert "impl" not in ready_keys(engine)
    stop = on_route_stop(t(engine))
    assert stop is not None and stop.why["stops"] == [{"key": "impl", "kind": "blocked"}]
    assert engine.wake_director("t1", "planner", stop.why) is not None
    assert engine.wake_director("t1", "planner", stop.why) is None


@pytest.mark.parametrize("form", [None, {"tdd": None}])
def test_an_implementer_starts_without_a_tester_unless_enabled(engine, form):
    add(engine, impl(form=form, next="done"))
    assert "impl/tdd" not in items_of(t(engine)["entries"])
    assert item_state(t(engine), "impl") == "ready" and ready_keys(engine) == ["impl"]


def test_a_report_whose_tests_all_pass_is_refused_unless_the_criteria_are_unclear(engine, repo):
    add(engine, impl(form={"tdd": "tester"}, next="done"))
    with pytest.raises(ItemRejected, match="nothing is red"):
        run_tester(engine, repo, 0, {})
    assert item_state(t(engine), "impl") == "waiting"
    run_tester(engine, repo, 0, {"criteria": "unclear"}, write_test=False)
    assert item_state(t(engine), "impl") == "blocked"


@pytest.mark.parametrize("form, expected", [({}, "reviewer"), ({"review": None}, None)])
def test_review_role_default_and_override_survive_snapshot(legacy_coding_fleet, form, expected):
    from blast.core.delegation import field_role
    from blast.core.fleet import fleet_from_snapshot, make_fleet_snapshot
    from blast.core.forms import prefill_schema

    fleet, _ = fleet_from_snapshot(make_fleet_snapshot(legacy_coding_fleet))
    fields = prefill_schema(fleet.templates()["implementer"].fields, form)
    review = next(f for f in fields if f.name == "review")
    assert review.default == "reviewer" and review.when == "has_diff"
    assert field_role(review) == expected
