"""Board routing: roots, item state, director, branch routing."""
import os
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from blast.core import (
    SUMMARY_MAX_CHARS,
    BlastEngine,
    TaskClosedError,
    TaskExistsError,
    entry_text,
    headline,
)
from blast.core.common import batch_lines, iter_board_records, write_locked, write_locked_many
from blast.core.items import Item, ItemRejected, RoleTraits, item_state, items_of
from blast.setup.settings import read_settings
from blast.dashboard import replay_blackboard
from fakes import FakeEmbedder, bound_engine, reopen_task

from test_blackboard import engine, ITEM_ROLES, _bytes, _it, _items_task, _report, _with_planner

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


# -- roots: items that wait for a person (docs/design/question-thread-plan.md) -------------------

# -- item state on the board (docs/design/item-state.md) ------------------------------------------

def _lines(engine):
    return [json.loads(line) for line in Path(engine.board_file("t1")).read_text().splitlines()]


def test_patches_are_no_part_of_the_record_stream(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    engine.block_item(tid, "a", "No access.")
    t = engine.get_blackboard_state(tid)
    assert [p["action"] for p in t["patches"]] == ["ITEM_UPDATED", "ITEM_UPDATED"]
    assert not any(r["action"] == "ITEM_UPDATED" for r in t["entries"] + t["events"] + t["messages"])
    assert t["entries"][-1]["action"] == "BLOCKED"
    assert all(p["id"] in engine.get_blackboard_state()["entries"] for p in t["patches"])
    eid = engine.tag_task(tid, add=["x"])  # the next event is numbered past the patches
    assert eid == "t1#4" and len({r["id"] for r in _lines(engine)}) == len(_lines(engine))
    task = next(x for x in replay_blackboard(engine.project)["tasks"] if x["id"] == tid)
    assert [e["action"] for e in task["events"]] == ["TASK_CREATED", "TASK_UPDATED"]  # the dashboard gets none
    assert task["items"][0]["state"] == "blocked"
    from blast.core.blackboard import event_text
    assert event_text(t["patches"][-1]) == f"item a: state=blocked, block={t['entries'][-1]['id']}"


def _tasks(eng):
    return {x["id"]: x for x in replay_blackboard(eng.project)["tasks"]}


def test_declare_without_a_cap_uses_the_configured_default(tmp_path):
    from blast.setup.config import write_config
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task("t1", title="Default", auto=True)
    assert _tasks(eng)["t1"]["max_cost_usd"] == 5.0
    write_config(tmp_path, {"new_task": {"max_cost_usd": 12.5}})
    eng.declare_task("t2", title="Configured", auto=True)
    eng.declare_task("t3", title="Explicit", auto=True, max_cost_usd=2.0)
    tasks = _tasks(eng)
    assert tasks["t2"]["max_cost_usd"] == 12.5 and tasks["t3"]["max_cost_usd"] == 2.0
    assert tasks["t1"]["max_cost_usd"] == 5.0                                  # existing tasks keep theirs


# -- one director item per turn (docs/design/interactive-planner.md §3.2) ------------------

def test_message_planner_creates_the_planner_lazily_and_makes_it_ready(engine):
    tid = _items_task(engine)
    rid = engine.message_planner(tid, "Map how runs are isolated.", fresh=True,
                                 refs=[{"type": "file", "value": "docs/x.md"}])
    t = engine.get_blackboard_state(tid)
    turn = t["entries"][-1]
    assert (turn["action"], turn["key"], turn["role"], turn["input_prompt"]) == (
        "ITEM", "planner@1", "planner", "Map how runs are isolated.")
    assert turn["id"] == rid and turn["why"] == {"kind": "message", "fresh": True}
    assert turn["refs"] == [{"type": "file", "value": "docs/x.md"}]
    assert item_state(t, "planner@1") == "ready"
    engine.message_planner(tid, "And the second thing.")
    t = engine.get_blackboard_state(tid)
    assert [e["key"] for e in t["entries"] if e["action"] == "ITEM"] == ["planner@1", "planner@2"]
    assert item_state(t, "planner@2") == "waiting"


def test_message_planner_marks_an_explicit_decision_and_omits_the_key_otherwise(engine):
    tid = _items_task(engine)
    engine.message_planner(tid, "Pick A or B.", decision=True)
    engine.message_planner(tid, "Also false.", decision=False)
    engine.message_planner(tid, "Plain question.")
    turns = [e for e in engine.get_blackboard_state(tid)["entries"] if e["action"] == "ITEM"]
    decided, false_flag, plain = (t["why"] for t in turns)
    assert decided == {"kind": "message", "fresh": False, "decision": True}
    assert false_flag == {"kind": "message", "fresh": False}
    assert plain == {"kind": "message", "fresh": False}


def _add_second_director(engine, monkeypatch):
    fleet = engine.fleet()
    lead = replace(fleet.roles["planner"], name="lead")
    both = replace(fleet, roles={**fleet.roles, "lead": lead})
    monkeypatch.setattr(engine, "fleet", lambda: both)


def test_message_planner_follows_the_director_setting_and_refuses_a_paused_task(engine, monkeypatch):
    _add_second_director(engine, monkeypatch)
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"director": "lead"})
    engine.message_planner(tid, "Lead this.")
    assert items_of(engine.get_blackboard_state(tid)["entries"])["lead@1"].role == "lead"
    engine.set_task_settings(tid, {"run": "paused"})
    with pytest.raises(ItemRejected, match="paused"):
        engine.message_planner(tid, "Hello?")


