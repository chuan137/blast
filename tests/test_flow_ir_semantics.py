"""Compiler semantics added after review of Phase 1: conditional joins, approval routing, creator permission,
duplicate gates, field validation and role form defaults. Public interface only (compile_flow)."""
import pytest

from blast.core.flow_ir import compile_flow
from blast.core.items import Item, ItemRejected, RoleTraits, next_targets
from tests.test_flow_ir import ROLES, branch, by_key, par, review, seq, step


def comp(spec, **kw):
    kw.setdefault("roles", ROLES)
    return compile_flow(spec, **kw)


def test_join_after_par_with_conditional_branch_keeps_each_group():
    c = comp(seq(par(seq(step("A"), branch("A", {"x": step("B"), "y": step("C")})), step("D")), step("E")))
    join = c.bindings["E"]["join"]
    assert sorted(map(sorted, ([r["item"] for r in g] for g in join))) == [["B", "C"], ["D"]]
    items = by_key(c)
    assert items["E"].after == () and all("E" not in next_targets(i.next) for i in c.items)
    assert items["E"].staged


def test_approved_branch_source_routes_and_is_not_rejected():
    c = comp(seq(step("A"), branch("A", {"go": step("B")})), approve="all")
    items = by_key(c)
    assert items["approve-A"].next == {"yes": "A", "no": None}
    assert items["A"].next == {"go": "approve-B"}


def test_branch_target_with_one_entry_makes_no_container():
    c = comp(seq(step("A"), branch("A", {"go": seq(step("B"), step("C"))})))
    items = by_key(c)
    assert set(items) == {"A", "B", "C"}
    assert items["A"].next == {"go": "B"} and items["B"].parent is None


def test_branch_target_with_several_entries_lists_them_in_bindings():
    c = comp(seq(step("A"), branch("A", {"go": par(step("B"), step("C"))})))
    assert set(by_key(c)) == {"A", "B", "C"}
    assert c.bindings["A"]["route_entries"] == {"go": ["B", "C"]}


def test_duplicate_explicit_gate_key_is_rejected():
    with pytest.raises(ItemRejected, match="'G'"):
        comp(par(review(step("A"), key="G"), review(step("B"), key="G")))


def test_creator_without_done_cannot_open_a_top_level_gate_to_done():
    creator = Item("c", role="planner", input_prompt="plan", next=None)
    with pytest.raises(ItemRejected, match="done"):
        comp(review(step("A"), key="G"), creator=creator)
    with pytest.raises(ItemRejected, match="done"):
        comp(step("A"), creator=creator)


def test_step_accepts_goal_and_constraints():
    c = comp(step("A", goal="the goal", constraints=["c1"]))
    assert "the goal" in by_key(c)["A"].input_prompt and "c1" in by_key(c)["A"].input_prompt


@pytest.mark.parametrize("bad,field", [
    ({"type": "seq", "steps": [step("A")], "extra": 1}, "extra"),
    ({"type": "par", "branches": [step("A")], "extra": 1}, "extra"),
    ({"type": []}, "type"),
    (step("A", goal=3), "goal"),
])
def test_bad_fields_name_the_field(bad, field):
    with pytest.raises(ItemRejected, match=field):
        comp(bad)


def test_empty_choice_mapping_names_on():
    with pytest.raises(ItemRejected, match="non-empty mapping"):
        comp(seq(step("A"), branch("A", {})))


def test_explicit_review_on_a_step_is_rejected():
    with pytest.raises(ItemRejected, match="review"):
        comp(step("A", role="implementer", input_form={"values": {"review": "reviewer"}}))
