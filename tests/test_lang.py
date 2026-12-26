"""The shared ``lang`` form field and the project's default language (task t78)."""
import json
from pathlib import Path

import pytest

from blast.agents import EXPLORER, PLANNER
from blast.agents.prompting import (comment_prompt, director_prompt, form_input_lines, form_output_lines,
                                    item_work, worker_prompt)
from blast.agents.runner import RunContext
from blast import BlastEngine
from blast.cli import main
from blast.core.forms import (BUILTIN_TEMPLATES, SHARED_FIELDS, Field, FormRejected, diff_template, load_templates,
                              validate_form)
from blast.core.items import Item, ItemRejected, RoleTraits, comment_work, item_schema, items_of, report_schema
from blast.setup.projects import ProjectError, init_project, load_project, project_lang, set_lang
from fakes import FakeEmbedder, bound_engine

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), "human": RoleTraits(),
         PLANNER: RoleTraits(directs="planned")}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("BLAST_PROJECT", "BLAST_HOME", "BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(k, raising=False)


# -- the field ------------------------------------------------------------------------------

def test_agent_templates_hold_the_shared_fields_and_human_holds_none():
    for name, t in BUILTIN_TEMPLATES.items():
        assert t.fields[-2:] == SHARED_FIELDS if name != "human" else t.fields == (), name
    triage = load_templates({"triage": {"fields": [{"name": "x"}]}})["triage"]
    assert triage.fields[-2:] == SHARED_FIELDS
    assert load_templates({"human": {"fields": [{"name": "x"}]}})["human"].fields == (Field("x"),)


def test_custom_forms_gain_no_field_and_diffs_do_not_special_case_lang():
    custom = Item("c", "C", EXPLORER, form={"fields": [{"name": "answer", "required": True}]})
    assert [f.name for f in item_schema(custom)] == ["answer"]
    base = BUILTIN_TEMPLATES["reviewer"]
    diff = diff_template(base, [f for f in base.fields if f.name not in ("lang", "output_lang")])
    assert diff == {"removed": ["lang", "output_lang"]}


def test_a_form_without_output_lang_still_validates():
    old = (Field("findings", required=True),)
    assert validate_form(old, {"findings": "ok"}, filler="agent")[0] == {"findings": "ok"}


def _input(work, name):
    if "input_form" in work:
        return work["input_form"]["values"].get(name)
    return next((f["value"] for f in work["form_inputs"] if f["name"] == name), None)


def _entries(e):
    return e.get_blackboard_state()["tasks"]["t1"]["entries"]


def test_new_items_store_the_default_and_a_creator_value_wins(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    set_lang(tmp_path, e.project_id, "zh")
    e = BlastEngine(str(tmp_path), embedder=FakeEmbedder(), project=e.project_id)
    e.declare_task(None, title="T")
    items = [Item("a", "A", EXPLORER, form={"lang": "German"}), Item("b", "B", EXPLORER),
             Item("c", "C", EXPLORER, form={"fields": [{"name": "lang", "fill": "creator"}]}),
             Item("h", "H", "human")]
    assert e.add_items("t1", items, roles=ROLES) == ["a", "b", "c", "h"]
    on = items_of(_entries(e))
    assert on["a"].form == {"lang": "German"} and on["b"].form == {"lang": "zh"} and not on["h"].form
    assert on["c"].form["fields"][0]["value"] == "zh"
    set_lang(tmp_path, e.project_id, "fr")  # a re-add after the default changed is still the same item
    e = BlastEngine(str(tmp_path), embedder=FakeEmbedder(), project=e.project_id)
    assert e.add_items("t1", items, roles=ROLES) == []
    e.yield_items("t1", "b", [Item("b/k", "K", EXPLORER)], roles=ROLES)
    assert items_of(_entries(e))["b/k"].form == {"lang": "fr"}


@pytest.mark.no_auto_output_lang
def test_report_must_repeat_the_lang_input(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item("a", "A", EXPLORER, form={"lang": "zh"})], roles=ROLES)
    for form, error in (({}, "output_lang: required, missing \\(must match lang='zh'\\)"),
                        ({"output_lang": "en"}, "does not match lang"),
                        ({"output_lang": "zh", "lang": "en"}, "lang: locked")):
        with pytest.raises(ItemRejected, match=error):
            e.report_item("t1", "a", "Done.", roles=ROLES, form={"findings": "ok", **form})
    e.report_item("t1", "a", "Done.", roles=ROLES, form={"findings": "ok", "output_lang": "zh"})
    form = next(r for r in _entries(e) if r.get("action") == "REPORT")["form"]
    assert form["lang"] == "zh" and form["output_lang"] == "zh"


def test_an_item_stored_without_the_default_gets_it_on_read(tmp_path):
    old = Item("a", "A", EXPLORER, template="explorer@1")
    schema = report_schema(old, form_defaults={"lang": "zh"})
    assert next(f for f in schema if f.name == "lang").value == "zh"
    t = {"entries": [], "title": "T"}
    assert _input(item_work(old, t, form_defaults={"lang": "zh"}), "lang") == "zh"


# -- the project setting --------------------------------------------------------------------

def test_project_lang_round_trips_and_old_project_json_loads(tmp_path):
    init_project(tmp_path, "p", roots=[])
    pj = tmp_path / "projects" / "p" / "project.json"
    assert "lang" not in json.loads(pj.read_text()) and load_project(tmp_path, "p").lang is None
    set_lang(tmp_path, "p", " zh ")
    assert json.loads(pj.read_text())["lang"] == "zh" and project_lang(tmp_path, "p") == "zh"
    set_lang(tmp_path, "p", None)
    assert "lang" not in json.loads(pj.read_text()) and project_lang(tmp_path, "p") is None
    for bad in ("", "  ", "a\nb", "x" * 41):
        with pytest.raises(ProjectError):
            set_lang(tmp_path, "p", bad)
    assert project_lang(tmp_path, "gone") is None


def test_cli_project_lang_sets_prints_and_unsets(tmp_path, capsys):
    init_project(tmp_path, "p", roots=[])
    home = ["--home", str(tmp_path), "--project", "p"]
    assert main(home + ["set", "--project"]) == 0
    assert "lang      en (global default)" in capsys.readouterr().out
    assert main(home + ["set", "--lang", "简体中文"]) == 0
    assert project_lang(tmp_path, "p") == "简体中文"
    capsys.readouterr()
    assert main(home + ["set", "--project", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["lang"] == "简体中文"
    assert main(home + ["project", "show"]) == 0
    assert "lang      简体中文" in capsys.readouterr().out
    assert main(home + ["set", "--unset-lang"]) == 0
    assert project_lang(tmp_path, "p") is None


# -- prompts --------------------------------------------------------------------------------

def _ctx(tmp_path, work, role, item, resume=False):
    return RunContext(home=Path(tmp_path), project="p", task="t1", role=role, author="x", cwd="/c", work=work,
                      session_id="s", resume=resume, item=item)


def _work(tmp_path, role, key, item_lang, proj_lang, **add):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item(key, "A", role, form={"lang": item_lang} if item_lang else None)], roles=ROLES, **add)
    t = e.get_blackboard_state()["tasks"]["t1"]
    return item_work(items_of(t["entries"])[key], t, form_defaults={"lang": proj_lang} if proj_lang else None)


def _check_blocks(work, p, lang):
    assert _input(work, "lang") == lang and "lang" not in [f["name"] for f in work["output_form"]["fields"]]
    assert f"Form inputs (locked):\n- lang: {lang} — Language" in p
    assert "含义：Required language" in p
    assert "<output_form>" in p and "`output_lang` (text, required, matches `lang`)" in p
    assert "<language>" not in p and "<own_form>" not in p and "`lang` (text" not in p


@pytest.mark.parametrize("item_lang, lang", [("German", "German"), (None, "en")])
def test_worker_prompt_renders_both_form_blocks(tmp_path, item_lang, lang):
    work = _work(tmp_path, EXPLORER, "a", item_lang, None)
    _check_blocks(work, worker_prompt(_ctx(tmp_path, work, EXPLORER, "a")), lang)


@pytest.mark.parametrize("item_lang, lang", [("German", "German"), (None, "en")])
def test_planner_prompt_renders_both_form_blocks(tmp_path, item_lang, lang):
    work = _work(tmp_path, PLANNER, "planner", item_lang, None, from_handler=True)
    _check_blocks(work, director_prompt(_ctx(tmp_path, work, PLANNER, "planner")), lang)
    reply = {**work, "reply": {"reply": "t1.9", "text": "Why?", "author": "human", "pending": True, "refs": [],
                               "earlier": [], "expanded": []}}
    _check_blocks(work, director_prompt(_ctx(tmp_path, reply, PLANNER, "planner")), lang)


def test_constraints_and_multi_line_inputs_render():
    text = "\n".join(form_output_lines([{"name": "ok", "type": "boolean", "required": True, "equals": True},
                                        {"name": "w", "type": "text", "equals": "yes"}], None))
    assert "`ok` (boolean, required, must be true)" in text and "`w` (text, optional, must be yes)" in text
    assert form_input_lines([{"name": "n", "value": "a\nb", "label": "L."}])[1] == "- n: — L.\n    a\n    b"
    assert form_input_lines([{"name": "n", "value": "a"}])[1] == "- n: a"


def _comment(tmp_path, asker_lang, by="a"):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item("a", "A", EXPLORER, form={"lang": asker_lang} if asker_lang else None),
                       Item("h", "Which?", "human", by=by)], roles=ROLES)
    t = e.get_blackboard_state()["tasks"]["t1"]
    work = comment_work(t, "h", shared_fields=SHARED_FIELDS, form_defaults={"lang": "zh"})
    work["reply"] = {"reply": "t1.9", "text": "Why?", "author": "human", "earlier": []}
    return work


