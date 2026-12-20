"""Work-item forms: templates, diff, permissions, core / extension validation, next mapping
(docs/design/work-item-forms.md section 4)."""
import re

import pytest

from blast.core.common import expand_record
from blast.core.forms import (parse_form_doc,
    
    BUILTIN_TEMPLATES, SHARED_FIELDS, Field, FormRejected, Template, apply_form_defaults, apply_template_diff,
    diff_template, get_template,
    RESERVED_FIELDS, check_reserved, load_templates, parse_template_id, resolve_next_value, type_label, validate_form,
    file_value, preview_of, text_too_long,
)
from blast.core.items import Item


# -- fields and templates --------------------------------------------------------------------

def test_field_rejects_bad_definitions():
    for kw in ({"type": "blob"}, {"fill": "robot"}, {"type": "choice"}, {"options": ("a",)},
               {"type": "ref", "kind": "tape"}, {"kind": "file"},
               {"type": "choice", "options": ("a",), "recommended": "b"}):
        with pytest.raises(ValueError):
            Field("x", **kw)
    with pytest.raises(ValueError):
        Field("Bad Name")


def test_creator_fields_are_locked_by_default():
    assert Field("goal", fill="creator").is_locked
    assert not Field("goal", fill="creator", locked=False).is_locked
    assert Field("x", locked=True).is_locked and not Field("x").is_locked


def test_legacy_person_fields_remain_editable_inputs():
    field = Field.from_dict({"name": "answer", "fill": "person"})
    assert field.fill == "input" and not field.is_locked


def test_field_round_trips_through_a_dict_with_only_non_defaults():
    f = Field("verdict", "choice", "ok?", options=("pass", "fail"), required=True, core=True)
    d = f.to_dict()
    assert d == {"name": "verdict", "type": "choice", "label": "ok?", "options": ["pass", "fail"],
                 "required": True, "core": True}
    assert Field.from_dict(d) == f
    with pytest.raises(ValueError):
        Field.from_dict({"name": "x", "bogus": 1})


def test_builtin_templates_hold_role_fields_only():
    assert set(BUILTIN_TEMPLATES) == {"planner", "explorer", "implementer", "tester", "reviewer", "chair", "discussant", "human"}
    for t in BUILTIN_TEMPLATES.values():
        assert t.version == (3 if t.name == "implementer" else 1)
        assert not set(RESERVED_FIELDS) & {f.name for f in t.fields}
    assert BUILTIN_TEMPLATES["planner"].fields[1:] == SHARED_FIELDS and BUILTIN_TEMPLATES["human"].fields == ()
    assert BUILTIN_TEMPLATES["planner"].fields[0].name == "notes"
    assert BUILTIN_TEMPLATES["reviewer"].id == "reviewer@1"
    assert BUILTIN_TEMPLATES["reviewer"].field("verdict").options == ("pass", "fail", "redesign")
    assert BUILTIN_TEMPLATES["explorer"].field("findings").required
    assert BUILTIN_TEMPLATES["implementer"].field("pr") is None


def test_template_ids_parse_and_resolve_against_the_loaded_version():
    assert parse_template_id("review@3") == ("review", 3) and parse_template_id("review") == ("review", None)
    for bad in ("", "@2", "review@x"):
        with pytest.raises(ValueError):
            parse_template_id(bad)
    assert get_template("reviewer@1").name == "reviewer" and get_template("reviewer").version == 1
    with pytest.raises(ValueError, match="version 1, not 2"):
        get_template("reviewer@2")
    with pytest.raises(ValueError, match="unknown template"):
        get_template("nope")


