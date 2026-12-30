"""Comment turns, forms, long content, flows: blast bb watch / report --form / --flow."""
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from blast.cli import build_parser, main
from blast.core.items import Item, folded, item_state, items_of
from blast.core.ref_header import document
from blast.core.run_context import fingerprint
from conftest import AGENT_RUN_ENV
from fakes import FakeEmbedder, bound_engine
from policy_helpers import run_policy

from test_cli import (  # noqa: F401 - fixtures and helpers
    healthy_server, run,
    PLANNER_KEY, ROLES, _HEAD,
    _declare, _entries, _gated, _items_task, _last, _last_report, _state,
)

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet", "healthy_server")


# -- comment turns and roots (docs/design/question-thread-plan.md) --------------------------------

def test_a_comment_turn_may_not_report_or_use_the_peoples_commands(run, engine, monkeypatch):
    _items_task(engine, Item("a", "Pick", "explorer"))
    engine.yield_items("t1", "a", [Item("q", "A or B?", "human")], roles=ROLES)
    monkeypatch.setenv("BLAST_TURN", "comment")
    before = len(_entries(engine))
    for argv in (("bb", "report", "--summary", "Done."), ("bb", "ask", "Again?"),
                 ("bb", "report", "--blocked", "no")):
        code, _, err = run(*argv, item="a")
        assert code == 3 and "comment turn" in err
    for argv in (("bb", "reply", "t1/a", "--summary", "x"), ("bb", "drop", "t1", "a", "--summary", "x")):
        code, _, err = run(*argv)                                     # even without $BLAST_ITEM
        assert code == 3 and "comment turn" in err
    assert len(_entries(engine)) == before
    code, out, err = run("bb", "show", "t1", "--item", "a")
    assert code == 0, err


def test_report_decline_closes_a_human_item_as_declined(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("q", "Which one?", "human"),
                Item("r", "And this?", "human"))
    before = len(_entries(engine))
    code, _, err = run("bb", "report", "t1", "--item", "a", "--decline")
    assert code == 3 and "may be declined" in err
    code, _, err = run("bb", "report", "t1", "--item", "q", "--decline", item="a")  # an item run
    assert code == 3 and "for people" in err
    code, _, err = run("bb", "report", "t1", "--item", "q", "--decline", "--blocked", "no")
    assert code == 2 and "--decline and --blocked" in err
    assert len(_entries(engine)) == before

    code, _, err = run("bb", "report", "t1", "--item", "q", "--decline")
    assert code == 0, err
    rep = [e for e in _entries(engine) if e.get("action") == "REPORT" and e.get("item") == "q"][-1]
    assert rep["declined"] and rep["author"] == "human" and rep["summary"]["title"] == "Declined"
    code, _, err = run("bb", "report", "t1", "--item", "r", "--decline", "--summary", "Not now.")
    assert code == 0, err
    rep = [e for e in _entries(engine) if e.get("action") == "REPORT" and e.get("item") == "r"][-1]
    assert rep["declined"] and rep["summary"]["title"] == "Not now."


def test_bb_settle_is_gone(run, capsys):
    with pytest.raises(SystemExit) as e:
        run("bb", "settle", "t1/q", "--note", "B")
    assert e.value.code == 2


def _start(engine, key, role="explorer"):
    engine.start_run("t1", role, lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                     author=f"claude-{role}", item=key)


def _sleeping(monkeypatch, *steps):
    """Replace the poll sleep by ``steps``, one per poll; after the last, the supervisor stops watching."""
    script = iter(steps)

    def sleep(_):
        try:
            next(script)()
        except StopIteration:
            raise KeyboardInterrupt

    monkeypatch.setattr("blast.cli.time.sleep", sleep)


def _two_items(engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "Measure A", "role": "explorer"},
                                          {"key": "b", "title": "Measure B", "role": "explorer"}])


def test_watch_follows_items_open_running_done_blocked(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: _start(engine, "a"),
              lambda: engine.report_item("t1", "a", "A uses 12 MB.", roles=ROLES, form={"findings": "12 MB"}),
              lambda: _start(engine, "b"),
              lambda: engine.block_item("t1", "b", "no benchmark exists"))
    code, out, err = run("bb", "watch", "--interval", "0")
    assert code == 0, err
    lines = out.splitlines()
    assert lines[:2] == ["t1/a explorer new->ready $0.00", "t1/b explorer new->ready $0.00"]
    assert "t1/a explorer ready->running $0.00" in lines
    i = next(n for n, l in enumerate(lines) if l.startswith("t1/a explorer running->done"))
    assert lines[i + 1].startswith("t1/a report ") and lines[i + 1].endswith(": A uses 12 MB.")
    j = next(n for n, l in enumerate(lines) if l.startswith("t1/b explorer running->blocked"))
    assert lines[j + 1] == "t1/b blocked: no benchmark exists"
    assert len(lines) == len(set(lines))  # nothing printed twice


def test_watch_until_idle_exits_4_when_an_item_is_blocked(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: _start(engine, "a"), lambda: _start(engine, "b"),
              lambda: engine.report_item("t1", "a", "A uses 12 MB.", roles=ROLES, form={"findings": "12 MB"}),
              lambda: engine.block_item("t1", "b", "no benchmark exists"))
    code, out, err = run("bb", "watch", "--until-idle", "--interval", "0")
    assert code == 4 and "t1/b" in err, (out, err)
    assert "t1/b blocked: no benchmark exists" in out.splitlines()


def test_watch_until_idle_exits_0_when_all_done_and_stays_quiet_meanwhile(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: _start(engine, "a"), lambda: None,
              lambda: engine.report_item("t1", "a", "A.", roles=ROLES, form={"findings": "A ok"}),
              lambda: engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"},
                                       timeout=60, author="claude-explorer", item="b"),
              lambda: engine.report_item("t1", "b", "B.", roles=ROLES, form={"findings": "B ok"}))
    code, out, err = run("bb", "watch", "t1", "--until-idle", "--interval", "0")
    assert code == 0, (out, err)
    assert out.splitlines().count("t1/a explorer ready->running $0.00") == 1
    assert run("bb", "watch", "--until-idle")[1] == ""  # all done on first sight: quiet, exits 0


def test_watch_waiting_for_a_person_exits_4_and_json_lines(run, engine):
    _gated(engine, approve="writes", items=[{"key": "fix", "title": "Fix the cache", "role": "implementer"}])
    code, out, err = run("bb", "watch", "--json", "--until-idle", "--interval", "0")
    assert code == 4 and "t1/approve-fix" in err, (out, err)
    events = [json.loads(l) for l in out.splitlines()]
    assert {"event": "waiting", "task": "t1", "key": "approve-fix", "for": "an answer",
                                                          "title": "Approve fix: Fix the cache"} in events
    assert any(e["event"] == "state" and e["key"] == "approve-fix" and e["to"] == "waiting" for e in events)


def test_watch_reports_a_resolved_task(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: engine.resolve_task("t1", "All measured."))
    code, out, err = run("bb", "watch", "--interval", "0")
    assert code == 0, err
    assert out.splitlines()[-1] == "t1 RESOLVED"


def test_watch_until_idle_does_not_wait_for_the_ready_items_of_a_draft(run, engine, monkeypatch):
    engine.declare_task(None, title="Pick a cache", goal="land one")
    engine.add_items("t1", [Item("a", "Measure A", "explorer")], roles=ROLES)
    assert _state(engine, "a") == "ready"
    monkeypatch.setattr("blast.cli.time.sleep", lambda _: pytest.fail("watch kept polling a draft"))
    code, out, err = run("bb", "watch", "t1", "--until-idle")
    assert code == 0, (out, err)


@pytest.mark.parametrize("as_json", [False, True])
def test_watch_announces_a_dropped_item(run, engine, monkeypatch, as_json):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: engine.drop_items("t1", ["a"], "Not needed."))
    code, out, err = run("bb", "watch", "--interval", "0", *(["--json"] if as_json else []))
    assert code == 0, err
    if as_json:
        assert {"event": "state", "task": "t1", "key": "a", "role": "explorer", "from": "ready", "to": "dropped",
                "cost_usd": 0.0} in [json.loads(l) for l in out.splitlines()]
    else:
        assert out.splitlines().count("t1/a explorer ready->dropped $0.00") == 1


def test_watch_until_idle_ignores_the_blocked_items_of_a_closed_task(run, engine):
    _two_items(engine)
    _start(engine, "b")
    engine.block_item("t1", "b", "no benchmark exists")
    engine.resolve_task("t1", "Dropped it.", outcome="ABANDONED")
    code, out, err = run("bb", "watch", "t1", "--until-idle", "--interval", "0")
    assert code == 0, (out, err)


def test_watch_rejects_a_negative_interval_before_any_output(run, engine, capsys):
    _two_items(engine)
    with pytest.raises(SystemExit) as e:
        run("bb", "watch", "--interval", "-1")
    assert e.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "--interval" in captured.err


# -- liveness: no server will run an auto task -------------------------------------------------

def test_liveness_no_server_file(tmp_path):
    from blast.core import liveness
    msg = liveness.problem(tmp_path)
    assert "start blast-server" in msg


def test_liveness_dead_pid(tmp_path):
    import time
    from blast.core import liveness
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    liveness.path(tmp_path).write_text(json.dumps(
        {"pid": child.pid, "started": time.time(), "heartbeat": time.time(), "agents": True}))
    assert "start blast-server" in liveness.problem(tmp_path)


def test_liveness_old_heartbeat_and_no_agents(tmp_path):
    import time
    from blast.core import liveness
    now = time.time()
    base = {"pid": os.getpid(), "started": now, "heartbeat": now, "agents": True}
    liveness.path(tmp_path).write_text(json.dumps(base | {"heartbeat": now - 600}))
    assert "restart blast-server" in liveness.problem(tmp_path)
    liveness.path(tmp_path).write_text(json.dumps(base | {"agents": False}))
    assert "restart blast-server" in liveness.problem(tmp_path)


