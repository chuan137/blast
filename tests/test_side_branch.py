"""Side-branch isolation and follow-up turns (docs/design/form-role-fields.md §3.4, §2 rule 3; §6 cases 6, 7)."""
import pytest

from blast.core.items import (
    Item, ItemRejected, RoleTraits, blocked_items, fold, is_sub_item, item_state, items_of, ready, why_idle,
    yield_return,
)
from blast.harness.handlers import Wake, challenges
from coding_roles import on_idle, on_route_stop, unrouted_stops
from fakes import FakeEmbedder, bound_engine

ROLES = {
    "explorer": RoleTraits(), "implementer": RoleTraits(writes=True), "reviewer": RoleTraits(),
    "human": RoleTraits(), "planner": RoleTraits(directs="planned"),
}
IMPL = {"tests": "ok", "approach": "reuse", "approach_reason": "fits"}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="Side", auto=True)
    return e


def it(key, role="explorer", **kw):
    return Item(key=key, title=f"do {key}", role=role, **kw)


def add(e, *items):
    e.add_items("t1", list(items), roles=ROLES)


def report(e, key, form=None, **kw):
    role = items_of(t(e)["entries"])[key].role
    form = {"explorer": {"findings": "x"}, "implementer": IMPL}.get(role) if form is None else form
    return e.report_item("t1", key, f"{key} done", roles=ROLES, form=form, **kw)


def t(e):
    return e.get_blackboard_state("t1")


def fit(e, key):
    return fold(t(e)["entries"] + t(e)["patches"])[key]


# -- §6.6: follow-up turns --------------------------------------------------------------------

def test_a_follow_up_turn_keeps_its_next_and_wakes_nobody(engine):
    add(engine, it("impl", "implementer", next="down"), it("down", staged=True, next="done"))
    first = report(engine, "impl", IMPL)
    report(engine, "down")
    engine.reply_task("t1", "why this way?", author="human", item="impl")
    assert item_state(t(engine), "impl") == "ready"
    report(engine, "impl", IMPL)  # no "next only points forward"
    assert item_state(t(engine), "impl") == "done" and item_state(t(engine), "down") == "done"
    assert fit(engine, "impl")["next_chosen"] == ["down"]
    last = [r for r in t(engine)["entries"] if r.get("action") == "REPORT"][-1]
    assert last["followup"] == first and "activates" not in last
    engine.reply_task("t1", "and again?", author="human", item="impl")
    report(engine, "impl", IMPL)
    assert [r for r in t(engine)["entries"] if r.get("action") == "REPORT"][-1]["followup"] == first
    assert not isinstance(on_idle(t(engine)), Wake)


def test_a_report_with_a_message_queued_behind_it_activates_nothing(engine):
    add(engine, it("a", next="b"), it("b", staged=True, next="done"))
    run = engine.start_run("t1", "explorer", lambda *_: {"session_id": "s1"}, timeout=60, item="a")
    engine.reply_task("t1", "one more thing", author="human", item="a")
    assert fit(engine, "a")["queued"]
    report(engine, "a")
    assert fit(engine, "b")["state"] == "staged" and item_state(t(engine), "a") != "done"
    engine.finish_run("t1", run["id"], "ok")
    report(engine, "a")  # the queued message's turn: still the first completion, so it routes
    assert item_state(t(engine), "a") == "done" and fit(engine, "b")["state"] == "open"


# -- §6.7: isolation --------------------------------------------------------------------------

def test_a_side_branch_neither_clears_nor_raises_a_challenge(engine):
    add(engine, it("rv", "reviewer", next={"pass": "done", "fail": None}), it("other", "implementer", next="done"))
    report(engine, "rv", {"verdict": "fail", "findings": "x"})
    engine.yield_items("t1", "other", [it("sub", "reviewer")], roles=ROLES)
    assert is_sub_item(items_of(t(engine)["entries"]), "sub")
    assert [c["item"] for c in challenges(t(engine))] == ["rv"]  # the sub ITEM clears nothing
    report(engine, "sub", {"verdict": "fail", "findings": "y"})
    assert [c["item"] for c in challenges(t(engine))] == ["rv"]
    assert [s["key"] for s in unrouted_stops(t(engine))] == ["rv"]


def test_a_new_item_answers_only_challenges_of_its_own_container(engine):
    add(engine, it("rv", "reviewer"), Item(key="th", title="th", role=None))
    report(engine, "rv", {"verdict": "fail", "findings": "x"})
    add(engine, it("inner", parent="th"))
    assert [c["item"] for c in challenges(t(engine))] == ["rv"]
    add(engine, it("fix", "implementer"))
    assert challenges(t(engine)) == []


def test_a_blocked_child_returns_to_its_parent_and_wakes_nobody(engine):
    add(engine, it("p", "implementer", next="done"))
    engine.yield_items("t1", "p", [it("sub")], roles=ROLES)
    engine.block_item("t1", "sub", "no network")
    assert [i.key for i in ready(t(engine))] == ["p"]
    assert yield_return(t(engine), "p") == {"sub": {"blocked": True, "reason": "no network"}}
    assert blocked_items(t(engine)) == [] and on_route_stop(t(engine)) is None
    report(engine, "p", IMPL)
    assert why_idle(t(engine)).kind == "drained"
    assert not isinstance(on_idle(t(engine)), Wake)  # every route reached done


# -- workers do not route ---------------------------------------------------------------------

@pytest.mark.parametrize("kw", [{"next_": "b"}, {"next_": ""}, {"items": [it("n")]}])
def test_a_worker_may_not_choose_next_or_add_items(engine, kw):
    add(engine, it("a", next="b"), it("b", staged=True))
    n = len(t(engine)["entries"])
    with pytest.raises(ItemRejected, match="does not direct"):
        report(engine, "a", **kw)
    assert len(t(engine)["entries"]) == n


def test_a_follow_up_on_a_stop_the_director_answered_is_not_new_again(engine):
    add(engine, it("ex"), it("slow"))

    def planner_turn():
        engine.wake_director("t1", "planner", {"kind": "drained"})
        run = engine.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item="planner")
        engine.report_item("t1", "planner", "nothing to add", roles=ROLES)
        engine.finish_run("t1", run["id"], "ok")

    report(engine, "ex")
    assert [s["key"] for s in unrouted_stops(t(engine))] == ["ex"]
    planner_turn()
    engine.reply_task("t1", "one question", author="human", item="ex")
    report(engine, "ex")
    assert unrouted_stops(t(engine)) == [] and on_route_stop(t(engine)) is None