def test_config_overrides_fields_adds_removes_and_bumps_the_version():
    cfg = {"reviewer": {"fields": [{"name": "verdict", "type": "choice", "options": ["pass", "fail", "partial"],
                                    "required": True, "core": True},
                                   {"name": "score", "type": "number"},
                                   {"name": "findings", "remove": True}]},
           "triage": {"version": 4, "fields": [{"name": "severity", "type": "number"}]}}
    ts = load_templates(cfg)
    r = ts["reviewer"]
    assert r.id == "reviewer@2" and r.field("verdict").options == ("pass", "fail", "partial")
    assert r.field("score").type == "number" and r.field("findings") is None
    assert ts["triage"].id == "triage@4" and [f.name for f in ts["triage"].fields] == ["severity", "lang", "output_lang"]
    assert [f.name for f in r.fields][-2:] == ["lang", "output_lang"]  # the shared fields stay last after an override
    assert BUILTIN_TEMPLATES["reviewer"].version == 1  # the built-ins are untouched
    assert load_templates(None) == BUILTIN_TEMPLATES
    with pytest.raises(ValueError):
        load_templates({"reviewer": {"version": 0}})
    assert get_template("reviewer@2", ts).version == 2


# -- diff ------------------------------------------------------------------------------------

def test_diff_template_records_added_removed_and_changed_fields():
    base = BUILTIN_TEMPLATES["reviewer"]
    assert diff_template(base, base.fields) == {}
    custom = [f for f in base.fields if f.name != "verdict"]
    custom = [Field.from_dict({**f.to_dict(), "required": True}) if f.name == "findings" else f for f in custom]
    custom.append(Field("score", "number", "0-10"))
    d = diff_template(base, custom)
    assert d == {"added": [{"name": "score", "type": "number", "label": "0-10"}], "removed": ["verdict"],
                 "changed": {"findings": {"required": [False, True]}}}
    assert apply_template_diff(base, d) == tuple(f for f in custom if f.name != "score") + (custom[-1],)


def test_diff_accepts_plain_dicts_and_tracks_options():
    base = BUILTIN_TEMPLATES["reviewer"]
    custom = [f.to_dict() for f in base.fields]
    custom[[f["name"] for f in custom].index("verdict")]["options"] = ["pass", "fail", "redesign", "partial"]
    d = diff_template(base, custom)
    assert d == {"changed": {"verdict": {"options": [("pass", "fail", "redesign"), ("pass", "fail", "redesign", "partial")]}}}
    assert apply_template_diff(base, d)[[f.name for f in base.fields].index("verdict")].options == (
        "pass", "fail", "redesign", "partial")


def test_form_doc_takes_each_section_as_written():
    body = "## Title\n\n- a < b && c &lt; d\n- List<str>, refs/<task>/x\n```\n  <notes>\n</summary>\n```"
    doc = f"\n<findings>\n\n{body}\n\n</findings>  \n\n<notes>\n</notes>\n<summary>\nOne.\n</summary>"
    assert parse_form_doc(doc, ["summary", "findings", "notes"]) == {"findings": body, "summary": "One."}


@pytest.mark.parametrize("doc, message", [
    ("<findigns>\nx\n</findigns>", "unknown tag <findigns>"),
    ("<findings>\nx\n</findings>\n<note>\ny\n</note>", "line 4: unknown tag <note>"),
    ("hello\n<findings>\nx\n</findings>", "line 1: text outside"),
    ("<findings>x</findings>", "unknown tag|text outside"),
    ("<findings>\nx\n</finding>", "no closing </findings>"),
    ("<findings>\nx\n</findings>\n<findings>\ny\n</findings>", "written twice"),
    ("<findings>\nx\n</findings>\ny\n</findings>", "line 4: text outside"),
    ("\n", "no field section"),
])
def test_form_doc_refuses_what_it_would_have_to_guess(doc, message):
    with pytest.raises(ValueError, match=message):
        parse_form_doc(doc, ["findings", "notes"])


