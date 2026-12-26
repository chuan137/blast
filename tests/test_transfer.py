"""One real delegated item from review through re-dispatch and replay."""
import pytest

from blast.cli.comm import item_preview
from blast.core.items import Item, ItemRejected, items_of
from blast.core.items.view import item_work
from blast.core.transfer import project
from blast.harness.hooks import item_owed
from policy_helpers import run_policy
from test_role_fields import (FAIL, PASS, ROLES, Run, add, change, engine, impl, reconcile_idle,
                              repo, review, t)

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


def work(engine, key):
    task = t(engine)
    return item_work(items_of(task["entries"])[key], task)


def test_one_card_retry_and_review(engine, repo, legacy_coding_fleet):
    engine.pin_task_fleet("t1", legacy_coding_fleet)
    add(engine, Item("impl", "Fix refresh", "implementer", next="done"))
    reports = []
    for n in range(2):
        change(engine, "impl", repo, str(n + 1))
        assert project(t(engine))["impl"]["owner"] == "reviewer"
        reports.append(review(engine, "impl/review", repo, FAIL))
        card = work(engine, "impl")["transfer"]
        assert [r["id"] for r in card["open"]] == reports[::-1]
    assert engine.wake_director("t1", "planner", reconcile_idle(t(engine)).why)
    planner = next(k for k in project(t(engine)) if k.startswith("planner@"))
    assert project(t(engine))["impl"]["recipient"] == planner
    assert work(engine, planner)["transfer"]["open"][0]["id"] == reports[-1]
    ref = "refs/t1/proof.txt"
    engine.refs_dir("t1").mkdir(exist_ok=True)
    (engine.refs_dir("t1") / "proof.txt").write_text("reproduction")
    def dispatch(**kwargs):
        return engine.report_item("t1", planner, "Only fix refresh", roles=ROLES,
                                  retry=["impl"], **kwargs)
    with pytest.raises(ItemRejected, match="pin"):
        dispatch(pins=["refs/t2/proof.txt"])
    with pytest.raises(ItemRejected, match="defer"):
        dispatch(deferred=["t1.999"])
    decision = dispatch(pins=[ref, ref], deferred=[reports[0]])
    card = work(engine, "impl")["transfer"]
    assert card["pins"] == [ref]
    assert card["ruling_id"] == decision
    assert card["dispositions"][reports[0]] == "deferred"
    assert project(t(engine))[planner]["scopes"] == ["impl"]
    preview = item_preview(engine, "t1", "impl")
    text = preview["preview"]
    assert preview["item"] == "impl" and text.count("Only fix refresh") == 1
    assert text.index("<assignment ") < text.index("<ruling ") < text.index("<materials ")
    assert f'<ruling source="{decision}"' in text and '<materials scope="impl">' in text
    materials = text[text.index("<materials "):text.index("</materials>")]
    assert reports[-1] in materials and "<ruling " not in materials
    assert "reproduction" in preview["preview"]
    change(engine, "impl", repo, "fixed")
    again = work(engine, "impl/review")["transfer"]
    assert again["ruling_id"] == decision and again["pins"] == []
    assert [r["id"] for r in again["open"]] == [reports[-1]]
    preview = item_preview(engine, "t1", "impl")
    assert preview["item"] == "impl/review"
    assert "Only fix refresh" in preview["preview"] and "Pinned" not in preview["preview"]
    review(engine, "impl/review", repo, PASS)
    card = project(t(engine))["impl"]
    assert not card["open"]
    assert card["dispositions"][reports[-1]] == "verified"
    assert card["dispositions"][reports[0]] == "deferred"


@pytest.mark.parametrize("blocked", [True, False])
def test_superseded_review_only_enters_history(engine, repo, blocked):
    add(engine, impl("impl", next="done"))
    change(engine, "impl", repo, "changed")
    run = Run(engine, "impl/review", repo)
    assert run.run["ruling_id"] is None
    newer = engine.reply_task("t1", "Use updated acceptance criteria", item="impl/review", open=False)
    assert project(t(engine))["impl"]["ruling_id"] == newer
    if blocked:
        result = engine.block_item("t1", "impl/review", "tests unavailable")
    else:
        result = engine.report_item("t1", "impl/review", "review done", roles=ROLES, form=FAIL)
    assert item_owed(t(engine), "t1", "impl/review") is None
    engine.finish_run("t1", run.run["id"], "ok")
    task = t(engine)
    entry = next(r for r in task["entries"] if r["id"] == result)
    assert entry["action"] == "STALE_REPORT"
    assert entry["blocked"] if blocked else entry["form"]["findings"] == "bug"
    assert not project(task)["impl"]["open"]
    assert not any(p.get("cause") == result for p in task["patches"])
    current = Run(engine, "impl/review", repo)
    assert current.run["ruling_id"] == newer
    assert item_owed(t(engine), "t1", "impl/review")
    current.report(PASS)
    assert project(t(engine))["impl"]["owner"] is None