def test_comment_turn_inherits_the_asking_items_lang(tmp_path):
    work = _comment(tmp_path, "en")
    assert _input(work, "lang") == "en"
    p = comment_prompt(_ctx(tmp_path, work, EXPLORER, "h"))
    assert "<input_form>" in p and "- lang: en — " in p and "lang: zh" not in p and "<language>" not in p
    assert "<input_form>" not in comment_prompt(_ctx(tmp_path, work, EXPLORER, "h", resume=True))


def test_comment_turn_without_an_asker_falls_back_to_the_default(tmp_path):
    assert _input(_comment(tmp_path, "en", by=None), "lang") == "zh"


def test_planner_board_rules_summarise_the_shared_fields(tmp_path):
    from blast.agents.roles import _role_form_note, planner_system
    assert "lang" not in _role_form_note("explorer") and "lang" not in _role_form_note("planner")
    init_project(tmp_path, "p", roots=[])
    ctx = _ctx(tmp_path, {}, PLANNER, "planner")
    summary = "Shared form fields (all roles): lang[input] (default: {}), output_lang*"
    assert summary.format("en") in planner_system(ctx)
    set_lang(tmp_path, "p", "zh")
    assert summary.format("zh") in planner_system(ctx)


def test_protocols_hold_one_generic_form_rule():
    from blast.agents.prompting import read_prompt
    protocol, worker = read_prompt("PROTOCOL.md"), read_prompt("WORKER.md")
    assert "<input_form>" in protocol and "<output_form>" in protocol
    for text in (protocol, worker):
        assert "Language" not in text and "`lang`" not in text