def test_reserved_record_fields_are_refused_with_a_hint():
    for name, hint in (("input_prompt", "item input_prompt"), ("summary", "--summary"), ("refs", "--ref")):
        with pytest.raises(ValueError, match=hint):
            check_reserved([Field("ok"), {"name": name}])
        with pytest.raises(ValueError, match=name):
            load_templates({"reviewer": {"fields": [{"name": name, "type": "text"}]}})
        with pytest.raises(ValueError, match=name):
            load_templates({"fresh": {"fields": [{"name": name, "remove": True}]}})
        with pytest.raises(FormRejected, match=hint):
            validate_form([Field("ok")], {name: "x"}, filler="agent")
    assert load_templates({"fresh": {"fields": [{"name": "a"}]}})["fresh"].id == "fresh@1"


# -- validation ------------------------------------------------------------------------------

def reviewer():
    return _own_fields("reviewer")


def _own_fields(role):
    """A built-in template without the shared fields."""
    t = BUILTIN_TEMPLATES[role]
    return Template(t.name, t.version, tuple(f for f in t.fields if f not in SHARED_FIELDS))


def test_a_complete_agent_form_validates():
    form, warnings = validate_form(reviewer(), {"verdict": "pass", "findings": "none"}, filler="agent")
    assert form == {"verdict": "pass", "findings": "none"} and warnings == []


def test_types_options_and_unknown_fields_are_rejected_together():
    with pytest.raises(FormRejected) as e:
        validate_form(reviewer(), {"findings": 3, "verdict": "maybe", "bogus": "x"}, filler="agent")
    msg = str(e.value)
    assert "findings: expected text" in msg and "verdict" in msg and "bogus" in msg
    assert len(e.value.errors) == 3


def test_number_and_ref_kinds_are_checked():
    t = [Field("n", "number"), Field("u", "ref", kind="url"), Field("p", "ref", kind="pr"),
         Field("f", "ref", kind="file", multi=True)]
    form, _ = validate_form(t, {"n": 2.5, "u": "https://x.io/a", "p": "#12", "f": ["a.py"]}, filler="agent")
    assert form["n"] == 2.5
    validate_form(t, {"p": "https://github.com/o/r/pull/3"}, filler="agent")
    for bad in ({"n": True}, {"n": "2"}, {"u": "ftp://x"}, {"p": "pr one"}, {"f": [""]}):
        with pytest.raises(FormRejected):
            validate_form(t, bad, filler="agent")


def test_fill_permissions():
    t = [Field("q", "text", fill="input", required=True), Field("a", "text"),
         Field("c", "text", fill="input")]
    with pytest.raises(FormRejected, match="q: filled by input, not by output"):
        validate_form(t, {"q": "x"}, filler="agent", complete=False)
    with pytest.raises(FormRejected, match="c: filled by input, not by output"):
        validate_form(t, {"c": "x"}, filler="agent", complete=False)
    assert validate_form(t, {"q": "yes"}, filler="input")[0] == {"q": "yes"}
    # an input provider may prefill any field
    assert validate_form(t, {"q": "p", "a": "a", "c": "c"}, filler="input", complete=False)[0] == {
        "q": "p", "a": "a", "c": "c"}
    with pytest.raises(ValueError):
        validate_form(t, {}, filler="robot")


def test_locked_fields_cannot_change_but_may_be_repeated():
    t = [Field("k", fill="creator", value="v"), Field("m")]
    with pytest.raises(FormRejected, match="k: locked"):
        validate_form(t, {"k": "other"}, filler="creator", complete=False)
    validate_form(t, {"k": "v"}, filler="creator", complete=False)
    # a locked field nobody prefilled can still be set by its filler
    form, _ = validate_form([Field("k", fill="agent", locked=True)], {"k": "v"}, filler="agent")
    assert form == {"k": "v"}


def test_every_missing_required_field_rejects():
    with pytest.raises(FormRejected, match="verdict: required, missing") as e:
        validate_form(reviewer(), {}, filler="agent")
    assert e.value.errors == ["verdict: required, missing"]
    t = _own_fields("explorer")
    with pytest.raises(FormRejected, match="findings: required, missing") as e:
        validate_form(t, {}, filler="agent")
    assert e.value.errors == ["findings: required, missing"]
    form, warnings = validate_form(t, {"findings": "found x"}, filler="agent")
    assert warnings == [] and form == {"findings": "found x"}
    # empty values count as missing; a draft is not checked for completeness
    with pytest.raises(FormRejected):
        validate_form(reviewer(), {"verdict": ""}, filler="agent")
    assert validate_form(reviewer(), {}, filler="agent", complete=False)[1] == []