def test_verify_one_issue_while_raising_another(engine, repo):
    add(engine, impl("impl", next="done"))
    change(engine, "impl", repo, "1")
    first = review(engine, "impl/review", repo, FAIL)
    change(engine, "impl", repo, "2")
    run = Run(engine, "impl/review", repo)
    with pytest.raises(ItemRejected, match="verified"):
        engine.report_item("t1", "impl/review", "second", roles=ROLES, form=FAIL, verified=["t1.999"])
    second = engine.report_item("t1", "impl/review", "second", roles=ROLES, form=FAIL, verified=[first])
    engine.finish_run("t1", run.run["id"], "ok")
    card = project(t(engine))["impl"]
    assert card["dispositions"] == {first: "verified", second: "still_open"}
    assert [r["id"] for r in card["open"]] == [second]


@pytest.mark.parametrize("stale", [False, True])
def test_review_gateway_verified_and_single_submission(engine, repo, monkeypatch, capsys, stale):
    from blast.agents.gateway import call_gateway, run_gateway
    from blast.cli import main
    from blast.core import gittree
    from blast.policy import PermissionSnapshot

    add(engine, impl("impl", next="done"))
    prior = []
    for n in (1, 2):
        change(engine, "impl", repo, str(n))
        prior.append(review(engine, "impl/review", repo, FAIL))
    change(engine, "impl", repo, "3")
    key = "impl/review"
    policy = run_policy(engine.fleet().roles["reviewer"]).snapshot()
    start = engine.start_run("t1", "reviewer", lambda *_: {
        "sandbox_policy": policy, "base_tree": gittree.tree(str(repo)), "session_id": "review",
    }, timeout=60, item=key, cwd=str(repo))
    sid = start["id"]
    if stale:
        engine.reply_task("t1", "Updated scope", item=key, open=False)
    with run_gateway(engine, "t1", sid) as env:
        for name, value in dict(env, BLAST_PROJECT=engine.project_id, BLAST_TASK="t1",
                                BLAST_RUN_ID=sid, BLAST_ITEM=key).items():
            monkeypatch.setenv(name, value)
        raw = dict(project=engine.project_id, task="t1", run=sid, item=key, op="report", form={})
        for malformed in (prior[0], [1], {}):
            with pytest.raises(ValueError, match="invalid report payload"):
                call_gateway(env, dict(raw, verified=malformed))
        with pytest.raises(ValueError, match="--blocked"):
            call_gateway(env, dict(raw, verified=prior, blocked="unavailable"))
        assert main(["bb", "report", "--blocked", "unavailable", "--verified", prior[0]]) == 3
        cmd = ["bb", "report", "--summary", "New finding", "--field", "verdict=fail",
               "--field", "findings=another bug", "--field", "output_lang=en"]
        if not stale:
            assert main(cmd + ["--verified", "t1.999"]) == 3
            assert "open findings" in capsys.readouterr().err
        assert main(cmd + ["--verified", prior[0], "--verified", prior[1]]) == 0
        assert main(cmd) == 3
        assert "already reported" in capsys.readouterr().err
        assert main(["bb", "report", "--blocked", "retry"]) == 3
    engine.finish_run("t1", sid, "ok")
    task = t(engine)
    results = [r for r in task["entries"] if r.get("item") == key and r["action"] in ("REPORT", "STALE_REPORT")]
    assert len(results) == 3
    assert results[-1]["action"] == ("STALE_REPORT" if stale else "REPORT")
    states = project(task)["impl"]["dispositions"]
    assert all(states[rid] == ("still_open" if stale else "verified") for rid in prior)
    if not stale:
        assert states[results[-1]["id"]] == "still_open"


