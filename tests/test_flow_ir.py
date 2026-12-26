"""Internal flow compiler (blast.core.flow_ir): declarative flow -> standard work items, bindings, review gates.

Contract under test (Phase 1; docs/design/declarative-flows.md §2 and §3.1). Not exposed on the CLI.

    compile_flow(spec, *, roles, task=None, limits=DEFAULT_LIMITS, approve="none", templates=None,
                 form_defaults=None, flow_id="f1") -> CompiledFlow

    CompiledFlow.flow_id       str
    CompiledFlow.root_keys     tuple of keys active on submission (the flow's entry set)
    CompiledFlow.items         tuple of Item, in board order; every Item carries flow_id
    CompiledFlow.bindings      dict: item key -> activation condition; every reviewer item has one
    CompiledFlow.review_gates  dict: gate key -> {"reviewer", "targets", "scope", "max_rounds",
                               "on_fail", "exits"}; exits lists the keys released when the gate passes

Rejections raise ItemRejected whose message names the offending key, role, or field. A rejected
compile never changes the task it was given. Item-level rules (validate_add) are tested by passing
the compiled items through validate_add.
"""
import copy

import pytest

from blast.core.items import DEFAULT_LIMITS, Item, ItemLimits, ItemRejected, RoleTraits, next_targets
from blast.core.items.validate import validate_add

ROLES = {
    "explorer": RoleTraits(),
    "implementer": RoleTraits(writes=True),
    "reviewer": RoleTraits(),
    "planner": RoleTraits(directs="planned"),
    "human": RoleTraits(),
}
EMPTY = {"entries": []}
BOARD_WITH_A = {"entries": [{"id": "t1.1", "kind": "msg", "action": "ITEM", "key": "A", "title": "A",
                             "role": "explorer", "after": []}]}


# -- spec builders -----------------------------------------------------------------------------------

def step(key, role="explorer", **kw):
    return {"type": "step", "key": key, "role": role, "input_prompt": f"{key} brief", **kw}


def seq(*steps, key=None):
    return _node("seq", key, steps=list(steps))


def par(*branches, key=None):
    return _node("par", key, branches=list(branches))


def review(work, key=None, **kw):
    return _node("review", key, work=work, **kw)


def branch(frm, on, default=None, key=None):
    return _node("branch", key, **{"from": frm, "on": on}, **({"default": default} if default else {}))


def _node(kind, key, **kw):
    node = {"type": kind, **kw}
    if key is not None:
        node["key"] = key
    return node


def compile_(spec, **kw):
    # Imported lazily so each row reports its own failure; the module is the missing behavior in Phase 1.
    from blast.core.flow_ir import compile_flow
    kw.setdefault("roles", ROLES)
    return compile_flow(spec, **kw)


def by_key(c):
    return {i.key: i for i in c.items}


def links(c):
    """Every activation edge as (from, to); each edge must be expressed by exactly one mechanism."""
    out = []
    for i in c.items:
        out += [(i.key, t) for t in next_targets(i.next) if t != "done"]
        out += [(a, i.key) for a in i.after]
    return sorted(out)


# -- legal projections (shared by the acceptance rows) -------------------------------------------------

LEGAL = {
    "single_step": step("docs"),
    "seq": seq(step("A"), step("B"), step("C")),
    "par": par(step("A"), step("B")),
    "nested_seq_par": seq(step("A"), par(step("B"), step("C")), step("D")),
    "single_review": review(step("impl", role="implementer")),
    "joint_tail_review": review(seq(step("runtime", role="implementer"), step("select", role="implementer")),
                                key="srt"),
    "implicit_group_review": review(seq(step("A"), step("B"))),
    "review_then_next": seq(review(seq(step("A"), step("B")), key="G"), step("C")),
    "branch": seq(step("A"), branch("A", {"proceed": review(seq(step("B"), step("C")), key="G"), "stop": None})),
}


# -- primitives: entry set, exit condition, hierarchy, staged initial values -----------------------------