def test_only_the_fillers_own_required_fields_are_expected():
    t = [Field("q", fill="input", required=True), Field("a", required=True, fill="agent")]
    form, warnings = validate_form(t, {"q": "Postgres."}, filler="input")
    assert form == {"q": "Postgres."} and warnings == []
    assert validate_form(BUILTIN_TEMPLATES["human"], {}, filler="input")[0] == {}


# -- next ------------------------------------------------------------------------------------

def test_single_and_list_next_pass_through():
    assert resolve_next_value("review", {}) == ["review"]
    assert resolve_next_value(["a", "b"], {}) == ["a", "b"]
    assert resolve_next_value("done", {}) == ["done"]
    assert resolve_next_value(None, {}) is None and resolve_next_value("", {}) is None


def test_explicit_next_wins_and_empty_is_deliberate():
    assert resolve_next_value("review", {}, "fix") == ["fix"]
    assert resolve_next_value("review", {}, ["fix", "docs"]) == ["fix", "docs"]
    assert resolve_next_value("review", {}, "") is None and resolve_next_value("review", {}, []) is None
    assert resolve_next_value({"pass": "merge"}, {"verdict": "pass"}, "fix") == ["fix"]
    with pytest.raises(ValueError):
        resolve_next_value(None, {}, [1])


def test_choice_mapped_next_follows_the_form_answer():
    m = {"pass": "merge", "fail": None}
    assert resolve_next_value(m, {"verdict": "pass"}) == ["merge"]
    assert resolve_next_value(m, {"verdict": "fail"}) is None
    assert resolve_next_value(m, {"verdict": "other"}) is None
    assert resolve_next_value(m, {}) is None
    y = {"yes": "done", "no": None}
    assert resolve_next_value(y, {"merged": "yes", "commit": "abc"}) == ["done"]
    assert resolve_next_value(y, {"merged": "no"}) is None
    assert resolve_next_value({"pass": ["a", "b"]}, {"verdict": "pass"}) == ["a", "b"]


# -- the item declaration is its own record fields -------------------------------------------

def test_an_item_folds_legacy_declaration_into_a_prompt_preserving_refs():
    it = Item.from_record({"key": "a", "role": "explorer", "title": "Find the leak", "goal": "in pool.py",
                           "constraints": ["no new deps"], "refs": [{"type": "file", "value": "pool.py"}]})
    assert it.to_fields() == {"key": "a", "input_prompt": "Find the leak\n\nin pool.py\n\n- no new deps",
                              "refs": [{"type": "file", "value": "pool.py"}],
                              "role": "explorer", "model": None, "after": [], "max_attempts": 3,
                              "final": False, "group": None}
    bare = Item.from_record({"key": "b", "role": "explorer", "title": "T"}).to_fields()
    assert not {"goal", "constraints", "refs", "why", "payload"} & set(bare)
    assert expand_record({"kind": "msg", "action": "ITEM", "key": "a", "goal": "G\nmore"}).get("title") is None


def test_long_prose_wall_emits_structure_warning_while_structured_lists_do_not():
    wall = "This is a dense unstructured prose paragraph without any bullet points or headings. " * 6
    _, warnings = validate_form(reviewer(), {"verdict": "pass", "findings": wall}, filler="agent")
    assert len(warnings) == 1 and "findings: long prose wall" in warnings[0]
    structured = ("### Key Findings\n"
                  "- **[HIGH] Root cause** — concise explanation.\n"
                  "  - Evidence: `blast/core/forms.py:124`.\n") * 4
    _, warnings = validate_form(reviewer(), {"verdict": "pass", "findings": structured}, filler="agent")
    assert warnings == []


