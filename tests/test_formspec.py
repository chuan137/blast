"""``FormSpec`` and the callers that read an item's form through it."""
from dataclasses import replace

import pytest

from blast.cli import _new_item_fields
from blast.core.forms import load_templates
from blast.core.items import Item, ItemRejected, approval_values, bind_form, item_schema

CUSTOM = {"fields": [{"name": "ok", "type": "choice", "options": ["yes", "no"], "fill": "input"}]}
DIFF = {"added": [{"name": "urgent", "type": "boolean", "fill": "creator"}]}


@pytest.mark.parametrize("extra", [{"template": "human"}, {"template_diff": DIFF}])
@pytest.mark.parametrize("role", ["human", None])
def test_custom_fields_beside_a_template_are_refused_on_write(role, extra):
    with pytest.raises(ItemRejected, match="whole schema"):
        bind_form(Item("a", "A", role, form=CUSTOM, **extra))


def test_a_stored_record_with_both_still_reads():
    rec = {"key": "a", "title": "A", "role": "human", "template": "nope", "template_diff": DIFF, "form": CUSTOM}
    it = Item.from_record(rec)
    assert [f.name for f in item_schema(it)] == ["ok"]
    wire = it.to_fields()
    assert wire["template"] == "nope" and wire["template_diff"] == DIFF
    assert "form" not in wire and wire["output_form"]["fields"][0]["fill"] == "output"


def test_legacy_unbound_approval_choice_is_a_human_output():
    item = bind_form(Item("a", "A", "human", form=CUSTOM))
    assert item.output_form == {"fields": [{**CUSTOM["fields"][0], "fill": "output"}]}
    assert CUSTOM["fields"][0]["fill"] == "input"


def test_approval_values_reads_a_template_human_item():
    templates = load_templates({"human": {"fields": CUSTOM["fields"]}})
    it = bind_form(Item("a", "A", "human"), templates)
    assert it.form is None
    assert approval_values(it, templates) == {"ok": "yes"}
    assert approval_values(replace(it, template="human@99"), templates) is None
    assert approval_values(bind_form(Item("b", "B", "human"))) is None


def test_new_item_fields_applies_template_diff(engine):
    item = {"key": "a", "title": "A", "role": "implementer", "template_diff": DIFF}
    assert _new_item_fields(engine, item, {"urgent": "true"})["urgent"].type == "boolean"
    assert "urgent" in _new_item_fields(engine, {**item, "template": "implementer"}, {"urgent": "true"})
    assert list(_new_item_fields(engine, item, CUSTOM)) == ["ok"]


@pytest.mark.parametrize("legacy", [
    {"name": "answer", "fill": "person"},
    {"name": "answer", "fill": "input", "locked": False},
])
def test_legacy_human_answers_and_context_round_trip(legacy):
    rec = {"key": "qa", "title": "Choose", "role": "human", "form": {"fields": [
        {"name": "topic", "fill": "input", "value": "release"},
        {"name": "detail", "fill": "input", "locked": True},
        legacy,
    ]}}
    item = Item.from_record(rec)
    assert item.input_form["values"] == {"topic": "release"}
    assert item.output_form["fields"] == [{"name": "answer", "fill": "output"}]
    assert [(f.name, f.fill, f.is_locked) for f in item_schema(Item.from_record(item.to_fields()))] == [
        ("topic", "input", True), ("detail", "input", True), ("answer", "output", False)]


def test_v2_schema_preserves_role_switch_multivalues_and_default():
    custom = {"schema_version": 2, "fields": [
        {"name": "paths", "type": ["text"], "fill": "input"},
        {"name": "review", "type": "role", "options": ["reviewer"], "default": "reviewer"},
        {"name": "notes", "type": "text", "default": "empty"},
    ], "values": {"paths": ["a", "b"], "review": None}}
    item = bind_form(Item("a", "A", "implementer", form=custom))
    assert item.input_form["values"] == {"paths": ["a", "b"], "review": None}
    assert [f["name"] for f in item.output_form["fields"]] == ["review", "notes"]
    paths, review, notes = item_schema(Item.from_record(item.to_fields()))
    assert paths.multi and paths.value == ["a", "b"]
    assert review.value == {"role": None} and notes.value == notes.default == "empty"


@pytest.mark.parametrize("form", [
    {"fields": []},
    {"fields": [{"name": "answer", "fill": "unknown"}]},
    {"fields": [{"type": "text"}]},
    {"fields": [None]},
    {"fields": [{"name": "ok"}], "schema_version": 7},
])
def test_bad_old_schema_reads_but_cannot_be_bound(form):
    item = Item.from_record({"key": "qa", "title": "A", "role": "human", "form": form})
    assert item.title == "A"
    with pytest.raises(ItemRejected):
        bind_form(item)


def test_separate_fields_have_unique_names_and_consistent_directions():
    inputs = {"fields": [{"name": "topic"}]}
    for field in ({"name": "topic"}, {"name": "detail", "fill": "input"}):
        with pytest.raises(ItemRejected):
            bind_form(Item("q", "Q", "human", input_form=inputs, output_form={"fields": [field]}))


def test_custom_input_prefills_are_typed_and_can_disable_delegation():
    with pytest.raises(ItemRejected, match="expected a boolean"):
        bind_form(Item("bad", "Bad", "explorer", input_form={
            "fields": [{"name": "active", "type": "boolean"}], "values": {"active": "no"}}))
    item = bind_form(Item("a", "A", "implementer", input_form={"values": {"review": None}},
                          output_form={"fields": [{"name": "review", "type": "role", "role": "reviewer"}]}))
    assert item_schema(item)[0].value == {"role": None}
