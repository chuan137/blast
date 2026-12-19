"""An implementer yields to the planner for design guidance (t112 part A): the child is a *guide request*
that runs nothing, starts one planner turn, is answered by the planner's own REPORT (`--answer`), and the
implementer then resumes in its own session. Going back to the main line is the implementer's `--blocked`."""
import pytest

from blast.core.items import (
    Item, ItemRejected, RoleTraits, folded, is_guide_item, item_state, items_of, ready, why_idle, yield_return,
)
from blast.harness.handlers import Wait, Wake
from coding_roles import reconcile_idle, reconcile_stops
from blast.harness.hooks import item_owed
from blast.harness.admit import DEFER, writer_gate
from fakes import FakeEmbedder, bound_engine

ROLES = {
    "explorer": RoleTraits(), "implementer": RoleTraits(writes=True, yields_to=("explorer", "planner", "human")),
    "reviewer": RoleTraits(), "human": RoleTraits(), "planner": RoleTraits(directs="planned"),
}
IMPL = {"tests": "ok"}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="Guide", auto=True)
    return e


def t(e):
    return e.get_blackboard_state("t1")


def impl(key="impl", **kw):
    return Item(key=key, title=f"do {key}", role="implementer", **kw)


def planner_turn(engine, run=True):
    """Start a planner turn and return its run."""
    task = t(engine)
    res = reconcile_idle(task, why_idle(task))
    assert isinstance(res, Wake), res
    assert engine.wake_director("t1", res.role, res.why, summary=res.summary)
    return engine.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item=turn_key(engine)) if run else None


def asking(engine, key="impl", child="impl/design"):
    """``key`` yields a request to the planner and ends its run."""
    run = engine.start_run("t1", "implementer", lambda *_: {"session_id": "s-impl"}, timeout=60, item=key)
    engine.yield_items("t1", key, [Item(key=child, title="how to split this?", role="planner")], roles=ROLES,
                       author="claude-implementer", summary="needs a direction",
                       agent_run={"run_id": run["id"], "item": key})
    engine.finish_run("t1", run["id"], "ok", session_id="s-impl")
    return run


def wakes(engine):
    return [r for r in t(engine)["entries"] if r.get("action") == "ITEM" and r.get("why")]


def turn_key(engine):
    return wakes(engine)[-1]["key"]


def seeded(engine):
    """A planner that already had its first turn, then one implementer step."""
    engine.wake_director("t1", "planner", {"kind": "start", "basis_id": "x"})
    run = engine.start_run("t1", "planner", lambda *_: {"session_id": "p0"}, timeout=60, item=turn_key(engine))
    engine.report_item("t1", turn_key(engine), "plan", roles=ROLES, items=[impl()], agent_run={"run_id": run["id"], "item": turn_key(engine)})
    engine.finish_run("t1", run["id"], "ok")


# -- the request ------------------------------------------------------------------------------

def test_a_yield_to_the_planner_runs_nothing_and_wakes_the_planner_once(engine):
    seeded(engine)
    asking(engine)
    items = items_of(t(engine)["entries"])
    assert is_guide_item(folded(t(engine)), folded(t(engine))["impl/design"])
    assert [i.key for i in ready(t(engine))] == []  # the request is not run; impl waits for it
    assert item_state(t(engine), "impl/design") == "waiting" and item_state(t(engine), "impl") == "waiting"
    assert items["impl/design"].role == "planner" and items["impl/design"].parent == "impl"
    before = len(wakes(engine))
    planner_turn(engine, run=False)
    assert len(wakes(engine)) == before + 1
    res = reconcile_idle(t(engine), why_idle(t(engine)))
    assert isinstance(res, Wait)  # woken already: not woken again while it is open
    assert len(wakes(engine)) == before + 1
    wk = wakes(engine)[-1]
    assert wk["why"]["kind"] == "guidance" and [g["key"] for g in wk["why"]["guides"]] == ["impl/design"]


