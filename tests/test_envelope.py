"""The control-flow envelope (docs/design/work-item-forms.md section 3, plan Phase 2): parent / next /
form on an item, the staged state, ready() with children, schema validation of add, yield and
report writes with write-time activation, the done right, limits, and REPLY modes."""
import os

import pytest

from blast.core.forms import diff_template, get_template
from blast.core.items import (
    Item, ItemLimits, ItemRejected, RoleTraits, STORED_STATES, board, fold, item_changes, item_state, next_state,
    ready, stored_state, why_idle,
)
from blast.core.items.validate import validate_add
from fakes import FakeEmbedder, bound_engine
from handoff_checks import note_path, parts, priorities, record_id

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


ROLES = {
    "explorer": RoleTraits(), "implementer": RoleTraits(writes=True), "reviewer": RoleTraits(),
    "human": RoleTraits(), "planner": RoleTraits(directs="planned"),
}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    raw = e.report_item

    def report_item(task_id, key, summary, **kw):
        # implementer reports must fill the required ``tests`` field; most tests here are about control flow
        # and do not care, so supply a stock value when the item's role demands one and the caller gave none.
        try:
            return raw(task_id, key, summary, **kw)
        except ItemRejected as err:
            if "tests: required" not in str(err):
                raise
            stock = {"tests": "n/a (test stub)"}
            return raw(task_id, key, summary, **{**kw, "form": {**stock, **(kw.get("form") or {})}})
    e.report_item = report_item
    return e


def it(key, role="implementer", **kw):
    return Item(key=key, title=f"do {key}", role=role, **kw)


def task(engine, *items, **kw):
    engine.declare_task(None, title="Envelope", **kw)
    if items:
        engine.add_items("t1", list(items), roles=ROLES)
    return "t1"


def t(engine):
    return engine.get_blackboard_state("t1")


def state(engine, key):
    return item_state(t(engine), key)


def keys_ready(engine):
    return [i.key for i in ready(t(engine))]


# -- the envelope and the states ---------------------------------------------------------------

def test_stored_states_are_the_six_names():
    assert STORED_STATES == ("staged", "open", "running", "done", "blocked", "dropped")


def test_envelope_fields_round_trip_through_the_record(engine):
    diff = {"removed": ["refs"]}
    tid = task(engine, it("a", "explorer", next="b", template="explorer", template_diff=diff), it("b", staged=True))
    rec = next(e for e in t(engine)["entries"] if e.get("key") == "a")
    assert (rec["next"], rec["template"], rec["template_diff"]) == ("b", "explorer@1", diff)
    assert "parent" not in rec and "staged" not in rec  # unset fields are not written
    folded = fold(t(engine)["entries"] + t(engine)["patches"])
    assert folded["a"]["next"] == "b" and folded["b"]["state"] == "staged" and folded["b"]["staged"] is True
    assert Item.from_record(rec).template_diff == diff and tid == "t1"


def test_a_staged_item_is_not_ready_and_does_not_hold_the_task_open(engine):
    task(engine, it("a"), it("b", staged=True))
    assert state(engine, "b") == "staged"
    assert keys_ready(engine) == ["a"]
    engine.report_item("t1", "a", "Done.", roles=ROLES)
    assert why_idle(t(engine)).kind == "drained"


def test_a_staged_item_cannot_report_or_yield_or_start(engine):
    task(engine, it("a"), it("b", staged=True))
    with pytest.raises(ItemRejected, match="staged"):
        engine.report_item("t1", "b", "no", roles=ROLES)
    with pytest.raises(ItemRejected, match="staged"):
        engine.yield_items("t1", "b", [it("c")], roles=ROLES)
    with pytest.raises(ItemRejected, match="staged"):
        next_state({"key": "b", "state": "staged", "staged": True}, {"action": "BLOCKED", "id": "x"})


def test_a_staged_item_can_be_dropped(engine):
    task(engine, it("a"), it("b", staged=True))
    engine.drop_items("t1", ["b"], "cleanup")
    assert state(engine, "b") == "dropped"


# -- ready(): after, activated children -------------------------------------------------------

def test_ready_waits_for_after_and_for_activated_children_but_not_staged_ones(engine):
    task(engine, it("p"), it("c1", parent="p"), it("c2", parent="p", staged=True))
    assert keys_ready(engine) == ["c1"] and state(engine, "p") == "waiting"
    engine.report_item("t1", "c1", "ok", roles=ROLES)
    assert keys_ready(engine) == ["p"]  # the staged child does not hold p
    task_state = t(engine)
    assert board(task_state).state("c2") == "staged"


def test_a_dropped_child_does_not_hold_the_parent(engine):
    task(engine, it("p"), it("c1", parent="p"), it("c2", parent="p"))
    engine.report_item("t1", "c1", "ok", roles=ROLES)
    assert keys_ready(engine) == ["c2"]
    engine.drop_items("t1", ["c2"], "no")
    assert keys_ready(engine) == ["p"]


