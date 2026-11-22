"""Work-item forms: templates, diff, permissions, core / extension validation, next mapping
(docs/design/work-item-forms.md section 4)."""
import pytest

from blast.core.common import expand_record
from blast.core.forms import (
    BUILTIN_TEMPLATES, Field, FormRejected, Template, apply_template_diff, diff_template, get_template,
    SUMMARY_MAX_CHARS, goal_title, load_templates, parse_template_id, resolve_next_value, validate_form,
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


def test_field_round_trips_through_a_dict_with_only_non_defaults():
    f = Field("verdict", "choice", "ok?", options=("pass", "fail"), required=True, core=True)
    d = f.to_dict()
    assert d == {"name": "verdict", "type": "choice", "label": "ok?", "options": ["pass", "fail"],
                 "required": True, "core": True}
    assert Field.from_dict(d) == f
    with pytest.raises(ValueError):
        Field.from_dict({"name": "x", "bogus": 1})


def test_builtin_templates_have_the_common_fields_and_role_extensions():
    assert set(BUILTIN_TEMPLATES) == {"planner", "explorer", "implementer", "reviewer", "chair", "discussant", "human"}
    for t in BUILTIN_TEMPLATES.values():
        assert t.version == 1 and {"goal", "summary", "refs"} <= {f.name for f in t.fields}
        assert t.field("goal").is_locked or t.name == "human"
    assert BUILTIN_TEMPLATES["reviewer"].id == "reviewer@1"
    assert BUILTIN_TEMPLATES["reviewer"].field("verdict").options == ("pass", "fail")
    assert BUILTIN_TEMPLATES["explorer"].field("findings").required
    assert BUILTIN_TEMPLATES["implementer"].field("pr").kind == "pr"
    assert all(f.fill == "person" for f in BUILTIN_TEMPLATES["human"].fields if f.name != "goal")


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
                                   {"name": "refs", "remove": True}]},
           "triage": {"version": 4, "fields": [{"name": "severity", "type": "number"}]}}
    ts = load_templates(cfg)
    r = ts["reviewer"]
    assert r.id == "reviewer@2" and r.field("verdict").options == ("pass", "fail", "partial")
    assert r.field("score").type == "number" and r.field("refs") is None and r.field("findings")
    assert ts["triage"].id == "triage@4" and ts["triage"].field("summary")
    assert BUILTIN_TEMPLATES["reviewer"].version == 1  # the built-ins are untouched
    assert load_templates(None) == BUILTIN_TEMPLATES
    with pytest.raises(ValueError):
        load_templates({"reviewer": {"version": 0}})
    assert get_template("reviewer@2", ts).version == 2


# -- diff ------------------------------------------------------------------------------------

def test_diff_template_records_added_removed_and_changed_fields():
    base = BUILTIN_TEMPLATES["reviewer"]
    assert diff_template(base, base.fields) == {}
    custom = [f for f in base.fields if f.name != "refs"]
    custom = [Field.from_dict({**f.to_dict(), "required": True}) if f.name == "findings" else f for f in custom]
    custom.append(Field("score", "number", "0-10"))
    d = diff_template(base, custom)
    assert d == {"added": [{"name": "score", "type": "number", "label": "0-10"}], "removed": ["refs"],
                 "changed": {"findings": {"required": [False, True]}}}
    assert apply_template_diff(base, d) == tuple(f for f in custom if f.name != "score") + (custom[-1],)


def test_diff_accepts_plain_dicts_and_tracks_options():
    base = BUILTIN_TEMPLATES["reviewer"]
    custom = [f.to_dict() for f in base.fields]
    custom[[f["name"] for f in custom].index("verdict")]["options"] = ["pass", "fail", "partial"]
    d = diff_template(base, custom)
    assert d == {"changed": {"verdict": {"options": [("pass", "fail"), ("pass", "fail", "partial")]}}}
    assert apply_template_diff(base, d)[[f.name for f in base.fields].index("verdict")].options == (
        "pass", "fail", "partial")


# -- validation ------------------------------------------------------------------------------

def reviewer():
    t = BUILTIN_TEMPLATES["reviewer"]
    return Template(t.name, t.version, tuple(
        Field.from_dict({**f.to_dict(), "value": "Check the diff.\nMore."}) if f.name == "goal" else f
        for f in t.fields))


