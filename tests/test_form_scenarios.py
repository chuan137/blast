"""The four scenarios of docs/design/work-item-forms.md section 5, end to end: a scheduler runs scripted
fake agents that talk to the board only through the `blast bb` CLI (yield, ask, report --field)."""
import io
import json
import os
import threading

import pytest

from blast.agents import CHAIR, DISCUSSANT, EXPLORER, IMPLEMENTER, PLANNER, REVIEWER
from blast.core import BlastEngine
from blast.core.items import Item, RoleTraits, folded, item_state
from blast.cli import main
from blast.harness.scheduler import Scheduler
from blast.core.projects import init_project
from fakes import FakeEmbedder, bound_engine
from test_scheduler import FakeRunner, _actions, _spec, _wait

ROLES = {EXPLORER: RoleTraits(), IMPLEMENTER: RoleTraits(writes=True), REVIEWER: RoleTraits(), CHAIR: RoleTraits(),
         DISCUSSANT: RoleTraits(), PLANNER: RoleTraits(directs="planned"), "human": RoleTraits()}
CLI_LOCK = threading.Lock()


@pytest.fixture(autouse=True)
def healthy_server(monkeypatch):
    monkeypatch.setattr("blast.cli.views._server_problem", lambda: None)


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "repo-alpha"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    return tmp_path


@pytest.fixture
def eng(home):
    e = bound_engine(str(home), embedder=FakeEmbedder(), project="alpha")
    e.declare_task(None, title="Scenario", auto=True)
    return e


def bb(home, *argv, item=None, author="agent"):
    """One `blast bb` command as an agent run of ``item`` (or, without it, as a person)."""
    with CLI_LOCK:
        old = {k: os.environ.get(k) for k in ("BLAST_ITEM", "BLAST_TASK", "BLAST_TURN", "BLAST_AUTHOR")}
        os.environ.pop("BLAST_TURN", None)
        os.environ["BLAST_TASK"], os.environ["BLAST_AUTHOR"] = "t1", author
        if item:
            os.environ["BLAST_ITEM"] = item
        else:
            os.environ.pop("BLAST_ITEM", None)
        try:
            code = main(["bb", *argv], engine=BlastEngine(str(home), project="alpha"))
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    assert code in (0, None), f"blast bb {' '.join(argv)} -> {code}"


def run(home, eng, script, specs, done, timeout=8.0):
    runner = FakeRunner(before_run=lambda h, p, a, s: script(a, s))
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=lambda pid: True)
    for s in specs:
        d.subscribe(s)
    try:
        ok = _wait(lambda: (d.scan() or True) and done(), timeout)
        for _ in range(3):
            d.scan()
    finally:
        d.stop()
    assert ok, [(c[4].item, dict(c[4].work).get("yielded")) for c in runner.calls]
    return runner


def _specs(*names):
    return [_spec(n, max_running=1, max_per_cwd=1) for n in names]


def test_test_statistics_and_details_round_trip_without_becoming_required(home, eng):
    role = IMPLEMENTER
    eng.add_items("t1", [Item("checked", "Check final code", role, template=role)], roles=ROLES, author="human")
    values = {"tests": "pytest -q: 8 passed, 0 failed; checks final code.",
              "test_stats": "8 passed, 0 failed"}
    args = [arg for name, value in values.items() for arg in ("--field", f"{name}={value}")]
    bb(home, "report", "--summary", "Final code checked.", *args, item="checked")
    t = eng.get_blackboard_state("t1")
    values = {"lang": "en", "output_lang": "en", **values}
    assert folded(t)["checked"]["form_values"] == values
    report = next(e for e in t["entries"] if e["action"] == "REPORT")
    assert report["form"] == values
    eng.add_items("t1", [Item("legacy", "Report without statistics", role, template=role)], roles=ROLES, author="human")
    legacy = {"tests": "Not run: environment unavailable."}
    args = [arg for name, value in legacy.items() for arg in ("--field", f"{name}={value}")]
    bb(home, "report", "--summary", "Recorded available evidence.", *args, item="legacy")
    assert folded(eng.get_blackboard_state("t1"))["legacy"]["form_values"] == {"lang": "en", "output_lang": "en", **legacy}