def test_the_planners_answer_ends_its_turn_and_resumes_the_implementer_in_its_session(engine):
    seeded(engine)
    asking(engine)
    run = planner_turn(engine)
    agent = {"run_id": run["id"], "item": turn_key(engine)}
    engine.report_item("t1", turn_key(engine), "split by module", roles=ROLES, answer=["impl/design"], agent_run=agent)
    task = t(engine)
    assert item_state(task, "impl/design") == "done"
    assert folded(task)[run["item"]]["result"]  # the answer is the turn's closing write
    assert item_owed(task, "t1", run["item"], roles=ROLES) is None  # the Stop hook does not chase it
    assert [i.key for i in ready(task)] == ["impl"]
    assert folded(task)["impl"]["session"] == "s-impl"  # resumed in the same session
    assert yield_return(task, "impl")["impl/design"]
    engine.finish_run("t1", run["id"], "ok")
    for _ in range(3):  # impl is ready: the task is not idle; nothing wakes the planner again
        assert reconcile_stops(t(engine)) is None
    assert len(wakes(engine)) == 2


def test_a_planner_that_is_busy_is_not_woken_twice_and_wakes_once_after_its_run(engine):
    seeded(engine)
    engine.wake_director("t1", "planner", {"kind": "drained", "basis_id": "y"})
    run = engine.start_run("t1", "planner", lambda *_: {"session_id": "p1"}, timeout=60, item=turn_key(engine))
    n = len(wakes(engine))
    asking(engine)  # during the planner's run
    for _ in range(3):
        assert isinstance(reconcile_idle(t(engine), why_idle(t(engine))), Wait)
        assert reconcile_stops(t(engine)) is None
    assert len(wakes(engine)) == n
    engine.report_item("t1", turn_key(engine), "waiting", roles=ROLES, agent_run={"run_id": run["id"], "item": turn_key(engine)})
    engine.finish_run("t1", run["id"], "ok")
    res = reconcile_idle(t(engine), why_idle(t(engine)))
    assert isinstance(res, Wake) and res.why["kind"] == "guidance"
    run2 = planner_turn(engine)
    assert len(wakes(engine)) == n + 1
    engine.report_item("t1", turn_key(engine), "go", roles=ROLES, answer=["impl/design"], agent_run={"run_id": run2["id"], "item": turn_key(engine)})
    engine.finish_run("t1", run2["id"], "ok")
    assert [i.key for i in ready(t(engine))] == ["impl"]


def test_a_request_made_before_the_planners_last_ok_run_started_is_not_woken_again(engine):
    seeded(engine)
    asking(engine)
    planner_turn(engine)  # its run started after the request: the prompt had it
    engine.report_item("t1", turn_key(engine), "hold", roles=ROLES)  # ends the turn without answering
    run = [r for r in t(engine)["entries"] if r.get("action") == "AGENT_STARTED" and r.get("item") == turn_key(engine)][-1]
    engine.finish_run("t1", run["id"], "ok")
    assert isinstance(reconcile_idle(t(engine), why_idle(t(engine))), Wait)


def test_other_agents_cannot_answer_a_request_and_the_planner_only_its_own_tasks_requests(engine):
    seeded(engine)
    asking(engine)
    run = planner_turn(engine)
    with pytest.raises(ItemRejected, match="not the item of your active run"):
        engine.report_item("t1", "impl/design", "x", roles=ROLES, agent_run={"run_id": "t1#nope", "item": turn_key(engine)})
    with pytest.raises(ItemRejected, match="not the item of your active run"):
        engine.report_item("t1", "impl/design", "x", roles=ROLES, agent_run={"run_id": run["id"], "item": "impl"})
    assert item_state(t(engine), "impl/design") != "done"


def test_the_planner_cannot_report_a_guide_request_item_and_answer_refuses_other_keys(engine):
    seeded(engine)
    asking(engine)
    run = planner_turn(engine)
    agent = {"run_id": run["id"], "item": turn_key(engine)}
    with pytest.raises(ItemRejected, match="not the item of your active run"):  # lock 2 has no opening any more
        engine.report_item("t1", "impl/design", "x", roles=ROLES, agent_run=agent)
    with pytest.raises(ItemRejected, match="not a guide request"):
        engine.report_item("t1", turn_key(engine), "x", roles=ROLES, answer=["impl"], agent_run=agent)
    with pytest.raises(ItemRejected, match="no item"):  # a key of another task is no item here
        engine.report_item("t1", turn_key(engine), "x", roles=ROLES, answer=["t2/impl/design"], agent_run=agent)
    engine.report_item("t1", turn_key(engine), "go on", roles=ROLES, answer=["impl/design"], agent_run=agent)
    engine.finish_run("t1", run["id"], "ok")
    run2 = planner_turn_again(engine)
    with pytest.raises(ItemRejected, match="already done"):
        engine.report_item("t1", turn_key(engine), "again", roles=ROLES, answer=["impl/design"],
                           agent_run={"run_id": run2["id"], "item": turn_key(engine)}, items=[Item(key="z", title="z", role="explorer")])


