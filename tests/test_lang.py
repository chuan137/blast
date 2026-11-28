"""The shared ``lang`` form field and the project's default language (task t78)."""
import json
from pathlib import Path

import pytest

from blast.agents import EXPLORER, PLANNER
from blast.agents.prompting import effective_lang, item_work, worker_prompt
from blast.agents.runner import RunContext
from blast.cli import main
from blast.core.forms import (BUILTIN_TEMPLATES, LANG_FIELD, Field, FormRejected, diff_template, load_templates,
                              validate_form)
from blast.core.items import Item, ItemRejected, RoleTraits, item_schema, items_of
from blast.core.projects import ProjectError, init_project, load_project, project_lang, set_lang
from fakes import FakeEmbedder, bound_engine

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), "human": RoleTraits(),
         PLANNER: RoleTraits(directs="planned")}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("BLAST_PROJECT", "BLAST_HOME", "BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(k, raising=False)


# -- the field ------------------------------------------------------------------------------

def test_every_builtin_template_has_one_optional_agent_filled_locked_lang():
    for t in BUILTIN_TEMPLATES.values():
        langs = [f for f in t.fields if f.name == "lang"]
        assert langs == [LANG_FIELD], t.name
        assert langs[0].fill == "agent" and langs[0].is_locked and not langs[0].required
    assert all(t.fields[-1] == LANG_FIELD for t in load_templates({"triage": {"fields": [{"name": "x"}]}}).values())


def test_creator_prefilled_lang_is_locked_and_an_empty_one_is_agent_fillable():
    fields = BUILTIN_TEMPLATES["explorer"].fields
    form, _ = validate_form(fields, {"findings": "ok", "lang": "de"}, filler="agent")
    assert form["lang"] == "de"
    form, _ = validate_form(fields, {"findings": "ok"}, filler="agent")  # lang stays optional
    assert "lang" not in form
    item = Item("x", "X", EXPLORER, template="explorer@1", form={"lang": "zh"})
    schema = item_schema(item)
    assert validate_form(schema, {"findings": "ok", "lang": "zh"}, filler="agent")[0]["lang"] == "zh"
    with pytest.raises(FormRejected, match="lang: locked"):
        validate_form(schema, {"findings": "ok", "lang": "en"}, filler="agent")


def test_board_refuses_an_agent_changing_a_prefilled_lang(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item("a", "A", EXPLORER, form={"lang": "zh"}), Item("b", "B", EXPLORER)], roles=ROLES)
    with pytest.raises(ItemRejected, match="locked"):
        e.report_item("t1", "a", "Done.", roles=ROLES, form={"findings": "ok", "lang": "en"})
    e.report_item("t1", "a", "Done.", roles=ROLES, form={"findings": "ok"})
    e.report_item("t1", "b", "Done.", roles=ROLES, form={"findings": "ok", "lang": "en"})
    reports = {r["item"]: r for r in e.get_blackboard_state()["tasks"]["t1"]["entries"] if r.get("action") == "REPORT"}
    assert reports["a"]["form"]["lang"] == "zh" and reports["b"]["form"]["lang"] == "en"


def test_custom_forms_and_template_diffs_gain_lang_and_a_creator_lang_wins_locked():
    custom = Item("c", "C", EXPLORER, form={"fields": [{"name": "answer", "required": True}]})
    assert [f.name for f in item_schema(custom)] == ["answer", "lang"]
    own = Item("c", "C", EXPLORER, form={"fields": [{"name": "answer"}, {"name": "lang", "value": "fr"}]})
    schema = item_schema(own)
    assert [f.name for f in schema] == ["answer", "lang"] and schema[1].is_locked
    with pytest.raises(FormRejected, match="locked"):
        validate_form(schema, {"lang": "en"}, filler="agent")
    base = BUILTIN_TEMPLATES["reviewer"]
    diff = diff_template(base, [f for f in base.fields if f.name != "lang"])
    assert diff == {}  # lang is never reported as removed
    removed = Item("r", "R", "reviewer", template="reviewer@1", template_diff={"removed": ["findings", "lang"]})
    assert [f.name for f in item_schema(removed)] == ["verdict", "tests", "test_stats", "lang"]