def test_scenario_1_a_review_yields_a_recheck_and_passes_on_resume_which_activates_merge(home, eng):
    eng.add_items("t1", [
        Item("implement", "Implement", IMPLEMENTER, next="review", template="implementer"),
        Item("review", "Review", REVIEWER, template="reviewer", staged=True,
             next={"pass": "merge", "fail": None}),
        Item("merge", "Merge", EXPLORER, staged=True, next="done")], roles=ROLES, author="human")
    seen = []

    def script(a, s):
        k = a.item
        if k == "implement":
            bb(home, "report", "--summary", "Built it.", "--field", "tests=pytest: 1 passed", item=k)
        elif k == "review" and a.work.get("yielded") is None:
            # reviewer yields to human (a valid target per yields_to rule; not another worker)
            bb(home, "yield", "--items", json.dumps([{"key": "recheck", "title": "Check the race",
                                                     "role": "human"}]), item=k)
        elif k == "review":
            seen.append(dict(a.work["yielded"]))
            bb(home, "report", "--summary", "Fixed and rechecked.", "--field", "verdict=pass", item=k)
        elif k == "merge":
            bb(home, "report", "--summary", "Merged.", "--field", "findings=merged cleanly", item=k)

    runner = FakeRunner(before_run=lambda h, p, a, s: script(a, s))
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=lambda pid: True)
    for s in _specs(IMPLEMENTER, REVIEWER, EXPLORER):
        d.subscribe(s)
    try:
        # run until "recheck" (a human question) appears and "review" is waiting
        assert _wait(lambda: (d.scan() or True) and
                     folded(eng.get_blackboard_state("t1")).get("recheck", {}).get("role") == "human" and
                     item_state(eng.get_blackboard_state("t1"), "review") == "waiting")
        # a person answers the human question card
        bb(home, "report", "--item", "recheck", "--summary", "Cache is locked.")
        # wait for the scenario to complete
        assert _wait(lambda: (d.scan() or True) and
                     item_state(eng.get_blackboard_state("t1"), "merge") == "done", timeout=8.0)
        for _ in range(3):
            d.scan()
    finally:
        d.stop()

    assert list(seen[0]) == ["recheck"]
    got = seen[0]["recheck"]
    assert (dict(got["summary"])["title"], list(got["refs"]), dict(got["form"])) == ("Cache is locked.", [], {})
    t = eng.get_blackboard_state("t1")
    assert [folded(t)["review"][f] for f in ("attempts", "yields")] == [1, 1]  # the resume cost no attempt
    assert folded(t)["review"]["form_values"]["verdict"] == "pass"


def test_scenario_1_a_fail_verdict_with_a_mapping_to_nothing_drops_the_staged_merge(home, eng):
    eng.add_items("t1", [
        Item("review", "Review", REVIEWER, template="reviewer", next={"pass": "merge", "fail": None}),
        Item("merge", "Merge", EXPLORER, staged=True, next="done")], roles=ROLES, author="human")
    bb(home, "report", "--summary", "Misses a lock.", "--field", "verdict=fail", "--field", "findings=no lock",
       item="review")
    t = eng.get_blackboard_state("t1")
    assert item_state(t, "review") == "done" and item_state(t, "merge") == "dropped"


def test_scenario_2_the_pr_is_merged_by_a_person_on_a_human_card(home, eng):
    pr_form = {"fields": [{"name": "pr", "type": "ref", "kind": "pr", "required": True}]}
    card = {"fields": [{"name": "merged", "type": "choice", "options": ["yes", "no"], "fill": "input",
                        "required": True, "core": True}]}
    eng.add_items("t1", [
        Item("implement", "Implement", IMPLEMENTER, next="merge-pr", form=pr_form),
        Item("merge-pr", "Merge the PR on GitHub", "human", staged=True, form=card,
             next={"yes": "done", "no": None})], roles=ROLES, author="human")

    def script(a, s):
        bb(home, "report", "--summary", "PR is up.", "--field", "pr=https://example.com/pull/7", item=a.item)

    run(home, eng, script, _specs(IMPLEMENTER), lambda: item_state(eng.get_blackboard_state("t1"), "implement") == "done")
    assert item_state(eng.get_blackboard_state("t1"), "merge-pr") == "waiting"   # activated, waits for a person
    bb(home, "report", "--item", "merge-pr", "--summary", "Merged on GitHub.", "--field", "merged=yes")
    assert folded(t := eng.get_blackboard_state("t1"))["merge-pr"]["form_values"] == {"merged": "yes"}
    t = eng.get_blackboard_state("t1")
    assert item_state(t, "merge-pr") == "done"
    assert folded(t)["merge-pr"]["form_values"]["merged"] == "yes"