def test_a_text_only_director_report_answers_a_message_but_not_a_wake(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.message_planner(tid, "Compare A and B before we code.")
    engine.report_item(tid, "planner@1", "Option B avoids the lock.", roles=ITEM_ROLES, author="claude-planner")
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "planner@1") == "done"
    # the harness wakes it: a woken turn must move the task
    wid = engine.wake_director(tid, "planner", {"kind": "drained", "blocked": [], "basis_id": "x"})
    t = engine.get_blackboard_state(tid)
    assert t["entries"][-1]["id"] == wid and item_state(t, "planner@2") == "ready"
    # a drained wake may wait (text-only): the task stays running, RESOLVED stays refused
    with pytest.raises(ItemRejected, match="may not close"):
        engine.report_item(tid, "planner@2", "Done.", roles=ITEM_ROLES, author="claude-planner", close="RESOLVED")
    engine.report_item(tid, "planner@2", "Nothing new; waiting for the person.", roles=ITEM_ROLES,
                       author="claude-planner")
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "planner@2") == "done" and not t.get("closed")
    # a drained wake that reopens: a real step still passes
    engine.wake_director(tid, "planner", {"kind": "drained", "blocked": [], "basis_id": "y"})
    engine.report_item(tid, "planner@3", "Explore first.", roles=ITEM_ROLES, author="claude-planner",
                       items=[_it("explore")])
    assert item_state(engine.get_blackboard_state(tid), "planner@3") == "done"


def test_a_final_wake_must_close_the_task(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "over_budget", "blocked": [], "basis_id": "x"}, final=True)
    with pytest.raises(ItemRejected, match="final"):
        engine.report_item(tid, "planner@1", "More.", roles=ITEM_ROLES, author="claude-planner", items=[_it("a")])
    engine.report_item(tid, "planner@1", "Spent.", roles=ITEM_ROLES, author="claude-planner", close="BUDGET_LIMITED")
    assert engine.get_blackboard_state(tid)["outcome"] == "BUDGET_LIMITED"


def test_wake_director_is_idempotent_per_basis_and_refuses_a_worker(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    why = {"kind": "start", "blocked": [], "basis_id": "t1#1"}
    first = engine.wake_director(tid, "planner", why, summary="Plan the task")
    assert first and engine.wake_director(tid, "planner", why) is None
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert (rec["action"], rec["author"], rec["why"], rec["final"], rec["input_prompt"]) == (
        "ITEM", "blast", why, False, "Plan the task")
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected):
        engine.wake_director(tid, "a", why)


