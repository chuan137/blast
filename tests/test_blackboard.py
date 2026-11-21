import os
from dataclasses import replace
import json
import time
from pathlib import Path

import pytest

from blast.core import (
    SUMMARY_MAX_CHARS,
    BlastEngine,
    TaskClosedError,
    TaskExistsError,
    TurnOrderError,
    entry_text,
    headline,
)
from blast.core.items import Item, ItemRejected, RoleTraits, item_state, items_of
from blast.core.settings import read_settings
from blast.dashboard import replay_blackboard
from fakes import FakeEmbedder, bound_engine, legacy_decide, legacy_turn, reopen_task


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def test_declare_task_bookend_and_exist_ok(engine):
    tid = "t_alpha1"
    eid = engine.declare_task(
        tid,
        title="Cache Eviction Policy",
        target="Choose an optimal eviction policy under 16MB RAM",
        constraints=["16MB RAM", "Pure Python"],
        budget_max_turns=3,
    )
    assert eid == "t1#1"  # the task is numbered 1; its TASK_CREATED is its first event

    # Duplicate declaration without exist_ok raises TaskExistsError
    with pytest.raises(TaskExistsError, match="already declared"):
        engine.declare_task(tid, title="Duplicate")

    # Duplicate with exist_ok=True returns existing eid without error
    same_eid = engine.declare_task(tid, title="Duplicate", exist_ok=True)
    assert same_eid == eid

    # Verify bookend on disk: no 'turn' key by default
    state = engine.get_blackboard_state(tid)
    assert state["task"] == tid
    assert state["budget_max_turns"] == 3
    assert state["current_turn"] == 0
    assert state["turns_used"] == 0
    assert state["status"] == "EXPLORING"


def test_tags_replay_from_declare_and_tag_entries(engine):
    tid = "t_tags"
    engine.declare_task(tid, title="Tags", tags=[" Perf ", "CLI", "perf"])
    assert engine.get_blackboard_state(tid)["tags"] == ["perf", "cli"]

    e1 = engine.tag_task(tid, add=["UX", "cli"], remove=["perf"])
    e2 = engine.tag_task(tid, add=["perf"])
    e3 = engine.tag_task(tid, remove=["ux"])
    state = engine.get_blackboard_state(tid)
    assert state["tags"] == ["cli", "perf"]

    # Append-only: TASK_CREATED keeps its tags, each change is a TASK_UPDATED event
    # carrying the new tags; no message is written
    updates = [e for e in state["events"] if e["action"] == "TASK_UPDATED"]
    assert [e["id"] for e in updates] == [e1, e2, e3] == ["t1#2", "t1#3", "t1#4"]
    assert all(e["kind"] == "event" for e in updates)
    assert [e["changes"] for e in updates] == [{"tags": ["cli", "ux"]}, {"tags": ["cli", "ux", "perf"]},
                                               {"tags": ["cli", "perf"]}]
    assert state["entries"][0]["action"] == "TASK_CREATED" and state["entries"][0]["tags"] == ["perf", "cli"]
    assert state["messages"] == []

    # Tags are metadata: no turn is taken, and the dashboard replay agrees
    assert state["current_turn"] == 0 and state["turns_used"] == 0
    [t] = replay_blackboard(engine.blackboard_file)["tasks"]
    assert t["tags"] == ["cli", "perf"]


def test_tag_changes_are_idempotent_and_validated(engine):
    tid = "t_tags_idem"
    engine.declare_task(tid, title="Tags", tags=["a"])
    before = len(engine.get_blackboard_state(tid)["entries"])
    # Adding a present tag or removing an absent one writes nothing
    assert engine.tag_task(tid, add=["A"]) is None
    assert engine.tag_task(tid, remove=["zzz"]) is None
    assert len(engine.get_blackboard_state(tid)["entries"]) == before

    # Replay applies TASK_UPDATED's new values: a repeated update changes nothing
    with open(engine.blackboard_file, "a") as f:
        for n in (2, 3):
            f.write(json.dumps({"id": f"t1#{n}", "task": tid, "kind": "event", "action": "TASK_UPDATED",
                                "changes": {"tags": ["a", "b"]}, "timestamp": 1.0}) + "\n")
    assert engine.get_blackboard_state(tid)["tags"] == ["a", "b"]

    for bad in ([""], ["  "], ["a,b"]):
        with pytest.raises(ValueError):
            engine.tag_task(tid, add=bad)
        with pytest.raises(ValueError):
            engine.declare_task("t_bad", title="Bad", tags=bad)
    with pytest.raises(ValueError, match="both added and removed"):
        engine.tag_task(tid, add=["c"], remove=["C"])
    with pytest.raises(ValueError, match="at least one tag"):
        engine.tag_task(tid)
    with pytest.raises(ValueError, match="unknown task"):
        engine.tag_task("t_none", add=["x"])


def test_tags_change_during_pending_turn_and_on_closed_tasks(engine):
    tid = "t_tags_closed"
    engine.declare_task(tid, title="Tags", budget_max_turns=1)
    legacy_turn(engine, tid, "PROPOSE", "Idea")
    engine.tag_task(tid, add=["pending"])  # no TurnOrderError while awaiting the decider
    legacy_decide(engine, tid, "STOP", "Done")
    engine.resolve_task(tid, summary="Resolved")

    engine.tag_task(tid, add=["archived"])
    state = engine.get_blackboard_state(tid)
    assert state["tags"] == ["pending", "archived"]
    assert state["status"] == "RESOLVED"  # tagging never reopens a task