# -- question fields: background, option notes, Other ----------------------------------------

def _q(**kw):
    base = dict(type="choice", label="Which?", options=("a", "b"), recommended="a", background="why", fill="input")
    base.update(kw)
    return Field("q", **base)


def test_question_attributes_belong_to_choice_fields_and_round_trip():
    f = _q(option_notes={"a": "keeps it", "b": "drops it"}, allow_other=True)
    assert Field.from_dict(f.to_dict()) == f
    assert Field("x").to_dict() == {"name": "x", "type": "text"}  # old records stay as they were
    for kw in ({"background": "why"}, {"allow_other": True}, {"option_notes": {"a": "x"}}):
        with pytest.raises(ValueError):
            Field("x", **kw)
    with pytest.raises(ValueError):
        _q(option_notes={"zzz": "not an option"})


def test_other_text_answers_a_choice_only_when_allowed():
    for allowed, ok in ((True, True), (False, False)):
        schema = (_q(allow_other=allowed),)
        if ok:
            form, _ = validate_form(schema, {"q": "something else"}, filler="input")
            assert form["q"] == "something else"
        else:
            with pytest.raises(FormRejected):
                validate_form(schema, {"q": "something else"}, filler="input")
    with pytest.raises(FormRejected):  # blank Other text is no answer
        validate_form((_q(allow_other=True, required=True),), {"q": "   "}, filler="input")


def test_see_attached_stub_emits_warning_but_real_content_does_not():
    for stub in ("See attached findings.", "see the attachment", "See ref for details"):
        _, warnings = validate_form(reviewer(), {"verdict": "pass", "findings": stub}, filler="agent")
        assert len(warnings) == 1 and "'see attached' stub" in warnings[0]
    _, warnings = validate_form(reviewer(), {"verdict": "pass", "findings": "- **Leak** — in `pool.py:3`."}, filler="agent")
    assert warnings == []


# -- union types: harness constraints ---------------------------------------------------------

UNION = [{"text": {"len_lt": 200}}, {"file": {"exists_in": "refs"}}]


@pytest.mark.parametrize("bad", [
    [{"text": {"len_max": 200}}],          # a constraint the harness does not have
    [{"file": {"len_lt": 200}}],           # a constraint on the wrong base
    [{"text": {"len_lt": 0}}],             # an argument it refuses
    [{"file": {"exists_in": "/tmp"}}],
    [{"blob": {}}],                        # an unknown base
    [],
])
def test_union_type_with_an_unknown_or_misused_constraint_is_an_invalid_definition(bad):
    with pytest.raises(ValueError):
        Field("findings", bad)


def test_union_type_round_trips_and_labels():
    f = Field.from_dict({"name": "findings", "type": UNION})
    assert Field.from_dict(f.to_dict()) == f and f.to_dict()["type"] == UNION
    assert type_label(f.type) == "text(len_lt=200) | file(exists_in=refs)"


def test_union_value_matches_the_variant_of_its_shape():
    f = Field("findings", UNION)
    exists = {"refs/t1/a-1-findings.md"}.__contains__
    ok = ["x" * 199, {"type": "file", "value": "refs/t1/a-1-findings.md"}]
    for v in ok:
        assert validate_form([f], {"findings": v}, filler="agent", file_exists=exists)[0]["findings"] == v
    bad = {"x" * 200: "200 chars, must be under 200",
           ("refs/t1/nope.md",): "does not exist",
           ("docs/a.md",): "is not under refs/",
           3: "expected text(len_lt=200) | file(exists_in=refs)"}
    for v, why in bad.items():
        v = {"type": "file", "value": v[0]} if isinstance(v, tuple) else v
        with pytest.raises(FormRejected, match=re.escape(why)):
            validate_form([f], {"findings": v}, filler="agent", file_exists=exists)
    with pytest.raises(FormRejected, match="no file store"):   # nothing to check exists_in against
        validate_form([f], {"findings": ok[1]}, filler="agent")