def test_a_woken_director_may_not_close_resolved_until_a_person_confirms(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    why = {"kind": "drained", "blocked": [], "basis_id": "x"}
    engine.wake_director(tid, "planner", why)
    with pytest.raises(ItemRejected, match="may not close the task RESOLVED on its own"):
        engine.report_item(tid, "planner@1", "All done.", roles=ITEM_ROLES, author="claude-planner", close="RESOLVED")
    # it asks; the person answers; the resumed turn may close
    [ask] = engine.yield_items(tid, "planner@1", [{"key": "confirm", "title": "Close the task?", "role": "human"}],
                               roles=ITEM_ROLES, author="claude-planner")
    with pytest.raises(ItemRejected, match="on its own"):               # asked, but not answered yet
        engine.report_item(tid, "planner@1", "All done.", roles=ITEM_ROLES, author="claude-planner", close="RESOLVED")
    engine.report_item(tid, ask, "Yes, close it.", roles=ITEM_ROLES, author="human")
    engine.report_item(tid, "planner@1", "All done.", roles=ITEM_ROLES, author="claude-planner", close="RESOLVED")
    assert engine.get_blackboard_state(tid)["outcome"] == "RESOLVED"


def test_a_director_answering_a_persons_message_may_close_resolved(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "start", "blocked": [], "basis_id": "x"})
    engine.report_item(tid, "planner@1", "Explore.", roles=ITEM_ROLES, author="claude-planner", items=[_it("a")])
    engine.message_planner(tid, "Looks good, merge and close.")         # the person asks to close
    engine.report_item(tid, "planner@2", "Closing.", roles=ITEM_ROLES, author="claude-planner", close="RESOLVED")
    assert engine.get_blackboard_state(tid)["outcome"] == "RESOLVED"


def test_a_final_bare_wake_closes_budget_limited_but_not_resolved(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "over_budget", "blocked": [], "basis_id": "x"}, final=True)
    with pytest.raises(ItemRejected, match="on its own"):
        engine.report_item(tid, "planner@1", "Done.", roles=ITEM_ROLES, author="claude-planner", close="RESOLVED")
    engine.report_item(tid, "planner@1", "Spent.", roles=ITEM_ROLES, author="claude-planner", close="BUDGET_LIMITED")
    assert engine.get_blackboard_state(tid)["outcome"] == "BUDGET_LIMITED"


# -- branch routing: hold reports and thread replies (branch-routing-and-waterfall.md §3.3B-C) -------

def test_a_woken_director_may_hold_with_a_summary_only_report_while_other_items_run(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.add_items(tid, [_it("ex"), _it("slow")], roles=ITEM_ROLES, author="human")
    engine.report_item(tid, "ex", "found it", roles=ITEM_ROLES, form={"findings": "x"})
    engine.wake_director(tid, "planner", {"kind": "route_stop", "blocked": [], "basis_id": "x"})
    engine.report_item(tid, "planner@1", "Hold ex until slow lands.", roles=ITEM_ROLES, author="claude-planner")
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "planner@1") == "done" and item_state(t, "slow") == "ready"


def test_a_reply_in_a_thread_root_wakes_the_planner_scoped_to_it(engine):
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.add_items(tid, [_it("th", role=None), _it("ex", parent="th")], roles=ITEM_ROLES, author="human")
    rid = engine.reply_task(tid, "Also check the linter.", item="th")
    t = engine.get_blackboard_state(tid)
    reply = next(e for e in t["entries"] if e["id"] == rid)
    assert reply["open"] is True                                         # a comment: the root's state stays
    [wake] = [e for e in t["entries"] if e.get("why")]
    assert wake["key"] == "planner@1" and wake["why"]["kind"] == "thread_reply"
    assert wake["why"]["scope"] == "th" and wake["why"]["basis_id"] == rid
    assert "linter" in wake["why"]["reply"]
    assert item_state(t, "planner@1") == "ready" and item_state(t, "th") == "waiting"
    # the answer may be text only, and its steps go under the thread
    engine.report_item(tid, "planner@1", "Adding a linter check.", roles=ITEM_ROLES, author="claude-planner",
                       items=[_it("lint", parent="th")])
    assert items_of(engine.get_blackboard_state(tid)["entries"])["lint"].parent == "th"


