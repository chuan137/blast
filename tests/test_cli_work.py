"""Work items, people, review: blast bb report / show / add / approve / ..."""
import contextlib
import json
import os
import re

import pytest

from blast.cli import main
from blast.core.items import Item, items_of
from conftest import AGENT_RUN_ENV
from fakes import FakeEmbedder, bound_engine

from test_cli import (  # noqa: F401 - fixtures and helpers
    healthy_server, review_flow, run,
    PLANNER_KEY, ROLES, _HEAD,
    _declare, _entries, _gated, _items_task, _last, _plan, _state,
)
from test_cli_forms import _budget_closed, _planner_wakes

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet", "healthy_server")


# ---------------------------------------------------------------- work items: blast bb report / show

def test_worker_report_ends_its_item(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"), Item("b", "Use A", "explorer", after=("a",)))
    code, out, err = run("bb", "report", "--summary", "A uses 12 MB.", "--field", "findings=12 MB RSS",
                         "--field", "notes=the numbers", item="a")
    assert code == 0, err
    rep = _entries(engine)[-1]
    assert rep["action"] == "REPORT" and rep["item"] == "a" and "step" not in rep and "plan" not in rep
    assert rep["form"]["findings"] == "12 MB RSS"
    assert rep["form"]["notes"] == "the numbers" and not rep["refs"]
    assert f"recorded {rep['id']}" in out and "next:" not in out
    assert _state(engine, "a") == "done" and _state(engine, "b") == "ready"  # the dependant starts at once
    code, _, err = run("bb", "report", "--summary", "Again.", "--field", "findings=again", item="a")
    assert code == 3 and "item 'a' is already done" in err


@pytest.mark.parametrize("flag", ["--full", "--all", "--ltm"])
def test_show_item_view_refuses_task_view_flags(run, engine, flag):
    _items_task(engine, Item("a", "A", "explorer"))
    before = len(_entries(engine))
    for argv, item in ((("t1/a",), None), (("t1", "--item", "a"), None), ((), "a")):
        code, out, err = run("bb", "show", *argv, flag, item=item)
        assert code == 2 and not out and flag in err and "task view" in err
    assert len(_entries(engine)) == before
    assert run("bb", "show", "t1/a")[0] == 0
    code, out, err = run("bb", "show", "t1", flag)
    assert code == 0 and out, err


@pytest.mark.parametrize("argv", [("--last", "1"), ("--repo", "x")])
def test_show_last_and_repo_are_gone(run, engine, argv):
    _items_task(engine)
    with pytest.raises(SystemExit) as exit_info:
        run("bb", "show", "t1", *argv)
    assert exit_info.value.code == 2


def test_report_is_refused_in_a_questions_comment_turn(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("q", "Which one?", "human"))
    code, _, err = run("bb", "report", "--summary", "Answered.", item="q")  # $BLAST_ITEM is the question
    assert code == 3 and "only a person resolves it" in err
    assert _state(engine, "q") != "done"


def test_report_takes_item_from_flag_and_needs_one(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer"))
    code, _, err = run("bb", "report", "--summary", "Done.")
    assert code == 2 and "pass --item KEY" in err and "$BLAST_ITEM" in err
    with pytest.raises(SystemExit):  # --step (and $BLAST_STEP) are gone
        run("bb", "report", "--step", "a", "--summary", "Done.")
    code, _, err = run("bb", "report", "--item", "b", "--summary", "B done.", "--field", "findings=B ok")
    assert code == 0, err
    assert _state(engine, "b") == "done" and _state(engine, "a") == "ready"
    code, _, err = run("bb", "report", "--item", "zz", "--summary", "x")
    assert code == 3 and "has no item 'zz'" in err


def test_worker_blocked_is_a_valid_end(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer", after=("a",)))
    before = engine.board_file("t1").read_bytes()
    with pytest.raises(SystemExit) as exc:
        run("bb", "report", "--blocked", item="a")
    assert exc.value.code == 2
    code, _, err = run("bb", "report", "--blocked", "x", "--summary", "y", item="a")
    assert code == 2 and "--blocked takes only the reason and --point, not --summary" in err
    assert engine.board_file("t1").read_bytes() == before
    code, out, err = run("bb", "report", "--blocked", "No benchmark exists.", item="a")
    assert code == 0, err
    blk = _entries(engine)[-1]
    assert blk["action"] == "BLOCKED" and blk["item"] == "a" and blk["summary"]["title"] == "No benchmark exists."
    assert f"recorded {blk['id']}" in out and "next:" not in out
    assert _state(engine, "a") == "blocked" and _state(engine, "b") == "waiting"


def test_worker_report_may_not_direct(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    before = engine.board_file("t1").read_bytes()
    for extra in (["--items", '[{"key": "x", "title": "X", "role": "explorer"}]'], ["--retry", "a"],
                  ["--drop", "a"], ["--close", "resolved"]):
        code, _, err = run("bb", "report", "--summary", "Done.", *extra, item="a")
        assert code == 3 and "which does not direct" in err and "nothing was written" in err, extra
    assert engine.board_file("t1").read_bytes() == before


def test_director_report_round_trip(run, engine, tmp_path):
    _items_task(engine)
    items = [{"key": "lru", "title": "Measure LRU", "role": "explorer",
              "goal": "RSS at 10k", "constraints": ["a log"], "refs": ["follow-up:t2", "docs/x.md"]},
             {"key": "check", "title": "Check LRU", "role": "reviewer", "after": ["lru"], "group": "review"}]
    f = tmp_path / "items.json"
    f.write_text(json.dumps(items))
    code, out, err = run("bb", "report", "--summary", "Measure, then check.", "--items", str(f), item=PLANNER_KEY)
    assert code == 0, err
    assert "added items: lru, check" in out
    rep = next(e for e in _entries(engine) if e["action"] == "REPORT")
    assert rep["item"] == PLANNER_KEY and rep["items"] == ["lru", "check"]
    check = next(e for e in _entries(engine) if e.get("key") == "check")
    assert check["after"] == ["lru"] and check["group"] == "review"
    assert _state(engine, "lru") == "ready" and _state(engine, PLANNER_KEY) == "done"

    # Round two (stuck): lru blocked; the next planner retries it, and adds an item from stdin.
    engine.block_item("t1", "lru", "flaky run")
    engine.add_items("t1", [Item("planner@t1.9", "Handle blocked items: lru", "planner")], roles=ROLES,
                     from_handler=True)
    code, out, err = run("bb", "report", "--summary", "Retry lru; add a sweep.", "--retry", "lru", "--items", "-",
                         stdin=json.dumps([{"key": "sweep", "title": "Sweep sizes", "role": "explorer",
                                            "after": ["lru"]}]), item="planner@t1.9")
    assert code == 0, err
    assert "added items: sweep" in out and "retried: lru" in out
    assert _state(engine, "lru") == "ready" and _state(engine, "check") == "waiting"

    # Round three: lru blocked again, not retried: dropped with its dependants; --drop names more.
    engine.block_item("t1", "lru", "really broken")
    engine.add_items("t1", [Item("planner@t1.15", "Handle blocked items: lru", "planner"),
                            Item("spare", "Spare", "explorer")], roles=ROLES, from_handler=True)
    code, out, err = run("bb", "report", "--summary", "Replace lru.", "--drop", "spare",
                         "--items", '[{"key": "lru-2", "title": "Measure LRU again", "role": "explorer"}]',
                         item="planner@t1.15")
    assert code == 0, err
    assert "dropped: lru, check, sweep, spare" in out
    assert {k: _state(engine, k) for k in ("lru", "check", "sweep", "spare", "lru-2")} == {
        "lru": "dropped", "check": "dropped", "sweep": "dropped", "spare": "dropped", "lru-2": "ready"}

    # Last round: close, with a learning.
    engine.report_item("t1", "lru-2", "Fits.", roles=ROLES, form={"findings": "12 MB"})
    engine.add_items("t1", [Item("planner@t1.20", "Re-plan", "planner")], roles=ROLES, from_handler=True)
    code, out, err = run("bb", "report", "--summary", "LRU fits in 12 MB.", "--close", "resolved",
                         "--learning", "LRU fits 10k entries in 12 MB", item="planner@t1.20")
    assert code == 0, err
    assert "task closed (RESOLVED)" in out and "next:" not in out
    res = _entries(engine)[-1]
    assert res["action"] == "RESOLVE_TASK" and res["outcome"] == "RESOLVED" and res["summary"]["title"] == "LRU fits in 12 MB."
    assert res["learnings"][0]["summary"] == "LRU fits 10k entries in 12 MB"
    [stored] = [m for m in engine._get_fold_cache()["active_memories"] if m["summary"] == "LRU fits 10k entries in 12 MB"]
    assert stored["payload"]["source"]["task"] == "t1"
    assert stored["payload"]["source"]["item"] == "planner@t1.20"


def test_start_wake_requires_an_action_without_other_work(run, engine):
    _items_task(engine)
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", item=PLANNER_KEY)
    assert code == 3 and "must carry items, retry or close" in err
    assert engine.board_file("t1").read_bytes() == before


def test_director_report_validation_errors_write_nothing(run, engine):
    engine.declare_task(None, title="Pick a cache", run="running")
    engine.message_planner("t1", "Plan or close.")
    engine.add_items("t1", [Item("old", "Old", "explorer")], roles=ROLES)
    before = engine.board_file("t1").read_bytes()
    invalid_reports = [
        (["--items", "[not json"], 2, "--items is not valid JSON"),
        (["--items", '{"key": "a"}'], 2, "--items must be a JSON array"),
        (["--items", "[]"], 2, "--items is an empty array"),
        (["--items", "nope.json"], 2, "--items: no such file"),
        (["--items", '["a"]'], 2, "--items[0] must be an object"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "final": true}]'], 2,
         "item 'a' has unknown field(s) final"),
        (["--items", '[{"key": "a", "role": "explorer"}]'], 2, "item 'a' needs input_prompt"),
        (["--items", '[{"key": "a", "title": "A", "goal": "G", "role": "explorer", "payload": {}}]'], 2,
         "item 'a' has a payload"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "after": "b"}]'], 2,
         "after must be a list of item keys"),
        (["--items", '[{"key": "a", "title": "A", "role": "wizard"}]'], 3, "item 'a' has unknown role 'wizard'"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "model": "gpt"}]'], 3,
         "configure role models in project settings"),
        (["--items", '[{"key": "a@1", "title": "A", "role": "explorer"}]'], 3, "may not contain '@'"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "after": ["x"]}]'], 3,
         "waits for unknown item 'x'"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "after": ["b"]}, '
                     '{"key": "b", "title": "B", "role": "explorer", "after": ["a"]}]'], 3, "dependency cycle"),
        (["--items", '[{"key": "old", "title": "Something else", "role": "explorer"}]'], 3,
         "item 'old' is already on the board with different content"),
        (["--items", '[{"key": "p2", "title": "Plan more", "role": "planner"}]'], 3,
         "a director may not emit an item with director role 'planner'"),
        (["--retry", "old"], 3, "retry: item 'old' is ready, not blocked"),
        (["--drop", "nope", "--close", "resolved"], 3, "drop: task has no item 'nope'"),
        (["--close", "resolved", "--retry", "old"], 3, "a report that closes the task may not add or retry items"),
        (["--learning", "x"], 2, "--learning goes with --close"),
    ]
    for args, code, message in invalid_reports:
        got, _, err = run("bb", "report", "--summary", "Plan.", *args, item="planner@1")
        assert got == code and message in err, (args, err)
        assert engine.board_file("t1").read_bytes() == before, args
        assert not any(engine.refs_dir("t1").glob("*")), args