def test_single_step_is_one_root_item_that_exits_to_done():
    c = compile_(step("docs"))
    assert c.root_keys == ("docs",)
    [it] = c.items
    assert (it.key, it.role, it.parent, it.staged, it.after) == ("docs", "explorer", None, False, ())
    assert it.next == "done"
    assert c.review_gates == {}


def test_seq_chains_its_steps_and_only_the_first_is_active():
    c = compile_(seq(step("A"), step("B"), step("C")))
    assert c.root_keys == ("A",)
    assert {k: i.staged for k, i in by_key(c).items()} == {"A": False, "B": True, "C": True}
    assert links(c) == [("A", "B"), ("B", "C")]
    assert by_key(c)["C"].next == "done"
    assert all(i.parent is None for i in c.items)


def test_par_branches_all_enter_together_and_are_not_linked():
    c = compile_(par(step("A"), step("B")))
    assert c.root_keys == ("A", "B")
    assert {i.key: i.staged for i in c.items} == {"A": False, "B": False}
    assert links(c) == []
    assert all(i.next == "done" for i in c.items)


def test_nested_seq_and_par_wait_for_every_branch_before_the_exit():
    c = compile_(seq(step("A"), par(step("B"), step("C")), step("D")))
    assert c.root_keys == ("A",)
    assert {k: i.staged for k, i in by_key(c).items()} == {"A": False, "B": True, "C": True, "D": True}
    assert links(c) == [("A", "B"), ("A", "C"), ("B", "D"), ("C", "D")]
    assert {i.key for i in c.items} == {"A", "B", "C", "D"}, "seq and par are not items"


def test_single_step_review_is_one_card_with_a_staged_reviewer_child():
    c = compile_(review(step("impl", role="implementer")))
    items = by_key(c)
    assert set(items) == {"impl", "impl/review"}
    assert c.root_keys == ("impl",)
    assert (items["impl"].parent, items["impl"].staged) == (None, False)
    rv = items["impl/review"]
    assert (rv.role, rv.parent, rv.staged, rv.after) == ("reviewer", "impl", True, ())
    assert "done" not in next_targets(items["impl"].next), "the work must not release the exit itself"
    gate = c.review_gates["impl"]
    assert gate["reviewer"] == "impl/review"
    assert list(gate["targets"]) == ["impl"]
    assert (gate["max_rounds"], gate["on_fail"]) == (2, "route_or_last")
    assert list(gate["exits"]) == ["done"]
    assert "impl/review" in c.bindings


def test_explicit_key_on_a_single_step_review_only_names_the_gate():
    c = compile_(review(step("impl", role="implementer"), key="gate1"))
    assert set(by_key(c)) == {"impl", "impl/review"}
    assert set(c.review_gates) == {"gate1"}
    assert list(c.review_gates["gate1"]["targets"]) == ["impl"]


def test_joint_tail_review_wraps_the_sequence_in_a_roleless_container():
    # When compiled without a creator the container falls back to role=None (backward compat).
    c = compile_(LEGAL["joint_tail_review"])
    items = by_key(c)
    assert set(items) == {"srt", "runtime", "select", "srt/review"}
    assert items["srt"].role is None and items["srt"].parent is None
    assert items["srt"].next == "done"
    assert items["runtime"].parent == "srt" and items["runtime"].staged is False
    assert items["select"].parent == "srt" and items["select"].staged is True
    assert items["srt/review"].parent == "srt" and items["srt/review"].role == "reviewer"
    assert c.root_keys == ("runtime",)
    assert links(c) == [("runtime", "select")]
    gate = c.review_gates["srt"]
    assert sorted(gate["targets"]) == ["runtime", "select"]
    assert gate["reviewer"] == "srt/review"