def test_scenario_3_a_stuck_item_asks_a_person_and_resumes_in_its_session_with_the_answer(home, eng):
    eng.add_items("t1", [Item("work", "Pick a port", EXPLORER, next="done", max_attempts=1)], roles=ROLES, author="human")
    got = []

    def script(a, s):
        if a.item == "work" and a.work.get("yielded") is None:
            bb(home, "ask", "Which port should the proxy use?", item="work")
        elif a.item == "work":
            got.append(dict(a.work["yielded"]))
            bb(home, "report", "--summary", "Used the person's port.", "--field", "findings=port 8443", item="work")

    runner = FakeRunner(before_run=lambda h, p, a, s: script(a, s))
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=lambda pid: True).subscribe(
        _spec(EXPLORER, max_running=1, max_per_cwd=1)
    )
    try:
        assert _wait(lambda: (d.scan() or True) and any(e.get("role") == "human" for e in
                                                        eng.get_blackboard_state("t1")["entries"]
                                                        if e.get("action") == "ITEM")
                     and item_state(eng.get_blackboard_state("t1"), "work") == "waiting")
        t = eng.get_blackboard_state("t1")
        [q] = [k for k, v in folded(t).items() if v.get("role") == "human"]
        assert item_state(t, "work") == "waiting"
        bb(home, "report", "--item", q, "--summary", "9443")
        assert _wait(lambda: (d.scan() or True) and item_state(eng.get_blackboard_state("t1"), "work") == "done")
    finally:
        d.stop()
    ans = list(got[0].values())[0]
    assert (dict(ans["summary"])["title"], list(ans["refs"]), dict(ans["form"])) == ("9443", [], {})
    w = folded(eng.get_blackboard_state("t1"))["work"]
    assert w["attempts"] == 1 and w["yields"] == 1 and not _actions(eng, "t1", "BLOCKED")


def test_scenario_4_a_chair_asks_humans_and_reports_the_decision(home, eng):
    # Formerly: chair yields discussant children. Now chair.yields_to = (planner, human) per the
    # worker-must-not-yield-worker rule; chair uses human question cards to gather input instead.
    eng.add_items("t1", [Item("meet", "Pick a storage layer", CHAIR, next="done", template="chair")],
                  roles=ROLES, author="human")
    seen = []

    def script(a, s):
        k = a.item
        if k == "meet" and a.work.get("yielded") is None:
            # chair yields human question cards (the only valid worker target besides planner)
            kids = [{"key": f"meet-{n}", "title": f"Vote for {n}?", "role": "human"}
                    for n in ("sqlite", "files")]
            bb(home, "yield", "--items", json.dumps(kids), "--summary", "round 1", item=k)
        elif k == "meet":
            seen.append(a.work["yielded"])
            bb(home, "report", "--summary", "Files win.", "--field", "decision=files", "--field",
               "rationale=simple", "--field", "dissent=sqlite for scale", item=k)

    runner = FakeRunner(before_run=lambda h, p, a, s: script(a, s))
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=lambda pid: True)
    for s in _specs(CHAIR):
        d.subscribe(s)
    try:
        # run until both human question cards are created and "meet" is waiting
        assert _wait(lambda: (d.scan() or True) and
                     all(folded(eng.get_blackboard_state("t1")).get(f"meet-{n}", {}).get("role") == "human"
                         for n in ("sqlite", "files")) and
                     item_state(eng.get_blackboard_state("t1"), "meet") == "waiting", timeout=8.0)
        # persons answer both question cards
        bb(home, "report", "--item", "meet-sqlite", "--summary", "sqlite is simpler")
        bb(home, "report", "--item", "meet-files", "--summary", "files are faster")
        # wait for the scenario to complete
        assert _wait(lambda: (d.scan() or True) and
                     item_state(eng.get_blackboard_state("t1"), "meet") == "done", timeout=8.0)
        for _ in range(3):
            d.scan()
    finally:
        d.stop()

    assert sorted(seen[0]) == ["meet-files", "meet-sqlite"]
    assert seen[0]["meet-files"]["summary"]["title"] == "files are faster"
    assert seen[0]["meet-files"]["form"] == {}
    f = folded(eng.get_blackboard_state("t1"))["meet"]
    assert f["form_values"]["decision"] == "files" and f["attempts"] == 1