def test_a_role_less_container_is_ready_for_the_harness_not_an_agent(engine):
    task(engine, it("grp", role=None), it("c", parent="grp", next="done"))
    assert keys_ready(engine) == ["c"] and board(t(engine)).ready_containers() == []
    engine.report_item("t1", "c", "ok", roles=ROLES)
    assert keys_ready(engine) == []
    assert [i.key for i in board(t(engine)).ready_containers()] == ["grp"]
    assert not board(t(engine)).on_person("grp")


def test_a_thread_root_stays_open_across_a_reactive_stop_until_a_follow_up_ends_it(engine):
    """branch-routing-and-waterfall.md §3.3A: a role-less root closes only once a step chose done and
    no step is an unrouted stop; the director's follow-up under the same parent routes the stop."""
    from blast.core.items import thread_stops
    task(engine, it("th", role=None, next="done"), it("ex", role="explorer", parent="th"))
    engine.report_item("t1", "ex", "found the cause", roles=ROLES, form={"findings": "x"})
    assert state(engine, "th") == "ready" and board(t(engine)).ready_containers() == []   # next: null keeps it open
    assert thread_stops(t(engine), "th") == ["ex"]
    engine.add_items("t1", [it("fix", parent="th", next="done")], roles=ROLES)
    assert thread_stops(t(engine), "th") == []                                    # the follow-up routes it
    assert board(t(engine)).ready_containers() == []                                      # fix still runs
    engine.report_item("t1", "fix", "fixed", roles=ROLES)
    assert [i.key for i in board(t(engine)).ready_containers()] == ["th"]


def test_a_thread_root_stays_open_after_a_failed_review(engine):
    task(engine, it("th", role=None, next="done"),
         it("rv", role="reviewer", parent="th", next={"pass": "done", "fail": None}))
    engine.report_item("t1", "rv", "two bugs", roles=ROLES, form={"verdict": "fail", "findings": "x"})
    assert board(t(engine)).ready_containers() == []
    engine.add_items("t1", [it("fix", parent="th", next="rv2"),
                            it("rv2", role="reviewer", parent="th", staged=True,
                               next={"pass": "done", "fail": None})], roles=ROLES)
    engine.report_item("t1", "fix", "fixed", roles=ROLES)
    engine.report_item("t1", "rv2", "clean", roles=ROLES, form={"verdict": "pass", "findings": "x"})
    assert [i.key for i in board(t(engine)).ready_containers()] == ["th"]


def test_a_thread_root_with_a_blocked_step_does_not_close(engine):
    task(engine, it("th", role=None), it("a", parent="th", next="done"), it("b", parent="th", next="done"))
    engine.report_item("t1", "a", "ok", roles=ROLES)
    engine.block_item("t1", "b", "stuck")
    assert board(t(engine)).ready_containers() == []


def test_a_step_under_a_thread_root_may_say_done_and_reopens_a_done_root(engine):
    task(engine, it("th", role=None), it("x", parent="th", next="done"))
    creator = Item(key="x", title="x", role="explorer", next=None)          # no done in its prefill
    assert [i.key for i in check(engine, it("y", parent="th", next="done"), creator=creator)] == ["y"]
    engine.report_item("t1", "x", "ok", roles=ROLES)
    engine.report_item("t1", "th", "closed", roles=ROLES)                   # what the harness does
    assert state(engine, "th") == "done"
    engine.add_items("t1", [it("more", parent="th", next="done")], roles=ROLES)
    assert state(engine, "th") != "done" and stored_state(fold(
        t(engine)["entries"] + t(engine)["patches"])["th"]) == "open"
    assert board(t(engine)).ready_containers() == []                                # until the new chain is done
    engine.report_item("t1", "more", "ok", roles=ROLES)
    assert [i.key for i in board(t(engine)).ready_containers()] == ["th"]


def test_a_done_worker_parent_still_refuses_children(engine):
    task(engine, it("a"))
    engine.report_item("t1", "a", "ok", roles=ROLES)
    with pytest.raises(ItemRejected, match="parent 'a' is done"):
        check(engine, it("c", parent="a"))


def test_a_human_parent_item_is_never_agent_ready(engine):
    task(engine, it("h", role="human"))
    assert keys_ready(engine) == []


# -- yield ------------------------------------------------------------------------------------

def test_yield_creates_open_children_with_next_done_and_suspends_the_parent(engine):
    task(engine, it("p", role="reviewer"))
    got = engine.yield_items("t1", "p", [it("fix", "implementer"), {"key": "q", "title": "q", "role": "human"}], roles=ROLES)
    assert got == ["fix", "q"]
    s = t(engine)
    recs = {e["key"]: e for e in s["entries"] if e.get("action") == "ITEM"}
    assert recs["fix"]["parent"] == "p" and recs["fix"]["next"] == "done" and "staged" not in recs["fix"]
    y = next(e for e in s["entries"] if e.get("action") == "YIELD")
    assert y["item"] == "p" and y["children"] == ["fix", "q"]
    folded = fold(s["entries"] + s["patches"])
    assert folded["p"]["yields"] == 1 and folded["fix"]["state"] == "open"
    assert state(engine, "p") == "waiting"
    assert keys_ready(engine) == ["fix"]