def test_multi_step_group_container_gets_creator_role_when_creator_is_given():
    """With a creator supplied, the container inherits the creator's director role (new model)."""
    creator = Item("plan@1", input_prompt="plan", role="planner", next="done", flow_id=None)
    c = compile_(LEGAL["joint_tail_review"], creator=creator)
    items = by_key(c)
    assert items["srt"].role == "planner", "container must carry the creator's director role"
    assert items["srt"].flow_id is not None, "container must have flow_id set"
    # Container must NOT be in root_keys (harness closes it; no agent runs it)
    assert "srt" not in c.root_keys
    assert c.root_keys == ("runtime",)
    # Children still reference the container as parent
    assert items["runtime"].parent == "srt"
    assert items["select"].parent == "srt"


def test_group_title_is_independent_of_the_key_and_reviewer_prompt():
    spec = review(seq(step("A"), step("B")), key="cache", title="修复缓存失效", input_prompt="Check stale reads")
    items = by_key(compile_(spec))
    assert items["cache"].title == "修复缓存失效"
    assert items["cache/review"].input_prompt == "Check stale reads"


def test_implicit_group_key_is_the_first_step_plus_group():
    c = compile_(review(seq(step("A"), step("B"))))
    assert set(by_key(c)) == {"A-group", "A", "B", "A-group/review"}
    assert set(c.review_gates) == {"A-group"}


def test_joint_review_holds_its_exit_for_the_next_sibling():
    c = compile_(LEGAL["review_then_next"])
    items = by_key(c)
    assert c.root_keys == ("A",)
    assert items["C"].staged is True
    assert "C" in c.review_gates["G"]["exits"]
    assert ("B", "C") not in links(c), "the tail step must not release the successor itself"
    assert "C" not in next_targets(items["B"].next)


def test_branch_keeps_its_choice_on_the_predecessor_and_stages_the_selected_subtree():
    c = compile_(LEGAL["branch"])
    items = by_key(c)
    assert c.root_keys == ("A",)
    # the predecessor routes by choice; the subtree entry is a sibling of A, so no cross-parent reference
    assert items["A"].next == {"proceed": "G", "stop": None}
    assert items["G"].parent is None and items["G"].staged is True
    assert items["B"].parent == "G" and items["B"].staged is True
    assert items["C"].parent == "G" and items["C"].staged is True
    assert "G" in c.review_gates and "G/review" in c.bindings


# -- acceptance: failures name the offender and write nothing ------------------------------------------

EMPTY_LISTS = [
    pytest.param(seq(key="S"), "steps", id="empty-seq"),
    pytest.param(par(key="P"), "branches", id="empty-par"),
    pytest.param(branch("A", {}), "on", id="empty-branch-choices"),
]

BAD_ROLES = [
    pytest.param(step("A", role="ghost"), "ghost", id="unknown-step-role"),
    pytest.param(step("A", role=None), "role", id="step-without-role"),
    pytest.param(review(step("A"), key="G", reviewer="ghost"), "ghost", id="unknown-reviewer"),
    pytest.param(seq(step("A"), step("B", role="planner")), "planner", id="director-role-as-step"),
]

BAD_ROUTES = [
    pytest.param(seq(step("A"), step("B"), branch("A", {"proceed": step("C")})), "A",
                 id="from-is-not-the-preceding-step"),
    pytest.param(seq(par(step("A"), step("B"), key="P"), branch("P", {"proceed": None})), "P",
                 id="from-is-not-a-step"),
    pytest.param(seq(step("A"), branch("A", {"proceed": "stop"})), "proceed",
                 id="choice-target-is-not-a-flow-or-null"),
    pytest.param(seq(step("A"), branch("A", {"proceed": None}, default="later")), "default",
                 id="default-is-not-a-flow-or-null"),
    pytest.param(seq(step("A"), _node("branch", None, on={"proceed": None})), "from",
                 id="branch-without-from"),
    pytest.param(branch("A", {"proceed": None}), "branch", id="branch-outside-a-seq"),
]