def test_director_report_long_notes_are_removed_when_refused(run, engine):
    _items_task(engine)
    code, _, err = run("bb", "report", "--summary", "Plan.", "--field", "notes=" + _HEAD + "n" * 301,
                       "--items", '[{"key": "a", "title": "A", "role": "explorer", "after": ["x"]}]', item=PLANNER_KEY)
    assert code == 3 and "unknown item 'x'" in err
    assert not engine.refs_dir("t1").exists() or not list(engine.refs_dir("t1").glob("*"))


def test_final_director_must_close(run, engine):
    engine.declare_task(None, title="Spent", auto=True)
    engine.add_items("t1", [Item("planner@t1.0", "Close the task: it is over budget", "planner", final=True)],
                     roles=ROLES, from_handler=True)
    code, _, err = run("bb", "report", "--summary", "More.", "--items",
                       '[{"key": "a", "title": "A", "role": "explorer"}]', item=PLANNER_KEY)
    assert code == 3 and "is final: its report must close the task" in err
    code, out, err = run("bb", "report", "--summary", "Out of money.", "--close", "budget_limited", item=PLANNER_KEY)
    assert code == 0 and "task closed (BUDGET_LIMITED)" in out, err


def test_director_report_refuses_roles_this_server_does_not_run(run, engine, monkeypatch):
    _items_task(engine)
    monkeypatch.setenv("BLAST_PLAN_ROLES", "explorer")
    items = '[{"key": "fix", "title": "Fix it", "role": "implementer"}]'
    code, _, err = run("bb", "report", "--summary", "Fix.", "--items", items, item=PLANNER_KEY)
    assert code == 3 and "role 'implementer' does not run on this server (roles: explorer, human, planner)" in err
    code, _, err = run("bb", "report", "--summary", "Fix.", "--items", items.replace("implementer", "explorer"),
                       item=PLANNER_KEY)
    assert code == 0, err


def test_preview_routing_and_pins_share_the_item_context(run, engine):
    _items_task(engine, Item("build", "Build", "explorer"))
    engine.block_item("t1", "build", "needs directions")
    engine.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (engine.refs_dir("t1") / "steps.md").write_text("Use the preview fixture.")
    pin = "refs/t1/steps.md"
    assert run("bb", "report", "--summary", "Try", "--pin", pin, item=PLANNER_KEY)[0] == 2
    code, _, err = run("bb", "report", "--summary", "Only check quantity.", "--retry", "build",
                       "--pin", pin, item=PLANNER_KEY)
    assert code == 0, err
    before = _entries(engine)
    assert run("bb", "show", "t1", "--preview")[0] == 2
    code, out, err = run("bb", "show", "t1/build", "--preview", "--json")
    assert code == 0, err
    preview = json.loads(out)["preview"]
    assert run("bb", "show", "t1/build", "--cwd", str(engine.root))[0] == 2
    assert run("bb", "show", "t1/build", "--preview", "--cwd", str(engine.root / "missing"))[0] == 2
    code, selected, err = run("bb", "show", "t1/build", "--preview", "--cwd", str(engine.root), "--json")
    assert code == 0 and json.loads(selected)["cwd"] == str(engine.root.resolve()), err
    assert "Only check quantity." in preview and pin in preview
    assert run("bb", "show", "t1/build", "--preview")[1].rstrip() == preview.rstrip()
    view = json.loads(run("bb", "show", "t1/build", "--json")[1])
    assert view["routing"] == [PLANNER_KEY]
    assert view["work"]["transfer"]["pins"] == [pin]
    assert "owner: explorer" in run("bb", "show", "t1/build")[1]
    assert _entries(engine) == before