def test_a_yielding_parent_is_ready_again_when_its_last_child_settles(engine):
    task(engine, it("p", role="reviewer"))
    engine.yield_items("t1", "p", [it("a"), it("b")], roles=ROLES)
    engine.report_item("t1", "a", "ok", roles=ROLES)
    assert state(engine, "p") == "waiting"
    engine.report_item("t1", "b", "ok", roles=ROLES)
    assert state(engine, "p") == "ready"
    assert fold(t(engine)["entries"] + t(engine)["patches"])["p"]["state"] == "open"  # no state change


def test_a_yield_may_be_repeated_up_to_max_yields(engine):
    task(engine, it("p"))
    lim = ItemLimits(yields=2)
    engine.yield_items("t1", "p", [it("a")], roles=ROLES, limits=lim)
    engine.report_item("t1", "a", "ok", roles=ROLES)
    engine.yield_items("t1", "p", [it("b")], roles=ROLES, limits=lim)
    engine.report_item("t1", "b", "ok", roles=ROLES)
    with pytest.raises(ItemRejected, match="max_yields"):
        engine.yield_items("t1", "p", [it("c")], roles=ROLES, limits=lim)


def test_yield_refuses_a_done_or_unknown_parent_and_empty_or_big_batches(engine):
    task(engine, it("p"), it("q"))
    engine.report_item("t1", "q", "ok", roles=ROLES)
    with pytest.raises(ItemRejected, match="done"):
        engine.yield_items("t1", "q", [it("x")], roles=ROLES)
    with pytest.raises(ItemRejected, match="no item"):
        engine.yield_items("t1", "ghost", [it("x")], roles=ROLES)
    with pytest.raises(ItemRejected, match="at least one"):
        engine.yield_items("t1", "p", [], roles=ROLES)
    with pytest.raises(ItemRejected, match="at most 2"):
        engine.yield_items("t1", "p", [it("x"), it("y"), it("z")], roles=ROLES, limits=ItemLimits(yield_children=2))
    assert not any(e.get("action") == "YIELD" for e in t(engine)["entries"])


def test_yield_children_are_siblings_of_each_other_only(engine):
    task(engine, it("p"), it("other"))
    with pytest.raises(ItemRejected, match="not a sibling"):
        engine.yield_items("t1", "p", [it("a", after=("other",))], roles=ROLES)
    with pytest.raises(ItemRejected, match="under 'p'"):
        engine.yield_items("t1", "p", [it("a", parent="other")], roles=ROLES)
    engine.yield_items("t1", "p", [it("a"), it("b", after=("a",), next="done")], roles=ROLES)
    assert keys_ready(engine) == ["other", "a"]


def test_yield_depth_limit(engine):
    task(engine, it("p"))
    lim = ItemLimits(depth=2)
    engine.yield_items("t1", "p", [it("a")], roles=ROLES, limits=lim)
    with pytest.raises(ItemRejected, match="nest at most 2"):
        engine.yield_items("t1", "a", [it("deep")], roles=ROLES, limits=lim)


def test_yield_counts_against_the_task_item_limit(engine):
    task(engine, it("p"))
    with pytest.raises(ItemRejected, match="at most 3 items"):
        engine.yield_items("t1", "p", [it("a"), it("b"), it("c")], roles=ROLES, limits=ItemLimits(items=3))


# -- validate_add: scope, cycles, forward only, done right -------------------------------------

def check(engine, *items, **kw):
    return validate_add(t(engine), items, roles=ROLES, **kw)


def test_after_and_next_stay_in_one_container(engine):
    task(engine, it("g1", role=None), it("x", parent="g1"), it("top"))
    with pytest.raises(ItemRejected, match="not a sibling"):
        check(engine, it("y", parent="g1", after=("top",)))
    with pytest.raises(ItemRejected, match="not a sibling"):
        check(engine, it("y", next="x"))
    with pytest.raises(ItemRejected, match="unknown next"):
        check(engine, it("y", next="nowhere"))
    assert [i.key for i in check(engine, it("y", parent="g1", next="x"), it("z", parent="g1", after=("x",)))] == ["y", "z"]


def test_a_parent_must_exist_and_not_be_settled(engine):
    task(engine, it("a"))
    engine.report_item("t1", "a", "ok", roles=ROLES)
    with pytest.raises(ItemRejected, match="no item of the task"):
        check(engine, it("c", parent="ghost"))
    with pytest.raises(ItemRejected, match="parent 'a' is done"):
        check(engine, it("c", parent="a"))