def test_checkpoint_and_bounded_turn_context_g4(engine):
    tid = "t_checkpoint"
    engine.declare_task(tid, title="Checkpoint Test", budget_max_turns=4)

    t1_id = legacy_turn(engine, tid, "PROPOSE", "Proposal 1")
    with pytest.raises(TurnOrderError, match="awaiting a decision"):
        engine.checkpoint_task(tid, summary="Incomplete checkpoint")
    legacy_decide(engine, tid, "CONTINUE", "Ok")

    t2_id = legacy_turn(engine, tid, "SPIKE_RESULT", "Spike 1")
    legacy_decide(engine, tid, "CONTINUE", "Ok")

    # Checkpoint turns 1-2 with a cumulative summary.
    c_id = engine.checkpoint_task(tid, summary="Turns 1-2: Proposal 1 verified by Spike 1.")
    assert c_id.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>

    # Turn 3 occurs after the checkpoint.
    t3_id = legacy_turn(engine, tid, "CRITIQUE", "Critique after compaction")

    ctx = engine.get_task_turn_context(tid)
    assert ctx["latest_summary"] == "Turns 1-2: Proposal 1 verified by Spike 1."
    # Earlier entries are represented by the checkpoint; the raw log remains intact.
    subsequent_ids = [e["id"] for e in ctx["subsequent_entries"]]
    assert t1_id not in subsequent_ids
    assert t2_id not in subsequent_ids
    assert t3_id in subsequent_ids
    raw_ids = {entry["id"] for entry in engine.get_blackboard_state(tid)["entries"]}
    assert {t1_id, t2_id}.issubset(raw_ids)


def test_checkpoint_requires_nonempty_summary(engine):
    tid = "t_checkpoint_summary"
    engine.declare_task(tid, title="Checkpoint Summary")
    with pytest.raises(ValueError, match="summary is required"):
        engine.checkpoint_task(tid, summary="  ")


def test_resolve_task_2phase_consolidation(engine):
    tid = "t_resolve"
    engine.declare_task(tid, title="Consolidation Test", budget_max_turns=2)
    p_id = legacy_turn(engine, tid, "PROPOSE", "Final candidate")
    legacy_decide(engine, tid, "STOP", "Target resolved")

    # Phase 1 + 2: resolve_task consolidates learnings into events.jsonl
    res_id = engine.resolve_task(
        tid,
        summary="Adopt final candidate.",
        chosen_idea_id=p_id,
        status="RESOLVED",
        learnings=[
            {"summary": "NPU DMA requires 64-byte alignment", "category": "constraint", "repo": "driver"},
            {"summary": "Port 9443 is default gRPC endpoint", "category": "config", "repo": "server"},
        ],
    )
    assert res_id.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>

    state = engine.get_blackboard_state(tid)
    assert state["status"] == "RESOLVED"
    assert len(state["learning_ids"]) == 2

    # Verify Phase 1 memories exist in events.jsonl and are queryable
    mems = engine.query_events("NPU DMA alignment", filter_repo="driver")
    assert len(mems) == 1
    assert "64-byte alignment" in mems[0]["summary"]


def test_resolve_ref_dual_target_g3(engine, tmp_path):
    # 1. Blackboard entry reference
    tid = "t_ref_test"
    engine.declare_task(tid, title="Ref Test")
    eid = legacy_turn(engine, tid, "PROPOSE", "Idea to reference")
    ref_b = engine.resolve_ref(eid)
    assert ref_b["type"] == "blackboard_entry"
    assert ref_b["record"]["id"] == eid

    # 2. Memory event reference
    mid = engine.push_event("Important invariant fact", category="invariant")
    ref_e = engine.resolve_ref(mid)
    assert ref_e["type"] == "memory_event"
    assert ref_e["record"]["id"] == mid

    # 3. Companion file reference under BLAST_HOME
    refs_dir = engine.refs_dir
    refs_dir.mkdir(exist_ok=True)
    comp_file = refs_dir / "note.md"
    comp_file.write_text("# Empirical Details\nVerified.")
    ref_f = engine.resolve_ref("refs/note.md")
    assert ref_f["type"] == "file"
    assert "Empirical Details" in ref_f["content"]

    # 4. Path traversal outside BLAST_HOME is rejected
    with pytest.raises(ValueError, match="path traversal"):
        engine.resolve_ref("../../etc/passwd")


def test_torn_line_recovery_on_blackboard(engine):
    tid = "t_torn"
    engine.declare_task(tid, title="Torn Line Test")
    legacy_turn(engine, tid, "PROPOSE", "Clean idea")

    # Simulate process crash mid-write without trailing newline
    with open(engine.blackboard_file, "a") as f:
        f.write('{"task": "t_torn", "action": "SPIKE_')

    # M4: subsequent append must repair the newline so the new record is not lost
    legacy_decide(engine, tid, "CONTINUE", "Decider after crash")
    state = engine.get_blackboard_state(tid)
    assert state["last_decider_check"]["verdict"] == "CONTINUE"


def test_dashboard_replay_compatibility(engine):
    tid = "t_dash_compat"
    engine.declare_task(tid, title="Dashboard Compatibility", budget_max_turns=3)
    p_id = legacy_turn(engine, tid, "PROPOSE", "Prop", refs=["refs/b_spec.md"])
    legacy_decide(engine, tid, "CONTINUE", "Next")
    legacy_turn(engine, tid, "SPIKE_RESULT", "Spike")
    legacy_decide(engine, tid, "STOP", "Done")
    engine.resolve_task(tid, summary="All good")

    # Verify blast.dashboard.replay_blackboard parses the file without errors
    dash_state = replay_blackboard(engine.blackboard_file)
    assert len(dash_state["tasks"]) >= 1
    t = next(x for x in dash_state["tasks"] if x["id"] == tid)
    assert t["status"] == "RESOLVED"
    assert t["total_turns"] == 2
    assert "refs/b_spec.md" in t["files"]