def test_liveness_stale_code(tmp_path):
    import time
    from blast.core import liveness
    now = time.time()
    liveness.path(tmp_path).write_text(json.dumps(
        {"pid": os.getpid(), "started": liveness.source_mtime() - 100, "heartbeat": now, "agents": True}))
    assert "older code" in liveness.problem(tmp_path) and "restart blast-server" in liveness.problem(tmp_path)


def test_liveness_healthy_and_beat(tmp_path):
    import time
    from blast.core import liveness
    liveness.write(tmp_path, agents=True, started=time.time() + 1)
    assert liveness.problem(tmp_path) is None
    old = json.loads(liveness.path(tmp_path).read_text())
    time.sleep(0.01)
    liveness.beat(tmp_path)
    assert json.loads(liveness.path(tmp_path).read_text())["heartbeat"] > old["heartbeat"]
    liveness.clear(tmp_path)
    assert not liveness.path(tmp_path).exists()


def test_cli_replaces_scheduler_hint_with_server_warning(engine, capsys, monkeypatch):
    from blast.core import liveness
    monkeypatch.undo()  # the real server check, not the autouse stub
    for name in AGENT_RUN_ENV:
        monkeypatch.delenv(name, raising=False)

    def go(*argv):
        capsys.readouterr()
        assert main(list(argv), engine=engine) == 0
        return capsys.readouterr().out

    go("bb", "declare", "Audit", "--goal", "x", "--running")
    out = go("bb", "add", "t1", "go", "--role", "explorer")
    assert "start blast-server" in out and "on its next scan" not in out
    assert "warning: no blast-server is running" in go("bb", "ls")
    assert "warning: no blast-server is running" in go("bb", "show", "t1")
    liveness.write(Path(engine.root), agents=True, started=liveness.source_mtime() + 1000)
    assert "warning" not in go("bb", "ls")
    assert "The scheduler starts go on its next scan." in go("bb", "show", "t1")


def test_next_step_on_a_resolved_worktree_task_depends_on_the_merge_record():
    from blast.cli import next_step
    t = {"id": "t9", "task": "t9", "run": "closed", "outcome": "RESOLVED", "worktree": True, "kind": "auto", "merge": None, "entries": []}
    hint = next_step(t)
    assert "git log HEAD..blast/t9" in hint and "git -C .worktrees/t9 status" in hint and "blast bb merge t9" in hint
    hint = next_step({**t, "merge": {"commit": "abcdef1234567890", "base": "main", "branch": "blast/t9"}})
    assert "merged as abcdef1234" in hint and "remove the worktree" in hint
    assert "uncommitted" not in hint and "commit there" not in hint


# -- forms: report --field, yield, ask, reply --mode (docs/design/work-item-forms.md) ---------

def _form_task(engine, *items):
    engine.declare_task(None, title="Forms", auto=True)
    engine.add_items("t1", list(items), roles=ROLES)
    return "t1"


def test_report_fills_the_form_with_fields_and_json_and_takes_next(run, engine):
    _form_task(engine, Item("rev", "Review", "reviewer", template="reviewer", next={"pass": "merge", "fail": None}),
               Item("merge", "Merge", "explorer", staged=True, next="done"))
    code, _, err = run("bb", "report", "--summary", "Fine.", "--field", "verdict=pass",
                       "--form-json", '{"findings": "none"}', item="rev")
    assert code == 0, err
    assert _state(engine, "merge") == "ready"
    rep = [e for e in _entries(engine) if e.get("action") == "REPORT"][-1]
    assert rep["form"]["verdict"] == "pass" and rep["form"]["findings"] == "none"


def test_a_worker_report_takes_no_next_and_no_add(run, engine):
    _form_task(engine, Item("rev", "Review", "reviewer", template="reviewer", next={"pass": "merge", "fail": None}),
               Item("merge", "Merge", "explorer", staged=True, next="done"))
    argv = ("bb", "report", "--summary", "Needs a fix.", "--field", "verdict=fail")
    code, _, err = run(*argv, "--next", "merge", item="rev")
    assert code == 3 and "does not direct" in err, err
    with pytest.raises(SystemExit):
        run(*argv, "--add", "[]", item="rev")
    assert _state(engine, "rev") == "ready"