def test_next_cannot_loop_or_point_back_at_an_item_that_ran(engine):
    task(engine, it("a"), it("b"))
    engine.report_item("t1", "a", "ok", roles=ROLES)
    with pytest.raises(ItemRejected, match="only points forward"):
        check(engine, it("c", next="a"))
    with pytest.raises(ItemRejected, match="cycle"):
        check(engine, it("x", next="y"), it("y", next="x"))
    with pytest.raises(ItemRejected, match="cycle"):
        check(engine, it("x", next="y"), it("y", after=("x",), next="x"))
    with pytest.raises(ItemRejected, match="itself"):
        check(engine, it("x", next="x"))


def test_done_in_next_needs_the_creators_prefill(engine):
    task(engine, it("a", next="b"), it("b", staged=True))
    with pytest.raises(ItemRejected, match="done"):
        check(engine, it("c", next="done"), creator=Item(key="a", title="a", role="explorer", next="b"))
    ok = check(engine, it("c", next="done"), creator=Item(key="a", title="a", role="explorer", next={"y": "done", "n": None}))
    assert [i.key for i in ok] == ["c"]
    assert check(engine, it("c", next="done"))  # the planner (no creator) may


def test_validate_add_allows_director_role_container_with_children_in_the_batch(engine):
    """A flow-synthesized container (director role + flow_id + children in batch) passes validate_add."""
    # This is the new container model: planner-role with flow_id, children in same batch
    task_dict = {"entries": []}
    grp = Item("grp", input_prompt="Group", role="planner", next="done", flow_id="f1")
    child = Item("c1", input_prompt="C1", role="explorer", parent="grp", next="done", flow_id="f1")
    result = validate_add(task_dict, [grp, child], roles=ROLES)
    keys = [i.key for i in result]
    assert "grp" in keys and "c1" in keys


def test_validate_add_rejects_director_role_item_without_flow_id():
    """A director-role item without flow_id (not a container) is rejected by non-handler validate_add."""
    task_dict = {"entries": []}
    plain_director = Item("plan-step", input_prompt="Plan", role="planner", next="done")
    with pytest.raises(ItemRejected, match="only the task handler"):
        validate_add(task_dict, [plain_director], roles=ROLES)


# -- report: form, next, activation ------------------------------------------------------------

def review_task(engine):
    """implement -> review -> merge(staged): review's next is a mapping on its verdict."""
    base = get_template("reviewer")
    return task(
        engine,
        it("impl", "implementer", next="review"),
        it("review", "reviewer", template="reviewer", next={"pass": "merge", "fail": None}, after=("impl",)),
        it("merge", "human", staged=True, next="done"),
    ), base


def test_report_activates_the_staged_sibling_its_next_names_in_the_same_write(engine):
    task(engine, it("a", next="b"), it("b", staged=True), it("c", staged=True))
    engine.report_item("t1", "a", "ok", roles=ROLES)
    s = t(engine)
    assert next(e for e in s["entries"] if e["action"] == "REPORT")["activates"] == ["b"]
    f = fold(s["entries"] + s["patches"])
    assert (f["b"]["state"], "staged" in f["b"]) == ("open", False)
    assert f["c"]["state"] == "staged"
    assert f["a"]["next_chosen"] == ["b"]
    assert keys_ready(engine) == ["b"]


def test_report_next_comes_from_a_choice_mapping_and_form_is_stored(engine):
    review_task(engine)
    engine.report_item("t1", "impl", "ok", roles=ROLES)
    engine.report_item("t1", "review", "reviewed", roles=ROLES,
                       form={"verdict": "pass", "findings": "clean"})
    s = t(engine)
    rep = [e for e in s["entries"] if e["action"] == "REPORT" and e["item"] == "review"][0]
    assert rep["next"] == ["merge"] and rep["form"] == {"lang": "en", "output_lang": "en", "verdict": "pass", "findings": "clean"} and rep["summary"] == {"title": "reviewed", "points": []}
    f = fold(s["entries"] + s["patches"])
    assert f["review"]["form_values"]["verdict"] == "pass" and f["review"]["next_chosen"] == ["merge"]
    assert f["merge"]["state"] == "open"


def test_a_failing_verdict_maps_to_empty_next_and_activates_nothing(engine):
    review_task(engine)
    engine.report_item("t1", "impl", "ok", roles=ROLES)
    engine.report_item("t1", "review", "bad", roles=ROLES, form={"verdict": "fail", "findings": "races"})
    f = fold(t(engine)["entries"] + t(engine)["patches"])
    # merge's only activator settled without choosing it: auto-dropped, no zombie staged card
    assert f["review"].get("next_chosen") is None and f["merge"]["state"] == "dropped"


def test_a_form_missing_a_core_field_or_with_a_bad_value_is_refused_and_nothing_written(engine):
    review_task(engine)
    engine.report_item("t1", "impl", "ok", roles=ROLES)
    n = len(t(engine)["entries"])
    with pytest.raises(ItemRejected, match="verdict"):
        engine.report_item("t1", "review", "x", roles=ROLES, form={"findings": "f"})
    with pytest.raises(ItemRejected, match="verdict"):
        engine.report_item("t1", "review", "x", roles=ROLES, form={"verdict": "maybe", "findings": "f"})
    assert len(t(engine)["entries"]) == n and state(engine, "review") == "ready"