def test_bb1_resolve_task_pre_validation_prevents_orphan_learnings(engine):
    """BB1: resolve_task must pre-validate under LOCK_SH before Phase 1 writes to events.jsonl."""
    # 1. Resolving nonexistent task raises ValueError without pushing any events
    with pytest.raises(ValueError, match="unknown task"):
        engine.resolve_task(
            "t_nonexistent",
            summary="Invalid",
            learnings=[{"summary": "Orphan memory on unknown task"}],
        )
    with open(engine.events_file, "r", encoding="utf-8") as f:
        assert f.read().strip() == ""

    # 2. Resolving already closed task raises TaskClosedError without pushing duplicate events
    tid = "t_closed_guard"
    engine.declare_task(tid, title="Closed Guard")
    legacy_turn(engine, tid, "PROPOSE", "Solution")
    legacy_decide(engine, tid, "STOP", "Done")
    engine.resolve_task(
        tid,
        summary="Initial resolution",
        learnings=[{"summary": "Legitimate learning"}],
    )

    with open(engine.events_file, "r", encoding="utf-8") as f:
        events_before = [json.loads(line) for line in f if line.strip()]
    assert len(events_before) == 1

    with pytest.raises(TaskClosedError, match="already RESOLVED"):
        engine.resolve_task(
            tid,
            summary="Second illegal resolution",
            learnings=[{"summary": "Orphan memory on already-resolved task"}],
        )

    with open(engine.events_file, "r", encoding="utf-8") as f:
        events_after = [json.loads(line) for line in f if line.strip()]
    assert len(events_after) == 1  # No orphan events written


def test_bb2_reopen_and_re_resolve_learning_ids_and_cleared_fields(engine):
    """BB2: Reopen + re-resolve must clear stale fields and produce distinct learning IDs."""
    tid = "t_reopen"
    engine.declare_task(tid, title="Reopen Test", budget_max_turns=1)
    p_id = legacy_turn(engine, tid, "PROPOSE", "Candidate 1")
    legacy_decide(engine, tid, "STOP", "Close turn 1")

    # Resolution 1
    engine.resolve_task(
        tid,
        summary="Resolution 1 conclusion",
        chosen_idea_id=p_id,
        learnings=[{"summary": "Learning from round 1"}],
    )
    state1 = engine.get_blackboard_state(tid)
    assert state1["status"] == "RESOLVED"
    assert state1["conclusion"] == "Resolution 1 conclusion"
    assert state1["chosen_idea_id"] == p_id
    assert len(state1["learning_ids"]) == 1
    lid1 = state1["learning_ids"][0]

    # Reopen the task: a TASK_UPDATED event with status EXPLORING
    reopen_task(engine, tid)

    state_reopened = engine.get_blackboard_state(tid)
    assert state_reopened["status"] == "EXPLORING"
    assert state_reopened["halted_by_decider"] is False
    assert state_reopened["conclusion"] is None
    assert state_reopened["chosen_idea_id"] is None
    assert state_reopened["learning_ids"] == []

    # Turn 2 in round 2
    s_id = legacy_turn(engine, tid, "SPIKE_RESULT", "Spike round 2")
    legacy_decide(engine, tid, "STOP", "Close turn 2")

    # Resolution 2
    engine.resolve_task(
        tid,
        summary="Resolution 2 conclusion",
        chosen_idea_id=s_id,
        learnings=[{"summary": "Learning from round 2"}],
    )
    state2 = engine.get_blackboard_state(tid)
    assert state2["status"] == "RESOLVED"
    assert state2["conclusion"] == "Resolution 2 conclusion"
    assert state2["chosen_idea_id"] == s_id
    assert len(state2["learning_ids"]) == 1
    lid2 = state2["learning_ids"][0]

    # Distinct IDs: round 2 learning must not collide with or overwrite round 1
    assert lid1 != lid2
    mems1 = engine.query_events("Learning from round 1")
    assert mems1[0]["id"] == lid1
    mems2 = engine.query_events("Learning from round 2")
    assert mems2[0]["id"] == lid2

    ref1 = engine.resolve_ref(lid1)
    assert ref1 is not None and ref1["record"]["summary"] == "Learning from round 1"
    ref2 = engine.resolve_ref(lid2)
    assert ref2 is not None and ref2["record"]["summary"] == "Learning from round 2"


def test_headline_is_first_line_or_first_sentence():
    assert headline("Use an LRU.\n\nBecause it is bounded.") == "Use an LRU."
    assert headline("Use an LRU. Because it is bounded.") == "Use an LRU."
    assert headline("## Use v2.1 of the cache\nmore") == "Use v2.1 of the cache"
    assert headline("No full stop here") == "No full stop here"


def test_entry_text_is_the_summary_or_an_event_description():
    assert entry_text({"kind": "msg", "action": "PROPOSE", "summary": " Gist.\n\nMore. "}) == "Gist.\n\nMore."
    run = {"kind": "event", "action": "AGENT_STARTED", "role": "explorer", "pid": 7, "item": "a", "model": "haiku"}
    assert entry_text(run) == "explorer run started (pid 7, item a, haiku)"
    assert entry_text({"kind": "event", "action": "TASK_UPDATED", "changes": {"tags": ["a", "b"]},
                       "reason": "triage"}) == "updated: tags=[a, b] (triage)"


# -- work items (docs/design/work-items.md): engine writes ------------------------------------

ITEM_ROLES = {
    "explorer": RoleTraits(),
    "implementer": RoleTraits(writes=True),
    "human": RoleTraits(),
    "planner": RoleTraits(directs="planned"),
}


def _it(key, role="explorer", **kw):
    return Item(key=key, title=f"do {key}", role=role, **kw)


def _items_task(engine, approve="none"):
    engine.declare_task(None, title="Items", approve=approve)
    return "t1"


def _bytes(engine):
    return engine.blackboard_file.read_bytes()


def _acts(engine, tid, n):
    return [e["action"] for e in engine.get_blackboard_state(tid)["entries"][-n:]]


def _patch(engine, tid, cause=None):
    """{item: changes} of the ITEM_UPDATED events record ``cause`` (default: the task's last record)
    caused: the item state its write stored (docs/design/item-state.md)."""
    t = engine.get_blackboard_state(tid)
    cause = cause or t["entries"][-1]["id"]
    return {p["item"]: p["changes"] for p in t["patches"] if p["cause"] == cause}