def test_report_warns_when_the_summary_repeats_the_title(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--summary", "Measure the cache", "--field", "findings=12 MB", item="a")
    assert code == 0 and "warning" in err and "repeats" in err
    assert _state(engine, "a") == "done"


def test_add_and_director_items_enforce_forms_and_accept_form_fields(run, engine):
    _items_task(engine)
    # director --items accepts goal, form (creator inputs), next, staged and auto-pins templates
    batch = json.dumps([
        {"key": "impl", "role": "implementer", "title": "Implement cap",
         "goal": "Cap LRU at 10k entries.",
         "form": {"files": ["blast/cache.py"]}, "next": "rev"},
        {"key": "rev", "role": "reviewer", "title": "Review cap", "after": ["impl"], "staged": True,
         "next": {"pass": "done", "fail": None}},
    ])
    code, _, err = run("bb", "report", "--summary", "Implement then review.", "--items", batch, item=PLANNER_KEY)
    assert code == 0, err
    by_key = items_of(_entries(engine))
    assert by_key["impl"].template == "implementer@3" and by_key["impl"].form == {"files": ["blast/cache.py"], "lang": "en"}
    assert by_key["rev"].template == "reviewer@1" and by_key["rev"].staged is True
    assert _state(engine, "impl") == "ready" and _state(engine, "rev") == "staged"
    # blast bb add supports --goal, --field, --next, --staged and auto-pins template
    code, _, err = run("bb", "add", "t1", "Extra check", "--role", "explorer", "--key", "extra",
                       "--goal", "Extra check\nCheck edge cases.", "--next", "done")
    assert code == 0, err
    assert items_of(_entries(engine))["extra"].template == "explorer@1"
    assert items_of(_entries(engine))["extra"].next == "done"
    # missing required field rejects on report; legacy --verdict flag is gone
    code, _, err = run("bb", "report", "--summary", "Done.", item="extra")
    assert code == 3 and "findings: required, missing" in err
    with pytest.raises(SystemExit):
        run("bb", "report", "--summary", "Ok.", "--verdict", "ENDORSE", item="rev")


@pytest.mark.parametrize("value", ["tester", "role:tester"])
def test_new_implementers_reject_the_legacy_tdd_field(run, engine, value):
    _items_task(engine)
    code, _, err = run("bb", "add", "t1", "Write code", "--role", "implementer",
                       "--key", "impl", "--field", f"tdd={value}")
    assert code != 0 and "tdd" in err


def test_yield_hands_children_to_the_harness_and_ask_is_a_human_child(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    code, out, err = run("bb", "yield", "--items", json.dumps([{"key": "c", "title": "Try B", "role": "explorer"}]), item="w")
    assert code == 0, err
    assert "yielded: c" in out and _state(engine, "c") == "ready" and _state(engine, "w") == "waiting"
    code, out, err = run("bb", "ask", "Which port?", item="w")
    assert code == 0, err
    [q] = [k for k, v in items_of(_entries(engine)).items() if v.role == "human"]
    assert items_of(_entries(engine))[q].parent == "w" and items_of(_entries(engine))[q].next == "done"
    code, _, err = run("bb", "ask", item="w")
    assert code == 2 and "needs the question" in err


def test_reply_mode_comment_discusses_and_reject_blocks(run, engine):
    _form_task(engine, Item("q", "Which one?", "human"))
    code, _, err = run("bb", "reply", "t1/q", "--mode", "comment", "--summary", "why?")
    assert code == 0, err
    rec = _entries(engine)[-1]
    assert rec["mode"] == "comment" and rec["open"] and _state(engine, "q") != "blocked"
    code, _, err = run("bb", "reply", "t1/q", "--mode", "reject", "--summary", "no")
    assert code == 0, err
    assert _state(engine, "q") == "blocked"


def test_report_has_no_handoff_flag_and_an_old_handoff_ref_still_shows(run, engine):
    """--handoff is gone (docs/design/step-outputs-and-diff.md): argparse refuses it and writes nothing;
    an old record's handoff ref still shows."""
    _items_task(engine, Item("a", "Measure A", "explorer"), Item("b", "Use A", "explorer", after=("a",)))
    before = engine.board_file("t1").read_bytes()
    with pytest.raises(SystemExit):
        run("bb", "report", "--summary", "A.", "--field", "findings=x", "--handoff", "notes", item="a")
    assert engine.board_file("t1").read_bytes() == before
    engine.report_item("t1", "a", "A.", roles=ROLES, form={"findings": "x", "lang": "en", "output_lang": "en"},
                       before_write=lambda eid: [{"type": "file", "value": f"refs/t1/{eid}-handoff.md"}])
    rep = _entries(engine)[-1]
    code, out, err = run("bb", "show", item="b")
    assert code == 0 and f"    handoff: refs/t1/{rep['id']}-handoff.md" in out, err


def test_show_prints_each_steps_diff_and_the_task_total(run, engine):
    """`blast bb show` uses the shared formatter: a step's `diff:` line under its summary, and the task's
    change total (from the steps' recorded summaries, no git) on the task and on an item."""
    _items_task(engine, Item("a", "Change A", "explorer"), Item("b", "Use A", "explorer", after=("a",)))
    sid = engine.start_run("t1", "explorer", lambda started, active: {"pid": 0}, timeout=60, item="a")["id"]
    engine.finish_run("t1", sid, "ok", data={"git": {"files": [{"path": "a.py", "status": "modified", "added": 5, "deleted": 2}],
                                                    "added": 5, "deleted": 2, "diff_ref": "refs/t1/a.diff"}})
    run("bb", "report", "--item", "a", "--summary", "A is faster.", "--field", "findings=2x")
    code, out, err = run("bb", "show", item="b")
    assert code == 0, err
    assert "    A is faster.\n    diff: refs/t1/a.diff (1 file, +5/-2)\n" in out
    assert "task changes: 1 file, +5/-2 across 1 step" in out
    code, out, err = run("bb", "show", "t1")
    assert code == 0 and "task changes: 1 file, +5/-2 across 1 step" in out, err
    assert "diff: refs/t1/a.diff (1 file, +5/-2)" in out
    code, out, _ = run("bb", "show", "t1", "--json")
    assert json.loads(out)["total"] == {"files": ["a.py"], "added": 5, "deleted": 2, "steps": 1}


def test_report_refuses_record_fields_in_the_form(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"))
    for flag, val in (("--form-json", '{"summary": "x"}'), ("--field", "refs=a.md"), ("--field", "input_prompt=g")):
        code, _, err = run("bb", "report", "--summary", "Done.", flag, val, item="a")
        assert code == 3 and "reserved record field" in err, err
    assert not [e for e in _entries(engine) if e["action"] == "REPORT"]
    code, _, err = run("bb", "report", "--summary", "Done.", "--field", "findings=f", item="a")
    assert code == 0, err
    rep = next(e for e in _entries(engine) if e["action"] == "REPORT")
    assert rep["summary"]["title"] == "Done." and rep["form"] == {"lang": "en", "output_lang": "en", "findings": "f"}
    code, _, err = run("bb", "report", "--form-json", '{"findings": "f"}', item="a")
    assert code != 0 and "--summary" in err


def _auto_task(engine):
    engine.declare_task(None, title="T", goal="x", auto=True)
    return "t1"


def test_set_run_closed_is_refused_by_the_cli_and_resolve_closes(engine, run):
    tid = _auto_task(engine)
    code, out, err = run("set", tid, "--run", "closed")
    assert code != 0 and "resolv" in (out + err)
    code, out, err = run("bb", "resolve", tid, "--outcome", "ABANDONED", "--summary", "Nope.")
    assert code == 0, err
    code, out, err = run("bb", "ls", "--all")
    assert "ABANDONED" in out
    code, out, err = run("set", tid, "--run", "running")
    assert code == 0, err
    assert engine.get_blackboard_state(tid)["outcome"] is None


def test_ask_questions_builds_a_card_with_background_options_and_other(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    qs = [{"id": "env", "text": "Does project env override the shell?", "background": "runner inherits os.environ (runner.py:12)",
           "options": [{"value": "fill_gaps", "note": "keep the shell's values"}, "override"], "recommended": "fill_gaps"}]
    code, out, err = run("bb", "ask", "Env semantics", "--questions", json.dumps(qs), item="w")
    assert code == 0, err
    [q] = [v for v in items_of(_entries(engine)).values() if v.role == "human"]
    [fld] = q.output_form["fields"]
    assert fld["background"].startswith("runner inherits") and fld["options"] == ["fill_gaps", "override"]
    assert fld["option_notes"] == {"fill_gaps": "keep the shell's values"} and fld["allow_other"] is True
    assert fld["recommended"] == "fill_gaps" and fld.get("fill", "output") == "output" and fld["required"] is True


def test_ask_questions_refuses_a_question_without_background_options_or_recommendation(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    good = {"id": "q", "text": "T?", "background": "b", "options": ["a", "b"], "recommended": "a"}
    for bad, msg in (({"background": ""}, "background is required"), ({"options": ["a"]}, "at least two options"),
                     ({"recommended": "z"}, "recommended must be one of"), ({"text": ""}, "text is required"),
                     ({"nope": 1}, "unknown attributes")):
        code, _, err = run("bb", "ask", "Card", "--questions", json.dumps([{**good, **bad}]), item="w")
        assert code == 2 and msg in err, (bad, err)
    code, _, err = run("bb", "ask", "Card", "--questions", "not json", item="w")
    assert code == 2 and "not valid JSON" in err


def test_the_card_can_be_answered_with_an_option_or_other_text(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    qs = [{"id": "q", "text": "T?", "background": "b", "options": ["a", "b"], "recommended": "a"}]
    run("bb", "ask", "Card", "--questions", json.dumps(qs), item="w")
    [key] = [k for k, v in items_of(_entries(engine)).items() if v.role == "human"]
    code, _, err = run("bb", "report", "--item", key, "--summary", "q: my own", "--form-json", '{"q": "my own"}')
    assert code == 0, err
    assert _state(engine, key) == "done"


def _fields(data):
    return {f["name"]: f for f in data["fields"]}


def test_show_item_shorthand_matches_item_option(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer", goal="g", constraints=("c1",)))
    _, short, err = run("bb", "show", "t1/a")
    assert err == ""
    _, long, _ = run("bb", "show", "t1", "--item", "a")
    assert short == long and short.startswith("# t1 item a: Measure A")
    _, js, _ = run("bb", "show", "t1/a", "--json")
    assert json.loads(js)["item"] == "a"
    _, planner, _ = run("bb", "show", "t1/" + PLANNER_KEY)
    assert planner.startswith(f"# t1 item {PLANNER_KEY}")
    code, _, err = run("bb", "show", "t1/zz")
    assert code == 2 and "has no item 'zz'" in err


def test_show_explorer_item_fields(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer", goal="find it", constraints=("a table", "cite"),
                             refs=({"type": "file", "value": "x.py"},)))
    _, out, _ = run("bb", "show", "t1/a")
    assert "Input Prompt:\nMeasure A\n\nfind it\n\n- a table\n- cite" in out
    assert "Output Form:\n  findings (output, " in out and "(unset)" in out
    _, js, _ = run("bb", "show", "t1/a", "--json")
    d = json.loads(js)
    assert d["headline"] == "Measure A" and d["input_prompt"] == "Measure A\n\nfind it\n\n- a table\n- cite"
    assert d["refs"][0]["value"] == "x.py" and d["state"] == "ready" and "work" in d
    f = _fields(d)["findings"]
    assert f["kind"] == "output" and isinstance(f["required"], bool) and f["value"] is None
    run("bb", "report", "--summary", "Done.", "--point", "Measured 12 MB.", "--field", "findings=12 MB", item="a")
    _, out, _ = run("bb", "show", "t1/a")
    assert "Report skeleton" not in out and "Form outputs" not in out
    assert "prompt (" not in out and "\nprompt:\n" not in out
    assert "Output Form:\n  findings (output, " in out and "12 MB" in out
    assert "activity:\n" in out and "REPORT" in out and "Done." in out and "- Measured 12 MB." in out
    run("bb", "reply", "t1/a", "--summary", "Double check peak memory.")
    _, out, _ = run("bb", "show", "t1/a")
    assert "HUMAN_REPLY" in out and "Double check peak memory." in out
    _, js, _ = run("bb", "show", "t1/a", "--json")
    d = json.loads(js)
    assert _fields(d)["findings"]["value"] == "12 MB"
    assert [r["action"] for r in d["records"]] == ["REPORT", "HUMAN_REPLY"]
    assert d["prompt"] is None and d["prompt_ref"] is None
    # when a run recorded its verbatim prompt, show prints it verbatim
    rel = "refs/t1/a-1-prompt.md"
    p = engine.resolve_ref_path(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("Verbatim prompt sent at run time.\n", encoding="utf-8")
    started = engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s", "prompt_ref": rel},
                               timeout=60, author="claude-explorer", item="a")
    engine.finish_run("t1", started["id"], "ok", session_id="s")
    _, out, _ = run("bb", "show", "t1/a")
    assert f"prompt ({started['id']}, {rel}):\nVerbatim prompt sent at run time." in out
    _, js, _ = run("bb", "show", "t1/a", "--json")
    d = json.loads(js)
    assert d["prompt_ref"] == rel and d["prompt"] == "Verbatim prompt sent at run time."


@pytest.mark.parametrize("role", ["implementer", "reviewer"])
def test_show_role_items_list_required_and_optional(run, engine, role):
    _items_task(engine, Item("w", "Work", role, goal="do it", constraints=("ok",)))
    _, out, _ = run("bb", "show", "t1/w")
    assert "Output Form:\n" in out and ("(output, required" in out or "(output, optional" in out)
    _, js, _ = run("bb", "show", "t1/w", "--json")
    fields = json.loads(js)["fields"]
    assert fields and all(f["kind"] in ("input", "output") and isinstance(f["required"], bool) for f in fields)
    assert any(f["kind"] == "output" for f in fields)
    if role == "implementer":
        assert "pr" not in _fields(json.loads(js))
        assert "tdd" not in _fields(json.loads(js))
    assert "Input Prompt:\nWork\n\ndo it" in out


def test_show_planner_item_declaration_and_fields(run, engine):
    _items_task(engine)
    _, out, _ = run("bb", "show", "t1/" + PLANNER_KEY)
    assert out.startswith(f"# t1 item {PLANNER_KEY}: Plan the task")
    _, js, _ = run("bb", "show", "t1/" + PLANNER_KEY, "--json")
    d = json.loads(js)
    for k in ("headline", "input_prompt", "input_form", "output_form", "refs", "fields", "directs", "work"):
        assert k in d
    assert d["headline"] == "Plan the task"


def test_a_harness_blocked_planner_shows_its_error_report_and_flags_the_task_blocked(run, engine):
    engine.declare_task(None, title="Gateway down", auto=True)
    why = {"kind": "start", "blocked": [], "basis_id": "t1.0"}
    engine.add_items("t1", [Item("planner@init", "Plan the task", "planner", why=why)],
                     roles=ROLES, author="blast", from_handler=True)
    err = "API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>"
    engine.block_item("t1", "planner@init", f"{err}\nRetries exhausted after 3 attempts\nlast run output:\n{err}. "
                      "This is a server-side issue.", author="blast")
    code, out, e = run("bb", "show", "t1/planner@init")
    assert code == 0, e
    lines = out.splitlines()
    head = next(i for i, ln in enumerate(lines) if ln.startswith("blocked ("))
    assert lines[head].endswith(f", by blast): {err}")
    assert lines[head + 1:head + 4] == ["  - Retries exhausted after 3 attempts", "  - last run output:",
                                        f"  - {err}. This is a server-side issue."]
    _, show, _ = run("bb", "show", "t1")
    assert "status blocked" in show
    _, ls, _ = run("bb", "ls")  # the task stays open, so it is listed, and flagged blocked
    assert ls.splitlines()[0] == "blocked or waiting on a person:"
    assert "t1/planner@init  blocked: API Error: 502 blast learn proxy: upstream: <urlopen erro..." in ls
    assert any(ln.startswith("t1  blocked ") for ln in ls.splitlines())
    [t1] = json.loads(run("bb", "ls", "--json")[1])
    assert t1["flag"] == "blocked" and t1["run"] != "closed" and t1["blocked"] == ["planner@init"]
    engine.retry_item("t1", "planner@init", author="person")  # a RETRY clears the derived flag
    assert json.loads(run("bb", "ls", "--json")[1])[0]["flag"] != "blocked"
def test_declare_drafts_by_default_and_auto_aliases_running(run, engine):
    def settings(task):
        t = engine.get_blackboard_state()["tasks"][task]
        assert "auto" not in t
        return t["run"]
    code, out, err = run("bb", "declare", "Draft")
    assert code == 0, err
    assert "task t1: Draft" in out and "next:" not in out and settings("t1") == "draft"
    code, out, err = run("bb", "declare", "Started", "--running", "--json")
    assert code == 0, err
    assert json.loads(out)["next"] and settings("t2") == "running"
    with pytest.raises(SystemExit):  # --idle is gone: a draft is the default
        run("bb", "declare", "Old", "--idle", "--json")


def test_set_director_none_and_no_auto_option(run, engine):
    run("bb", "declare", "Plain", "--json")
    code, out, err = run("set", "t1", "--director", "none")
    assert code == 0, err
    assert engine.get_blackboard_state()["tasks"]["t1"]["director"] == "none" and "none (a person)" in out
    code, out, _ = run("set", "t1", "--director", "planner")
    assert code == 0 and engine.get_blackboard_state()["tasks"]["t1"]["director"] == "planner"
    with pytest.raises(SystemExit):
        run("set", "t1", "--auto", "on")


def test_bb_msg_makes_the_planner_and_messages_it(run, engine):
    run("bb", "declare", "Plain", "--json")
    code, out, err = run("bb", "msg", "t1", "Plan the cache.", "--ref", "t1#1")
    assert code == 0, err
    entries = engine.get_blackboard_state()["tasks"]["t1"]["entries"]
    reply = next(e for e in entries if e["action"] == "ITEM")
    assert (reply["key"], reply["input_prompt"], reply["why"]["fresh"]) == ("planner@1", "Plan the cache.", False)
    assert "recorded" in out and "planner@1" in out and "next:" in out
    code, out, err = run("bb", "msg", "t1", "Start over", "--fresh", "--via", "proxy", "--json")
    assert code == 0, err
    second = json.loads(out)["record"]
    assert second["key"] == "planner@2" and second["why"]["fresh"] is True and second["why"]["via"] == "proxy"
    code, out, err = run("bb", "show", "t1", "--json")
    assert code == 0, err
    turns = json.loads(out)["items"]["items"]
    assert [turn["state"] for turn in turns] == ["ready", "waiting"]
    assert turns[1]["queued"] and not turns[1]["after"]


def test_bb_msg_decision_flag_is_stored_and_shown_in_bb_show(run, engine):
    run("bb", "declare", "Plain", "--json")
    code, out, err = run("bb", "msg", "t1", "Pick the cache.", "--decision", "--json")
    assert code == 0, err
    assert json.loads(out)["record"]["why"] == {"kind": "message", "fresh": False, "decision": True}
    code, out, err = run("bb", "msg", "t1", "Plain note.", "--json")
    assert code == 0, err
    assert "decision" not in json.loads(out)["record"]["why"]
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert out.count("[决策]") == 1, out
    run("bb", "declare", "Plain only", "--json")
    assert run("bb", "msg", "t2", "Plain note.")[0] == 0
    code, out, err = run("bb", "show", "t2")
    assert code == 0, err
    assert "[决策]" not in out, out


def test_bb_director_reply_alias_and_numbered_turn_preserve_markdown(run, engine):
    run("bb", "declare", "Plain")
    prompt = "# Topic\n\n- Detail\n" + "x" * 1700
    for i, target in enumerate(("planner", "planner@1"), 1):
        code, out, err = run("bb", "reply", f"t1/{target}", "--summary", prompt, "--point", "Last", "--json")
        assert code == 0, err
        record = json.loads(out)["record"]
        assert record["key"] == f"planner@{i}" and record["input_prompt"] == prompt + "\n- Last"
    assert all(r["action"] != "HUMAN_REPLY" for r in engine.get_blackboard_state("t1")["entries"])


def test_bb_msg_and_run_running_start_a_draft(run, engine):
    def settings(task):
        return engine.get_blackboard_state()["tasks"][task]["run"]
    run("bb", "declare", "Msg", "--json")
    run("bb", "declare", "Run", "--json")
    assert settings("t1") == settings("t2") == "draft"
    assert run("bb", "msg", "t1", "Plan it.")[0] == 0 and settings("t1") == "running"
    assert run("set", "t2", "--run", "running")[0] == 0 and settings("t2") == "running"
    run("bb", "declare", "Idle word", "--json")
    assert run("set", "t3", "--run", "running")[0] == 0 and settings("t3") == "running"
    assert run("set", "t3", "--run", "draft")[0] == 0 and settings("t3") == "draft"


def test_bb_msg_refuses_a_paused_task_and_empty_text(run, engine):
    run("bb", "declare", "Plain", "--json")
    assert run("bb", "msg", "t1", "")[0] == 2
    run("set", "t1", "--run", "paused")
    code, _, err = run("bb", "msg", "t1", "hello")
    assert code == 2 and "paused" in err


def test_show_and_ls_hint_what_a_person_can_do_on_an_interactive_task(run, engine):
    run("bb", "declare", "Plain", "--json")
    run("bb", "msg", "t1", "Plan it.")
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert code == 0 and "Plan it." in out  # the planner's turn is inline
    nxt = out.split("next:")[1]
    assert 'blast bb msg t1' in nxt and "--director none" in nxt and "blast bb resolve t1" in nxt
    run("set", "t1", "--director", "none")
    assert "--director planner" in run("bb", "show", "t1")[1].split("next:")[1]


def test_ls_surfaces_a_drained_interactive_task_as_waiting_on_you(run, engine):
    engine.declare_task(None, title="Pick a cache", goal="land one", run="running", director="none")
    engine.message_planner("t1", {"title": "Plan it", "points": []})  # puts the planner on duty
    engine.add_items("t1", [Item("a", "A", "explorer")], roles=ROLES, author="planner")
    engine.report_item("t1", "planner@1", "planned", roles=ROLES)
    engine.report_item("t1", "a", "done a", roles=ROLES, form={"findings": "x"})
    engine.set_task_settings("t1", {"director": "none"})  # the person takes the chair back
    code, out, _ = run("bb", "ls")
    assert code == 0 and "waiting on you" in out and "done 1/1" in out  # the planner item is not counted
    engine.set_task_settings("t1", {"director": "planner"})
    assert "waiting on you" not in run("bb", "ls")[1]
    assert json.loads(run("bb", "ls", "--json")[1])[0]["drained_waiting"] is False


def _field_args(*pairs):
    return build_parser().parse_args(["bb", "report", "--summary", "s", *[a for p in pairs for a in ("--field", p)]])


def test_field_values_are_text_or_json():
    from blast.cli import _form_arg
    assert _form_arg(_field_args("n=3", "xs=[1, 2]", "t=plain", "at=@")) == {"n": 3, "xs": [1, 2], "t": "plain",
                                                                           "at": "@"}


@pytest.mark.parametrize("value, old", [("-", "NAME=-"), ("@/tmp/f.md", "NAME=@FILE")])
def test_field_stdin_and_file_values_explain_the_document(value, old):
    from blast.cli import CliError, _form_arg
    with pytest.raises(CliError) as e:
        _form_arg(_field_args(f"findings={value}"))
    message = str(e.value)
    assert f"--field {old} is gone" in message
    assert "blast bb report --form - <<'EOF'\n<summary>" in message and "<findings>\n<TEXT>\n</findings>\nEOF" in message


def test_add_refuses_a_file_value_with_a_form_json_example(run, engine):
    _declare(run)
    code, _, err = run("bb", "add", "t1", "A", "--role", "explorer", "--field", "notes=@/tmp/f.md")
    assert code == 2 and "--field NAME=@FILE is gone" in err and "--form-json - <<'EOF'" in err, err


@pytest.mark.parametrize("flag", ["--form-json", "--field"])
def test_report_saves_text_over_300_chars_from_any_flag(run, engine, flag):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    long = _HEAD + "x" * 301
    arg = json.dumps({"findings": long}) if flag == "--form-json" else "findings=" + long
    code, _, err = run("bb", "report", "--summary", "One.", flag, arg, item="a")
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"]["chars"] == len(long)


def test_report_keeps_300_chars_of_findings_inline(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=" + "x" * 300, item="a")
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"] == "x" * 300


def test_a_long_value_never_overwrites_a_different_copy(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    earlier = engine.resolve_ref_path("refs/t1/a-1-findings.md")
    earlier.parent.mkdir(parents=True, exist_ok=True)
    earlier.write_text("attempt one\n", encoding="utf-8")
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=" + _HEAD + _LONG, item="a")
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"]["value"] == "refs/t1/a-1-findings-2.md"
    assert earlier.read_text(encoding="utf-8") == "attempt one\n"


@pytest.mark.parametrize("via", ["field", "document"])
def test_report_refuses_a_long_agent_text_without_a_header(run, engine, via):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    if via == "field":
        args, stdin = ("--field", f"findings={_LONG}"), None
    else:
        args, stdin = ("--form", "-"), _doc(findings=_LONG.rstrip("\n"))
    code, _, err = run("bb", "report", "--summary", "One.", *args, item="a", stdin=stdin)
    assert code != 0, err
    assert "title" in err and "description" in err, err  # say to add the header, as a skill does
    assert not engine.resolve_ref_path("refs/t1/a-1-findings.md").exists()
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT" and e.get("item") == "a"]


def test_report_saves_a_long_agent_text_with_a_header_as_written(run, engine):
    from blast.core.ref_header import document
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    doc = document("Cache trace", "LRU misses fall after warm-up", _LONG.rstrip("\n"))
    code, _, err = run("bb", "report", "--summary", "One.", "--form", "-", item="a", stdin=_doc(findings=doc))
    assert code == 0, err
    value = _last_report(engine)["form"]["findings"]["value"]
    assert value == "refs/t1/a-1-findings.md"
    assert engine.resolve_ref_path(value).read_text(encoding="utf-8") == doc


def test_a_header_does_not_count_toward_the_300_chars_of_findings(run, engine):
    from blast.core.ref_header import document
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    doc = document("Cache trace", "LRU misses fall after warm-up", "x" * 300)
    code, _, err = run("bb", "report", "--summary", "One.", "--form", "-", item="a",
                       stdin=_doc(findings=doc))
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"] == doc  # stays inline: only the body is measured


# --- long content: auto-saved fields, stdin, the 300-char agent REPORT summary ------------------

_LONG = "## Findings\n- `x.py:1` costs $5\n" + "y" * 300 + "\n"


@pytest.mark.parametrize("via", ["inline", "document"])
def test_report_saves_long_findings_as_a_ref(run, engine, monkeypatch, via):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    monkeypatch.setattr("sys.stdin", io.StringIO(_HEAD + _LONG))
    args = ("--field", f"findings={_HEAD + _LONG}")
    if via == "document":
        monkeypatch.setattr("sys.stdin", io.StringIO(_doc(findings=(_HEAD + _LONG).rstrip("\n"))))
        args = ("--form", "-")
    code, _, err = run("bb", "report", "--summary", "One.", *args, item="a")
    assert code == 0, err
    long = _HEAD + (_LONG if via == "inline" else _LONG.rstrip("\n"))
    value = _last_report(engine)["form"]["findings"]
    assert (value["value"], value["chars"]) == ("refs/t1/a-1-findings.md", len(long))
    assert engine.resolve_ref_path(value["value"]).read_text(encoding="utf-8") == long
    code, out, err = run("bb", "show", "t1", "--item", "a")
    assert code == 0 and "refs/t1/a-1-findings.md" in out, err
    assert f"({len(long)} chars)" in out and "Cache trace — LRU misses fall after warm-up" in out  # the header as preview


def _doc(**sections):
    return "".join(f"<{k}>\n{v}\n</{k}>\n" for k, v in sections.items())


def test_report_takes_a_document_as_written(run, engine):
    _items_task(engine, Item("a", "Review the cache", "reviewer"))
    body = "## Findings\n\n- a < b && c &lt; d\n- List<str>, $HOME\n[1, 2]"
    code, _, err = run("bb", "report", "--form", "-", item="a",
                       stdin=_doc(summary="One.\ntwo", findings=body, verdict="pass"))
    assert code == 0, err
    rep = _last_report(engine)
    assert rep["summary"] == {"title": "One.", "points": ["two"]}
    assert rep["form"]["findings"] == body and rep["form"]["verdict"] == "pass"


def test_document_then_form_json_then_field_and_summary_flag(run, engine):
    _items_task(engine, Item("a", "Review the cache", "reviewer"))
    code, _, err = run("bb", "report", "--form", "-", "--form-json", '{"findings": "json", "notes": "json"}',
                       "--field", "notes=field", "--summary", "Flag.", item="a",
                       stdin=_doc(summary="Doc.", findings="doc", notes="doc", verdict=" fail "))
    assert code == 0, err
    rep = _last_report(engine)
    assert rep["summary"]["title"] == "Flag."
    assert (rep["form"]["findings"], rep["form"]["notes"], rep["form"]["verdict"]) == ("json", "field", "fail")


def test_document_sections_take_the_field_type(run, engine):
    schema = {"fields": [{"name": "n", "type": "number"}, {"name": "ok", "type": "boolean"},
                         {"name": "xs", "type": "text", "multi": True}, {"name": "ns", "type": "number", "multi": True},
                         {"name": "t", "type": "text"}]}
    _form_task(engine, Item("a", "Work", "explorer", form=schema, next="done"))
    code, _, err = run("bb", "report", "--form", "-", item="a", stdin=_doc(summary="One.", n="many", ok="yes"))
    assert code == 3 and "n: expected a number" in err and "ok: expected a boolean" in err, err
    code, _, err = run("bb", "report", "--form", "-", item="a",
                       stdin=_doc(summary="One.", n=" 2.5 ", ok="False", xs="a b\n\nc", ns="1\n2", t="true"))
    assert code == 0, err
    form = _last_report(engine)["form"]
    assert {k: form[k] for k in ("n", "ok", "xs", "ns", "t")} == {
        "n": 2.5, "ok": False, "xs": ["a b", "c"], "ns": [1, 2], "t": "true"}


def test_a_planner_writes_long_text_as_the_notes_field(run, engine):
    engine.declare_task(None, title="Pick a cache", goal="land one", run="running")
    engine.message_planner("t1", {"title": "Plan it", "points": []})
    code, _, err = run("bb", "report", "--summary", "Planned.", "--field", "notes=" + _HEAD + _LONG, item="planner@1")
    assert code == 0, err
    assert _last_report(engine)["form"]["notes"]["value"] == "refs/t1/planner@1-1-notes.md"


@pytest.mark.parametrize("doc, message", [
    ("<summary>\nOne.\n</summary>\n<note>\nx\n</note>\n", "unknown tag <note>"),
    ("<summary>\nOne.\n</summary>\n<findings>\nx\n", "no closing </findings>"),
    ("<findings>\nx\n</findings>\n<findings>\ny\n</findings>\n", "written twice"),
    ("", "no field section"),
])
def test_report_refuses_a_bad_document(run, engine, doc, message):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--form", "-", item="a", stdin=doc)
    assert code == 2 and message in err, err
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT"]


@pytest.mark.parametrize("args, message", [
    (("--attach", "-"), "--attach is gone"),
    (("--attach", "@/tmp/x.log"), "--attach is gone"),
    (("--attach",), "--attach is gone"),
    (("--field", "notes=-"), "--field NAME=- is gone"),
    (("--field", "notes=@/tmp/x.md"), "--field NAME=@FILE is gone"),
    (("--form", "x.md"), "pass --form -"),
])
def test_report_explains_the_removed_arguments(run, engine, args, message):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=ok", *args, item="a")
    assert code == 2 and message in err, err
    if message != "pass --form -":
        assert "blast bb report --form - <<'EOF'" in err
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT"]


def test_report_reads_stdin_once_and_not_at_all_without_a_dash(run, engine, monkeypatch):
    class Stdin(io.StringIO):
        reads = 0

        def read(self, *a):
            self.reads += 1
            return super().read(*a)

    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    stdin = Stdin(_doc(summary="One.", findings="x"))
    monkeypatch.setattr("sys.stdin", stdin)
    code, _, err = run("bb", "report", "--form", "-", "--summary", "-", item="a")
    assert code == 2 and "only one argument" in err and stdin.reads == 1
    stdin = Stdin("unread")
    monkeypatch.setattr("sys.stdin", stdin)
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=ok", item="a")
    assert code == 0 and stdin.reads == 0, err


@pytest.mark.parametrize("n", [300, 301])
def test_resolve_takes_a_document(run, engine, n):
    _declare(run)
    code, _, err = run("bb", "resolve", "t1", "--form", "-",
                       stdin=_doc(summary="Done.\n" + "p" * 300 + "\n" + "q" * 300, notes="n" * n))
    assert code == 0, err
    res = [e for e in _entries(engine) if e.get("action") == "RESOLVE_TASK"][-1]
    assert res["summary"]["title"] == "Done." and len(res["summary"]["points"]) == 2
    if n == 300:
        assert res["notes"] == "n" * n and not res["refs"]
    else:
        rel = f"refs/t1/{res['id']}-notes.md"
        assert "notes" not in res and res["refs"] == [{"type": "file", "value": rel}]
        assert engine.resolve_ref_path(rel).read_text(encoding="utf-8") == "n" * n


def test_resolve_refuses_attach_an_unknown_section_and_a_long_summary(run, engine):
    _declare(run)
    code, _, err = run("bb", "resolve", "t1", "--summary", "Done.", "--attach", "x")
    assert code == 2 and "--attach is gone" in err and "blast bb resolve --form - <<'EOF'" in err
    code, _, err = run("bb", "resolve", "t1", "--form", "-", stdin=_doc(summary="Done.", findings="x"))
    assert code == 2 and "unknown tag <findings>" in err
    long = "Done.\n" + "\n".join(["p" * 300] * 5)
    code, _, err = run("bb", "resolve", "t1", "--form", "-", stdin=_doc(summary=long))
    assert code == 2 and "1500" in err, err
    assert not [e for e in _entries(engine) if e.get("action") == "RESOLVE_TASK"]


def test_agent_report_summary_is_at_most_300_chars(run, engine):
    _items_task(engine, Item("a", "Review the cache", "reviewer"))
    points = ["--point", "p" * 150, "--point", "q" * 147]  # with "One." 301 chars
    code, _, err = run("bb", "report", "--summary", "One.", *points, "--field", "verdict=pass",
                       "--field", "findings=" + _HEAD + _LONG, item="a")
    assert code == 3 and "301 chars (max 300)" in err and "--form -" in err
    code, _, both = run("bb", "report", "--summary", "One.", *points, "--field", "verdict=maybe", item="a")
    assert code == 3 and "301 chars (max 300)" in both and "verdict:" in both
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT"]
    assert not list(engine.refs_dir("t1").glob("*.md"))  # a refused report leaves no copies
    code, _, err = run("bb", "checkpoint", "t1", "--summary", "One.", *points)
    assert code == 0, err
    code, _, err = run("bb", "report", "--summary", "One.", "--point", "p" * 150, "--point", "q" * 146,
                       "--field", "verdict=pass", "--field", "findings=ok", item="a")
    assert code == 0, err
    code, _, err = run("bb", "resolve", "t1", "--summary", "One.", *points)
    assert code == 0, err


def test_a_persons_card_answer_may_exceed_300_chars(run, engine):
    _items_task(engine, Item("q", "Which port?", "human"))
    code, _, err = run("bb", "report", "t1", "--item", "q", "--summary", "One.", "--point", "p" * 300,
                       "--point", "q" * 300)
    assert code == 0, err


def test_cli_help_runs_without_name_error(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    for args in (["--help"], ["set", "--help"], ["bb", "declare", "--help"], ["bb", "add", "--help"]):
        result = subprocess.run([sys.executable, "-m", "blast.cli", *args], cwd=tmp_path, env=env,
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
        assert "NameError" not in result.stderr


def test_field_true_false_is_a_bool_only_for_boolean_fields(run, engine):
    from blast.cli import _form_arg
    assert _form_arg(_field_args("flag=true")) == {"flag": "true"}  # no known type: text
    schema = {"fields": [{"name": "flag", "type": "boolean", "required": True, "equals": True},
                         {"name": "note", "type": "text"}]}
    _form_task(engine, Item("a", "Work", "explorer", next="done", form=schema))
    code, _, err = run("bb", "report", "--summary", "No.", "--field", "flag=FALSE", item="a")
    assert code == 3 and "flag: must be True, got False" in err
    code, _, err = run("bb", "report", "--summary", "Yes.", "--field", "flag=True", "--field", "note=true", item="a")
    assert code == 0, err
    report = next(e for e in _entries(engine) if e.get("action") == "REPORT")
    assert report["form"]["flag"] is True and report["form"]["note"] == "true"


def test_add_field_prefills_a_boolean(run, engine):
    _form_task(engine, Item("a", "Work", "explorer", next="done"))
    form = json.dumps({"fields": [{"name": "flag", "type": "boolean", "fill": "creator"}]})
    code, _, err = run("bb", "add", "t1", "Gate", "--role", "explorer", "--key", "gate",
                       "--form-json", form, "--field", "flag=false")
    assert code == 0, err
    assert items_of(_entries(engine))["gate"].input_form["values"]["flag"] is False


@pytest.mark.parametrize("word", ["start", "resume", "pause", "hold", "idle", "stop"])
def test_set_refuses_the_old_run_aliases(run, engine, word):
    run("bb", "declare", "Plain", "--json")
    before = engine.board_file("t1").read_bytes()
    with pytest.raises(SystemExit) as exc:
        run("set", "t1", "--run", word)
    assert exc.value.code == 2 and engine.board_file("t1").read_bytes() == before


def test_set_refuses_a_reason_with_nothing_to_change(run, engine):
    run("bb", "declare", "Plain", "--json")
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("set", "t1", "--reason", "why")
    assert code == 2 and "--reason" in err and engine.board_file("t1").read_bytes() == before


def test_bb_set_is_gone(run, engine):
    run("bb", "declare", "Plain", "--json")
    with pytest.raises(SystemExit) as exc:
        run("bb", "set", "t1", "--tag", "x")
    assert exc.value.code == 2


@pytest.mark.parametrize("flags", [
    ("--max-cost", "999"), ("--max-attempts", "9"), ("--tag", "x"), ("--untag", "x"), ("--director", "none"),
    ("--run", "paused"), ("--test-cmd", "echo pwned"), ("--unset-test-cmd",), ("--env", "FOO=bar"),
    ("--unset-env", "FOO"), ("--max-running", "50"), ("--unset-max-running",), ("--lang", "en"), ("--unset-lang",),
    ("--model", "implementer=opus"), ("--effort", "implementer=high"), ("--fleet", "coding"), ("--unset-fleet",),
])
def test_set_writes_are_refused_in_an_item_run(run, engine, flags):
    run("bb", "declare", "Plain", "--json")
    project = run("set", "--project", "--json")[1]
    before = engine.board_file("t1").read_bytes()
    settings = run("set", "t1", "--json")[1]
    code, _, err = run("set", *flags, item="impl")
    assert code == 2 and "$BLAST_ITEM" in err
    assert engine.board_file("t1").read_bytes() == before
    assert run("set", "t1", "--json")[1] == settings and run("set", "--project", "--json")[1] == project


def test_set_reads_in_an_item_run_and_a_person_still_writes(run, engine):
    run("bb", "declare", "Plain", "--json")
    for argv in (("set",), ("set", "t1"), ("set", "--task", "t1"), ("set", "--project"), ("set", "--show-env")):
        code, _, err = run(*argv, item="impl")
        assert code == 0, err
    assert run("set", "--lang", "en")[0] == 0
    assert run("set", "t1", "--max-cost", "7", "--tag", "mine")[0] == 0
    view = json.loads(run("set", "t1", "--json")[1])["settings"]
    assert view["max_cost_usd"] == 7 and view["tags"] == ["mine"]


def test_add_canonical_io_show_and_report(run, engine):
    engine.declare_task("t1", title="Task")
    prompt = "# Check summary\n\nRead the release notes."
    inputs = {"fields": [{"name": "goal", "type": "text"}], "values": {"goal": "Check spelling"}}
    outputs = {"fields": [{"name": "title", "type": "text", "required": True}]}
    code, _, err = run("bb", "add", "t1", "--input-prompt", "-", "--role", "explorer",
                       "--input-form", json.dumps(inputs), "--output-form", json.dumps(outputs), stdin=prompt)
    assert code == 0, err
    item = _last(engine, "ITEM")
    assert item["key"] == "check-summary" and item["input_prompt"] == prompt
    assert not set(item) & {"title", "goal", "constraints", "form"}
    code, _, err = run("bb", "report", "--summary", "Reviewed.", "--field", "title=Launch", item="check-summary")
    assert code == 0, err
    code, out, err = run("bb", "show", "t1/check-summary")
    assert code == 0, err
    assert out.index("Input Prompt:") < out.index("Input Form:") < out.index("Output Form:")
    assert "Check spelling" in out and "Launch" in out
    code, out, err = run("bb", "show", "t1/check-summary", "--json")
    assert code == 0, err
    view = json.loads(out)
    assert view["headline"] == "Check summary" and view["input_prompt"] == prompt
    assert view["input_form"]["values"] == {"goal": "Check spelling"}
    assert view["output_form"]["values"] == {"title": "Launch"}
    assert view["output"]["title"] == "Reviewed." and not view["output"]["declined"]


def test_add_new_uses_prompt_headline_without_changing_task_schema(run, engine):
    code, _, err = run("bb", "add", "--new", "--input-prompt", "x" * 4001, "--role", "explorer")
    assert code == 2 and "4000" in err
    assert engine.get_blackboard_state()["tasks"] == {}
    prompt = "## Check spelling\n\nRead all docs."
    code, _, err = run("bb", "add", "--new", "--input-prompt", prompt, "--role", "explorer", "--no-worktree")
    assert code == 0, err
    assert _last(engine, "TASK_CREATED")["title"] == "Check spelling"
    assert _last(engine, "ITEM")["input_prompt"] == prompt


def test_add_rejects_mixed_instructions_and_malformed_sections(run, engine):
    engine.declare_task("t1", title="Task")
    for args, hint in [(["--goal", "legacy"], "--goal"), (["--input-form", "1"], "JSON object"),
                       (["--output-form", "{"], "not valid JSON")]:
        code, _, err = run("bb", "add", "t1", "--input-prompt", "A", "--role", "explorer", *args)
        assert code == 2 and hint in err
    assert not items_of(_entries(engine))


def test_director_and_child_json_accept_canonical_inputs(run, engine):
    _items_task(engine)
    items = [{"key": "inspect", "role": "explorer", "input_prompt": "Inspect", "input_form": {"values": {"lang": "en"}}}]
    code, _, err = run("bb", "report", "--summary", "Inspect it.", "--items", json.dumps(items), item=PLANNER_KEY)
    assert code == 0, err
    child = {"key": "inspect/confirm", "role": "human", "input_prompt": "Confirm?",
             "output_form": {"fields": [{"name": "approved", "type": "boolean"}]}}
    code, _, err = run("bb", "yield", "--items", json.dumps([child]), item="inspect")
    assert code == 0, err
    assert _last(engine, "ITEM")["output_form"]["fields"][0]["name"] == "approved"


def test_refs_run_context_counts_only_cli_reads(run, engine, monkeypatch):
    _items_task(engine, Item("a", "Read", "explorer"))
    root = engine.refs_dir("t1")
    root.mkdir(exist_ok=True)
    (root / "plan.md").write_text("计划\n")
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    monkeypatch.delenv("BLAST_RUN_ID", raising=False)
    sid = engine.claim_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60, item="a",
                           validate=lambda t: True)["id"]
    before = engine.board_file("t1").read_bytes()
    assert run("bb", "refs", "plan.md")[0] == 0  # manual
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    assert run("bb", "refs", item="a")[0] == 0
    assert run("bb", "refs", "--json", item="a")[0] == 0
    assert run("bb", "refs", "plan.md", item="a")[:2] == (0, "计划\n")
    assert run("bb", "ref", "refs/t1/plan.md", "--json", item="a")[0] == 0
    assert run("bb", "refs", "missing", item="a")[0] == 2
    assert run("bb", "ref", "t1", item="a")[0] == 0
    assert engine.board_file("t1").read_bytes() == before
    fid = engine.finish_run("t1", sid, "timeout", data={"seconds": 60})
    assert engine.resolve_ref(fid)["record"]["data"] == {
        "seconds": 60, "context": {"refs_listed": 2, "refs_read": [
            {"path": "refs/t1/plan.md", "reads": 2, "chars": 3, "shas": [fingerprint("计划\n")]}]}}
    retry = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60, item="a")["id"]
    assert run("bb", "refs", "plan.md", item="a")[0] == 0  # stale run
    monkeypatch.setenv("BLAST_RUN_ID", retry)
    assert run("bb", "refs", item="a")[0] == 0
    end = engine.finish_run("t1", retry, "ok")
    assert engine.resolve_ref(end)["record"]["data"]["context"] == {"refs_listed": 1, "refs_read": []}
    assert not list(root.parent.glob(".context-*"))


def test_audit_and_show_report_run_health(run, engine, monkeypatch):
    _items_task(engine, Item("a", "Read", "explorer"))
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60, item="a")["id"]
    engine.finish_run("t1", sid, "ok", cost_usd=0.5, data={"last_ctx_tokens": 10**6})
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_RUN_ID", raising=False)
    code, out, _ = run("bb", "audit", "t1")
    assert code == 0 and "$0.50 over 1 finished runs" in out and "session_snowball x1" in out
    assert "first_call_in in 1 of 1 runs" in out
    code, out, _ = run("bb", "audit", "t1", "--json")
    assert json.loads(out)["attribution"]["first"] == {"runs": 1, "cost_usd": 0.5}
    assert "warnings: session_snowball x1" in run("bb", "show", "t1")[1]
    assert json.loads(run("bb", "show", "t1", "--json")[1])["items"]["warnings"] == {"session_snowball": 1}


def test_refs_run_context_tolerates_damaged_log(run, engine, monkeypatch):
    _declare(run)
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60)["id"]
    journal = engine.task_dir("t1") / f".context-{sid}.jsonl"
    journal.write_bytes(b'broken\n')
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    assert run("bb", "refs", "--json")[:2] == (0, "[]\n")
    end = engine.finish_run("t1", sid, "abandoned")
    assert engine.resolve_ref(end)["record"]["data"]["context"] == {
        "refs_listed": 1, "refs_read": [], "incomplete": True}
    assert not journal.exists()


def test_refs_unavailable_journal_does_not_break_reads_or_finish(run, engine, monkeypatch):
    _declare(run)
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60)["id"]
    journal = engine.task_dir("t1") / f".context-{sid}.jsonl"
    journal.unlink()
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    assert run("bb", "refs", "--json")[:2] == (0, "[]\n")
    assert not journal.exists()
    end = engine.finish_run("t1", sid, "error", data={"returncode": 7})
    assert engine.resolve_ref(end)["record"]["data"] == {"returncode": 7}


@pytest.mark.parametrize("comment", [False, True])
def test_scheduled_sandbox_policy(run, engine, monkeypatch, comment):
    from blast.policy import PermissionSnapshot

    _items_task(engine, Item("a", "Read", "explorer"))
    engine.declare_task(None, title="Another task", goal="unrelated")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    role = engine.fleet().roles["explorer"]
    policy = run_policy(role, mode="comment" if comment else "normal").snapshot()
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0, "sandbox_policy": policy},
                           timeout=60, item="a")["id"]
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    before = engine.board_file("t1").read_bytes()
    assert run("bb", "refs", item="a")[0] == 0
    code, _, err = run("bb", "report", "t2", "--summary", "Wrong task", item="a")
    assert code == 3 and "run's task" in err
    for cmd in (("bb", "commit"), ("bb", "merge"), ("bb", "test", "run", "--cmd", "refs"),
                ("bb", "checkpoint", "--summary", "unexpected"), ("mem", "retire", "e_unknown")):
        code, _, err = run(*cmd, item="a")
        assert code == 3 and "sandbox policy" in err, err
    assert engine.board_file("t1").read_bytes() == before
    # bb ref is a read, but --attach writes: it stays in the run's task and is no comment turn's
    source = engine.board_file("t1").parent / "shot.png"
    source.write_bytes(b"png")
    code, _, err = run("bb", "ref", "--attach", str(source), "--task", "t2", item="a")
    assert code == 3 and "run's task" in err, err
    monkeypatch.setenv("BLAST_TURN", "comment")
    code, _, err = run("bb", "ref", "--attach", str(source), "--task", "t1", item="a")
    assert code == 3 and "comment turn" in err, err
    monkeypatch.delenv("BLAST_TURN")
    assert not (engine.refs_dir("t2") / "shot.png").exists() and not (engine.refs_dir("t1") / "shot.png").exists()
    with monkeypatch.context() as sandboxed:
        sandboxed.setenv("BLAST_GATEWAY_SOCKET", "/nonexistent")
        sandboxed.setenv("BLAST_ITEM", "a")
        code, _, err = run("bb", "ref", "--attach", str(source), item="a")
        assert code == 3 and "sandboxed run" in err, err
    code, _, err = run("bb", "report", "--summary", "Done.", "--field", "findings=done", item="a")
    if comment:
        assert code == 3 and "sandbox policy" in err
        assert engine.board_file("t1").read_bytes() == before
    else:
        assert code == 0, err
    engine.finish_run("t1", sid, "ok")
    assert run("bb", "commit", item="a")[0] == 3


def test_bb_ref_takes_a_ref_or_attach_not_both(run, engine, tmp_path, capsys):
    _items_task(engine, Item("a", "Read", "explorer"))
    engine.refs_dir("t1").mkdir(exist_ok=True)
    (engine.refs_dir("t1") / "note.md").write_text("note")
    source = tmp_path / "shot.png"
    source.write_bytes(b"png")
    before = sorted(engine.refs_dir("t1").iterdir())
    for argv in (["refs/t1/note.md", "--attach", str(source)], ["--attach", str(source), "refs/t1/note.md"]):
        with pytest.raises(SystemExit) as exc:
            run("bb", "ref", *argv, "--task", "t1")
        assert exc.value.code != 0, argv
        assert "not allowed with" in capsys.readouterr().err, argv
        assert sorted(engine.refs_dir("t1").iterdir()) == before, argv


def test_bb_diff_boundaries_scoped_reports_and_recorded_file_previews(run, engine):
    _items_task(engine, Item("build", "Build", "explorer"), Item("other", "Other", "explorer"))
    start = _entries(engine)[-1]["id"]
    engine.report_item("t1", "other", "Different branch", roles=ROLES, form={"findings": "OK"})
    root = engine.refs_dir("t1")
    root.mkdir(exist_ok=True)
    (root / "log.md").write_text("current log")
    report = engine.report_item("t1", "build", "Review results", roles=ROLES,
                                form={"findings": "---\ntitle: previous evidence\ndescription: earlier run\n---\n\n" + "previous evidence " * 50},
                                refs=[{"type": "file", "value": "refs/t1/log.md"}])
    end = engine.reply_task("t1", "Recheck the cache", item="build")
    engine.reply_task("t1", "Later reply", item="build")
    spec = f"{start}..{end}"
    code, out, err = run("bb", "diff", spec, "--scope", "build", "--json")
    assert code == 0, err
    data = json.loads(out)
    assert [r["id"] for r in data["messages"]] == [report, end]
    recorded, live = data["messages"][0]["refs"]
    assert recorded["source"] == "record" and "previous evidence" in recorded["summary"]
    assert live["source"] == "current" and live["summary"] == "current log"
    (root / Path(recorded["path"]).name).write_text("overwritten")
    text = run("bb", "diff", spec)[1]
    assert "previous evidence" in text and "overwritten" not in text
    assert "Different branch" in text and "Recheck the cache" in text and "Later reply" not in text
    assert json.loads(run("bb", "diff", f"{end}..{end}", "--json")[1])["messages"] == []
    for invalid in ("t1.1..t2.1", "t1.1..t1.999", "t1#1..t1.2", f"{end}..{start}"):
        assert run("bb", "diff", invalid)[0] == 2
    assert run("bb", "diff", spec, "--scope", "missing")[0] == 2


# -- Phase 3a: blast bb report --flow JSON|FILE|- (docs/design/declarative-flows.md §3.1) ---------------
# The director's REPORT carries a declarative flow, written through the engine's internal flow path. Each
# case runs the CLI on a fresh board and reads the folded state; none may write when a rule is broken.

CHAIN_FLOW = {"type": "seq", "steps": [
    {"type": "step", "key": "A", "role": "explorer", "input_prompt": "Measure A."},
    {"type": "step", "key": "B", "role": "implementer", "input_prompt": "Use A."}]}
REVIEWED_FLOW = {"type": "seq", "steps": [
    {"type": "step", "key": "A", "role": "explorer", "input_prompt": "Measure A."},
    {"type": "review", "work": {"type": "step", "key": "B", "role": "implementer", "input_prompt": "Use A."}}]}


def _flow_view(st):
    """{item key: (state, review_state)} of the folded task: what the engine advanced to."""
    return {k: (item_state(st, k), v.get("review_state")) for k, v in folded(st).items()}


def _start_run(engine, tid, key):
    """The live run of item ``key``: an agent reports while its run is open, as the scheduler runs it."""
    return engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"},
                            timeout=60, item=key)["id"]


def _finish_run(engine, tid, key, run_id, *, diff=True):
    """The run ends and the harness records what it changed (its diff) on the run."""
    data = None
    if diff:
        name = key.replace("/", "_") + ".diff"
        path = engine.refs_dir(tid)
        path.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("diff\n", encoding="utf-8")
        data = {"git": {"diff_ref": f"refs/{tid}/{name}", "files": [{"path": "b.py"}], "added": 1, "deleted": 0}}
    engine.finish_run(tid, run_id, "ok", data=data)


@pytest.mark.parametrize("source", ["json", "file", "stdin"])
def test_report_flow_takes_inline_json_a_file_or_stdin(run, engine, tmp_path, source):
    _items_task(engine)
    spec = json.dumps(CHAIN_FLOW)
    if source == "json":
        code, out, err = run("bb", "report", "--summary", "Plan.", "--flow", spec, item=PLANNER_KEY)
    elif source == "file":
        f = tmp_path / "flow.json"
        f.write_text(spec)
        code, out, err = run("bb", "report", "--summary", "Plan.", "--flow", str(f), item=PLANNER_KEY)
    else:
        code, out, err = run("bb", "report", "--summary", "Plan.", "--flow", "-", stdin=spec, item=PLANNER_KEY)
    assert code == 0, err
    flows = [e for e in _entries(engine) if e.get("action") == "FLOW"]
    assert len(flows) == 1, source
    assert _state(engine, "A") == "ready" and _state(engine, "B") == "staged", source
    assert _state(engine, PLANNER_KEY) == "done", source


@pytest.mark.parametrize("args, message", [
    (["--flow", '{"type": "seq", "steps": ['], "--flow is not valid JSON"),
    (["--flow", "nope.json"], "--flow: no such file"),
])
def test_report_flow_bad_source_is_refused_and_writes_nothing(run, engine, args, message):
    _items_task(engine)
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", *args, item=PLANNER_KEY)
    assert code == 2 and message in err, err
    assert engine.board_file("t1").read_bytes() == before
    assert not engine.refs_dir("t1").exists() or not any(engine.refs_dir("t1").glob("*"))


@pytest.mark.parametrize("extra", [
    ["--items", '[{"key": "x", "title": "X", "role": "explorer"}]'],
    ["--close", "resolved"],
])
def test_report_flow_is_exclusive_with_items_and_close(run, engine, extra):
    _items_task(engine)
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", "--flow", json.dumps(CHAIN_FLOW), *extra,
                       item=PLANNER_KEY)
    assert code in (2, 3) and "combined" in err, err  # a usage error, or the engine's refusal
    assert engine.board_file("t1").read_bytes() == before


def test_report_flow_combines_with_retry_and_drop(run, engine):
    _items_task(engine, Item("old", "Old", "explorer"), Item("spare", "Spare", "explorer"))
    engine.block_item("t1", "old", "flaky run")
    code, out, err = run("bb", "report", "--summary", "Replan.", "--flow", json.dumps(CHAIN_FLOW),
                         "--retry", "old", "--drop", "spare", item=PLANNER_KEY)
    assert code == 0, err
    assert "retried: old" in out and "dropped: spare" in out
    assert _state(engine, "old") == "ready" and _state(engine, "spare") == "dropped"
    assert _state(engine, "A") == "ready" and _state(engine, "B") == "staged"


def test_report_flow_from_a_worker_exits_3_and_writes_nothing(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Done.", "--flow", json.dumps(CHAIN_FLOW), item="a")
    assert code == 3 and "director" in err and "nothing was written" in err, err
    assert engine.board_file("t1").read_bytes() == before
    assert _state(engine, "a") == "ready"


@pytest.mark.parametrize("flow, label", [
    ({"type": "seq", "steps": [{"type": "step", "key": "A", "role": "wizard", "input_prompt": "x"}]}, "unknown role"),
    ({"type": "seq", "steps": [{"type": "step", "key": "old", "role": "explorer", "input_prompt": "x"}]}, "key clash"),
    ({"type": "review", "key": "g", "work": {"type": "step", "key": "A", "role": "explorer", "input_prompt": "x"},
      "on_fail": "human"}, "on_fail human"),
])
def test_refused_report_flow_writes_nothing(run, engine, flow, label):
    _items_task(engine, Item("old", "Old", "explorer"))
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", "--flow", json.dumps(flow), item=PLANNER_KEY)
    assert code == 3 and "nothing was written" in err, (label, err)
    assert engine.board_file("t1").read_bytes() == before, label
    assert _state(engine, PLANNER_KEY) == "ready", label


def test_report_flow_end_to_end_matches_the_internal_entry(run, engine, tmp_path):
    """seq(A, review(B)) sent through the CLI advances to the review, releases it on a pass, and ends in the
    same states as the same flow sent through the engine's internal entry."""
    _items_task(engine)
    code, _, err = run("bb", "report", "--summary", "Plan.", "--flow", json.dumps(REVIEWED_FLOW), item=PLANNER_KEY)
    assert code == 0, err
    assert _state(engine, "A") == "ready" and _state(engine, "B") == "staged"

    run_a = _start_run(engine, "t1", "A")
    code, _, err = run("bb", "report", "--summary", "A done.", "--field", "findings=A done.", item="A")
    assert code == 0, err
    _finish_run(engine, "t1", "A", run_a)
    assert _state(engine, "B") == "ready"

    run_b = _start_run(engine, "t1", "B")
    code, _, err = run("bb", "report", "--summary", "B done.", "--field", "tests=B done.", item="B")
    assert code == 0, err
    _finish_run(engine, "t1", "B", run_b)
    assert _state(engine, "B/review") == "ready"

    run_r = _start_run(engine, "t1", "B/review")
    code, _, err = run("bb", "report", "--summary", "Pass.", "--field", "verdict=pass",
                       "--field", "findings=None.", item="B/review")
    assert code == 0, err
    _finish_run(engine, "t1", "B/review", run_r, diff=False)
    via_cli = _flow_view(engine.get_blackboard_state("t1"))
    assert via_cli["B/review"][0] == "done"

    internal = bound_engine(str(tmp_path / "internal"), embedder=FakeEmbedder())
    _items_task(internal)
    internal.report_item("t1", PLANNER_KEY, "Plan.", roles=ROLES, author="claude-planner",
                         flow=REVIEWED_FLOW)
    run_a = _start_run(internal, "t1", "A")
    internal.report_item("t1", "A", "A done.", roles=ROLES, author="agent", form={"findings": "A done."},
                         agent_run={"item": "A"})
    _finish_run(internal, "t1", "A", run_a)
    run_b = _start_run(internal, "t1", "B")
    internal.report_item("t1", "B", "B done.", roles=ROLES, author="agent", form={"tests": "B done."},
                         agent_run={"item": "B"})
    _finish_run(internal, "t1", "B", run_b)
    run_r = _start_run(internal, "t1", "B/review")
    internal.report_item("t1", "B/review", "Pass.", roles=ROLES, author="agent",
                         form={"verdict": "pass", "findings": "None."}, agent_run={"item": "B/review"})
    _finish_run(internal, "t1", "B/review", run_r, diff=False)
    assert via_cli == _flow_view(internal.get_blackboard_state("t1"))


# -- a BUDGET_LIMITED task raised from the CLI: the cap, the resume and the planner's wake ------------

def _budget_closed(engine, *, outcome="BUDGET_LIMITED", director=None):
    """t1 closed by its cap: one finished run cost $6 of a $5 cap."""
    engine.declare_task("t1", title="Budget task", max_cost_usd=5.0)
    if director:
        engine.set_task_settings("t1", {"director": director})
    started = engine.start_run("t1", "planner", lambda t, ts: {"pid": os.getpid(), "session_id": "s1"}, timeout=60)
    engine.finish_run("t1", started["id"], "ok", cost_usd=6.0)
    engine.resolve_task("t1", "Over budget.", outcome=outcome, author="agent")


def _planner_wakes(engine):
    return [e for e in engine.get_blackboard_state("t1")["entries"]
            if e.get("action") == "ITEM" and (e.get("why") or {}).get("kind") == "message"]


@pytest.mark.parametrize("extra", [(), ("--run", "running")])
def test_set_a_raised_cap_resumes_a_budget_limited_task_and_wakes_its_planner_once(run, engine, extra):
    _budget_closed(engine)
    code, _, err = run("set", "t1", "--max-cost", "20", *extra)
    assert code == 0, err
    t = engine.get_blackboard_state("t1")
    assert (t["run"], t.get("outcome"), t["max_cost_usd"]) == ("running", None, 20.0)
    [turn] = _planner_wakes(engine)
    assert turn["role"] == "planner" and "$20" in turn["input_prompt"]
    assert item_state(t, turn["key"]) == "ready"


def test_set_a_cap_still_under_spend_keeps_the_budget_limited_task_closed(run, engine):
    _budget_closed(engine)
    code, _, err = run("set", "t1", "--max-cost", "5.5")
    assert code == 0, err
    t = engine.get_blackboard_state("t1")
    assert (t["run"], t.get("outcome")) == ("closed", "BUDGET_LIMITED")
    assert _planner_wakes(engine) == []


def test_set_a_raised_cap_with_no_director_resumes_the_task_without_a_wake(run, engine):
    _budget_closed(engine, director="none")
    code, _, err = run("set", "t1", "--max-cost", "20")
    assert code == 0, err
    assert engine.get_blackboard_state("t1")["run"] == "running"
    assert _planner_wakes(engine) == []


def test_set_a_raised_cap_on_a_resolved_task_keeps_it_closed_and_wakes_nobody(run, engine):
    _budget_closed(engine, outcome="RESOLVED")
    code, _, err = run("set", "t1", "--max-cost", "20")
    assert code == 0, err
    t = engine.get_blackboard_state("t1")
    assert (t["run"], t.get("outcome")) == ("closed", "RESOLVED")
    assert _planner_wakes(engine) == []