KEY_CONFLICTS = [
    pytest.param(seq(step("A"), par(step("A"), step("B"))), "A", None, id="duplicate-inside-the-flow"),
    pytest.param(step("A"), "A", BOARD_WITH_A, id="already-on-the-board"),
    pytest.param(par(step("A-group"), review(seq(step("A"), step("B")))), "A-group", None,
                 id="step-collides-with-derived-group"),
    pytest.param(par(step("A/review"), review(step("A"))), "A/review", None,
                 id="step-collides-with-derived-review-key"),
    pytest.param(review(seq(step("A"), step("B")), key="A"), "A", None,
                 id="gate-named-like-a-step"),
    pytest.param(step("bad:key"), "bad:key", None, id="colon-in-key"),
]

NESTED_REVIEWS = [
    pytest.param(review(seq(step("A"), review(step("B")))), id="review-inside-review-sequence"),
    pytest.param(review(review(step("A"))), id="review-of-review"),
    pytest.param(review(par(seq(step("A"), review(step("B"))), step("C"))), id="deep-nested-review"),
]

BAD_FIELDS = [
    pytest.param(step("A", after=["X"]), "after", id="unknown-step-field-after"),
    pytest.param(step("A", next="done"), "next", id="unknown-step-field-next"),
    pytest.param(review(step("A"), on_fail="bogus"), "on_fail", id="unknown-on-fail"),
    pytest.param(review(step("A"), title="Single"), "title", id="single-review-title"),
    pytest.param(review(seq(step("A"), step("B")), title="  "), "title", id="blank-group-title"),
    pytest.param(review(step("A"), max_rounds=0), "max_rounds", id="zero-max-rounds"),
    pytest.param(review(step("A"), max_rounds=-1), "max_rounds", id="negative-max-rounds"),
    pytest.param(review(step("A"), max_rounds="2"), "max_rounds", id="string-max-rounds"),
    pytest.param(review(step("A"), max_rounds=True), "max_rounds", id="bool-max-rounds"),
]


@pytest.mark.parametrize("spec, names", EMPTY_LISTS)
def test_empty_list_is_rejected(spec, names):
    with pytest.raises(ItemRejected, match=names):
        compile_(spec)


@pytest.mark.parametrize("spec, names", BAD_ROLES)
def test_wrong_role_is_rejected(spec, names):
    with pytest.raises(ItemRejected, match=names):
        compile_(spec)


@pytest.mark.parametrize("spec, names", BAD_ROUTES)
def test_invalid_route_is_rejected(spec, names):
    with pytest.raises(ItemRejected, match=names):
        compile_(spec)


@pytest.mark.parametrize("spec, names, board", KEY_CONFLICTS)
def test_key_conflict_is_rejected(spec, names, board):
    with pytest.raises(ItemRejected, match=names):
        compile_(spec, task=board or EMPTY)


@pytest.mark.parametrize("spec", NESTED_REVIEWS)
def test_nested_review_is_rejected(spec):
    with pytest.raises(ItemRejected, match="review"):
        compile_(spec)


@pytest.mark.parametrize("spec, names", BAD_FIELDS)
def test_unknown_or_invalid_field_is_rejected(spec, names):
    with pytest.raises(ItemRejected, match=names):
        compile_(spec)


@pytest.mark.parametrize("spec", [
    pytest.param(seq(step("A", role="ghost")), id="ghost-role"),
    pytest.param(seq(step("A"), step("A")), id="duplicate-key"),
    pytest.param(seq(step("A"), branch("A", {"proceed": "stop"})), id="bad-choice-target"),
])
def test_rejections_leave_the_board_and_the_spec_untouched(spec):
    task, before = copy.deepcopy(BOARD_WITH_A), copy.deepcopy(BOARD_WITH_A)
    frozen = copy.deepcopy(spec)
    with pytest.raises(ItemRejected):
        compile_(spec, task=task)
    assert task == before
    assert spec == frozen


def test_a_legal_compile_does_not_mutate_its_spec():
    spec = LEGAL["joint_tail_review"]
    frozen = copy.deepcopy(spec)
    compile_(spec)
    assert spec == frozen


# -- acceptance: approval expansion counts against ItemLimits ---------------------------------------