def test_a_reply_in_a_thread_root_of_a_person_directed_task_wakes_nobody(engine):
    engine.declare_task(None, title="Solo", director="none")
    engine.add_items("t1", [_it("th", role=None), _it("ex", parent="th")], roles=ITEM_ROLES, author="human")
    engine.reply_task("t1", "Note this.", item="th")
    assert not [e for e in engine.get_blackboard_state("t1")["entries"] if e.get("action") == "WAKE"]


def test_a_message_on_a_running_director_none_task_puts_the_planner_on_duty(engine):
    from blast.core.items import is_directed_task
    engine.declare_task(None, title="Chore", director="none")
    engine.set_task_settings("t1", {"run": "running"})
    assert not is_directed_task(engine.get_blackboard_state("t1"))
    engine.message_planner("t1", "Plan the cache.")
    t = engine.get_blackboard_state("t1")
    assert t["run"] == "running" and t["director"] != "none" and is_directed_task(t)
    changes = [e["changes"] for e in t["events"] if e["action"] == "TASK_UPDATED"]
    assert changes[-1] == {"director": None}


def test_a_message_to_a_planner_waiting_on_its_card_runs_it_now_and_only_once(engine):
    from blast.core.items import yield_return
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "start"})
    card = {"key": "approve", "title": "Approve", "role": "human",
            "form": {"fields": [{"name": "ok", "type": "choice", "options": ["a", "b"], "required": True, "fill": "input"}]}}
    engine.yield_items(tid, "planner@1", [card], roles=ITEM_ROLES, author="claude-planner")
    assert item_state(engine.get_blackboard_state(tid), "planner@1") == "waiting"
    engine.message_planner(tid, "Also consider X.")
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "planner@1") == "waiting" and item_state(t, "planner@2") == "ready"
    assert item_state(t, "approve") == "waiting"
    assert yield_return(t, "planner@1") == {}  # no child finished: nothing to return
    # the run that read the message yields again: the planner waits on the cards, not on the old message
    s = engine.start_run(tid, "planner", lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60, item="planner@2")
    engine.yield_items(tid, "planner@2", [{**card, "key": "approve-2"}], roles=ITEM_ROLES, author="claude-planner")
    engine.finish_run(tid, s["id"], "ok")
    assert item_state(engine.get_blackboard_state(tid), "planner@2") == "waiting"


def test_a_person_dropping_a_card_wakes_the_planner_with_the_drop_and_its_reason(engine):
    from blast.agents.prompting import yield_lines
    from blast.core.items import yield_return
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "start"})
    card = {"key": "ask", "title": "Scope?", "role": "human",
            "form": {"fields": [{"name": "scope", "type": "choice", "options": ["a", "b"], "required": True, "fill": "input"}]}}
    engine.yield_items(tid, "planner@1", [card], roles=ITEM_ROLES, author="claude-planner")
    engine.drop_items(tid, ["ask"], "not now", author="human")
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "ask") == "dropped" and item_state(t, "planner@1") == "ready"
    back = yield_return(t, "planner@1")
    assert back == {"ask": {"dropped": True, "summary": {"title": "not now", "points": []}}}
    assert "dropped by the person" in "\n".join(yield_lines(back, True))


def test_a_director_dropping_its_own_stale_card_is_no_decision_of_the_person(engine):
    from blast.core.items import yield_return
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "start"})
    card = {"key": "ask", "title": "Scope?", "role": "human",
            "form": {"fields": [{"name": "scope", "type": "choice", "options": ["a", "b"], "required": True, "fill": "input"}]}}
    engine.yield_items(tid, "planner@1", [card], roles=ITEM_ROLES, author="claude-planner")
    engine.drop_items(tid, ["ask"], "replaced", author="claude-planner")
    assert yield_return(engine.get_blackboard_state(tid), "planner@1") == {}