def test_show_a_worker_item(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"),
                Item("b", "Use A", "explorer", after=("a",),
                     goal="compare with A", constraints=("a table",),
                     refs=({"type": "task", "value": "t2", "relation": "follow-up"},)))
    run("bb", "report", "--summary", "A uses 12 MB.\n\nMeasured with bench/rss.py.",
        "--field", "findings=12 MB", "--ref", "docs/log.md", item="a")
    rep = next(e for e in _entries(engine) if e["action"] == "REPORT")
    code, out, err = run("bb", "show", item="b")
    assert code == 0, err
    assert out.startswith("# t1 item b: Use A\n")
    assert "role explorer, state ready, template explorer@1, after a, max_attempts 3" in out
    assert "Input Prompt:\nUse A\n\ncompare with A\n\n- a table\n\nInput Form:" in out and "- t2 (task, follow-up)" in out
    assert f"- `a` (REPORT {rep['id']}):\n" in out
    assert "    A uses 12 MB.\n    - Measured with bench/rss.py.\n    lang: en\n    findings: 12 MB\n    output_lang: en\n" in out
    assert "docs/log.md" in out
    assert "    diff:" not in out   # the step changed no file: no diff line
    assert "next: end item b: blast bb report --summary" in out
    assert "why:" not in out and "PLAN" not in out
    code, out, _ = run("bb", "show", "--item", "a", "--json")
    data = json.loads(out)
    assert data["item"] == "a" and data["state"] == "done" and data["work"]["title"] == "Measure A"
    code, _, err = run("bb", "show", "--item", "zz")
    assert code == 2 and "has no item 'zz'" in err


def test_show_a_planner_item(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"), Item("b", "Measure B", "explorer"), max_cost=2.0)
    run("bb", "report", "--summary", "A uses 12 MB.", "--field", "findings=12 MB", item="a")
    run("bb", "report", "--blocked", "no benchmark for B", item="b")
    why = {"kind": "stuck", "blocked": [{"key": "b", "reason": "no benchmark for B", "role": "explorer"}],
           "basis_id": "t1.7"}
    engine.add_items("t1", [Item("planner@t1.7", "Handle blocked items: b", "planner", why=why)],
                     roles=ROLES, from_handler=True)
    code, out, err = run("bb", "show", item="planner@t1.7")
    assert code == 0, err
    assert "why: stuck (basis t1.7)\n  blocked b (explorer): no benchmark for B" in out
    assert "spend: $0.00 of $2.00" in out
    assert "- `a` explorer, done: Measure A\n    report: A uses 12 MB." in out
    assert "- `b` explorer, blocked: Measure B\n    blocked: no benchmark for B" in out
    assert "next: end item planner@t1.7 with one REPORT" in out and "--retry KEY" in out


def test_show_without_an_item_on_a_running_task_points_at_items(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    code, out, _ = run("bb", "show")
    assert code == 0 and "next: running task, items: 1 ready." in out and "bb plan" not in out.split("next:")[1]


# ---------------------------------------------------------------- people: add, approve, reject, reply,
# drop, retry, hold, release; ls and show (docs/design/work-items.md, People)


def test_declare_takes_approve_and_no_kind(run, engine):
    code, out, err = run("bb", "declare", "Gated", "--running", "--approve", "writes", "--json")
    assert code == 0, err
    t = engine.get_blackboard_state(json.loads(out)["task"])
    assert t["approve"] == "writes" and "kind" not in t
    with pytest.raises(SystemExit):
        run("bb", "declare", "Custom", "--kind", "custom")
    with pytest.raises(SystemExit):
        run("bb", "declare", "Bad", "--approve", "some")


def test_declare_fixed_names_a_registered_flow_and_show_prints_it(run, engine, review_flow):
    code, out, err = run("bb", "declare", "Fixed", "--running", "--flow", "review", "--json")
    assert code == 0, err
    tid = json.loads(out)["task"]
    t = engine.get_blackboard_state(tid)
    assert t["flow"] == "review"
    code, out, err = run("bb", "show", tid)
    assert code == 0, err
    assert "flow: review" in out
    code, out, _ = run("bb", "show", tid, "--json")
    assert json.loads(out)["items"]["flow"] == "review"


@pytest.mark.parametrize("argv,match", [
    (["--flow", "nope"], "no flow is registered as 'nope'"),
])
def test_declare_refuses_an_unknown_flow(run, engine, review_flow,
                                                                                       argv, match):
    code, _, err = run("bb", "declare", "Bad", *argv)
    assert code != 0 and match in err
    assert engine.get_blackboard_state()["tasks"] == {}


def test_declare_sees_flows_registered_by_the_modules_in_blast_flows(run, engine, tmp_path, monkeypatch):
    from blast.harness.flowspec import FLOWS
    mod = tmp_path / "mods" / "my_cli_flows.py"
    mod.parent.mkdir()
    mod.write_text("from blast.flows import item, register\n"
                   "register('mine', item('a', 'explorer', 'Look'))\n")
    monkeypatch.syspath_prepend(str(mod.parent))
    monkeypatch.setenv("BLAST_FLOWS", "my_cli_flows")
    monkeypatch.setattr("blast.harness.flowspec.FLOWS", dict(FLOWS))   # the module registers here
    code, out, err = run("bb", "declare", "Mine", "--running", "--flow", "mine", "--json")
    assert code == 0, err
    assert "mine" not in FLOWS
    assert engine.get_blackboard_state(json.loads(out)["task"])["flow"] == "mine"


def test_person_answers_a_human_item_and_its_dependants_become_ready(run, engine):
    _gated(engine, approve="none", items=[{"key": "q", "title": "Which size?", "role": "human"},
                                          {"key": "go", "title": "Measure that size", "role": "explorer",
                                           "after": ["q"]}])
    code, out, err = run("bb", "reply", "--summary", "10k entries.")   # the only item waiting on a person
    assert code == 0, err
    rec = _last(engine, "HUMAN_REPLY")
    assert (rec["item"], rec["summary"]["title"], rec["reject"], rec["author"]) == ("q", "10k entries.", False, "human")
    assert _state(engine, "q") == "waiting" and _state(engine, "go") == "waiting"   # the conversation goes on
    assert "blast bb report t1 --item q --summary" in out and "closes it" in out
    code, out, err = run("bb", "report", "t1", "--item", "q", "--summary", "10k entries.")
    assert code == 0, err
    assert _last(engine, "REPORT")["item"] == "q"
    assert _state(engine, "q") == "done" and _state(engine, "go") == "ready"
    assert "next: q is done. running task, items: 1 ready, 1 done. The scheduler starts go on its next scan." in out
    assert run("bb", "report", "t1", "--item", "q", "--summary", "again")[0] != 0                  # already done


def test_person_rejects_a_human_item(run, engine):
    _gated(engine, approve="none", items=[{"key": "q", "title": "Which size?", "role": "human"}])
    code, _, err = run("bb", "reply", "--mode", "reject", "--summary", "Ask me later.")
    assert code == 0, err
    assert _state(engine, "q") == "blocked"


def test_task_and_key_forms(run, engine):
    _gated(engine)
    engine.declare_task(None, title="Other", auto=True)          # t2: several open tasks now
    code, _, err = run("bb", "reply", "approve-lru", "--summary", "x")
    assert code == 2 and "several open tasks" in err
    assert run("bb", "report", "t1", "--item", "approve-lru", "--summary", "approved", "--field", "approved=yes")[0] == 0
    assert run("bb", "report", "#1", "--item", "approve-compact", "--summary", "approved", "--field", "approved=yes")[0] == 0
    for argv in (("approve", "t1", "approve-lru"),                     # bb approve is gone (use bb report)
                 ("reply", "t1", "x", "--summary", "s", "--answer"),   # so is reply --answer
                 ("reject", "t1", "approve-lru", "--reason", "no")):   # reject is gone too (use reply --mode reject)
        with pytest.raises(SystemExit) as ex:
            run("bb", *argv)
        assert ex.value.code == 2
    assert _state(engine, "lru") == _state(engine, "compact") == "ready"
    code, _, err = run("bb", "retry", "t1/lru", "t2/compact")
    assert code == 2 and "names another task" in err
    code, _, err = run("bb", "retry", "t1", "a", "b")
    assert code == 2 and "too many arguments" in err


def test_person_adds_items_with_and_without_a_key(run, engine):
    _gated(engine, approve="all")
    code, out, err = run("bb", "add", "Check the LRU numbers twice", "--role", "reviewer", "--after", "lru",
                         "--goal", "both runs", "--constraint", "a table", "--ref", "follow-up:t2")
    assert code == 0, err
    rec = _last(engine, "ITEM")
    assert rec["key"] == "check-the-lru-numbers" and rec["author"] == "human" and "payload" not in rec
    assert rec["input_prompt"] == "Check the LRU numbers twice\n\nboth runs\n\n- a table"
    assert rec["refs"] == [{"type": "task", "value": "t2", "relation": "follow-up"}]
    assert (rec["after"], rec["model"]) == (["lru"], None)
    assert "added item check-the-lru-numbers" in out and "next: check-the-lru-numbers starts when lru is done." in out
    code, _, err = run("bb", "add", "t1", "Check", "the", "LRU", "numbers", "twice", "--role", "reviewer")
    assert code == 0, err
    assert _last(engine, "ITEM")["key"] == "check-the-lru-numbers-2"
    code, out, err = run("bb", "add", "Run it now", "--role", "explorer", "--key", "now")
    assert code == 0 and _state(engine, "now") == "ready", err   # not gated by approve: all
    assert "the scheduler starts now on its next scan" in out


def test_add_refusals_write_nothing(run, engine):
    _gated(engine)
    before = engine.board_file("t1").read_bytes()
    for argv, msg in ((["Plan again", "--role", "planner"], "only the task handler may add 'planner'"),
                      (["X", "--role", "wizard"], "unknown role 'wizard'"),
                      (["X", "--role", "explorer", "--after", "nope"], "waits for unknown item 'nope'"),
                      (["X", "--role", "explorer", "--key", "lru"], "already on the board with different content"),
                      (["X", "--role", "explorer", "--key", "a@b"], "may not contain '@'")):
        code, _, err = run("bb", "add", *argv)
        assert code == 3 and msg in err and "nothing was written" in err, (argv, err)
    with pytest.raises(SystemExit):  # argparse: --payload is gone
        run("bb", "add", "X", "--role", "explorer", "--payload", "{}")
    assert engine.board_file("t1").read_bytes() == before


def test_person_drops_and_retries_items(run, engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "A", "role": "explorer"},
                                          {"key": "b", "title": "B", "role": "explorer", "after": ["a"]},
                                          {"key": "c", "title": "C", "role": "explorer"}])
    code, out, err = run("bb", "drop", "a", "--summary", "Not needed.")
    assert code == 0, err
    assert _last(engine, "DROP")["keys"] == ["a", "b"] and "dropped: a, b" in out
    engine.block_item("t1", "c", "flaky")
    code, out, err = run("bb", "retry", "c")
    assert code == 0, err
    assert _last(engine, "RETRY")["item"] == "c" and _state(engine, "c") == "ready"
    assert "attempt count restarts" in out
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "retry", "c")
    assert code == 3 and "is open, not blocked" in err  # the table refuses it, speaking the stored state
    code, _, err = run("bb", "drop", "t1/zz", "--summary", "x")
    assert code == 3 and "has no item 'zz'" in err
    code, _, err = run("bb", "drop", "c")
    assert code == 2 and "needs --summary" in err
    assert engine.board_file("t1").read_bytes() == before
    assert "prompt" not in _last(engine, "RETRY")