def test_a_complete_agent_form_validates_and_carries_the_creators_goal():
    form, warnings = validate_form(reviewer(), {"summary": "Looks right.", "verdict": "pass",
                                                "findings": "none", "refs": ["a.py", "t1.3"]}, filler="agent")
    assert form["goal"].startswith("Check the diff.") and form["verdict"] == "pass" and warnings == []


def test_types_options_and_unknown_fields_are_rejected_together():
    with pytest.raises(FormRejected) as e:
        validate_form(reviewer(), {"summary": 3, "verdict": "maybe", "bogus": "x", "refs": "a.py"}, filler="agent")
    msg = str(e.value)
    assert "summary: expected text" in msg and "verdict" in msg and "bogus" in msg and "refs: expected a list" in msg
    assert len(e.value.errors) == 4


def test_number_and_ref_kinds_are_checked():
    t = [Field("n", "number"), Field("u", "ref", kind="url"), Field("p", "ref", kind="pr"),
         Field("f", "ref", kind="file", multi=True)]
    form, _ = validate_form(t, {"n": 2.5, "u": "https://x.io/a", "p": "#12", "f": ["a.py"]}, filler="agent")
    assert form["n"] == 2.5
    validate_form(t, {"p": "https://github.com/o/r/pull/3"}, filler="agent")
    for bad in ({"n": True}, {"n": "2"}, {"u": "ftp://x"}, {"p": "pr one"}, {"f": [""]}):
        with pytest.raises(FormRejected):
            validate_form(t, bad, filler="agent")


def test_summary_is_capped():
    validate_form(reviewer(), {"summary": "x" * 1500, "verdict": "pass"}, filler="agent")
    with pytest.raises(FormRejected, match="1500"):
        validate_form(reviewer(), {"summary": "x" * 1501, "verdict": "pass"}, filler="agent")


def test_fill_permissions():
    t = [Field("q", "text", fill="person", required=True), Field("a", "text"), Field("c", "text", fill="creator")]
    with pytest.raises(FormRejected, match="q: filled by person, not by agent"):
        validate_form(t, {"q": "x"}, filler="agent", complete=False)
    with pytest.raises(FormRejected, match="c: filled by creator, not by agent"):
        validate_form(t, {"c": "x"}, filler="agent", complete=False)
    with pytest.raises(FormRejected, match="a: filled by agent, not by person"):
        validate_form(t, {"a": "x"}, filler="person", complete=False)
    assert validate_form(t, {"q": "yes"}, filler="person")[0] == {"q": "yes"}
    # a creator drafts any field
    assert validate_form(t, {"q": "p", "a": "a", "c": "c"}, filler="creator", complete=False)[0] == {
        "q": "p", "a": "a", "c": "c"}
    with pytest.raises(ValueError):
        validate_form(t, {}, filler="robot")


def test_locked_fields_cannot_change_but_may_be_repeated():
    t = reviewer()
    with pytest.raises(FormRejected, match="goal: locked"):
        validate_form(t, {"goal": "Something else", "summary": "s", "verdict": "pass"}, filler="agent")
    validate_form(t, {"goal": "Check the diff.\nMore.", "summary": "s", "verdict": "pass"}, filler="agent")
    # a locked field nobody prefilled can still be set by its filler
    form, _ = validate_form([Field("k", fill="agent", locked=True)], {"k": "v"}, filler="agent")
    assert form == {"k": "v"}


def test_every_missing_required_field_rejects():
    with pytest.raises(FormRejected, match="verdict: required, missing") as e:
        validate_form(reviewer(), {"summary": "ok"}, filler="agent")
    assert e.value.errors == ["verdict: required, missing"]
    t = BUILTIN_TEMPLATES["explorer"]
    explorer_with_goal = Template("explorer", 1, tuple(
        Field.from_dict({**f.to_dict(), "value": "g"}) if f.name == "goal" else f for f in t.fields))
    with pytest.raises(FormRejected, match="findings: required, missing") as e:
        validate_form(explorer_with_goal, {"summary": "done"}, filler="agent")
    assert e.value.errors == ["findings: required, missing"]
    form, warnings = validate_form(explorer_with_goal, {"summary": "done", "findings": "found x"}, filler="agent")
    assert warnings == [] and form["summary"] == "done" and form["findings"] == "found x"
    with pytest.raises(FormRejected, match="summary"):
        validate_form(t, {"findings": "x"}, filler="agent")
    # empty values count as missing; a draft is not checked for completeness
    with pytest.raises(FormRejected):
        validate_form(reviewer(), {"summary": "", "verdict": "pass"}, filler="agent")
    assert validate_form(reviewer(), {}, filler="agent", complete=False)[1] == []