def test_declining_a_human_question_card_skips_required_fields_resumes_parent_and_does_not_confirm_close(engine):
    from blast.agents.prompting import yield_lines
    from blast.core.items import yield_return

    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "start"})
    ask_card = {
        "key": "ask-all", "title": "Choose options", "role": "human",
        "form": {"fields": [
            {"name": "q1", "type": "choice", "options": ["a", "b"], "required": True, "fill": "input"},
            {"name": "q2", "type": "choice", "options": ["x", "y"], "required": True, "fill": "input"},
        ]},
    }
    engine.yield_items(tid, "planner@1", [ask_card], roles=ITEM_ROLES, author="claude-planner")
    # non-human items cannot be declined
    engine.add_items(tid, [_it("work")], roles=ITEM_ROLES, author="human")
    with pytest.raises(ItemRejected, match="only a 'human' item may be declined"):
        engine.report_item(tid, "work", "Declined", roles=ITEM_ROLES, declined=True)
    # declining bypasses required person fields, settles the ask child, and wakes the yielding parent with declined: True
    engine.report_item(tid, "ask-all", "Use defaults.", roles=ITEM_ROLES, author="human", declined=True)
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "ask-all") == "done"
    assert item_state(t, "planner@1") == "ready"
    ret = yield_return(t, "planner@1")
    assert ret["ask-all"]["declined"] is True
    assert ret["ask-all"]["form"] == {}
    assert ret["ask-all"]["summary"]["title"] == "Use defaults."
    prompt_out = "\n".join(yield_lines(ret, resumed=True))
    assert "do NOT re-ask" in prompt_out
    # a declined ask card does NOT satisfy human-confirmed RESOLVED closing on an autonomous WAKE turn
    with pytest.raises(ItemRejected, match="ask"):
        engine.report_item(tid, "planner@1", "Closing anyway.", roles=ITEM_ROLES, author="claude-planner", close="RESOLVED")


def test_messages_during_a_run_and_retry_rebuild_the_same_queue_after_restart(engine):
    from blast.core.items import board, ready

    tid = _items_task(engine)
    engine.message_planner(tid, "First")
    start = engine.start_run(tid, "planner", lambda *_: {"session_id": "first"}, timeout=60, item="planner@1")
    for prompt in ("Second", "Third", "Fourth"):
        engine.message_planner(tid, prompt)
    assert ready(engine.get_blackboard_state(tid)) == []
    engine.block_item(tid, "planner@1", "blocked")
    assert ready(engine.get_blackboard_state(tid)) == []  # process still owns the session
    engine.finish_run(tid, start["id"], "ok")
    engine.retry_item(tid, "planner@1")
    engine.drop_items(tid, ["planner@3"], "skip")
    engine.message_planner(tid, "Fifth")
    replay = BlastEngine(str(engine.root), project=engine.project_id).get_blackboard_state(tid)
    assert board(replay).director_queue == ["planner@2", "planner@4", "planner@1", "planner@5"]
    assert [it.key for it in ready(replay)] == ["planner@2"]


def test_card_return_queues_at_answer_event_and_retains_its_sources(engine):
    from blast.core.items import board, start_sources
    from blast.core.items.view import item_work

    tid = _items_task(engine)
    source = engine.message_planner(tid, "Pick a scope")
    [child] = engine.yield_items(tid, "planner@1", [_it("ask", "human")], roles=ITEM_ROLES)
    engine.message_planner(tid, "While we wait")
    engine.message_planner(tid, "Next")
    engine.report_item(tid, child, "Yes", roles=ITEM_ROLES, author="human")
    engine.message_planner(tid, "Last")
    t = engine.get_blackboard_state(tid)
    assert board(t).director_queue == ["planner@2", "planner@3", "planner@1", "planner@4"]
    assert start_sources(t, "planner@1") == [source]
    assert start_sources(t, "planner@1", resume=True) == [next(r["id"] for r in t["entries"] if r["action"] == "REPORT")]
    work = item_work(items_of(t["entries"])["planner@1"], t)
    assert work["yielded"]["ask"] and not work["reply"]["pending"]
    for key in ("planner@2", "planner@3", "planner@1"):
        _report(engine, tid, key)
    assert board(engine.get_blackboard_state(tid)).director_queue == ["planner@4"]