def test_a_form_for_a_container_without_one_is_refused_and_role_items_validate_unknown_fields(engine):
    task(engine, it("c", role=None), it("a"))
    with pytest.raises(ItemRejected, match="no form"):
        engine.report_item("t1", "c", "x", roles=ROLES, form={"x": 1})
    with pytest.raises(ItemRejected, match="not a field of this form"):
        engine.report_item("t1", "a", "x", roles=ROLES, form={"x": 1})


def test_the_executing_agent_cannot_change_a_creator_field(engine):
    task(engine, it("a", "implementer", template="implementer", goal="Fix the bug\nmore"))
    with pytest.raises(ItemRejected, match="goal"):
        engine.report_item("t1", "a", "x", roles=ROLES, form={"goal": "something else"})


def test_a_template_diff_changes_the_schema(engine):
    base = get_template("explorer")
    diff = diff_template(base, [f for f in base.fields if f.name != "refs"])
    task(engine, it("a", template="explorer", template_diff=diff))
    with pytest.raises(ItemRejected, match="refs"):
        engine.report_item("t1", "a", "x", roles=ROLES, form={"findings": "f", "refs": ["a"]})


def test_a_persons_next_overrides_the_prefill_and_may_clear_it(engine):
    task(engine, it("a", "human", next="b"), it("b", staged=True), it("c", staged=True))
    engine.report_item("t1", "a", "ok", roles=ROLES, next_="c")
    f = fold(t(engine)["entries"] + t(engine)["patches"])
    assert (f["b"]["state"], f["c"]["state"]) == ("dropped", "open")  # the branch not taken is dropped
    engine.declare_task(None, title="Second")
    engine.add_items("t2", [it("a", "human", next="b"), it("b", staged=True)], roles=ROLES)
    engine.report_item("t2", "a", "ok", roles=ROLES, next_="")
    f2 = fold(engine.get_blackboard_state("t2")["entries"] + engine.get_blackboard_state("t2")["patches"])
    assert f2["a"].get("next_chosen") is None and f2["b"]["state"] == "dropped"


def test_report_next_must_be_a_forward_sibling(engine):
    task(engine, it("g", role=None), it("a", "human", parent="g", next="b"), it("b", parent="g", staged=True),
         it("top"), it("done1"))
    engine.report_item("t1", "done1", "ok", roles=ROLES)
    for bad, match in (("top", "not a sibling"), ("ghost", "no item"), ("a", "itself"), ("done1", "not a sibling")):
        with pytest.raises(ItemRejected, match=match):
            engine.report_item("t1", "a", "x", roles=ROLES, next_=bad)


def test_report_may_not_point_next_at_a_sibling_that_already_ran(engine):
    task(engine, it("a", next="b"), it("b", staged=True), it("z", next="b"))
    engine.report_item("t1", "z", "ok", roles=ROLES)
    engine.report_item("t1", "a", "ok", roles=ROLES)
    task_state = t(engine)
    assert stored_state(fold(task_state["entries"] + task_state["patches"])["b"]) == "open"


def test_done_right_a_middle_item_cannot_end_the_route(engine):
    task(engine, it("mid", "human", next="last"), it("last", staged=True, next="done"))
    with pytest.raises(ItemRejected, match="done"):
        engine.report_item("t1", "mid", "x", roles=ROLES, next_="done")
    n = len(t(engine)["entries"])
    engine.report_item("t1", "mid", "ok", roles=ROLES)
    engine.report_item("t1", "last", "ok", roles=ROLES)  # prefilled with done: allowed
    assert len(t(engine)["entries"]) > n


def test_a_mapping_with_done_lets_the_item_choose_done(engine):
    task(engine, it("approve", "human", template="human", next={"yes": "done", "no": None}))
    sch = get_template("human")
    assert sch.name == "human"
    engine.report_item("t1", "approve", "go", roles=ROLES, next_="done")
    f = fold(t(engine)["entries"] + t(engine)["patches"])
    assert f["approve"]["next_chosen"] == ["done"]


def test_a_worker_without_an_envelope_still_may_not_add_items(engine):
    task(engine, it("a"))
    with pytest.raises(ItemRejected, match="does not direct"):
        engine.report_item("t1", "a", "x", roles=ROLES, items=[it("n")])


def test_parallel_children_activate_independently(engine):
    task(engine, it("p"), it("a", parent="p", next="done"), it("b", parent="p", next="done"))
    engine.report_item("t1", "b", "ok", roles=ROLES)
    engine.report_item("t1", "a", "ok", roles=ROLES)
    assert keys_ready(engine) == ["p"]


# -- the transition table ----------------------------------------------------------------------