def _with_planner(engine, approve="none", **kw):
    tid = _items_task(engine, approve)
    engine.add_items(tid, [_it("planner@t1#1", "planner", **kw)], roles=ITEM_ROLES, from_handler=True)
    return tid, "planner@t1#1"


def _report(engine, tid, key, summary="Done.", **kw):
    if "form" not in kw:
        it = items_of(engine.get_blackboard_state(tid)["entries"]).get(key)
        if it is not None and it.role == "explorer":
            kw["form"] = {"findings": summary}
    return engine.report_item(tid, key, summary, roles=ITEM_ROLES, **kw)


def test_declare_task_approve_and_flow(engine):
    engine.declare_task(None, title="Default")
    t = engine.get_blackboard_state("t1")
    assert t["approve"] == "none" and "kind" not in t
    assert t["flow"] is None and "flow" not in t["entries"][0]
    engine.declare_task(None, title="Fixed", approve="writes", flow="review")
    t = engine.get_blackboard_state("t2")
    assert (t["approve"], t["flow"]) == ("writes", "review")
    assert t["entries"][0]["kind"] == "event" and "task_kind" not in t["entries"][0]
    assert t["entries"][0]["flow"] == "review"
    with pytest.raises(ValueError, match="approve"):
        engine.declare_task(None, title="Bad", approve="some")


@pytest.mark.parametrize("kw,match", [
    ({"flow": "two words"}, "flow must be"),
    ({"flow": ""}, "flow must be"),
])
def test_declare_task_refuses_a_bad_flow(engine, kw, match):
    with pytest.raises(ValueError, match=match):
        engine.declare_task(None, title="Bad", **kw)
    assert engine.get_blackboard_state()["tasks"] == {}


def test_add_items_writes_one_item_per_new_key_and_is_idempotent(engine):
    tid = _items_task(engine)
    assert engine.add_items(tid, [_it("a"), _it("b", after=("a",))], roles=ITEM_ROLES) == ["a", "b"]
    t = engine.get_blackboard_state(tid)
    a = t["entries"][-2]
    assert a["action"] == "ITEM" and a["summary"] == "do a" and a["author"] == "agent"
    assert list(items_of(t["entries"])) == ["a", "b"]
    assert _patch(engine, tid, a["id"]) == {"a": {"state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0}}
    assert all(p["kind"] == "event" and p["action"] == "ITEM_UPDATED" and p["author"] == "agent" for p in t["patches"])
    before = _bytes(engine)
    assert engine.add_items(tid, [_it("a"), _it("b", after=("a",))], roles=ITEM_ROLES) == []
    assert _bytes(engine) == before


def test_add_items_rejects_without_writing(engine):
    tid = _items_task(engine)
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="director"):
        engine.add_items(tid, [_it("ok"), _it("p", "planner")], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="title"):
        engine.add_items(tid, [Item(key="x", title=" ", role="explorer")], roles=ITEM_ROLES)
    assert _bytes(engine) == before


def test_add_items_accepts_plain_dicts(engine):
    tid = _items_task(engine)
    assert engine.add_items(tid, [{"key": "a", "title": "A", "role": "explorer"}], roles=ITEM_ROLES) == ["a"]


def test_item_writes_refuse_a_closed_task(engine):
    tid = _items_task(engine)
    engine.resolve_task(tid, "Done.")
    with pytest.raises(TaskClosedError):
        engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)


def test_drop_items_takes_dependants(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b", after=("a",)), _it("c", after=("b",)), _it("d")],
                     roles=ITEM_ROLES)
    did = engine.drop_items(tid, ["a"], "Not needed.", author="human")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["id"] == did and rec["action"] == "DROP"
    assert rec["keys"] == ["a", "b", "c"] and rec["summary"] == "Not needed."
    assert _patch(engine, tid, did) == {k: {"state": "dropped"} for k in "abc"}
    # Everything named is dropped already: nothing to write.
    before = _bytes(engine)
    assert engine.drop_items(tid, ["b"], "Again.") is None
    assert _bytes(engine) == before


def test_drop_items_rejects_unknown_and_done_keys(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b")], roles=ITEM_ROLES)
    _report(engine, tid, "a")
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="no item 'ghost'"):
        engine.drop_items(tid, ["b", "ghost"], "x")
    with pytest.raises(ItemRejected, match="done"):
        engine.drop_items(tid, ["a"], "x")
    assert _bytes(engine) == before


def test_retry_only_a_blocked_item(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="not blocked"):
        engine.retry_item(tid, "a")
    engine.block_item(tid, "a", "Cannot reach the server.")
    rid = engine.retry_item(tid, "a", author="human")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["id"] == rid and (rec["action"], rec["item"], rec["summary"]) == ("RETRY", "a", "retry a")
    assert "prompt" not in rec  # a plain retry writes the RETRY as before
    assert _patch(engine, tid, rid) == {"a": {"state": "open", "block": None}}
    assert item_state(engine.get_blackboard_state(tid), "a") == "ready"