def test_only_the_fillers_own_required_fields_are_expected():
    human = BUILTIN_TEMPLATES["human"]
    form, warnings = validate_form(
        Template("human", 1, tuple(Field.from_dict({**f.to_dict(), "value": "Which db?"}) if f.name == "goal" else f
                                   for f in human.fields)), {"summary": "Postgres."}, filler="person")
    assert form["summary"] == "Postgres." and warnings == []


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
    assert resolve_next_value(m, {"summary": "s", "verdict": "pass"}) == ["merge"]
    assert resolve_next_value(m, {"summary": "s", "verdict": "fail"}) is None
    assert resolve_next_value(m, {"summary": "s", "verdict": "other"}) is None
    assert resolve_next_value(m, {}) is None
    y = {"yes": "done", "no": None}
    assert resolve_next_value(y, {"merged": "yes", "commit": "abc"}) == ["done"]
    assert resolve_next_value(y, {"merged": "no"}) is None
    assert resolve_next_value({"pass": ["a", "b"]}, {"verdict": "pass"}) == ["a", "b"]


# -- goal is the title -----------------------------------------------------------------------

def test_the_title_is_the_goals_first_line():
    assert goal_title("\n  Find the leak  \nlook at pool.py") == "Find the leak" and goal_title(None) == ""
    long_line = ("Round 1 on t30 (simplify the blast bb CLI surface; design only, no code changes). "
                 "Your angle: Minimalist: the fewest verbs and flags that still cover every use.")
    assert goal_title(long_line) == "Round 1 on t30 (simplify the blast bb CLI surface; design only, no code changes)"
    it = Item.from_record({"key": "a", "role": "explorer", "goal": "Find the leak\nin pool.py"})
    assert it.title == "Find the leak" and it.to_fields()["goal"] == "Find the leak\nin pool.py"
    assert "title" not in it.to_fields() and it.to_state()["title"] == "Find the leak"
    old = Item.from_record({"key": "a", "role": "explorer", "title": "Old"})  # an old board's ITEM
    assert old.title == "Old" and old.to_fields()["goal"] == "Old"
    rec = expand_record({"kind": "msg", "action": "ITEM", "key": "a", "goal": "G\nmore"})
    assert rec["title"] == "G"


def test_long_prose_wall_emits_structure_warning_while_structured_lists_do_not():
    wall = "This is a dense unstructured prose paragraph without any bullet points or headings. " * 6
    _, warnings = validate_form(reviewer(), {"summary": "ok", "verdict": "pass", "findings": wall}, filler="agent")
    assert len(warnings) == 1 and "findings: long prose wall" in warnings[0]
    structured = ("### Key Findings\n"
                  "- **[HIGH] Root cause** — concise explanation.\n"
                  "  - Evidence: `blast/core/forms.py:124`.\n") * 4
    _, warnings = validate_form(reviewer(), {"summary": "ok", "verdict": "pass", "findings": structured}, filler="agent")
    assert warnings == []


def test_summary_field_reads_as_a_commit_message_and_keeps_its_cap():
    """docs/design/step-outputs-and-diff.md, Agent context: the summary is the commit message (why and
    the takeaway); the diff is recorded by the harness; the 1500-char cap stays."""
    for name, t in BUILTIN_TEMPLATES.items():
        f = t.field("summary")
        assert f is not None and f.required, name
        assert "commit message" in f.label and "why" in f.label and "diff" in f.label, name
        assert str(SUMMARY_MAX_CHARS) in f.label, name
    assert SUMMARY_MAX_CHARS == 1500