def test_approval_expansion_counts_every_item_it_creates():
    spec = seq(step("A"), step("B"), step("C"))
    assert len(compile_(spec, limits=ItemLimits(items=6), approve="all").items) == 6
    with pytest.raises(ItemRejected, match="at most 5"):
        compile_(spec, limits=ItemLimits(items=5), approve="all")


def test_approval_items_are_human_and_wait_for_the_step_they_release():
    c = compile_(seq(step("A"), step("B")), approve="all")
    items = by_key(c)
    assert {"approve-A", "approve-B"} <= set(items)
    assert items["approve-A"].role == "human"
    assert items["approve-A"].next == {"yes": "A", "no": None}


def test_without_approval_the_flow_counts_only_its_own_items():
    spec = seq(step("A"), step("B"), step("C"))
    assert len(compile_(spec, limits=ItemLimits(items=3)).items) == 3
    with pytest.raises(ItemRejected, match="at most 2"):
        compile_(spec, limits=ItemLimits(items=2))


def test_default_limits_apply_when_none_are_given():
    assert DEFAULT_LIMITS == ItemLimits()
    assert len(compile_(seq(*[step(f"s{i}") for i in range(DEFAULT_LIMITS.items)])).items) == DEFAULT_LIMITS.items


# -- acceptance: every legal projection is accepted by validate_add and round-trips ------------------

@pytest.mark.parametrize("name", sorted(LEGAL))
def test_every_legal_projection_passes_validate_add(name):
    c = compile_(LEGAL[name])
    accepted = validate_add(EMPTY, c.items, roles=ROLES)
    assert [i.key for i in accepted] == [i.key for i in c.items]


@pytest.mark.parametrize("name", sorted(LEGAL))
def test_every_item_round_trips_and_keeps_its_flow_id(name):
    c = compile_(LEGAL[name], flow_id="f42")
    for it in c.items:
        assert it.flow_id == "f42"
        assert Item.from_record(it.to_fields()) == it


@pytest.mark.parametrize("name", sorted(LEGAL))
def test_compiled_steps_are_already_form_bound(name):
    from blast.core.items import bind_form
    c = compile_(LEGAL[name])
    for it in c.items:
        if it.role is not None:
            assert bind_form(it, None, None) == it


# -- t195: planner@n turn as non-minting root parent (Step 2 of spec) -------------------------

def _creator_turn(key="planner@2"):
    """A synthetic director turn item used as the flow's root parent."""
    return Item(key=key, input_prompt="plan the work", role="planner", next="done")


def test_creator_turn_is_not_in_compiled_items():
    """When creator.key is used as root parent it must NOT be re-emitted into compiled.items."""
    creator = _creator_turn()
    c = compile_(step("impl"), creator=creator)
    keys = [it.key for it in c.items]
    assert creator.key not in keys, f"turn {creator.key!r} must not be re-minted in compiled.items"


def test_children_parent_is_creator_key():
    """Top-level flow steps must be filed with parent == creator.key."""
    creator = _creator_turn()
    c = compile_(step("impl"), creator=creator)
    items = by_key(c)
    assert items["impl"].parent == creator.key


def test_gate_card_is_creator_key_for_single_step_review():
    """A single-step review with creator → gate card == creator.key; not in compiled.items."""
    creator = _creator_turn()
    c = compile_(review(step("impl")), creator=creator)
    items = by_key(c)
    # impl is a single-step review; card == impl (not the creator key)
    # But the creator must still not be re-minted
    assert creator.key not in [it.key for it in c.items]
    assert items["impl"].parent == creator.key


def test_multi_step_review_inner_group_still_minted():
    """Multi-step review: inner group card IS still minted (has flow_id), creator turn is NOT."""
    creator = _creator_turn()
    c = compile_(review(seq(step("A"), step("B"))), creator=creator)
    keys = [it.key for it in c.items]
    assert creator.key not in keys
    # Inner group card exists
    group_key = "A-group"
    assert group_key in keys
    items = by_key(c)
    assert items[group_key].flow_id is not None
    assert items["A"].parent == group_key
    assert items[group_key].parent == creator.key