def test_shared_review_pass_verifies_findings_on_settled_siblings():
    helper = "feat/review"
    items = {key: {"key": key, "state": "done"} for key in ("s1", "s2", helper)}
    entries = [
        {"id": "t1.1", "action": "DELEGATE", "item": helper, "delegated_for": {"item": "s1"}},
        {"id": "t1.2", "action": "REPORT", "item": helper, "verdict": "fail"},
        {"id": "t1.3", "action": "DELEGATE", "item": helper, "delegated_for": {"item": "s2"}},
        {"id": "t1.4", "action": "REPORT", "item": helper, "verdict": "pass",
         "settle": [{"item": "s1"}, {"item": "s2"}]},
    ]
    card = project({"entries": entries}, items)["s1"]
    assert card["dispositions"] == {"t1.2": "verified"}
    assert card["open"] == []


# -- Phase 0: a routed stop's wake scopes the thread root, and its changes reach that thread ----------

def test_t176_wake_changes_reach_the_stopped_thread_and_skip_unrelated_ones():
    from test_handlers import _ran, auto, fire
    from blast.core.items import folded
    from blast.core.transfer import for_work
    from blast.harness.handlers import Wake
    b = _ran(auto().item("planner", role="planner"))
    start = len(b.entries)  # the planner's run began here; the threads then worked
    b.item("srt", role=None).item("ui", role=None)
    b.item("runtime", role="implementer", parent="srt").item("panel", role="implementer", parent="ui")
    b.item("select", role="implementer", parent="srt")
    b.add("REPORT", item="runtime", summary="runtime ok", next=["done"])
    b.add("REPORT", item="panel", summary="panel ok", next=["done"])
    b.report("select")
    res = fire(b)
    assert isinstance(res, Wake) and res.why["scope"] == "srt"
    b.add("WAKE", item="planner", why=res.why, summary={"title": "wake", "points": []})
    b.entries.insert(start, {"id": "t1#90", "kind": "event", "action": "AGENT_STARTED", "item": "planner"})
    seen = for_work(b.task, "planner", folded(b.task), {}, start)
    assert seen["scope"] == "srt"
    keys = {r["item"] for r in seen["changes"]["messages"]}
    assert {"runtime", "select"} <= keys and "panel" not in keys and "ui" not in keys


def test_stops_in_nested_containers_of_one_thread_share_one_root_scope():
    from test_handlers import _ran, auto, fire
    from blast.harness.handlers import Wake
    b = _ran(auto().item("planner", role="planner"))
    b.item("srt", role=None).item("inner-a", role=None, parent="srt").item("inner-b", role=None, parent="srt")
    b.item("x", role="implementer", parent="inner-a").item("y", role="implementer", parent="inner-b")
    b.report("x").report("y")
    res = fire(b)
    assert isinstance(res, Wake) and res.why["kind"] == "route_stop"
    assert res.why["scope"] == "srt" and "scopes" not in res.why


# -- t195: _root_of with director turn as container ----------------------------------------

def test_root_of_steps_under_director_turn_container():
    """Steps under a director turn (now a container since it has children) have that turn as root."""
    from blast.core.items import folded
    from blast.core.transfer import thread_root

    # Build a task where planner@2 is the dispatching turn and impl/review are its children
    from tests.test_handlers import Board  # noqa: PLC0415
    b = Board(auto=True)
    b.add("ITEM", key="planner@2", role="planner", parent=None, after=[], title="plan")
    b.add("ITEM", key="impl", role="explorer", parent="planner@2", after=[], title="impl")
    b.add("REPORT", item="planner@2", summary={"title": "dispatching", "points": []})
    task = b.task

    # impl's thread root must be planner@2 (the director turn container)
    assert thread_root(task, "impl") == "planner@2"


def test_root_of_step_under_director_turn_no_children_stops_at_child():
    """A step whose parent is a director turn WITHOUT any children: root stays at the child."""
    from blast.core.items import folded
    from blast.core.transfer import thread_root

    from tests.test_handlers import Board  # noqa: PLC0415
    b = Board(auto=True)
    b.add("ITEM", key="planner@1", role="planner", parent=None, after=[], title="plan")
    # planner@1 has NO children; some step is added with no parent
    b.add("ITEM", key="impl", role="explorer", parent=None, after=[], title="impl")
    b.add("REPORT", item="planner@1", summary={"title": "done", "points": []})
    task = b.task

    # impl has no parent → root is impl itself
    assert thread_root(task, "impl") == "impl"