def test_retry_with_note_stores_the_note_and_show_displays_it(run, engine):
    _gated(engine, approve="none", items=[{"key": "c", "title": "C", "role": "explorer"}])
    engine.block_item("t1", "c", "blocked by mistake")
    code, _, err = run("bb", "retry", "c", "--note", "")
    assert code == 2 and "--note is empty" in err and _state(engine, "c") == "blocked"
    code, out, err = run("bb", "retry", "t1/c", "--note", "The fixture exists; look in tests/data.")
    assert code == 0, err
    rec = _last(engine, "RETRY")
    assert rec["prompt"] == "The fixture exists; look in tests/data." and _state(engine, "c") == "ready"
    assert "appended to the first prompt of its next attempt" in out
    code, out, err = run("bb", "show", "t1", "--item", "c")
    assert code == 0, err
    assert f"Guidance from a person on this retry (human, RETRY {rec['id']})" in out
    assert "The fixture exists; look in tests/data." in out
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert "note: The fixture exists; look in tests/data." in out


def test_drop_and_retry_refuse_removed_flags_and_long_titles(run, engine, capsys):
    _gated(engine, approve="none", items=[{"key": "c", "title": "C", "role": "explorer"}])
    engine.block_item("t1", "c", "flaky")
    before = engine.board_file("t1").read_bytes()
    for argv, flag in ((("bb", "drop", "c", "--reason", "x"), "--reason"),
                       (("bb", "retry", "c", "--prompt", "x"), "--prompt")):
        with pytest.raises(SystemExit) as exc:
            run(*argv)
        assert exc.value.code == 2
        assert f"unrecognized arguments: {flag}" in capsys.readouterr().err
    code, _, err = run("bb", "drop", "c", "--summary", "Too long. " * 20)
    assert code != 0 and "160" in err, err
    assert engine.board_file("t1").read_bytes() == before
    code, _, err = run("bb", "drop", "c", "--summary", "x" * 160)
    assert code == 0, err
    assert _last(engine, "DROP")["summary"]["title"] == "x" * 160


def test_dropping_a_running_item_says_the_run_is_stopped(run, engine):
    _gated(engine, approve="none")
    engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                     author="claude-explorer", item="lru")
    code, out, err = run("bb", "drop", "lru", "--summary", "Wrong idea.")
    assert code == 0, err
    assert "the scheduler stops the run of lru on its next scan" in out