def test_retry_with_a_prompt_stores_the_note_on_the_retry(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    engine.block_item(tid, "a", "Cannot reach the server.")
    blocked = engine.get_blackboard_state(tid)["entries"][-1]
    before = list(engine.get_blackboard_state(tid)["entries"])
    rid = engine.retry_item(tid, "a", author="human", prompt="  The server is up again; use port 8080.\n")
    entries = engine.get_blackboard_state(tid)["entries"]
    rec = entries[-1]
    assert rec["id"] == rid and (rec["action"], rec["item"]) == ("RETRY", "a")
    assert rec["prompt"] == "The server is up again; use port 8080." and rec["summary"] == "retry a"
    assert entries[:len(before)] == before and blocked in entries  # append-only: past entries untouched
    engine.block_item(tid, "a", "again")
    assert "prompt" not in engine.get_blackboard_state(tid)["entries"][-1]
    engine.retry_item(tid, "a", prompt="   ")  # a blank note is a plain retry
    assert "prompt" not in engine.get_blackboard_state(tid)["entries"][-1]


def test_block_item_validate_callback_and_states(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b")], roles=ITEM_ROLES)
    before = _bytes(engine)
    seen = []
    assert engine.block_item(tid, "a", "No.", validate=lambda t: seen.append(t["task"]) or False) is None
    assert seen == [tid] and _bytes(engine) == before
    bid = engine.block_item(tid, "a", "No access.", validate=lambda t: True)
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["id"] == bid and (rec["item"], rec["summary"]) == ("a", "No access.")
    assert _patch(engine, tid, bid) == {"a": {"state": "blocked", "block": bid}}
    with pytest.raises(ItemRejected, match="already blocked"):
        engine.block_item(tid, "a", "Again.")
    _report(engine, tid, "b")
    with pytest.raises(ItemRejected, match="already done"):
        engine.block_item(tid, "b", "Late.")
    with pytest.raises(ItemRejected, match="no item"):
        engine.block_item(tid, "ghost", "x")


def test_a_human_item_stays_open_through_its_replies_until_it_is_resolved(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("q", "human"), _it("a")], roles=ITEM_ROLES)
    rid = engine.reply_task(tid, "Use port 9443.", item="q")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert rec["id"] == rid and rec["action"] == "HUMAN_REPLY"
    assert (rec["item"], rec["summary"], rec["reject"]) == ("q", "Use port 9443.", False)
    assert rec["fresh"] is False and rec["refs"] == [] and rec["open"] is True
    assert item_state(t, "q") == "waiting"                      # a reply is a turn of the conversation
    assert _patch(engine, tid, rid) == {"q": {"comment": rid}}  # and changes no state
    engine.reply_task(tid, "And the pool size?", item="q")
    assert item_state(engine.get_blackboard_state(tid), "q") == "waiting"
    eid = engine.report_item(tid, "q", "Use 9443.", roles=ITEM_ROLES, author="Chuan")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert (rec["id"], rec["action"], rec["item"]) == (eid, "REPORT", "q")
    assert _patch(engine, tid, eid)["q"]["state"] == "done"
    assert item_state(t, "q") == "done"
    with pytest.raises(ItemRejected, match="done"):
        engine.reply_task(tid, "Again.", item="q")


def _comment_turn(engine, tid, key, outcome=None):
    """A comment turn on question ``key``, claimed like the runner does; finished with ``outcome``."""
    s = engine.claim_run(tid, "planner", lambda t, ts: {"pid": None, "session_id": "s-p", "work": {"kind": "comment"}},
                         timeout=60, validate=lambda t: True, item=key)
    if outcome:
        engine.finish_run(tid, s["id"], outcome)
    return s


def test_retry_comment_turn_makes_the_last_reply_due_again(engine):
    from blast.core.items import comment_due
    tid = _items_task(engine)
    engine.add_items(tid, [_it("p", "planner")], roles=ITEM_ROLES, from_handler=True)
    engine.report_item(tid, "p", "Ask.", roles=ITEM_ROLES, items=[{"key": "q", "title": "Which port?", "role": "human"}])
    with pytest.raises(ItemRejected, match="no reply"):
        engine.retry_comment_turn(tid, "q")
    engine.reply_task(tid, "9443.", item="q")
    with pytest.raises(ItemRejected, match="already due"):
        engine.retry_comment_turn(tid, "q")
    s = _comment_turn(engine, tid, "q")
    with pytest.raises(ItemRejected, match="running"):
        engine.retry_comment_turn(tid, "q")
    engine.finish_run(tid, s["id"], "error", data={"subtype": "resume_failed"})
    t = engine.get_blackboard_state(tid)
    assert not comment_due(t, "q") and item_state(t, "q") == "waiting"
    rid = engine.retry_comment_turn(tid, "q", author="Chuan")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert (rec["id"], rec["action"], rec["item"], rec["author"]) == (rid, "RETRY", "q", "Chuan")
    assert _patch(engine, tid, rid) == {"q": {"comment_seen": None, "comment_failed": None}}
    assert comment_due(t, "q") and item_state(t, "q") == "waiting"
    with pytest.raises(ItemRejected, match="does not wait for a person|is done"):
        engine.retry_comment_turn(tid, "p")
    engine.report_item(tid, "q", "done.", roles=ITEM_ROLES, author="Chuan")
    with pytest.raises(ItemRejected, match="done"):
        engine.retry_comment_turn(tid, "q")


def test_a_comment_turn_finishes_after_its_question_is_resolved(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("p", "planner")], roles=ITEM_ROLES, from_handler=True)
    engine.report_item(tid, "p", "Ask.", roles=ITEM_ROLES, items=[{"key": "q", "title": "Which?", "role": "human"}])
    engine.reply_task(tid, "A.", item="q")
    s = _comment_turn(engine, tid, "q")
    engine.report_item(tid, "q", "done.", roles=ITEM_ROLES, author="Chuan")
    fid = engine.finish_run(tid, s["id"], "ok", data={"result": "A it is.", "subtype": "success"})
    t = engine.get_blackboard_state(tid)
    assert t["entries"][-1]["id"] == fid and t["entries"][-1]["data"]["result"] == "A it is."
    assert item_state(t, "q") == "done"


def test_a_person_closes_a_human_item_with_a_report(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("q", "human"), _it("r", "human")], roles=ITEM_ROLES)
    rid = engine.report_item(tid, "q", "Use 9443; keep the pool at 10.", roles=ITEM_ROLES, author="Chuan")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert (rec["id"], rec["action"], rec["summary"], rec["author"]) == (rid, "REPORT", "Use 9443; keep the pool at 10.", "Chuan")
    assert item_state(engine.get_blackboard_state(tid), "q") == "done"
    with pytest.raises(ItemRejected, match="already done"):
        engine.report_item(tid, "q", "Again.", roles=ITEM_ROLES, author="Chuan")