def planner_turn_again(engine):
    engine.wake_director("t1", "planner", {"kind": "drained", "basis_id": "again"})
    return engine.start_run("t1", "planner", lambda *_: {"session_id": "p2"}, timeout=60, item=turn_key(engine))


def test_the_answer_reaches_the_implementers_prompt(engine):
    from blast.core.items import yield_return
    seeded(engine)
    asking(engine)
    run = planner_turn(engine)
    engine.report_item("t1", turn_key(engine), "continue: use the registry", roles=ROLES, answer=["impl/design"],
                       agent_run={"run_id": run["id"], "item": turn_key(engine)})
    ret = yield_return(t(engine), "impl")
    assert "use the registry" in str(ret["impl/design"])


def test_stop_and_report_goes_back_to_the_main_line_through_the_implementer(engine):
    from coding_roles import wake_reasons
    seeded(engine)
    engine.add_items("t1", [Item(key="slow", title="slow", role="explorer")], roles=ROLES)
    asking(engine)
    run = planner_turn(engine)
    engine.report_item("t1", turn_key(engine), "stop and report where you are; I will re-plan", roles=ROLES,
                       answer=["impl/design"], agent_run={"run_id": run["id"], "item": turn_key(engine)})
    engine.finish_run("t1", run["id"], "ok")
    assert item_state(t(engine), "impl") == "ready"  # not dropped: it resumes and reports itself
    irun = engine.start_run("t1", "implementer", lambda *_: {"session_id": "s-impl"}, timeout=60, item="impl")
    engine.block_item("t1", "impl", {"title": "design does not fit", "points": []}, author="claude-implementer",
                      agent_run={"run_id": irun["id"], "item": "impl"})
    engine.finish_run("t1", irun["id"], "ok", session_id="s-impl")
    res = reconcile_stops(t(engine), ["slow"])
    assert isinstance(res, Wake) and res.why["kind"] == "route_stop" and "impl" in [s["key"] for s in res.why["stops"]]
    engine.wake_director("t1", res.role, res.why, summary=res.summary)
    prun = engine.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item=turn_key(engine))
    engine.report_item("t1", turn_key(engine), "re-plan", roles=ROLES, items=[Item(key="impl-2", title="redo", role="implementer", next="done")],
                       agent_run={"run_id": prun["id"], "item": turn_key(engine)})
    engine.finish_run("t1", prun["id"], "ok")
    task = t(engine)
    assert "impl-2" in [i.key for i in ready(task)]
    assert item_state(task, "impl") == "dropped" and not wake_reasons(task, "planner")  # no stale next, nothing left unrouted


def test_the_waiting_writer_keeps_the_tree(engine):
    seeded(engine)
    engine.add_items("t1", [impl("other")], roles=ROLES)
    asking(engine)
    gate = writer_gate(ROLES)
    other = items_of(t(engine)["entries"])["other"]
    assert gate(other, t(engine), frozenset()).kind == DEFER


def test_only_a_worker_may_yield_to_a_director(engine):
    seeded(engine)
    engine.add_items("t1", [Item(key="ex", title="ex", role="explorer")], roles=ROLES)
    narrow = {**ROLES, "explorer": RoleTraits(yields_to=("human",))}  # yields_to still gates it
    with pytest.raises(ItemRejected, match="yield only to"):
        engine.yield_items("t1", "ex", [Item(key="ex/q", title="q", role="planner")], roles=narrow)
    roles = {**ROLES, "implementer": RoleTraits(writes=True, yields_to=("explorer", "human"))}
    with pytest.raises(ItemRejected, match="yield only to"):
        engine.yield_items("t1", "impl", [Item(key="impl/q", title="q", role="planner")], roles=roles)
    with pytest.raises(ItemRejected, match="only the task handler"):  # the add path stays closed
        engine.add_items("t1", [Item(key="p2", title="plan", role="planner")], roles=ROLES)