# -- generic self-checks: boolean, matches, equals, defaults ----------------------------------

def _errors(schema, values, **kw):
    with pytest.raises(FormRejected) as e:
        validate_form(schema, values, filler="agent", **kw)
    return e.value.errors


def test_boolean_takes_only_bools():
    t = [Field("ok", "boolean", required=True)]
    for v in (True, False):
        assert validate_form(t, {"ok": v}, filler="agent")[0] == {"ok": v}
    for bad in ("true", 1, 0):
        assert _errors(t, {"ok": bad}) == ["ok: expected a boolean"]


def test_matches_compares_with_a_filled_target():
    t = [Field("lang", fill="creator", value="zh"), Field("out", required=True, matches="lang")]
    assert validate_form(t, {"out": "zh"}, filler="agent")[0] == {"lang": "zh", "out": "zh"}
    assert _errors(t, {"out": "en"}) == ["out: 'en' does not match lang ('zh')"]
    assert _errors(t, {}) == ["out: required, missing (must match lang='zh')"]
    assert validate_form(t, {"out": "en"}, filler="agent", complete=False)[0]["out"] == "en"
    assert Field.from_dict(t[1].to_dict()) == t[1]


def test_matches_is_skipped_when_the_target_or_an_optional_value_is_empty():
    t = [Field("lang", fill="creator"), Field("out", required=True, matches="lang")]
    assert validate_form(t, {"out": "en"}, filler="agent")[0] == {"out": "en"}
    assert _errors(t, {}) == ["out: required, missing"]
    optional = [Field("lang", fill="creator", value="zh"), Field("out", matches="lang")]
    assert validate_form(optional, {}, filler="agent")[0] == {"lang": "zh"}


def test_equals_gates_a_report():
    t = [Field("checked", "boolean", required=True, equals=True)]
    assert validate_form(t, {"checked": True}, filler="agent")[0] == {"checked": True}
    assert _errors(t, {"checked": False}) == ["checked: must be True, got False"]
    assert _errors(t, {}) == ["checked: required, missing (must be True)"]
    choice = [Field("c", "choice", options=("yes", "no"), equals="yes")]
    assert _errors(choice, {"c": "no"}) == ["c: must be 'yes', got 'no'"]
    assert validate_form(choice, {}, filler="agent")[0] == {}
    off = Field("off", "boolean", equals=False)
    assert Field.from_dict(off.to_dict()) == off and off.to_dict()["equals"] is False


def test_invalid_matches_is_refused():
    for bad in ("out", "Bad Name", "", 3):
        with pytest.raises(ValueError, match="matches"):
            Field("out", matches=bad)
    with pytest.raises(ValueError, match="matches unknown field 'nope'"):
        load_templates({"reviewer": {"fields": [{"name": "out", "matches": "nope"}]}})
    assert load_templates({"reviewer": {"fields": [{"name": "out", "matches": "lang"}]}})
    assert _errors([Field("out", matches="nope")], {}, complete=False) == ["out: matches unknown field 'nope'"]


def test_form_defaults_fill_only_unset_creator_fields():
    t = (Field("a", fill="creator"), Field("b", fill="creator", value="mine"), Field("c"),
         Field("d", fill="creator", value=""), Field("e", fill="creator"))
    out = apply_form_defaults(t, {"a": "x", "b": "x", "c": "x", "d": "x", "e": "", "zzz": "x"})
    assert [f.value for f in out] == ["x", "mine", None, "x", None]
    assert apply_form_defaults(t, None) == t and apply_form_defaults(t, {}) == t


def test_core_values_picks_the_filled_core_fields():
    from blast.core.forms import Field, Template, core_values
    flds = (Field("risk", "choice", options=("low", "high"), core=True), Field("score", "number", core=True),
            Field("note"), Field("empty", core=True))
    values = {"risk": "high", "score": 0, "note": "x", "empty": ""}
    assert core_values(flds, values) == {"risk": "high", "score": 0}
    assert core_values(Template("t", 1, flds), values) == {"risk": "high", "score": 0}
    assert core_values([f.to_dict() for f in flds], values) == {"risk": "high", "score": 0}


