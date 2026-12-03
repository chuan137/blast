"""``FormSpec`` and the callers that read an item's form through it."""
from dataclasses import replace

import pytest

from blast.cli import _new_item_fields
from blast.core.forms import load_templates
from blast.core.items import Item, ItemRejected, approval_values, bind_form, item_schema

CUSTOM = {"fields": [{"name": "ok", "type": "choice", "options": ["yes", "no"], "fill": "person"}]}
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
    assert {k: it.to_fields()[k] for k in ("template", "template_diff", "form")} == {
        k: rec[k] for k in ("template", "template_diff", "form")}


def test_custom_field_dicts_are_stored_as_given():
    assert bind_form(Item("a", "A", "human", form=CUSTOM)).form == CUSTOM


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