def test_next_state_rows_for_the_new_records():
    base = {"key": "a", "role": "explorer", "state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0}
    assert next_state(base, {"action": "YIELD", "id": "t1.5", "item": "a"}) == {"yields": 1, "yielding": "t1.5"}
    assert next_state({**base, "yields": 1}, {"action": "YIELD", "id": "t1.6", "item": "a"}) == {"yields": 2, "yielding": "t1.6"}
    ch = next_state(base, {"action": "REPORT", "id": "t1.7", "item": "a", "form": {"x": 1}, "next": ["b"]})
    assert ch == {"state": "done", "result": "t1.7", "form_values": {"x": 1}, "next_chosen": ["b"]}
    new = next_state(None, {"action": "ITEM", "id": "t1.2", "key": "s", "title": "s", "role": "explorer", "staged": True})
    assert new["state"] == "staged"
    for st in ("done", "dropped", "blocked"):
        with pytest.raises(ItemRejected, match="only an open or running"):
            next_state({**base, "state": st}, {"action": "YIELD", "id": "t1.8", "item": "a"})
    running = {**base, "state": "running", "run": "t1#5"}
    assert next_state(running, {"action": "YIELD", "id": "t1.9", "item": "a"}) == {"yields": 1, "yielding": "t1.9"}


def test_activation_patch_only_touches_staged_items():
    items = {"a": {"key": "a", "state": "open", "role": "explorer"},
             "b": {"key": "b", "state": "staged", "staged": True, "role": "explorer"},
             "c": {"key": "c", "state": "open", "role": "explorer"}}
    got = item_changes(items, {"action": "REPORT", "id": "t1.4", "item": "a", "activates": ["b", "c", "zz"]})
    assert got["b"] == {"staged": None, "state": "open"} and "c" not in got and "zz" not in got
    assert got["a"]["state"] == "done"


# -- REPLY modes ------------------------------------------------------------------------------

def test_reply_mode_comment_discusses_and_changes_no_state(engine):
    task(engine, it("q", "human"))
    engine.reply_task("t1", "thinking", item="q", mode="comment")
    rec = [e for e in t(engine)["entries"] if e["action"] == "HUMAN_REPLY"][0]
    assert rec["mode"] == "comment" and rec["open"] is True and rec["reject"] is False
    assert state(engine, "q") == "waiting"


def test_reply_mode_reject_blocks_a_human_item(engine):
    task(engine, it("q", "human"))
    engine.reply_task("t1", "no way", item="q", mode="reject")
    rec = [e for e in t(engine)["entries"] if e["action"] == "HUMAN_REPLY"][0]
    assert rec["mode"] == "reject" and rec["reject"] is True
    assert state(engine, "q") == "blocked"


def test_reply_mode_is_checked(engine):
    task(engine, it("q", "human"))
    with pytest.raises(ItemRejected, match="mode"):
        engine.reply_task("t1", "x", item="q", mode="shout")
    with pytest.raises(ItemRejected, match="contradicts"):
        engine.reply_task("t1", "x", item="q", mode="comment", reject=True)


# -- branch-scoped halt and staged auto-drop on the engine (t70) -------------------------------

def _drops(engine):
    return [e for e in t(engine)["entries"] if e.get("action") == "DROP"]


def test_staged_autodrop_a_failed_review_drops_merge_and_its_staged_tail_in_the_same_append(engine):
    task(engine, it("review", "reviewer", template="reviewer", next={"pass": "merge", "fail": None}),
         it("merge", staged=True, next="deploy"), it("deploy", staged=True, next="done"), it("par"))
    engine.report_item("t1", "review", "bad", roles=ROLES, form={"verdict": "fail", "findings": "races"})
    assert (state(engine, "merge"), state(engine, "deploy"), state(engine, "par")) == ("dropped", "dropped", "ready")
    drop = _drops(engine)[-1]
    assert drop["keys"] == ["merge", "deploy"] and "no route" in drop["summary"]["title"]
    assert not [k for k in ("merge", "deploy") if state(engine, k) == "staged"]


def test_staged_autodrop_keeps_a_target_another_open_route_can_still_activate(engine):
    task(engine, it("review", "reviewer", template="reviewer", next={"pass": "merge", "fail": "fix"}),
         it("fix", staged=True, next="review2"),
         it("review2", "reviewer", template="reviewer", staged=True, next={"pass": "merge", "fail": None}),
         it("merge", staged=True, next="done"))
    engine.report_item("t1", "review", "bad", roles=ROLES, form={"verdict": "fail", "findings": "races"})
    assert (state(engine, "fix"), state(engine, "merge")) == ("ready", "staged")  # review2 may still choose it
    engine.report_item("t1", "fix", "fixed", roles=ROLES)
    engine.report_item("t1", "review2", "still bad", roles=ROLES, form={"verdict": "fail", "findings": "races"})
    assert state(engine, "merge") == "dropped"


def test_staged_autodrop_when_the_upstream_is_dropped(engine):
    task(engine, it("a", next="b"), it("b", staged=True, next="c"), it("c", staged=True), it("par"))
    engine.drop_items("t1", ["a"], "not needed")
    assert [state(engine, k) for k in ("a", "b", "c", "par")] == ["dropped", "dropped", "dropped", "ready"]


def test_halted_after_a_failed_review_opens_its_fix_and_holds_its_after_dependants(engine):
    task(engine, it("review", "reviewer", template="reviewer", next={"pass": "done", "fail": "fix"}),
         it("fix", staged=True), it("merge", after=("review",)), it("par"))
    assert keys_ready(engine) == ["review", "par"]
    engine.report_item("t1", "review", "bad", roles=ROLES, form={"verdict": "fail", "findings": "races"})
    assert state(engine, "fix") == "ready" and state(engine, "merge") == "waiting"
    assert keys_ready(engine) == ["fix", "par"]


def test_an_implementer_report_without_tests_is_refused_and_with_tests_is_stored(tmp_path):
    from blast.core.forms import FormRejected, get_template, validate_form
    tpl = get_template("implementer")
    with pytest.raises(FormRejected, match="tests"):
        validate_form(tpl, {}, filler="agent")
    with pytest.raises(FormRejected, match="tests"):
        validate_form(tpl, {"files": []}, filler="agent")
    assert validate_form(tpl, {"tests": "uv run pytest -q: 10 passed", "output_lang": "en"},
                         filler="agent")[0]["tests"].startswith("uv run")

    raw = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    raw.declare_task(None, title="Envelope")
    raw.add_items("t1", [it("a")], roles=ROLES)
    with pytest.raises(ItemRejected, match="tests: required"):
        raw.report_item("t1", "a", "done", roles=ROLES)
    raw.report_item("t1", "a", "done", roles=ROLES,
                    form={"tests": "pytest: 3 passed"})
    assert state(raw, "a") == "done"



def test_a_stale_next_never_refuses_the_report(engine):
    # t112: the planner dropped part-b and re-planned part-b2 (after part-a) while part-a ran; part-a
    # is done and its result kept; its branch stops so the planner re-routes it
    from coding_roles import wake_reasons
    task(engine, it("a", next="b"), it("b", staged=True, next="done"), it("b2", after=("a",), next="done"))
    engine.drop_items("t1", ["b"], {"title": "re-planned", "points": []})
    engine.report_item("t1", "a", "ok", roles=ROLES)
    s = t(engine)
    a = fold(s["entries"] + s["patches"])["a"]
    assert stored_state(a) == "done" and not a.get("next_chosen")
    rep = next(r for r in s["entries"] if r.get("action") == "REPORT" and r.get("item") == "a")
    assert "dropped" in rep["route_error"]
    stops = wake_reasons(s, "planner")
    assert [x["key"] for x in stops] == ["a"] and "dropped" in stops[0]["route_error"]
    assert "b2" in keys_ready(engine)  # the creator re-planned: the stop does not hold b2 back


def test_the_live_next_steps_still_run_when_one_is_stale(engine):
    task(engine, it("a", next=["b", "c"]), it("b", staged=True, next="done"), it("c", staged=True, next="done"))
    engine.drop_items("t1", ["b"], {"title": "not needed", "points": []})
    engine.report_item("t1", "a", "ok", roles=ROLES)
    s = t(engine)
    a = fold(s["entries"] + s["patches"])["a"]
    assert stored_state(a) == "done" and a.get("next_chosen") == ["c"]
    assert state(engine, "c") == "ready"


# -- the handoff note: the engine writes refs/<task>/handoff-<stem>.md after each item write ----------

def test_a_yield_note_lists_its_record_as_p1_and_the_child_keys_without_points(engine):
    task(engine, it("p", role="reviewer"))
    engine.yield_items("t1", "p", [it("fix-lock", "explorer"), {"key": "ask-ttl", "title": "ask", "role": "human"}],
                       roles=ROLES, summary={"title": "Split the review.",
                                             "points": ["Lock order needs a fix.", "TTL is a policy call."]})
    path = note_path(engine, "p")
    assert path.is_file()
    text = path.read_text()
    yielded = record_id(t(engine), "YIELD")
    assert yielded in parts(text)[0] and priorities(text)[yielded] == "P1"
    assert "Split the review." in text
    assert "Lock order needs a fix." not in text and "TTL is a policy call." not in text
    assert "fix-lock" in parts(text)[1] and "ask-ttl" in parts(text)[1]
    # the points the note leaves out are one read away, under the listed id
    record = engine.resolve_ref(yielded)["record"]
    assert list(record["summary"]["points"]) == ["Lock order needs a fix.", "TTL is a policy call."]


def test_a_report_note_lists_its_record_as_p2_without_points(engine):
    task(engine, it("a", "explorer"))
    engine.report_item("t1", "a", {"title": "Mapped the cache.", "points": ["Two callers."]},
                       roles=ROLES, form={"findings": "ok"})
    text = note_path(engine, "a").read_text()
    reported = record_id(t(engine), "REPORT", "a")
    assert reported in parts(text)[0] and priorities(text)[reported] == "P2"
    assert "Mapped the cache." in parts(text)[0] and "Two callers." not in text


HEADER = "---\ntitle: Evidence\ndescription: The finding in full.\n---\n"


def test_long_points_and_findings_do_not_lengthen_the_note(engine):
    task(engine, it("a", "reviewer"), it("b", "reviewer"))
    for key, points, findings in (("a", ["x"], "y" * 400), ("b", ["x" * 90] * 3, "y" * 8000)):
        engine.report_item("t1", key, {"title": "Same title.", "points": points},
                           roles=ROLES, form={"verdict": "fail", "findings": HEADER + findings})
    short, long = note_path(engine, "a").read_text(), note_path(engine, "b").read_text()
    assert len(short) == len(long), (short, long)
    assert "xxxx" not in long and "yyyy" not in long


@pytest.mark.parametrize("verdict", ["fail", "redesign"])
def test_the_findings_file_of_a_failed_review_is_p1_and_every_listed_ref_reads(engine, verdict):
    task(engine, it("check", "reviewer"))
    engine.report_item("t1", "check", {"title": "Race found.", "points": []}, roles=ROLES,
                       form={"verdict": verdict, "findings": HEADER + "The lock is dropped early.\n" * 40},
                       refs=[{"type": "pr", "value": "#12"}, {"type": "file", "value": "docs/x.md"}])
    text = note_path(engine, "check").read_text()
    rows = priorities(text)
    findings = [v for v, p in rows.items() if p == "P1"]
    assert len(findings) == 1 and findings[0].startswith("refs/t1/")
    assert findings[0] in parts(text)[1] and rows[record_id(t(engine), "REPORT", "check")] == "P2"
    assert list(rows.values()) == sorted(rows.values())
    assert all(engine.resolve_ref(v) for v in rows), rows  # a pr or repo path is left to the record


def test_a_failed_review_without_a_findings_file_makes_its_report_p1(engine):
    task(engine, it("check", "reviewer"))
    engine.report_item("t1", "check", {"title": "Race found.", "points": []}, roles=ROLES,
                       form={"verdict": "fail", "findings": "Lock dropped early."})
    text = note_path(engine, "check").read_text()
    assert priorities(text)[record_id(t(engine), "REPORT", "check")] == "P1"
    assert "Lock dropped early." not in text


def test_a_block_writes_the_note_and_its_reason_sits_under_the_unresolved_part(engine):
    task(engine, it("a", "explorer"))
    blocked = engine.block_item("t1", "a", {"title": "Needs the staging key.", "points": []})
    text = note_path(engine, "a").read_text()
    assert blocked and blocked in text
    assert "Needs the staging key." in parts(text)[1]


def test_keys_that_differ_only_by_slash_and_underscore_write_different_notes(engine):
    task(engine, it("impl/review", "explorer"), it("impl_review", "explorer"))
    engine.report_item("t1", "impl/review", {"title": "Slash key finding.", "points": []},
                       roles=ROLES, form={"findings": "x"})
    engine.report_item("t1", "impl_review", {"title": "Underscore key finding.", "points": []},
                       roles=ROLES, form={"findings": "y"})
    slash, under = note_path(engine, "impl+review"), note_path(engine, "impl_review")
    assert slash != under and slash.is_file() and under.is_file()
    assert "Slash key finding." in slash.read_text() and "Underscore key finding." not in slash.read_text()
    assert "Underscore key finding." in under.read_text() and "Slash key finding." not in under.read_text()


def test_a_second_report_rewrites_the_note_with_the_latest_record(engine):
    task(engine, it("a", "explorer"))
    engine.report_item("t1", "a", {"title": "First pass.", "points": []}, roles=ROLES, form={"findings": "one"})
    engine.reply_task("t1", "Redo it.", item="a")
    engine.report_item("t1", "a", {"title": "Second pass.", "points": []}, roles=ROLES, form={"findings": "two"})
    text = note_path(engine, "a").read_text()
    assert record_id(t(engine), "REPORT", "a") in text
    assert "Second pass." in text and "First pass." not in text


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes into read-only directories")
def test_a_failed_note_write_keeps_the_record_and_the_call_returns(engine):
    task(engine, it("a", "explorer"), it("b", "explorer"))
    refs = engine.refs_dir("t1")
    refs.mkdir(parents=True, exist_ok=True)
    refs.chmod(0o500)  # every write into the task's refs now fails with an OSError
    try:
        engine.report_item("t1", "a", {"title": "Done despite the disk.", "points": []},
                           roles=ROLES, form={"findings": "ok"})
        engine.block_item("t1", "b", {"title": "Blocked despite the disk.", "points": []})
    finally:
        refs.chmod(0o700)
    s = t(engine)
    assert state(engine, "a") == "done" and state(engine, "b") == "blocked"
    assert record_id(s, "REPORT", "a") and record_id(s, "BLOCKED", "b")