def test_director_close_serializes_with_messages_and_budget_cancellation(engine):
    from blast.core.items import ready

    tid = _items_task(engine)
    engine.message_planner(tid, "Close", side="close")
    engine.message_planner(tid, "Wait")
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="queued instructions: planner@2"):
        _report(engine, tid, "planner@1", close="RESOLVED")
    assert _bytes(engine) == before
    _report(engine, tid, "planner@1")
    assert [i.key for i in ready(engine.get_blackboard_state(tid))] == ["planner@2"]
    _report(engine, tid, "planner@2")
    engine.wake_director(tid, "planner", {"kind": "over_budget"}, final=True)
    engine.message_planner(tid, "Too late")
    _report(engine, tid, "planner@3", close="BUDGET_LIMITED")
    t = engine.get_blackboard_state(tid)
    assert t["outcome"] == "BUDGET_LIMITED" and item_state(t, "planner@4") == "dropped"
    assert "budget" in t["entries"][-2]["summary"]["title"]
    with pytest.raises(TaskClosedError):
        engine.message_planner(tid, "Closed")


def test_concurrent_messages_and_wakes_allocate_once(engine):
    from concurrent.futures import ThreadPoolExecutor
    from blast.core.items import ready

    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    why = {"kind": "start", "basis_id": "t1#1"}
    with ThreadPoolExecutor(6) as pool:
        futures = [pool.submit(engine.wake_director, tid, "planner", why) for _ in range(3)]
        futures += [pool.submit(engine.message_planner, tid, f"Question {i}") for i in range(3)]
        ids = [f.result() for f in futures]
    assert len(set(ids[3:])) == 3 and sum(bool(x) for x in ids[:3]) <= 1
    t = engine.get_blackboard_state(tid)
    assert list(items_of(t["entries"])) == [f"planner@{i+1}" for i in range(sum(bool(x) for x in ids))]
    assert [it.key for it in ready(t)] == ["planner@1"]


def test_legacy_queued_reply_runs_before_new_numbered_turn(engine):
    from blast.core.items import ready, open_reply

    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.add_items(tid, [_it("planner", "planner")], roles=ITEM_ROLES, from_handler=True)
    start = engine.start_run(tid, "planner", lambda *_: {"session_id": "old"}, timeout=60, item="planner")
    # Replay the pre-cutover writer while the singleton is running.
    engine._write_items(tid, lambda state, _: [engine._put(
        state, tid, "HUMAN_REPLY", author="human", item="planner", summary={"title": "legacy", "points": []})])
    engine.reply_task(tid, "New", item="planner")
    engine.finish_run(tid, start["id"], "ok")
    t = engine.get_blackboard_state(tid)
    assert open_reply(t, "planner")["text"] == "legacy"
    assert [it.key for it in ready(t)] == ["planner"]
    _report(engine, tid, "planner")
    assert [it.key for it in ready(engine.get_blackboard_state(tid))] == ["planner@1"]


def test_auto_wake_limit_resets_and_fifty_messages_leave_room_for_workers(engine):
    from blast.core.items import consecutive_auto_wakes

    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    for n in range(1, 11):
        assert engine.wake_director(tid, "planner", {"kind": "drained", "basis_id": f"wake-{n}"})
        _report(engine, tid, f"planner@{n}")
    assert engine.wake_director(tid, "planner", {"kind": "drained", "basis_id": "extra"}) is None
    engine.message_planner(tid, "Go on")
    _report(engine, tid, "planner@11")
    assert engine.wake_director(tid, "planner", {"kind": "drained", "basis_id": "extra"})
    assert consecutive_auto_wakes(engine.get_blackboard_state(tid)["entries"], "planner") == 1
    for n in range(51):
        engine.message_planner(tid, f"Question {n}")
    assert engine.add_items(tid, [_it("worker")], roles=ITEM_ROLES)
    assert item_state(engine.get_blackboard_state(tid), "worker") == "ready"


