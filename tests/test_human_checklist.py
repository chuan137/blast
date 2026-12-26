"""A ``human`` checklist: ticks are stored on the item, the last required one writes its REPORT
(docs/design/buddy-ui-plan.md, Phase 1)."""
import json
import urllib.error
import urllib.request

import pytest

from blast import embeddings
from blast.cli import main
from blast.core import BlastEngine
from blast.setup.projects import init_project
from fakes import FakeEmbedder, bound_engine
from blast.core.forms import FormSpec, checklist_complete, checklist_summary, todo_fields
from blast.core.items import ItemRejected, folded, items_of, ready
from blast.agents.traits import default_role_traits

ROLES = default_role_traits()
THREE = [{"id": "a", "text": "seed vault"}, {"id": "b", "text": "push", "cmd": "git push"},
         {"id": "c", "text": "verify"}]


@pytest.fixture
def eng(tmp_path):
    e = bound_engine(str(tmp_path))
    e.declare_task("t1", "deploy", goal="ship it")
    return e


def card(key="ops", todos=THREE, **extra):
    return {"key": key, "title": "do by hand", "role": "human", "next": "done",
            "form": FormSpec.custom_wire(todo_fields(todos)), **extra}


def task(eng):
    return eng.get_blackboard_state()["tasks"]["t1"]


def state(eng, key="ops"):
    return folded(task(eng))[key]


def check(eng, patch, key="ops"):
    return eng.check_human_item("t1", key, patch, roles=ROLES)


def actions(eng):
    t = task(eng)
    return [r["action"] for r in t["entries"] + t["patches"]]


def test_ticks_are_stored_then_the_last_one_reports(eng):
    eng.add_items("t1", [card()], roles=ROLES)
    for name, ticked in (("a", {"a": True}), ("b", {"a": True, "b": True})):
        assert check(eng, {name: True}) == {"settled": False, "form_values": ticked}
        assert state(eng)["state"] == "open"
        assert state(eng)["form_values"] == ticked  # re-read from the board
        assert "REPORT" not in actions(eng)
    res = check(eng, {"c": True})
    assert res["settled"] and state(eng)["state"] == "done"
    report = next(r for r in task(eng)["entries"] if r["id"] == res["report_id"])
    assert report["summary"]["title"] == "完成 3/3 项待办：seed vault"
    assert report["summary"]["points"] == ["[x] seed vault", "[x] push", "[x] verify"]
    assert report["form"] == {"a": True, "b": True, "c": True}


def test_untick_and_repeat(eng):
    eng.add_items("t1", [card()], roles=ROLES)
    check(eng, {"a": True})
    before = len(actions(eng))
    check(eng, {"a": True})
    assert len(actions(eng)) == before  # nothing changed, nothing written
    assert check(eng, {"a": False})["form_values"] == {"a": False}
    assert state(eng)["state"] == "open"


def test_required_text_slot_holds_the_card_open(eng):
    todos = [{"id": "push", "text": "push"}, {"id": "image_tag", "text": "built tag", "type": "text"},
             {"id": "extra", "text": "tidy", "required": False}]
    eng.add_items("t1", [card(todos=todos)], roles=ROLES)
    assert not check(eng, {"push": True})["settled"]
    assert state(eng)["state"] == "open"
    res = check(eng, {"image_tag": "v1.2"})
    assert res["settled"] and res["form_values"] == {"push": True, "image_tag": "v1.2"}
    report = next(r for r in task(eng)["entries"] if r["id"] == res["report_id"])
    assert "image_tag: v1.2" in report["summary"]["points"]


def test_the_settling_patch_may_clear_an_optional_value(eng):
    todos = [{"id": "a", "text": "push"}, {"id": "note", "text": "note", "type": "text", "required": False}]
    eng.add_items("t1", [card(todos=todos)], roles=ROLES)
    check(eng, {"note": "old"})
    res = check(eng, {"a": True, "note": ""})
    assert res["settled"] and res["form_values"] == {"a": True}
    report = next(r for r in task(eng)["entries"] if r["id"] == res["report_id"])
    assert report["form"] == {"a": True} and report["summary"]["points"] == ["[x] push"]


@pytest.mark.parametrize("bad", [["x"], {"x": 1}, 3, []])
def test_upsert_refuses_a_non_string_id(eng, bad):
    with pytest.raises(ValueError, match="id must be a string"):
        eng.upsert_human_todos("t1", "release", [{"id": bad, "text": "one"}], roles=ROLES)
    assert not items_of(task(eng)["entries"])


