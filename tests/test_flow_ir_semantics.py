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
    # t195 realignment: when creator IS the root parent (container), its children are always
    # allowed to say next=done and gates are allowed to exit with done.  The old restriction
    # (creator.next must contain "done") only applied when the creator was NOT a container.
    # Now that the creator turn is always a container when it dispatches children, both compile
    # calls succeed without error.
    creator = Item("c", role="planner", input_prompt="plan", next=None)
    # review gate with exits=[done]: allowed inside a creator-rooted container
    c1 = comp(review(step("A"), key="G"), creator=creator)
    assert "G" in c1.review_gates
    # plain step with next=done: allowed inside a creator-rooted container
    c2 = comp(step("A"), creator=creator)
    items2 = by_key(c2)
    assert items2["A"].parent == creator.key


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


def test_branch_choosing_par_waits_for_every_selected_branch():
    c = comp(seq(step("A"), branch("A", {"go": par(step("B"), step("C")), "other": step("D")}), step("E")))
    assert c.bindings["E"]["join"] == [[{"all": [[{"item": "B"}], [{"item": "C"}]]}, {"item": "D"}]]
    assert by_key(c)["E"].after == ()


def test_branch_with_only_null_choices_keeps_the_stop():
    c = comp(seq(par(seq(step("A"), branch("A", {"x": None, "y": None})), step("D")), step("E")))
    assert c.bindings["E"]["join"] == [[{"stop": True}], [{"item": "D"}]]


def test_join_after_review_gate_waits_for_the_gate_not_the_work():
    c = comp(seq(par(step("A"), review(step("B"), key="G")), step("C")))
    assert c.bindings["C"]["join"] == [[{"item": "A"}], [{"gate": "G"}]]
    assert by_key(c)["C"].after == ()


@pytest.mark.parametrize("approve", ["none", "writes"])
def test_test_files_follow_only_downstream_writers_in_a_review(approve):
    from blast.setup.fleet import builtin_coding_fleet
    fleet = builtin_coding_fleet()
    flow = review(seq(par(seq(step("red", "tester"), step("core", "implementer")),
                          step("other", "implementer")), step("verify", "implementer")))
    compiled = comp(flow, roles=fleet.role_traits(), templates=fleet.templates(), approve=approve)
    assert {k: b["frozen_by"] for k, b in compiled.bindings.items() if "frozen_by" in b} == {
        "core": ["red"], "verify": ["red"]}


@pytest.mark.parametrize('legacy', [False, True])
def test_flow_preserves_tdd_fields_only_on_legacy_snapshots(legacy, legacy_coding_fleet):
    from blast.setup.fleet import builtin_coding_fleet
    from blast.core.items import report_schema
    fleet = legacy_coding_fleet if legacy else builtin_coding_fleet()
    templates = fleet.templates()
    kw = {"roles": fleet.role_traits(), "templates": templates}
    plain = compile_flow(step("A", role="implementer"), **kw).items[0]
    fields = {f.name: f for f in report_schema(plain, templates)}
    if legacy:
        assert fields["review"].value == {"role": None}
    else:
        assert "review" not in fields and "tdd" not in fields
        return
    tdd = compile_flow(step("A", role="implementer", input_form={"values": {"tdd": "role:tester"}}), **kw).items[0]
    fields = {f.name: f for f in report_schema(tdd, templates)}
    assert fields["review"].value == {"role": None}
    assert fields["tdd"].value == "tester"


@pytest.mark.parametrize("bad", [
    {"type": "par", "branches": 1},
    {"type": "seq", "steps": 1},
    {"type": "seq", "steps": "ab"},
    {"type": "branch", "from": "A", "on": 1},
    {"type": "branch", "from": "A", "on": {"x": step("B")}, "default": 3},
])
def test_review_with_malformed_subtree_is_item_rejected_cleanly(bad):
    with pytest.raises(ItemRejected):
        comp(review(seq(step("A"), bad), key="G"))


def test_review_with_malformed_branch_is_item_rejected():
    with pytest.raises(ItemRejected):
        comp(review(seq(step("A"), {"type": "branch", "from": "A", "on": [1]}), key="G"))


def test_review_targets_include_the_default_path():
    c = comp(review(seq(step("A"), branch("A", {"x": step("B")}, default=step("D"))), key="G"))
    assert sorted(c.review_gates["G"]["targets"]) == ["A", "B", "D"]


@pytest.mark.parametrize("work,word", [
    ({"type": "par", "branches": 1}, "branches"),
    ({"type": "seq", "steps": 1}, "steps"),
])
def test_review_directly_over_malformed_container_names_the_field(work, word):
    with pytest.raises(ItemRejected, match=word):
        comp(review(work))


@pytest.mark.parametrize("key", [["G"], "", 3, {"a": 1}])
def test_review_with_invalid_explicit_key_is_item_rejected(key):
    with pytest.raises(ItemRejected, match="key"):
        comp(review(step("A"), key=key))


@pytest.mark.parametrize("group", [False, True])
def test_review_compiles_each_step_once(group):
    class CountedStep(dict):
        reads = 0

        def __getitem__(self, key):
            if key == "input_prompt":
                self.reads += 1
            return super().__getitem__(key)

    first = CountedStep(step("A"))
    comp(review(seq(first, step("B")) if group else first), approve="all")
    assert first.reads == 1