def test_no_approve_resolve_or_ask_writer_is_left(engine):
    for name in ("approve_item", "resolve_item", "ask_item"):
        assert not hasattr(engine, name)
    tid = _items_task(engine)
    for action in ("ASK", "APPROVE", "RESOLVE"):
        with pytest.raises(ValueError):
            engine._put(engine.get_blackboard_state(), tid, action, author="x", item="a", summary="s")


def test_a_directors_report_records_which_item_proposed_each_item(engine):
    tid = _items_task(engine)
    roles = {**ITEM_ROLES, "planner": RoleTraits(directs="planned")}
    engine.add_items(tid, [_it("p", "planner")], roles=roles, from_handler=True)
    engine.report_item(tid, "p", "Ask first.", roles=roles, items=[{"key": "q", "title": "Which size?", "role": "human"}])
    ent = [e for e in engine.get_blackboard_state(tid)["entries"] if e.get("action") == "ITEM"]
    assert [(e["key"], e.get("by")) for e in ent] == [("p", None), ("q", "p")]
    report = next(e for e in engine.get_blackboard_state(tid)["entries"] if e.get("action") == "REPORT")
    assert ent[1]["under"] == report["id"]                      # and hangs under that report as a subthread


def test_an_item_may_hang_under_a_message_of_the_task_and_nothing_else(engine):
    tid = _items_task(engine)
    ids = [e["id"] for e in engine.get_blackboard_state(tid)["entries"]]
    engine.add_items(tid, [replace(_it("q", "human"), under=ids[-1])], roles=ITEM_ROLES)
    rec = [e for e in engine.get_blackboard_state(tid)["entries"] if e.get("key") == "q"][0]
    assert rec["under"] == ids[-1]
    with pytest.raises(ItemRejected, match="no message of the task"):
        engine.add_items(tid, [replace(_it("r", "human"), under="t99.1")], roles=ITEM_ROLES)


def test_reply_and_task_record_who_typed_them_only_when_given(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("q", "human"), _it("a")], roles=ITEM_ROLES)
    engine.reply_task(tid, "Plain.", item="a")
    assert "via" not in engine.get_blackboard_state(tid)["entries"][-1]
    engine.reply_task(tid, "Use port 9443.", item="q", author="Chuan", via="claude")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert (rec["author"], rec["via"]) == ("Chuan", "claude")
    eid = engine.declare_task(None, "Typed for a person", author="Chuan", via="claude")
    t2 = engine.get_blackboard_state()["entries"][eid]
    assert t2["via"] == "claude"


def _reply_state(engine, tid, key):
    return item_state(engine.get_blackboard_state(tid), key)


def _start(engine, tid, key):
    engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60, item=key)


def test_reply_task_is_accepted_on_waiting_ready_blocked_and_done_items(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("w", after=("r",)), _it("r"), _it("blk"), _it("dn")], roles=ITEM_ROLES)
    engine.block_item(tid, "blk", "no network")
    _report(engine, tid, "dn")
    for key in ("w", "r", "blk", "dn"):
        rid = engine.reply_task(tid, f"note for {key}", item=key, roles=ITEM_ROLES)
        rec = engine.get_blackboard_state(tid)["entries"][-1]
        assert rec["id"] == rid and rec["action"] == "HUMAN_REPLY" and rec["item"] == key
    assert _reply_state(engine, tid, "blk") == "ready"  # the reply cleared the block
    assert _reply_state(engine, tid, "dn") == "ready"  # the reply reopened it
    assert _reply_state(engine, tid, "w") == "waiting"


def test_reply_task_on_a_running_item_is_queued(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    _start(engine, tid, "a")
    rid = engine.reply_task(tid, "Also do X.", item="a", roles=ITEM_ROLES)
    assert _patch(engine, tid, rid) == {"a": {"reply": rid, "queued": True}}
    _report(engine, tid, "a")
    assert _patch(engine, tid) == {}  # the REPORT of the run the reply is queued on moves nothing
    assert _reply_state(engine, tid, "a") != "done"  # the run's REPORT does not close the item


def test_reply_task_refuses_dropped_director_and_closed_task(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("p", "planner")], roles=ITEM_ROLES, from_handler=True)
    with pytest.raises(ItemRejected, match="planner's"):
        engine.reply_task(tid, "Plan B.", item="p", roles=ITEM_ROLES)
    engine.drop_items(tid, ["a"], "not needed")
    with pytest.raises(ItemRejected, match="dropped"):
        engine.reply_task(tid, "Hi.", item="a", roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="no item"):
        engine.reply_task(tid, "Hi.", item="ghost", roles=ITEM_ROLES)
    engine.resolve_task(tid, "over")
    with pytest.raises(TaskClosedError, match="closed"):
        engine.reply_task(tid, "Hi.", item="p")


def test_reply_task_writes_fresh(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    engine.reply_task(tid, "Start over.", item="a", fresh=True)
    assert engine.get_blackboard_state(tid)["entries"][-1]["fresh"] is True


def test_reply_task_refs_come_from_the_tokens(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("lru"), _it("b")], roles=ITEM_ROLES)
    text = ("See @lru, then @b. and @lru again; mail me@b, ignore @ghost. Read [[refs/notes.md]] and "
            "[[ e_12 ]], [[]].")
    engine.reply_task(tid, text, item="a", refs=["m_1"])
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["refs"] == ["m_1", "@lru", "@b", "refs/notes.md", "e_12"]


def test_reply_task_reject_needs_a_gated_item(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="not a .human. item"):
        engine.reply_task(tid, "No.", item="a", reject=True)


def test_worker_report_marks_the_item_done(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    rid = _report(engine, tid, "a", "Found it.", refs=["refs/x.md"], author="claude-explorer")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert rec["id"] == rid and (rec["action"], rec["item"], rec["refs"]) == ("REPORT", "a", ["refs/x.md"])
    assert "items" not in rec and item_state(t, "a") == "done"
    assert _patch(engine, tid, rid) == {
        "a": {"state": "done", "result": rid,
              "form_values": {"goal": "do a", "summary": "Found it.", "findings": "Found it."}}
    }
    with pytest.raises(ItemRejected, match="already done"):
        _report(engine, tid, "a")


@pytest.mark.parametrize("extra", [{"items": [_it("x")]}, {"drop": ["b"]}, {"retry": ["b"]}, {"close": "RESOLVED"}])
def test_worker_report_may_not_direct(engine, extra):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b")], roles=ITEM_ROLES)
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="does not direct"):
        _report(engine, tid, "a", **extra)
    assert _bytes(engine) == before