def test_person_pauses_and_resumes_a_task_with_set(run, engine):
    _gated(engine, approve="none")
    code, out, err = run("set", "--run", "paused", "--reason", "Lunch.")
    assert code == 0, err
    assert _last(engine, "TASK_UPDATED")["reason"] == "Lunch." and "run=paused (Lunch.)" in out
    assert "next:" not in out
    assert _state(engine, "lru") == "waiting"
    before = engine.board_file("t1").read_bytes()
    code, out, _ = run("set", "--run", "paused")  # already paused: nothing to write
    assert code == 0 and out.startswith("no change")
    assert engine.board_file("t1").read_bytes() == before
    code, out, err = run("set", "--run", "running")
    assert code == 0, err
    assert _last(engine, "TASK_UPDATED")["changes"] == {"run": "running"} and _state(engine, "lru") == "ready"
    assert "run=running" in out and "next:" not in out


def test_set_omits_task_settings_when_current_task_is_unclear(run, engine, monkeypatch):
    code, out, err = run("set")
    assert code == 0 and "project settings" in out and "settings of t" not in out and not err

    engine.declare_task(None, title="First")
    code, out, err = run("set")
    assert code == 0 and "project settings" in out and "settings of t1" in out and not err

    engine.declare_task(None, title="Second")
    code, out, err = run("set")
    assert code == 0 and "project settings" in out and "settings of t" not in out and not err
    code, _, err = run("set", "--run", "paused")
    assert code == 2 and "several open tasks" in err

    monkeypatch.setenv("BLAST_TASK", "t2")
    code, out, err = run("set", "--run", "paused")
    assert code == 0 and "settings of t2" in out and not err
    code, out, err = run("set", "--task", "t1")
    assert code == 0 and "settings of t1" in out and "project settings" not in out and not err


def test_set_project_settings_are_atomic_and_omit_env_values(run, engine):
    code, out, err = run("set", "--project", "--lang", "en", "--env", "DEMO=example")
    assert code == 0 and "en" in out and "DEMO" in out and "example" not in out and not err
    code, out, err = run("set", "--project", "--json")
    assert code == 0 and not err
    assert json.loads(out) == {"project": engine.project_id, "lang": "en", "env_names": ["DEMO"]}

    code, out, err = run("set", "--show-env", "--json")
    assert code == 0 and not err
    assert json.loads(out)["env"] == {"DEMO": "example"}

    code, _, err = run("set", "--lang", "de", "--unset-env", "MISSING")
    assert code == 2 and "MISSING" in err
    code, _, err = run("set", "--lang", "de", "--run", "paused")
    assert code == 2 and "either project or task" in err
    code, out, _ = run("set", "--project", "--json")
    assert code == 0 and json.loads(out)["lang"] == "en"

    code, out, err = run("set", "--unset-lang", "--unset-env", "DEMO", "--json")
    assert code == 0 and not err
    assert json.loads(out) == {"project": engine.project_id, "lang": None, "env_names": []}


def test_set_changes_cost_attempts_and_models_and_refuses_bad_values(run, engine):
    _gated(engine, approve="none")
    assert run("set", "--max-cost", "9.5", "--max-attempts", "2")[0] == 0
    assert run("set", "--model", "implementer=opus", "--model", "explorer=haiku")[0] == 0
    assert run("set", "--project", "--effort", "planner=high")[0] == 0
    assert json.loads(run("set", "--project", "--json")[1])["efforts"] == {"planner": "high"}
    assert run("set", "--effort", "planner=")[0] == 0
    assert "efforts" not in json.loads(run("set", "--project", "--json")[1])
    assert run("set", "--model", "explorer=")[0] == 0
    assert json.loads(run("set", "--project", "--json")[1])["models"] == {"implementer": "opus"}
    assert run("set", "--task", "t1", "--model", "explorer=haiku")[0] == 2
    assert run("set", "--max-attempts", "each")[0] == 0
    assert engine.get_blackboard_state("t1")["max_attempts"] is None
    before = engine.board_file("t1").read_bytes()
    for bad in (("--max-cost", "-1"), ("--max-attempts", "0"), ("--max-attempts", "many"), ("--model", "implementer=gpt"),
                ("--model", "nobody=opus"), ("--model", "implementer")):
        code, _, err = run("set", *bad)
        assert code == 2 and err, bad
    assert engine.board_file("t1").read_bytes() == before