def test_cli_ask_output_fields_hold_the_card(eng, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_ITEM", raising=False)
    eng.add_items("t1", [{"key": "plan", "title": "plan", "role": "planner"}], roles=ROLES, from_handler=True)
    ask = ["bb", "ask", "Release", "--task", "t1", "--item", "plan", "--todos", json.dumps(THREE[:1])]
    assert main(ask + ["--output-fields", '[{"name": "a"}]'], engine=eng) == 2  # clashes with the to-do
    assert main(ask + ["--output-fields", '[{"name": "image_tag", "required": true}]'], engine=eng) == 0
    capsys.readouterr()
    key = next(k for k in items_of(task(eng)["entries"]) if k != "plan")
    assert not check(eng, {"a": True}, key=key)["settled"]
    assert check(eng, {"image_tag": "v1"}, key=key)["settled"]


def test_settling_activates_next(eng):
    eng.add_items("t1", [card(next="verify"),
                         {"key": "verify", "title": "verify", "role": "implementer", "staged": True,
                          "next": "done"}], roles=ROLES)
    assert state(eng, "verify")["state"] == "staged"
    check(eng, {"a": True, "b": True, "c": True})
    assert state(eng, "verify")["state"] == "open"
    assert [i.key for i in ready(task(eng))] == ["verify"]


def test_settling_resumes_the_parent_planner(eng):
    eng.add_items("t1", [{"key": "plan", "title": "plan", "role": "planner"}], roles=ROLES, from_handler=True)
    eng.yield_items("t1", "plan", [card()], roles=ROLES)
    assert [i.key for i in ready(task(eng))] == []
    check(eng, {"a": True, "b": True, "c": True})
    assert [i.key for i in ready(task(eng))] == ["plan"]


def test_a_plain_report_keeps_the_ticks(eng):
    eng.add_items("t1", [card()], roles=ROLES)
    check(eng, {"a": True, "b": True})
    eng.report_item("t1", "ops", "done by hand", roles=ROLES, author="human", form={"c": True})
    assert state(eng)["form_values"] == {"a": True, "b": True, "c": True}


@pytest.mark.parametrize("key,patch,why", [
    ("ops", {"nope": True}, "not a field"),
    ("ops", {"a": "yes"}, "expected a boolean"),
    ("ops", {}, "nothing to check"),
    ("work", {"a": True}, "only a 'human' item"),
    ("later", {"a": True}, "is staged"),
    ("gone", {"a": True}, "is done"),
])
def test_refusals_write_nothing(eng, key, patch, why):
    eng.add_items("t1", [card(), card("later", staged=True), card("gone"),
                         {"key": "work", "title": "work", "role": "implementer"}], roles=ROLES)
    check(eng, {"a": True, "b": True, "c": True}, key="gone")
    before = actions(eng)
    with pytest.raises(ItemRejected, match=why):
        check(eng, patch, key=key)
    assert actions(eng) == before


def test_nothing_required_never_settles(eng):
    spec = todo_fields([{"id": "a", "text": "maybe", "required": False}])
    eng.add_items("t1", [card(todos=[{"id": "a", "text": "maybe", "required": False}])], roles=ROLES)
    assert not checklist_complete(FormSpec.parse(None, None, FormSpec.custom_wire(spec)), {"a": True})
    assert not check(eng, {"a": True})["settled"]


def test_long_checklist_summary_fits(eng):
    todos = [{"id": f"x{i}", "text": "长" * 400} for i in range(12)]
    eng.add_items("t1", [card(todos=todos)], roles=ROLES)
    assert check(eng, {f"x{i}": True for i in range(12)})["settled"]
    summary = checklist_summary(todo_fields(todos), {f"x{i}": True for i in range(12)})
    assert summary["points"][-1].startswith("… 另 ")


def test_upsert_appends_to_the_open_list_then_starts_another(eng):
    first = eng.upsert_human_todos("t1", "release", [{"text": "one"}], roles=ROLES)
    assert first == {"key": "human-todos", "fields": ["todo_1"], "created": True}
    eng.upsert_human_todos("t1", "ignored", [{"text": "two"}], roles=ROLES)
    item = items_of(task(eng)["entries"])["human-todos"]
    assert item.title == "release" and [f["name"] for f in item.form["fields"]] == ["todo_1", "todo_2"]
    assert not check(eng, {"todo_1": True}, key="human-todos")["settled"]
    eng.upsert_human_todos("t1", "release", [{"text": "three"}], roles=ROLES)
    assert state(eng, "human-todos")["form_values"] == {"todo_1": True}
    assert check(eng, {"todo_2": True, "todo_3": True}, key="human-todos")["settled"]
    assert eng.upsert_human_todos("t1", "again", [{"text": "four"}], roles=ROLES)["key"] == "human-todos-2"


def test_cli_ask_check_show(eng, capsys, monkeypatch):
    def run(*argv):
        code = main(list(argv), engine=eng)
        out = capsys.readouterr()
        assert code == 0, out.err
        return out.out

    monkeypatch.delenv("BLAST_ITEM", raising=False)
    eng.add_items("t1", [{"key": "plan", "title": "plan", "role": "planner"}], roles=ROLES, from_handler=True)
    run("bb", "ask", "Release by hand", "--todos", json.dumps(THREE), "--task", "t1", "--item", "plan")
    key = next(k for k in items_of(task(eng)["entries"]) if k != "plan")

    run("bb", "check", f"t1/{key}", "a")
    shown = run("bb", "show", f"t1/{key}")
    block = shown[shown.index("checklist:"):].split("\n")[1:6]
    assert [line.rstrip() for line in block] == [
        "  [x] seed vault  (a)",
        "  [ ] push  (b)",
        "      `git push`",
        "  [ ] verify  (c)",
        f"  tick: blast bb check t1/{key} FIELD  (a value: FIELD=VALUE)",
    ]
    assert "[x] seed vault  (a)" in run("bb", "show", "t1")

    run("bb", "check", f"t1/{key}", "b=true", "c")
    assert state(eng, key)["state"] == "done"
    done = run("bb", "show", f"t1/{key}")
    assert "[x] verify  (c)" in done and "tick:" not in done


def test_cli_todo(eng, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_ITEM", raising=False)
    assert main(["bb", "todo", "t1", "push it", "--cmd", "git push"], engine=eng) == 0
    out = capsys.readouterr().out
    assert "[ ] push it  (todo_1)" in out and "`git push`" in out
    monkeypatch.setenv("BLAST_ITEM", "plan")  # an agent's run may not tick for a person
    assert main(["bb", "check", "t1/human-todos", "todo_1"], engine=eng) == 3


def test_http_todos_and_check(tmp_path, start_server):
    init_project(tmp_path, "p", roots=[str(tmp_path)])
    e = BlastEngine(str(tmp_path), project="p")
    e.declare_task("t1", "deploy")
    srv = start_server(FakeEmbedder("m"))

    def call(path, body=None):
        req = urllib.request.Request(srv.url + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with embeddings._DIRECT.open(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def served():
        items = call("/api/state?project=p")[1]["tasks"][0]["items"]
        return next(i for i in items if i["key"] == "human-todos")

    base = {"project": "p", "task": "t1"}
    code, res = call("/api/tasks/todos", {**base, "todos": [{"id": "a", "text": "one"}, {"id": "b", "text": "two"}]})
    assert code == 200 and res["key"] == "human-todos", res
    code, res = call("/api/items/check", {**base, "item": "human-todos", "form": {"a": True}})
    assert code == 200 and res["settled"] is False and res["form_values"] == {"a": True}, res
    assert served()["state"] == "waiting" and served()["output_form"]["values"] == {"a": True}
    call("/api/tasks/todos", {**base, "todos": [{"id": "c", "text": "three"}]})
    assert [f["name"] for f in served()["output_form"]["fields"]] == ["a", "b", "c"]
    assert call("/api/items/check", {**base, "item": "human-todos", "form": {"zz": True}})[0] == 409
    assert call("/api/items/check", {**base, "item": "human-todos"})[0] == 400
    assert call("/api/tasks/todos", base)[0] == 400
    assert call("/api/tasks/todos", {**base, "todos": [{"id": ["x"], "text": "bad"}]})[0] == 400
    code, res = call("/api/items/check", {**base, "item": "human-todos", "form": {"b": True, "c": True}})
    assert code == 200 and res["settled"] is True and res["id"] == res["report_id"], res
    assert served()["state"] == "done"


def test_human_checklist_keeps_creator_context_out_of_answers(eng):
    item = {"key": "ops", "input_prompt": "Ship", "role": "human",
            "input_form": {"fields": [{"name": "goal", "required": True}], "values": {"goal": "release"}},
            "output_form": {"fields": todo_fields(THREE[:2])}}
    eng.add_items("t1", [item], roles=ROLES)
    with pytest.raises(ItemRejected, match="locked"):
        check(eng, {"goal": "edit"})
    assert not check(eng, {"a": True})["settled"]
    result = check(eng, {"b": True})
    report = next(r for r in task(eng)["entries"] if r["id"] == result["report_id"])
    assert report["summary"]["points"] == ["[x] seed vault", "[x] push"]
    assert "goal" not in report["summary"]["title"]