def test_director_report_needs_items_retry_or_close(engine):
    tid, p = _with_planner(engine)
    with pytest.raises(ItemRejected, match="must carry items, retry or close"):
        _report(engine, tid, p)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="must carry items, retry or close"):
        _report(engine, tid, p, drop=["a"])  # drop alone does not direct the task


def test_director_report_writes_report_and_items_in_one_append(engine):
    tid, p = _with_planner(engine)
    _report(engine, tid, p, "Plan: explore, then implement.",
            items=[_it("explore"), _it("impl", "implementer", after=("explore",))])
    t = engine.get_blackboard_state(tid)
    rep, a, b = t["entries"][-3:]
    assert (rep["action"], rep["item"], rep["items"]) == ("REPORT", p, ["explore", "impl"])
    assert (a["action"], a["key"], b["key"], b["after"]) == ("ITEM", "explore", "impl", ["explore"])
    assert "approve" not in a and "approve" not in b
    assert _patch(engine, tid, rep["id"]) == {
        p: {"state": "done", "result": rep["id"],
            "form_values": {"goal": f"do {p}", "summary": "Plan: explore, then implement."}}
    }
    assert _patch(engine, tid, b["id"]) == {"impl": {"state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0}}
    assert item_state(t, p) == "done" and item_state(t, "explore") == "ready"


def test_director_may_not_emit_a_director(engine):
    tid, p = _with_planner(engine)
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="may not emit an item with director role"):
        _report(engine, tid, p, items=[_it("next", "planner")])
    assert _bytes(engine) == before


@pytest.mark.parametrize("mode,gated", [("none", set()), ("writes", {"impl"}), ("all", {"explore", "impl"})])
def test_approval_is_mounted_by_the_engine(engine, mode, gated):
    tid, p = _with_planner(engine, approve=mode)
    # The caller asks for approval on nothing, or on the wrong item: the engine decides. A gated item is
    # staged, and a human ``approve-<key>`` item beside it activates it on ``yes`` (a human item is never gated).
    _report(engine, tid, p, items=[_it("explore"), _it("impl", "implementer"), _it("q", "human")])
    t = engine.get_blackboard_state(tid)
    items = items_of(t["entries"])
    assert {k for k in items if k.startswith("approve-")} == {f"approve-{k}" for k in gated}
    for k in gated:
        ask = items[f"approve-{k}"]
        assert (ask.role, ask.next, items[k].staged) == ("human", {"yes": k, "no": None}, True)
        assert item_state(t, k) == "staged" and item_state(t, f"approve-{k}") == "waiting"


def test_items_a_person_adds_are_not_gated(engine):
    tid = _items_task(engine, approve="all")
    engine.add_items(tid, [_it("impl", "implementer")], roles=ITEM_ROLES, author="human")
    t = engine.get_blackboard_state(tid)
    assert "approve-impl" not in items_of(t["entries"]) and item_state(t, "impl") == "ready"


def test_director_report_retries_and_drops_blocked_items(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("a2", after=("a",)), _it("b"), _it("b2", after=("b",)), _it("c")],
                     roles=ITEM_ROLES)
    engine.block_item(tid, "a", "Flaky.")
    engine.block_item(tid, "b", "Wrong approach.")
    engine.add_items(tid, [_it("planner@t1#9", "planner")], roles=ITEM_ROLES, from_handler=True)
    _report(engine, tid, "planner@t1#9", "Retry a; replace b.", retry=["a"], items=[_it("b-new")])
    t = engine.get_blackboard_state(tid)
    rep, drop, retry, new = t["entries"][-4:]
    assert rep["action"] == "REPORT" and rep["retry"] == ["a"]
    assert drop["action"] == "DROP" and drop["keys"] == ["b", "b2"]
    assert (retry["action"], retry["item"]) == ("RETRY", "a")
    assert (new["action"], new["key"]) == ("ITEM", "b-new")
    assert _patch(engine, tid, drop["id"]) == {"b": {"state": "dropped"}, "b2": {"state": "dropped"}}
    assert _patch(engine, tid, retry["id"]) == {"a": {"state": "open", "block": None}}
    states = {k: item_state(t, k) for k in items_of(t["entries"])}
    assert states == {"a": "ready", "a2": "waiting", "b": "dropped", "b2": "dropped", "c": "ready",
                      "planner@t1#9": "done", "b-new": "ready"}


def test_director_drop_takes_dependants_and_rejects_done_items(engine):
    tid, p = _with_planner(engine)
    engine.add_items(tid, [_it("a"), _it("b", after=("a",)), _it("done")], roles=ITEM_ROLES)
    _report(engine, tid, "done")
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="done"):
        _report(engine, tid, p, drop=["done"], items=[_it("x")])
    assert _bytes(engine) == before
    _report(engine, tid, p, drop=["a"], items=[_it("x")])
    drop = engine.get_blackboard_state(tid)["entries"][-2]
    assert drop["action"] == "DROP" and drop["keys"] == ["a", "b"]


def test_director_retry_names_blocked_items_only(engine):
    tid, p = _with_planner(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="retry: item 'a' is ready, not blocked"):
        _report(engine, tid, p, retry=["a"])
    with pytest.raises(ItemRejected, match="retry: task has no item"):
        _report(engine, tid, p, retry=["ghost"])
    assert _bytes(engine) == before