def test_message_racing_a_close_is_either_rejected_or_left_ready(engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    tid = _items_task(engine)
    engine.message_planner(tid, "Finish")
    barrier = Barrier(2)

    def closing():
        barrier.wait()
        try:
            _report(engine, tid, "planner@1", close="RESOLVED")
        except ItemRejected as exc:
            assert "planner@2" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(1) as pool:
        closed = pool.submit(closing)
        barrier.wait()
        try:
            engine.message_planner(tid, "One more question")
        except TaskClosedError:
            assert closed.result()
            assert engine.get_blackboard_state(tid)["run"] == "closed"
        else:
            assert not closed.result()
            _report(engine, tid, "planner@1")
            assert item_state(engine.get_blackboard_state(tid), "planner@2") == "ready"


def test_a_stale_claim_cannot_launch_a_second_director(engine, monkeypatch):
    _add_second_director(engine, monkeypatch)
    tid = _items_task(engine)
    engine.message_planner(tid, "Plan")
    engine.message_planner(tid, "Review", role="lead")
    first = engine.claim_run(tid, "planner", lambda *_: {"session_id": "p"}, timeout=60,
                             item="planner@1", validate=lambda _: True)
    assert first
    _report(engine, tid, "planner@1")
    assert engine.claim_run(tid, "lead", lambda *_: pytest.fail("launched concurrently"), timeout=60,
                            item="lead@1", validate=lambda _: True) is None
    engine.finish_run(tid, first["id"], "ok")
    assert item_state(engine.get_blackboard_state(tid), "lead@1") == "ready"


def test_pausing_a_task_does_not_hide_accepted_instructions_from_a_closing_run(engine):
    tid = _items_task(engine)
    engine.message_planner(tid, "Wrap up")
    start = engine.start_run(tid, "planner", lambda *_: {"session_id": "p"}, timeout=60, item="planner@1")
    engine.message_planner(tid, "Please wait")
    engine.set_task_settings(tid, {"run": "paused"})
    with pytest.raises(ItemRejected, match="queued instructions: planner@2"):
        _report(engine, tid, "planner@1", close="RESOLVED")
    _report(engine, tid, "planner@1")
    engine.finish_run(tid, start["id"], "ok")
    assert item_state(engine.get_blackboard_state(tid), "planner@2") == "waiting"
    engine.set_task_settings(tid, {"run": "running"})
    assert item_state(engine.get_blackboard_state(tid), "planner@2") == "ready"


# -- t195: planner turn as container root (branch-routing-and-waterfall §3.3) ----------------

def test_flow_dispatch_with_creator_turn_as_root_parent_no_clash(engine):
    """planner@1 dispatches a flow: compiled children get parent=planner@1; no clash on board."""
    from blast.core.items import items_of, flow_bindings
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "start", "blocked": [], "basis_id": "t1#1"})
    flow = {"type": "step", "key": "impl", "role": "explorer", "input_prompt": "Implement it"}
    engine.report_item(tid, "planner@1", "Dispatching work.", roles=ITEM_ROLES,
                       author="claude-planner", flow=flow)
    t = engine.get_blackboard_state(tid)
    board_items = items_of(t["entries"])
    # impl must exist and have planner@1 as parent
    assert "impl" in board_items
    assert board_items["impl"].parent == "planner@1"
    # planner@1 must NOT be duplicated; only one ITEM record for it
    impl_entries = [e for e in t["entries"] if e.get("action") == "ITEM" and e.get("key") == "planner@1"]
    assert len(impl_entries) == 1, "planner@1 must appear exactly once as ITEM (no re-mint)"


def test_flow_dispatch_containers_children_stay_open_after_done(engine):
    """When all children of a planner turn are done, the turn stays OPEN (never auto-closed)."""
    from blast.core.items import item_state, items_of
    tid = _items_task(engine)
    engine.set_task_settings(tid, {"run": "running"})
    engine.wake_director(tid, "planner", {"kind": "start", "blocked": [], "basis_id": "t1#1"})
    flow = {"type": "step", "key": "impl", "role": "explorer", "input_prompt": "Implement it"}
    engine.report_item(tid, "planner@1", "Dispatching.", roles=ITEM_ROLES,
                       author="claude-planner", flow=flow)
    # Mark the child done
    engine.report_item(tid, "impl", "Done exploring.", roles=ITEM_ROLES, form={"findings": "ok"})
    t = engine.get_blackboard_state(tid)
    # planner@1 itself must remain DONE (it reported with a summary) not re-opened as a container
    # The key distinction: planner@1 HAS a result (its own REPORT) so stored_state = DONE
    # But the container is still OPEN in the new model means: the harness does NOT re-report it.
    # Verify no second REPORT was written for planner@1
    reports_for_planner = [e for e in t["entries"] if e.get("action") == "REPORT" and e.get("item") == "planner@1"]
    assert len(reports_for_planner) == 1, "planner@1 must have exactly its own one REPORT (not harness-closed)"