def test_builtin_templates_are_the_coding_fleets():
    from blast.core.fleet import builtin_coding_fleet
    fleet = builtin_coding_fleet()
    assert SHARED_FIELDS == fleet.shared_fields
    assert BUILTIN_TEMPLATES == fleet.templates()  # Field equality covers halt_on
    assert BUILTIN_TEMPLATES["reviewer"].field("verdict").halt_on == ("fail", "redesign")
    assert BUILTIN_TEMPLATES["explorer"].field("recommendation") is None


@pytest.mark.parametrize("first,second", [("forms", "fleet"), ("fleet", "forms")])
def test_forms_and_fleet_import_in_either_order(first, second):
    import subprocess
    import sys
    from pathlib import Path
    # a fresh interpreter with the ``blast.core`` init stubbed out, so ``first`` really is imported first
    code = f"""
import importlib, sys, types
import blast
core = types.ModuleType("blast.core")
core.__path__ = [blast.__path__[0] + "/core"]
sys.modules["blast.core"] = core
importlib.import_module("blast.core.{first}")
importlib.import_module("blast.core.{second}")
from blast.core.forms import BUILTIN_TEMPLATES, SHARED_FIELDS
assert BUILTIN_TEMPLATES["reviewer"].fields[-2:] == SHARED_FIELDS
"""
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).parent.parent)


def test_text_takes_a_stored_file_that_exists():
    schema = [Field("body")]
    value = file_value("refs/t1/a.md", "x" * 400)
    assert value["chars"] == 400 and len(value["preview"]) == 200
    assert validate_form(schema, {"body": value}, filler="agent", file_exists=lambda p: True)[0]["body"] == value
    for bad, exists in ((value, False), (file_value("docs/a.md"), True)):
        with pytest.raises(FormRejected):
            validate_form(schema, {"body": bad}, filler="agent", file_exists=lambda p: exists)


def test_preview_is_the_first_paragraph_and_keeps_a_cut_tests_ref():
    cite = "tests: refs/t1/impl.tests.json"
    assert preview_of("one\n\ntwo") == "one"
    assert preview_of("y" * 300 + "\n" + cite).endswith("\n" + cite)


def test_only_text_that_may_be_a_file_is_stored_as_one():
    union = Field.from_dict({"name": "f", "type": [{"text": {"len_lt": 200}}, {"file": {"exists_in": "refs"}}]})
    assert text_too_long(union, "x" * 200) and not text_too_long(union, "x" * 199)
    assert text_too_long(Field("f"), "x" * 301) and not text_too_long(Field("f"), "x" * 300)
    assert not text_too_long(Field("lang", inline=True), "x" * 301) and not text_too_long(Field("f", "ref"), "x" * 301)
    assert validate_form([union], {"f": "x" * 250}, filler="agent", spill=True)[0]["f"] == "x" * 250


def test_inline_matches_and_equals_values_are_never_stored_as_files():
    long = "x" * 301
    for f in (Field("a", inline=True), Field("a", matches="b"), Field("a", equals="y")):
        assert not text_too_long(f, long)
    assert text_too_long(Field("lang"), long)  # no name is special


def test_a_header_is_not_counted_toward_the_long_text_limit():
    from blast.core.ref_header import document
    head = ("Cache trace", "LRU misses fall after warm-up")
    assert not text_too_long(Field("f"), document(*head, "x" * 300))  # 300 body chars stay inline
    assert text_too_long(Field("f"), document(*head, "x" * 301))  # the body is what is measured
    assert text_too_long(Field("f"), "x" * 301)  # without a header nothing changes