def test_link_adds_typed_links_and_refuses_bad_ones(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    code, out, err = run("bb", "link", "t1", "--blocks", "t2", "--relates", "t2")
    assert code == 0, err
    assert engine.get_blackboard_state("t1")["links"] == [{"type": "blocks", "task": "t2"}, {"type": "relates", "task": "t2"}]
    assert _last(engine, "TASK_UPDATED")["changes"]["links"][0] == {"type": "blocks", "task": "t2"}
    code, out, _ = run("bb", "link", "t1", "--blocks", "t2")
    assert code == 0 and out.startswith("no change")
    code, out, _ = run("bb", "link", "t1")
    assert "t1 blocks t2" in out
    code, _, err = run("bb", "link", "t1", "--blocks", "t1")
    assert code == 2 and "itself" in err
    code, _, err = run("bb", "link", "t1", "--unlink", "blocks")
    assert code == 2
    code, _, _ = run("bb", "link", "t1", "--unlink", "relates=t2")
    assert code == 0 and engine.get_blackboard_state("t1")["links"] == [{"type": "blocks", "task": "t2"}]


def test_link_refuses_a_blocks_cycle(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    engine.declare_task("t3", "Third", author="human")
    assert run("bb", "link", "t1", "--blocks", "t2")[0] == 0
    assert run("bb", "link", "t2", "--blocks", "t3")[0] == 0
    before = engine.board_file("t3").read_bytes()
    code, _, err = run("bb", "link", "t3", "--blocks", "t1")
    assert code == 2 and "cycle: t1 blocks t2 blocks t3" in err
    assert engine.board_file("t3").read_bytes() == before
    assert run("bb", "link", "t3", "--relates", "t1")[0] == 0
    assert run("bb", "link", "t1", "--blocks", "t3")[0] == 0  # a second path, no cycle


def test_show_names_the_tasks_that_hold_a_task_back(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    assert "waits for" not in run("bb", "show", "t2")[1]
    run("bb", "link", "t1", "--blocks", "t2")
    code, out, err = run("bb", "show", "t2")
    assert code == 0, err
    assert "waits for: t1 (blocks)" in out
    engine.resolve_task("t1", "Done", author="human")
    assert "waits for" not in run("bb", "show", "t2")[1]


def test_link_no_such_link_reason_alone_and_part_of(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    code, out, _ = run("bb", "link", "t1", "--unlink", "blocks=t2")
    assert code == 0 and out.strip() == "no change: no such link"
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "link", "t1", "--reason", "why")
    assert code == 2 and "--reason" in err
    with pytest.raises(SystemExit) as e:
        run("bb", "link", "t1", "--part-of", "t2")
    assert e.value.code == 2
    assert engine.board_file("t1").read_bytes() == before
    # a part-of link already on a board is still shown, and can be removed
    engine.link_task("t1", add=[{"type": "part-of", "task": "t2"}])
    assert "t1 part-of t2" in run("bb", "link", "t1")[1]
    assert run("bb", "link", "t1", "--unlink", "part-of=t2")[0] == 0
    assert engine.get_blackboard_state("t1")["links"] == []


def test_link_blocks_is_for_people(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    run("bb", "link", "t1", "--blocks", "t2")
    before = engine.board_file("t1").read_bytes()
    for opt in (("--blocks", "t2"), ("--unlink", "blocks=t2")):
        code, _, err = run("bb", "link", "t1", *opt, item="explorer")
        assert code == 3 and "for people" in err, opt
    assert engine.board_file("t1").read_bytes() == before
    assert run("bb", "link", "t1", "--relates", "t2", item="explorer")[0] == 0
    assert run("bb", "link", "t1", "--unlink", "relates=t2", item="explorer")[0] == 0


def test_ref_points_a_task_item_to_show(run, engine):
    _gated(engine, approve="none")
    code, _, err = run("bb", "ref", "t1/explorer")
    assert code == 2 and "blast bb show t1/explorer" in err


def _every_state(engine):
    """t1 with an item in every state, and one waiting on a person."""
    _gated(engine, approve="writes", items=[
        {"key": "run", "title": "Running item", "role": "explorer"},
        {"key": "rdy", "title": "Ready item", "role": "explorer"},
        {"key": "dep", "title": "Waits on rdy", "role": "explorer", "after": ["rdy"]},
        {"key": "blk", "title": "Blocked item", "role": "explorer"},
        {"key": "drp", "title": "Dropped item", "role": "explorer"},
        {"key": "fix", "title": "Fix the cache", "role": "implementer"}])
    engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                     author="claude-explorer", item="run")
    engine.block_item("t1", "blk", "no benchmark exists")
    engine.drop_items("t1", ["drp"], "not needed")


def test_ls_lists_what_needs_a_person_first_and_counts_items(run, engine):
    _every_state(engine)
    engine.declare_task(None, title="By hand")
    code, out, err = run("bb", "ls")
    assert code == 0, err
    lines = out.splitlines()
    assert lines[:3] == ["blocked or waiting on a person:",
                         "  t1/approve-fix  waits for an answer           Approve fix: Fix the cache",
                         "  t1/blk          blocked: no benchmark exists  Blocked item"]
    row = next(line for line in lines if line.startswith("t1 "))
    assert "blocked  running 1/7, ready 1/7, waiting 2/7, blocked 1/7, dropped 1/7  $0.00/$5.00" in row
    assert "Pick a cache" in row
    assert any(line.startswith("t2 ") and "draft" in line for line in lines)
    data = {t["label"]: t for t in json.loads(run("bb", "ls", "--json")[1])}
    assert data["t1"]["waiting_on_person"] == ["approve-fix"] and data["t1"]["blocked"] == ["blk"]
    assert data["t1"]["items"]["waiting"] == 2 and data["t1"]["flag"] == "blocked" and "items" not in data["t2"]
    assert data["t1"]["run"] == "running"  # derived: the stored run setting is unchanged


def test_ls_items_prints_a_line_per_item_but_not_dropped_ones(run, engine):
    _every_state(engine)
    code, out, err = run("bb", "ls", "--items")
    assert code == 0, err
    lines = out.splitlines()
    i = next(n for n, line in enumerate(lines) if line.startswith("t1 "))
    block = [line for line in lines[i + 1:] if line.startswith("    ")]
    assert any(re.match(r"    running +explorer +run +Running item +\d+s +\$0\.00$", l) for l in block)
    assert any(re.match(r"    blocked +explorer +blk +Blocked item +\$0\.00 +blocked: no benchmark exists$", l) for l in block)
    assert any(re.match(r"    done +planner +planner@t1\.0 +Plan the task +\$0\.00$", l) for l in block)
    assert any(" approve-fix " in l and "waiting" in l for l in block)
    assert not any("Dropped item" in l for l in block) and "Dropped item" not in "\n".join(lines[:i])
    assert "    running" not in run("bb", "ls")[1]
    rows = {r["key"]: r for r in json.loads(run("bb", "ls", "--json")[1])[0]["item_list"]}
    assert "drp" not in rows and rows["run"]["state"] == "running" and rows["run"]["elapsed"] >= 0
    assert rows["blk"]["reason"] == "no benchmark exists" and rows["blk"]["elapsed"] is None
    assert rows["planner@t1.0"]["state"] == "done"


def test_show_prints_the_items_of_a_task(run, engine):
    _every_state(engine)
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert "status blocked\n" in out and "turns used" not in out
    assert "goal: land one" in out
    assert "items (approve writes): spent $0.00 of $5.00" in out
    # `role  state  [key] title`, each item's records under it as `who  label  [id] text`
    assert "  planner      done     [planner@t1.0] Plan the task\n" in out
    assert re.search(r"^ +\[t1\.\d+\] Plan\.$", out, re.M)  # its report
    assert "  explorer     running  [run] Running item\n" in out
    assert "  explorer     ready    [rdy] Ready item\n" in out
    assert "  explorer     waiting  [dep] Waits on rdy  (after rdy)\n" in out
    assert "  explorer     blocked  [blk] Blocked item\n" in out
    assert re.search(r"^ +blocked +\[t1\.\d+\] no benchmark exists", out, re.M)
    assert "  explorer     dropped  [drp] Dropped item\n" in out
    assert "  implementer  staged   [fix] Fix the cache" in out
    assert "  human        waiting  [approve-fix] Approve fix: Fix the cache" in out
    assert "next: running task, items: 1 running, 1 ready, 2 waiting, 1 blocked, 1 dropped. " \
           "Waiting for you: t1/approve-fix (an answer)" in out
    data = json.loads(run("bb", "show", "t1", "--json")[1])["items"]
    assert {i["key"]: i["state"] for i in data["items"]}["approve-fix"] == "waiting" and data["approve"] == "writes"


def test_show_orders_children_under_their_parent_root_with_an_arrow(run, engine):
    _items_task(engine, Item("root", "Root", "explorer"), Item("solo", "Solo", "explorer"))
    engine.add_items("t1", [Item("kid", "Kid", "explorer", parent="root")], roles=ROLES)
    out = run("bb", "show", "t1")[1]
    lines = [l for l in out.splitlines() if re.search(r"\[(root|kid|solo)\]", l)]
    assert [re.search(r"\[(\w+)\]", l).group(1) for l in lines] == ["root", "kid", "solo"]
    assert "↳ Kid" in lines[1] and "↳" not in lines[0] + lines[2]


def test_show_says_held_and_idle(run, engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "A", "role": "explorer"}])
    engine.set_task_settings("t1", {"run": "paused"}, note="Lunch.")
    code, out, _ = run("bb", "show")
    assert "status paused" in out and "held: Lunch. (blast set t1 --run running)" in out and "idle:" not in out
    engine.set_task_settings("t1", {"run": "running"})
    engine.block_item("t1", "a", "dead end")
    code, out, _ = run("bb", "show")
    assert "idle: stuck, blocked a; the scheduler wakes the planner on its next scan" in out
    assert "The task is idle (stuck): the scheduler wakes the planner on its next scan." in out


def test_show_on_a_task_driven_by_hand_without_items(run, engine):
    tid = _declare(run)
    code, out, err = run("bb", "show", tid)
    assert code == 0, err
    assert "turns used" not in out and "items (" not in out


def test_declare_auto_and_show_lists_items(run, engine):
    code, out, err = run("bb", "declare", "Pick a cache", "--goal", "land one", "--running",
                         "--max-cost", "2", "--json")
    assert code == 0, err
    tid = json.loads(out)["task"]
    assert engine.get_blackboard_state(tid)["max_cost_usd"] == 2.0
    code, out, _ = run("bb", "show", tid)
    assert code == 0 and "items (approve none): spent $0.00 of $2.00" in out and "(no items yet)" in out
    assert "next: running task with no items yet" in out


@pytest.mark.parametrize("argv", [
    ("bb", "add", "t1", "Extra work", "--role", "explorer"),
    ("bb", "resolve", "t1", "--summary", "done"),
    ("bb", "drop", "t1", "a"),
])
def test_people_commands_refuse_in_an_item_run(run, engine, argv):
    engine.declare_task(None, title="People only", auto=True)
    code, _, err = run(*argv, item="a")
    assert code == 3 and f"blast bb {argv[1]} is for people" in err and "blast bb report" in err
    assert [e["action"] for e in engine.get_blackboard_state("t1")["entries"]] == ["TASK_CREATED"]


def test_people_commands_work_outside_an_item_run(run, engine):
    engine.declare_task(None, title="People only", auto=True)
    code, _, err = run("bb", "add", "t1", "Extra work", "--role", "explorer")
    assert code == 0, err


def test_add_new_files_a_one_item_task_with_the_planner_on_duty_and_runs_it_with_running(run, engine):
    code, out, err = run("bb", "add", "--new", "Fix typo in README", "--role", "implementer", "--running")
    assert code == 0, err
    t = engine.get_blackboard_state("t1")
    assert t["run"] == "running" and "auto" not in t["tags"] and t["title"] == "Fix typo in README" and t["goal"] == ""
    assert t["director"] != "none"  # the planner is on duty by default
    [item] = [i for i in items_of(t["entries"]).values()]
    assert item.next != "done" and item.role == "implementer"
    assert "task t1: Fix typo in README" in out and "added item fix-typo-in-readme" in out
    code, _, err = run("bb", "add", "--new", "Look around", "--role", "explorer")
    assert code == 0, err
    assert engine.get_blackboard_state("t2")["run"] == "draft"


def test_add_task_flags_need_new(run, engine):
    engine.declare_task(None, title="Open", goal="x")
    before = engine.board_file("t1").read_bytes()
    for flag in ("--running", "--no-worktree"):
        code, _, err = run("bb", "add", "X", "--role", "explorer", flag)
        assert code == 2 and f"{flag} goes with --new" in err, err
    assert engine.board_file("t1").read_bytes() == before
    code, _, err = run("bb", "add", "--new", "X", "--role", "explorer", "--after", "a")
    assert code == 2 and "--after" in err


@pytest.mark.parametrize("flag", [
    ["--via", "x"], ["--auto"], ["--task-goal", "x"], ["--max-cost", "1"], ["--approve", "all"], ["--tag", "x"],
    ["--worktree"], ["--group", "g"], ["--parent", "p"], ["--template", "explorer@1"],
])
def test_add_removed_flags_are_rejected(run, engine, capsys, flag):
    with pytest.raises(SystemExit) as ex:
        run("bb", "add", "--new", "X", "--role", "explorer", *flag)
    assert ex.value.code == 2
    assert f"unrecognized arguments: {flag[0]}" in capsys.readouterr().err


def test_add_new_with_a_refused_item_declares_no_task(run, engine):
    code, _, err = run("bb", "add", "--new", "X", "--role", "explorer", "--next", "nowhere")
    assert code == 3 and "unknown next" in err, err
    assert engine.get_blackboard_state()["tasks"] == {}
    code, out, err = run("bb", "ls", "--all")
    assert code == 0 and "X" not in out, out


def test_add_new_torn_after_its_first_record_leaves_no_task(run, engine, monkeypatch):
    from blast.core.blackboard import mixin as blackboard
    real = blackboard.write_locked_many

    def tear(f, entries):
        real(f, entries[:1])  # TASK_CREATED reaches the disk, then the disk is full
        raise OSError("disk full")

    monkeypatch.setattr(blackboard, "write_locked_many", tear)
    with contextlib.suppress(OSError):
        assert run("bb", "add", "--new", "Torn", "--role", "explorer")[0] != 0
    monkeypatch.undo()  # also restores the agent-run env the autouse fixture cleared
    for name in AGENT_RUN_ENV:
        monkeypatch.delenv(name, raising=False)
    code, out, err = run("bb", "ls", "--all")
    assert code == 0 and "Torn" not in out, out
    assert engine.get_blackboard_state()["tasks"] == {}


def test_add_help_hides_under(run, capsys):
    with pytest.raises(SystemExit):
        run("bb", "add", "--help")
    out = capsys.readouterr().out
    assert "--new" in out and "--under" not in out


def _git_root(path):
    import subprocess
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return path


def test_worktree_flag_needs_a_git_root_and_shows_its_path(run, engine, tmp_path, capsys):
    from blast.setup.projects import init_project
    plain = tmp_path / "plain"
    plain.mkdir()
    init_project(engine.root, "wt", roots=[str(plain)])
    eng = bound_engine(str(engine.root), embedder=FakeEmbedder(), project="wt")

    def cli(*argv):
        code = main(list(argv), engine=eng)
        out = capsys.readouterr()
        return code, out.out, out.err

    _git_root(plain)
    code, out, err = cli("bb", "add", "--new", "Fix it", "--role", "implementer")
    assert code == 0, err
    assert eng.get_blackboard_state("t1")["worktree"] is True
    code, out, err = cli("bb", "show", "t1")
    assert code == 0 and "worktree: .worktrees/t1 (branch blast/t1, made on its first run)" in out


def test_worktree_is_the_default_with_opt_out_and_non_git_fallback(run, engine, tmp_path, capsys):
    from blast.setup.projects import init_project
    plain = tmp_path / "plain2"
    plain.mkdir()
    init_project(engine.root, "wt2", roots=[str(plain)])
    eng = bound_engine(str(engine.root), embedder=FakeEmbedder(), project="wt2")

    def cli(*argv):
        code = main(list(argv), engine=eng)
        out = capsys.readouterr()
        return code, out.out, out.err

    code, _, err = cli("bb", "declare", "A", "--goal", "y")          # non-git, no flag: falls back
    assert code == 0, err
    assert eng.get_blackboard_state("t1")["worktree"] is False
    _git_root(plain)
    code, _, err = cli("bb", "declare", "B", "--goal", "y")          # git, no flag: on
    assert code == 0, err
    assert eng.get_blackboard_state("t2")["worktree"] is True
    code, _, err = cli("bb", "declare", "C", "--goal", "y", "--no-worktree")
    assert code == 0, err
    assert eng.get_blackboard_state("t3")["worktree"] is False
    code, _, err = cli("bb", "add", "--new", "D", "--role", "implementer")
    assert code == 0, err
    assert eng.get_blackboard_state("t4")["worktree"] is True
    code, _, err = cli("bb", "add", "--new", "E", "--role", "implementer", "--no-worktree")
    assert code == 0, err
    assert eng.get_blackboard_state("t5")["worktree"] is False


def test_a_worktree_fallback_warns_on_stderr(run, engine, tmp_path, capsys):
    from blast.setup.projects import init_project
    plain, repo = tmp_path / "plain3", _git_root(tmp_path / "repo3")
    plain.mkdir()
    cases = [  # project, roots, the reason the warning gives (None: a worktree is made)
        ("noroot", [], "there is no project root"),
        ("nogit", [str(plain)], f"project root {plain.resolve()} is not a git work tree"),
        ("git", [str(repo)], None),
    ]
    commands = [("declare", "A", "--goal", "y"), ("add", "--new", "B", "--role", "implementer")]
    for project, roots, why in cases:
        init_project(engine.root, project, roots=roots)
        eng = bound_engine(str(engine.root), embedder=FakeEmbedder(), project=project)
        for command in commands:
            for flag in ((), ("--no-worktree",)):
                argv = ["bb", *command, *flag, "--json"]
                code = main(argv, engine=eng)
                out = capsys.readouterr()
                assert code == 0, (project, argv, out.err)
                tid = json.loads(out.out)["task"]
                assert eng.get_blackboard_state(tid)["worktree"] is (why is None and not flag), (project, argv)
                if why is None or flag:
                    assert "worktree" not in out.err, (project, argv)
                else:
                    assert why in out.err and "runs in the project directory" in out.err, (project, argv)
                    assert "--no-worktree" in out.err, (project, argv)


def test_reply_is_accepted_on_any_open_item_and_takes_fresh(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer", after=("a",)),
                Item("c", "C", "explorer"))
    code, out, err = run("bb", "reply", "t1/b", "--summary", "Mind @a and [[refs/n.md]].")   # waiting
    assert code == 0, err
    rec = _entries(engine)[-1]
    assert rec["action"] == "HUMAN_REPLY" and rec["item"] == "b" and rec["fresh"] is False
    assert rec["refs"] == [{"type": "file", "value": "refs/n.md"}]   # @a stays a mention in the text
    code, _, err = run("bb", "reply", "t1/a", "--summary", "Start over.", "--fresh")   # ready
    assert code == 0, err
    assert _entries(engine)[-1]["fresh"] is True
    run("bb", "report", "--blocked", "x", item="c")
    assert run("bb", "reply", "t1/c", "--summary", "Try again.")[0] == 0   # blocked
    assert _state(engine, "c") == "ready"
    run("bb", "report", "--summary", "ok", "--field", "findings=h", item="c")
    assert run("bb", "reply", "t1/c", "--summary", "One more thing.")[0] == 0   # done
    assert _state(engine, "c") == "ready"
    engine.drop_items("t1", ["b"], "no")
    code, _, err = run("bb", "reply", "t1/b", "--summary", "Hi.")
    assert code == 3 and "dropped" in err


def test_a_person_s_words_typed_by_a_claude_session_record_who_typed_them(run, engine, monkeypatch):
    """Inside an interactive Claude Code session a reply or a task written as a person records via="claude";
    --via names someone else or nobody; an agent run (BLAST_AUTHOR) writes as itself and gets none."""
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer"))
    code, out, err = run("bb", "declare", "From a plain terminal", "--json")
    assert code == 0, err
    created = next(e for e in engine.get_blackboard_state(json.loads(out)["task"])["entries"]
                   if e.get("action") == "TASK_CREATED")
    assert (created["author"], "via" in created) == ("human", False)
    assert run("bb", "reply", "t1/a", "--summary", "Plain.")[0] == 0
    assert "via" not in _entries(engine)[-1]
    monkeypatch.setenv("CLAUDECODE", "1")
    assert run("bb", "reply", "t1/a", "--summary", "Typed for me.")[0] == 0
    rec = _entries(engine)[-1]
    assert (rec["author"], rec["via"]) == ("human", "claude")
    assert run("bb", "reply", "t1/b", "--summary", "From the phone.", "--via", "copilot")[0] == 0
    assert _entries(engine)[-1]["via"] == "copilot"
    assert run("bb", "reply", "t1/b", "--summary", "I typed this.", "--via", "")[0] == 0
    assert "via" not in _entries(engine)[-1]
    code, out, err = run("bb", "declare", "Deploy bots", "--author", "Chuan", "--json")
    assert code == 0, err
    tid = json.loads(out)["task"]
    created = next(e for e in engine.get_blackboard_state(tid)["entries"] if e.get("action") == "TASK_CREATED")
    assert (created["author"], created["via"]) == ("Chuan", "claude")
    code, out, err = run("bb", "declare", "Goal typed in the session", "--json")   # no author: the person's goal
    assert code == 0, err
    tid2 = json.loads(out)["task"]
    created = next(e for e in engine.get_blackboard_state(tid2)["entries"] if e.get("action") == "TASK_CREATED")
    assert (created["author"], created["via"]) == ("human", "claude")
    code, out, err = run("bb", "declare", "Agent's own task", "--author", "agent", "--json")
    assert code == 0, err
    tid3 = json.loads(out)["task"]
    created = next(e for e in engine.get_blackboard_state(tid3)["entries"] if e.get("action") == "TASK_CREATED")
    assert (created["author"], "via" in created) == ("agent", False)
    monkeypatch.setenv("BLAST_AUTHOR", "claude-explorer")
    assert run("bb", "reply", "t1/a", "--summary", "As the agent.", "--author", "human")[0] == 0
    assert "via" not in _entries(engine)[-1]
    code, out, err = run("bb", "declare", "Planner's subtask", "--json")   # an agent run declares as itself
    assert code == 0, err
    created = next(e for e in engine.get_blackboard_state(json.loads(out)["task"])["entries"]
                   if e.get("action") == "TASK_CREATED")
    assert (created["author"], "via" in created) == ("claude-explorer", False)


def test_reply_takes_the_planner_item_and_refuses_a_closed_task(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    code, _, err = run("bb", "reply", f"t1/{PLANNER_KEY}", "--summary", "Hi.")
    assert code == 0, err  # a message to the director (interactive-planner.md §3.2)
    engine.resolve_task("t1", "over")
    code, _, err = run("bb", "reply", "t1/a", "--summary", "Hi.")
    assert code != 0 and "closed" in err


def test_report_rejects_removed_flags(run, engine, capsys):
    _items_task(engine, Item("a", "A", "explorer"))
    before = engine.board_file("t1").read_bytes()
    for flag in ("--add", "--ask", "--reason", "--learnings", "--category", "--tag", "--repo"):
        with pytest.raises(SystemExit) as exc:
            run("bb", "report", "--summary", "Done.", flag, "x", item="a")
        assert exc.value.code == 2
        assert f"unrecognized arguments: {flag}" in capsys.readouterr().err
    assert engine.board_file("t1").read_bytes() == before


def test_add_under_hangs_a_question_under_a_message(run, engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "A", "role": "explorer"}])
    msg = next(e["id"] for e in engine.get_blackboard_state("t1")["entries"] if e.get("action") == "ITEM")
    num = msg.split(".")[1]
    code, _, err = run("bb", "add", "t1", "Which size?", "--role", "human", "--key", "q", "--under", num)
    assert code == 0, err
    assert _last(engine, "ITEM")["under"] == msg                # 6 is read as t1.6
    code, _, err = run("bb", "add", "t1", "Other?", "--role", "human", "--key", "r", "--under", "t1.999")
    assert code != 0 and "no message of the task" in err


@pytest.mark.parametrize("extra", [(), ("--run", "running")])
def test_set_director_none_with_a_raised_cap_resumes_without_waking_the_planner(run, engine, extra):
    _budget_closed(engine)
    code, _, err = run("set", "t1", "--max-cost", "20", "--director", "none", *extra)
    assert code == 0, err
    t = engine.get_blackboard_state("t1")
    assert (t["run"], t.get("outcome"), t["director"]) == ("running", None, "none")
    assert _planner_wakes(engine) == []