# -- re-planning ------------------------------------------------------------------------------

def test_replanning_drops_the_implementer_with_its_request_and_frees_the_tree(engine):
    seeded(engine)
    engine.add_items("t1", [Item(key="feat", title="feat", role=None)], roles=ROLES)
    engine.add_items("t1", [impl("feat/impl", parent="feat", next="done"), impl("other")], roles=ROLES)
    asking(engine, key="feat/impl", child="feat/impl/design")
    gate = writer_gate(ROLES)
    other = lambda: gate(items_of(t(engine)["entries"])["other"], t(engine), frozenset()).kind  # noqa: E731
    assert other() == DEFER
    run = planner_turn(engine)
    engine.report_item("t1", turn_key(engine), "re-plan", roles=ROLES, drop=["feat/impl"],
                       items=[impl("feat/impl-2", parent="feat", next="done")],
                       agent_run={"run_id": run["id"], "item": turn_key(engine)})
    task = t(engine)
    assert item_state(task, "feat/impl") == "dropped" and item_state(task, "feat/impl/design") == "dropped"
    assert other() != DEFER  # the write lock went with the dropped implementer
    assert item_state(task, "feat") != "done"  # the container is not closed over a dropped step
    assert item_state(task, "feat/impl-2") in ("ready", "waiting")
    engine.finish_run("t1", run["id"], "ok")
    assert not isinstance(reconcile_idle(t(engine), why_idle(t(engine))), Wake)


# -- ordinary planner steps are unchanged -----------------------------------------------------

def test_a_planner_step_is_not_a_guide_request_and_still_runs(engine):
    seeded(engine)
    engine.add_items("t1", [Item(key="th", title="th", role=None)], roles=ROLES)
    task = t(engine)
    assert not is_guide_item(folded(task), {"key": "planner", "role": "planner", "parent": None})
    assert not is_guide_item(folded(task), {"key": "step", "role": "planner", "parent": "th"})
    step = {"key": "impl/design", "role": "planner", "parent": "impl"}
    assert is_guide_item(folded(task), step)
    # a director item of the plan (top-level, key != role) is a normal ready item
    engine.add_items("t1", [Item(key="plan-2", title="p", role="explorer")], roles=ROLES)
    assert "plan-2" in [i.key for i in ready(t(engine))]


def test_a_request_and_a_stopped_step_wake_the_planner_together(engine):
    seeded(engine)
    engine.add_items("t1", [Item(key="ex", title="ex", role="explorer"), Item(key="slow", title="slow", role="explorer")], roles=ROLES)
    engine.report_item("t1", "ex", "done", roles=ROLES, form={"findings": "x"})  # a dead end while slow runs
    asking(engine)
    res = reconcile_stops(t(engine), ["slow"])
    assert isinstance(res, Wake) and res.why["kind"] == "route_stop"
    assert [g["key"] for g in res.why["guides"]] == ["impl/design"]
    engine.wake_director("t1", res.role, res.why, summary=res.summary)
    run = engine.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item=turn_key(engine))
    # one REPORT answers the request and routes the stop
    engine.report_item("t1", turn_key(engine), "route ex", roles=ROLES, items=[Item(key="fix", title="fix", role="explorer")],
                       answer=["impl/design"], agent_run={"run_id": run["id"], "item": turn_key(engine)})
    engine.finish_run("t1", run["id"], "ok")
    assert {"impl", "fix"} <= {i.key for i in ready(t(engine))}


def test_a_queued_instruction_shows_a_guide_that_arrived_before_start(engine):
    from pathlib import Path
    from blast.agents.prompting import director_prompt, item_work
    from blast.agents.runner import RunContext

    seeded(engine)
    engine.message_planner("t1", "Check the latest change.")
    asking(engine)
    task = t(engine)
    [turn] = ready(task)
    assert turn.key == "planner@2"
    assert reconcile_stops(task) is None
    work = item_work(turn, task)
    for resume in (False, True):
        prompt = director_prompt(RunContext(home=Path("/h"), project="p", task="t1", role="planner",
                                            author="a", cwd="/c", work=work, session_id="s",
                                            resume=resume, item=turn.key))
        assert "--answer" in prompt and "impl/design" in prompt and "how to split this?" in prompt