def test_view_attributes_round_trip_and_are_checked():
    f = Field("c", "choice", options=("yes", "no"), tones={"yes": "warn", "no": ""}, display="chip")
    assert Field.from_dict(f.to_dict()) == f
    s = Field("s", display="compact", summary_of="t", inline=True)
    assert Field.from_dict(s.to_dict()) == s
    for bad in ({"display": "big"}, {"summary_of": "a"}, {"inline": "yes"}, {"tones": {"yes": "pass"}}):
        with pytest.raises(ValueError):
            Field("a", **bad)
    for tones in ({"maybe": "pass"}, {"yes": "red"}):
        with pytest.raises(ValueError):
            Field("c", "choice", options=("yes",), tones=tones)
    with pytest.raises(ValueError, match="summary_of unknown field"):
        load_templates({"x": {"fields": [{"name": "a", "summary_of": "gone"}]}})


def test_builtin_view_attributes():
    t = BUILTIN_TEMPLATES
    assert t["implementer"].field("lang").inline
    assert t["reviewer"].field("findings").display == "body"
    assert t["reviewer"].field("tests") is None
    assert t["reviewer"].field("test_stats") is None
    assert t["implementer"].field("test_stats").summary_of == "tests"
    assert t["explorer"].field("findings").display == "body"
    assert t["discussant"].field("changed_mind").tones == {"yes": "warn", "no": ""}


def test_field_schema_versions_and_bound_values():
    from blast.core.forms import FormSpec

    def v2(**attrs):
        return Field.from_dict({"name": "setting", **attrs}, schema_version=2)

    scalar = Field.from_dict({"name": "setting", "type": ["text"]})
    sequence = v2(type=["text"], required=True)
    assert scalar.is_union and not scalar.multi
    assert sequence.multi and not sequence.is_union
    for invalid in ("one", []):
        with pytest.raises(FormRejected):
            validate_form([sequence], {"setting": invalid}, filler="agent")
    assert validate_form([sequence], {"setting": ["one"]}, filler="agent")[0]["setting"] == ["one"]
    for typ, value in [("boolean", False), ("number", 0)]:
        f = v2(type=typ, default=value)
        assert f.default is value and f.value is value
        assert Field.from_dict(f.to_dict()) == f
    option = {"value": "reviewer", "description": "Review changes."}
    role = v2(type="role", default="reviewer", options=[option])
    assert "Review changes." in role.instructions()
    assert "本项取值：null" in role.instructions({"setting": None})
    for invalid in ("tester", {"role": None}, {"role": "reviewer"}):
        with pytest.raises(FormRejected):
            validate_form([role], {"setting": invalid}, filler="creator")
    with pytest.raises(ValueError, match="invalid default"):
        v2(type="role", default="tester", options=[option])
    custom = FormSpec.parse(None, None, {"schema_version": 2, "fields": [
        {"name": "setting", "type": ["text"], "fill": "creator", "default": ["a"]}]})
    bound = FormSpec.parse(None, None, custom.with_values({"setting": ["b"]}))
    assert bound.schema()[0].default == ["a"] and bound.schema()[0].value == ["b"]
    assert bound.prefilled() == {"setting": ["b"]}


def test_role_shorthand_is_scoped_to_untyped_v2_declarations():
    def parse(**kw):
        return Field.from_dict({"name": "delegate", **kw}, schema_version=2)

    review = parse(default="role:reviewer")
    assert (review.type, review.phase, review.options, review.default) == ("role", "after", ("reviewer",), "reviewer")
    tdd = parse(fill="input", options=[{"value": "role:tester", "description": "First"}])
    assert (tdd.phase, tdd.default, tdd.option_notes) == ("before", None, {"tester": "First"})
    assert Field.from_dict(tdd.to_dict()) == tdd
    assert parse(type="text", default="role:tester").default == "role:tester"
    assert Field.from_dict({"name": "x", "default": "role:tester"}).type == "text"
    for opts in (["role:"], ["role:tester", "other"], ["role:tester", "role:tester"]):
        with pytest.raises(ValueError):
            parse(options=opts)
    with pytest.raises(ValueError):
        parse(fill="input", default="role:tester", phase="after")