# -- end to end through the CLI -------------------------------------------------------------

def _cli(e, capsys, *argv):
    code = main(list(argv), engine=e)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.no_auto_output_lang
def test_cli_report_exits_3_until_output_lang_matches(tmp_path, capsys, monkeypatch):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item("a", "A", EXPLORER, next="done", form={"lang": "zh"})], roles=ROLES)
    monkeypatch.setenv("BLAST_ITEM", "a")
    report = ("bb", "report", "--summary", "Done.", "--field", "findings=ok")
    for extra, error in (((), "output_lang: required, missing (must match lang='zh')"),
                         (("--field", "output_lang=en"), "output_lang: 'en' does not match lang ('zh')")):
        code, _, err = _cli(e, capsys, *report, *extra)
        assert code == 3 and error in err and "nothing was written" in err
    assert not [r for r in _entries(e) if r.get("action") == "REPORT"]
    code, _, err = _cli(e, capsys, *report, "--field", "output_lang=zh")
    assert code == 0, err


@pytest.mark.no_auto_output_lang
def test_a_custom_form_without_output_lang_reports_and_shows(tmp_path, capsys):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    old = {"fields": [{"name": "answer", "required": True}, {"name": "lang", "locked": True}]}
    e.add_items("t1", [Item("a", "A", EXPLORER, form=old)], roles=ROLES)
    e.report_item("t1", "a", "Done.", roles=ROLES, form={"answer": "yes"})
    code, out, err = _cli(e, capsys, "bb", "show", "t1", "--item", "a")
    assert code == 0 and "answer" in out and "output_lang" not in out, err


def test_comment_turn_falls_back_when_the_asking_item_holds_no_lang(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item("a", "A", EXPLORER, form={"fields": [{"name": "x"}]}),
                       Item("h", "Which?", "human", by="a")], roles=ROLES)
    t = e.get_blackboard_state()["tasks"]["t1"]
    assert not items_of(t["entries"])["h"].form
    assert _input(comment_work(t, "h", shared_fields=SHARED_FIELDS, form_defaults={"lang": "zh"}), "lang") == "zh"