def test_a_form_without_lang_still_validates():
    old = (Field("findings", required=True),)
    assert validate_form(old, {"findings": "ok"}, filler="agent")[0] == {"findings": "ok"}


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

def _prompt(tmp_path, item_lang, proj_lang):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item("a", "A", EXPLORER, form={"lang": item_lang} if item_lang else None)], roles=ROLES)
    t = e.get_blackboard_state()["tasks"]["t1"]
    work = item_work(items_of(t["entries"])["a"], t, project_lang=proj_lang)
    ctx = RunContext(home=Path(tmp_path), project="p", task="t1", role=EXPLORER, author="x", cwd="/c", work=work,
                     session_id="s", resume=False, item="a")
    return work, worker_prompt(ctx)


def test_prompt_states_item_lang_over_project_lang(tmp_path):
    work, p = _prompt(tmp_path, "German", "zh")
    assert work["lang"] == "German" and "<language>" in p and "Write in German:" in p
    assert "The creator set the `lang` field" in p


def test_prompt_states_project_lang_and_asks_to_fill_the_empty_field(tmp_path):
    work, p = _prompt(tmp_path, None, "zh")
    assert work["lang"] == "zh" and "Write in zh:" in p and "`--field lang=zh`" in p


def test_prompt_without_any_lang_uses_english(tmp_path):
    work, p = _prompt(tmp_path, None, None)
    assert work["lang"] == "en" and "Write in en:" in p
    assert "`lang` (text, optional)" in p  # only the optional field listing
    assert effective_lang("", "  ") == "en" and effective_lang(None, "en") == "en"


def test_planner_board_rules_state_lang_once_with_the_project_default(tmp_path):
    from blast.agents.roles import _role_form_note, planner_system
    assert "lang" not in _role_form_note("explorer") and "lang" not in _role_form_note("planner")
    init_project(tmp_path, "p", roots=[])
    ctx = RunContext(home=Path(tmp_path), project="p", task="t1", role=PLANNER, author="pl", cwd="/c", work={},
                     session_id="s", resume=False, item="planner")
    assert "the project default, en" in planner_system(ctx)
    (tmp_path / "settings.json").write_text('{"lang":"German"}')
    assert "the project default, German" in planner_system(ctx)
    set_lang(tmp_path, "p", "zh")
    assert "the project default, zh" in planner_system(ctx)


def _planner_prompt(tmp_path, item_lang, proj_lang):
    from blast.agents.prompting import director_prompt
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="T")
    e.add_items("t1", [Item("planner", "Plan", PLANNER, form={"lang": item_lang} if item_lang else None)],
                roles=ROLES, from_handler=True)
    t = e.get_blackboard_state()["tasks"]["t1"]
    work = item_work(items_of(t["entries"])["planner"], t, project_lang=proj_lang)
    ctx = RunContext(home=Path(tmp_path), project="p", task="t1", role=PLANNER, author="pl", cwd="/c", work=work,
                     session_id="s", resume=False, item="planner")
    return director_prompt(ctx)


def test_planner_prompt_states_item_lang_over_project_lang(tmp_path):
    p = _planner_prompt(tmp_path, "German", "zh")
    assert "<language>" in p and "Write in German:" in p and "Write in zh" not in p
    assert "The creator set the `lang` field" in p


def test_planner_prompt_states_project_lang_alone(tmp_path):
    p = _planner_prompt(tmp_path, None, "zh")
    assert "<language>" in p and "Write in zh:" in p and "`--field lang=zh`" in p


def test_planner_prompt_without_any_lang_uses_english(tmp_path):
    p = _planner_prompt(tmp_path, None, None)
    assert "Write in en:" in p