def test_retried_item_may_not_depend_on_a_dropped_one(engine):
    tid, p = _with_planner(engine)
    engine.add_items(tid, [_it("a"), _it("b", after=("a",))], roles=ITEM_ROLES)
    engine.block_item(tid, "a", "x")
    engine.block_item(tid, "b", "y")
    with pytest.raises(ItemRejected, match="depend on an item this report drops"):
        _report(engine, tid, p, retry=["b"])  # a is dropped, and b waits for a


def test_emitted_item_may_not_wait_on_a_key_dropped_in_the_same_report(engine):
    tid, p = _with_planner(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    engine.block_item(tid, "a", "x")
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="dropped"):
        _report(engine, tid, p, items=[_it("next", after=("a",))])
    assert _bytes(engine) == before


def test_report_item_atomicity_any_error_writes_nothing(engine):
    tid, p = _with_planner(engine)
    engine.add_items(tid, [_it("a"), _it("b")], roles=ITEM_ROLES)
    engine.block_item(tid, "a", "x")
    before = _bytes(engine)
    # Valid retry and drop, but the second new item is bad: no REPORT, DROP, RETRY or ITEM lands.
    with pytest.raises(ItemRejected, match="unknown item 'ghost'"):
        _report(engine, tid, p, retry=["a"], drop=["b"], items=[_it("ok"), _it("bad", after=("ghost",))])
    with pytest.raises(ItemRejected, match="different content"):
        _report(engine, tid, p, items=[Item(key="b", title="other", role="explorer")])
    assert _bytes(engine) == before


def test_director_close_resolves_the_task_in_the_same_append(engine):
    tid, p = _with_planner(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    engine.block_item(tid, "a", "x")
    rid = _report(engine, tid, p, "Goal met.",
                  close={"status": "resolved", "learnings": [{"summary": "Port 9443 is free on CI."}]})
    t = engine.get_blackboard_state(tid)
    rep, drop, res = t["entries"][-3:]
    assert rep["id"] == rid and rep["close"] == "RESOLVED"
    assert drop["action"] == "DROP" and drop["keys"] == ["a"]
    assert res["action"] == "RESOLVE_TASK" and res["status"] == "RESOLVED" and res["summary"] == "Goal met."
    assert rid in res["refs"] and len(res["learning_ids"]) == 1 and res["learning_ids"][0] in res["refs"]
    assert t["status"] == "RESOLVED"
    pushed = [json.loads(line) for line in Path(engine.events_file).read_text().splitlines() if line.strip()]
    assert [(e["id"], e["summary"]) for e in pushed] == [(res["learning_ids"][0], "Port 9443 is free on CI.")]


def test_director_close_rules(engine):
    tid, p = _with_planner(engine)
    with pytest.raises(ItemRejected, match="close status"):
        _report(engine, tid, p, close="DONE")
    with pytest.raises(ItemRejected, match="may not add or retry"):
        _report(engine, tid, p, close="RESOLVED", items=[_it("x")])
    _report(engine, tid, p, close="ABANDONED")
    assert engine.get_blackboard_state(tid)["status"] == "ABANDONED"


def test_final_director_report_must_close(engine):
    tid, p = _with_planner(engine, final=True)
    with pytest.raises(ItemRejected, match="final"):
        _report(engine, tid, p, items=[_it("x")])
    _report(engine, tid, p, "Out of budget.", close="BUDGET_LIMITED")
    assert engine.get_blackboard_state(tid)["status"] == "BUDGET_LIMITED"


def test_worktree_flag_round_trips(engine):
    engine.declare_task(None, title="W", worktree=True)
    engine.declare_task(None, title="P")
    assert engine.get_blackboard_state("t1")["worktree"] is True
    assert engine.get_blackboard_state("t2")["worktree"] is False


# -- roots: items that wait for a person (docs/design/question-thread-plan.md) -------------------

# -- item state on the board (docs/design/item-state.md) ------------------------------------------

def _lines(engine):
    return [json.loads(line) for line in Path(engine.blackboard_file).read_text().splitlines()]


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
    task = next(x for x in replay_blackboard(Path(engine.blackboard_file))["tasks"] if x["id"] == tid)
    assert [e["action"] for e in task["events"]] == ["TASK_CREATED", "TASK_UPDATED"]  # the dashboard gets none
    assert task["items"][0]["state"] == "blocked"
    from blast.core.blackboard import event_text
    assert event_text(t["patches"][-1]) == f"item a: state=blocked, block={t['entries'][-1]['id']}"


def test_an_item_from_before_patches_gets_none(engine):
    from blast.core.items import fold
    tid = _items_task(engine)
    with open(engine.blackboard_file, "a") as f:  # an old board: the ITEM is there, no state was ever stored
        f.write(json.dumps({"id": "t1.1", "task": tid, "kind": "msg", "action": "ITEM", "author": "agent",
                            "summary": "do old", "key": "old", "title": "do old", "role": "explorer",
                            "timestamp": 1.0}) + "\n")
    engine.block_item(tid, "old", "No access.")
    engine.add_items(tid, [_it("new")], roles=ITEM_ROLES)
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "old") == "blocked" and [p["item"] for p in t["patches"]] == ["new"]
    folded = fold(t["entries"] + t["patches"])
    assert "state" not in folded["old"] and folded["new"]["state"] == "open"


def _tasks(eng):
    return {x["id"]: x for x in replay_blackboard(Path(eng.blackboard_file))["tasks"]}


def test_declare_without_a_cap_uses_the_configured_default(tmp_path):
    from blast.core.config import write_config
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task("t_a", title="Default", auto=True)
    assert _tasks(eng)["t_a"]["max_cost_usd"] == 5.0
    write_config(tmp_path, {"new_task": {"max_cost_usd": 12.5}})
    eng.declare_task("t_b", title="Configured", auto=True)
    eng.declare_task("t_c", title="Explicit", auto=True, max_cost_usd=2.0)
    tasks = _tasks(eng)
    assert tasks["t_b"]["max_cost_usd"] == 12.5 and tasks["t_c"]["max_cost_usd"] == 2.0
    assert tasks["t_a"]["max_cost_usd"] == 5.0                                  # existing tasks keep theirs