# -- Phase 0: a closing write leaves no empty container behind (declarative-flows-plan.md Phase 0) --

def _shell_task(engine, *, open_child=False, nested=False):
    """A task whose role-less container ``srt`` holds one finished step ``a`` (and an open step ``b``
    when ``open_child``); ``nested`` puts ``srt`` inside a container ``outer``."""
    tid = _items_task(engine)
    items = [_it("outer", role=None), _it("srt", role=None, parent="outer")] if nested else [_it("srt", role=None)]
    items.append(_it("a", parent="srt"))
    if open_child:
        items.append(_it("b", parent="srt"))
    engine.add_items(tid, items, roles=ITEM_ROLES, author="human")
    _report(engine, tid, "a")
    return tid


@pytest.mark.parametrize("outcome", ["RESOLVED", "ABANDONED", "BUDGET_LIMITED"])
def test_resolve_task_drops_the_empty_container_for_every_outcome(engine, outcome):
    tid = _shell_task(engine, nested=True)
    engine.resolve_task(tid, "Done.", outcome=outcome)
    t = engine.get_blackboard_state(tid)
    assert t["outcome"] == outcome
    assert item_state(t, "srt") == "dropped" and item_state(t, "outer") == "dropped"  # leaf first, then root


def test_resolve_task_keeps_a_container_with_an_open_step(engine):
    tid = _shell_task(engine, open_child=True)
    engine.resolve_task(tid, "Done.", outcome="ABANDONED")
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "srt") != "dropped" and item_state(t, "b") != "dropped"


@pytest.mark.parametrize("outcome, final", [("RESOLVED", False), ("ABANDONED", False), ("BUDGET_LIMITED", True)])
def test_director_close_drops_the_empty_container_for_every_outcome(engine, outcome, final):
    tid, p = _with_planner(engine, final=final)
    engine.add_items(tid, [_it("srt", role=None), _it("a", parent="srt")], roles=ITEM_ROLES)
    _report(engine, tid, "a")
    _report(engine, tid, p, "Closing.", close=outcome)
    t = engine.get_blackboard_state(tid)
    assert t["outcome"] == outcome
    assert item_state(t, "srt") == "dropped"


def test_resolve_task_keeps_a_container_with_a_blocked_step(engine):
    tid = _shell_task(engine, open_child=True)
    engine.block_item(tid, "b", "x")
    engine.resolve_task(tid, "Done.", outcome="RESOLVED")
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "srt") != "dropped" and item_state(t, "b") == "blocked"


def test_the_next_append_cuts_off_an_uncommitted_batch(tmp_path):
    """Any later writer, not only a flow one, removes a batch a crash left open before it appends."""
    path = tmp_path / "board.jsonl"
    batch = [json.dumps(e) + "\n" for e in batch_lines("b1", [{"n": 1}, {"n": 2}])]
    for tail in (batch[0], batch[0] + batch[1], batch[0] + batch[1][:4], "".join(batch[:2]) + batch[2][:9]):
        path.write_text('{"n": 0}\n' + tail, encoding="utf-8")
        with open(path, "a+", encoding="utf-8") as f:
            write_locked(f, {"n": 3})
        assert path.read_text(encoding="utf-8") == '{"n": 0}\n{"n": 3}\n', tail


def test_a_committed_batch_is_read_without_its_framing_and_kept_by_later_appends(tmp_path):
    path = tmp_path / "board.jsonl"
    with open(path, "a+", encoding="utf-8") as f:
        write_locked_many(f, batch_lines("b1", [{"n": 1}, {"n": 2}]))
        write_locked(f, {"n": 3})
        f.seek(0)
        assert list(iter_board_records(f, path)) == [{"n": 1}, {"n": 2}, {"n": 3}]
