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
from fakes import FakeEmbedder, bound_engine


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


def test_single_agent_turn_lifecycle_and_order_enforcement(engine):
    tid = "t_turn_loop"
    engine.declare_task(tid, title="Turn Loop Test", budget_max_turns=3)

    # Turn 1: PROPOSE
    eid1 = engine.record_turn(
        tid,
        action="PROPOSE",
        summary="Implement OrderedDict LRU with periodic cleanup.",
    )
    assert eid1.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>

    state = engine.get_blackboard_state(tid)
    assert state["current_turn"] == 1
    assert state["turns_used"] == 1
    assert state["awaiting_decider"] is True

    # Invariant: Cannot record a second action in Turn 1 before decider evaluates
    with pytest.raises(TurnOrderError, match="awaiting decide_turn"):
        engine.record_turn(tid, action="SPIKE_RESULT", summary="Premature spike")

    # Turn 1: Decider check -> CONTINUE
    dec_id1 = engine.decide_turn(
        tid,
        verdict="CONTINUE",
        summary="LRU proposed, empirical RSS spike needed in Turn 2.",
    )
    assert dec_id1.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>

    state = engine.get_blackboard_state(tid)
    assert state["current_turn"] == 1
    assert state["awaiting_decider"] is False
    assert state["budget_remaining"] == 2

    # Turn 2: SPIKE_RESULT
    eid2 = engine.record_turn(
        tid,
        action="SPIKE_RESULT",
        links=[{"relation": "tests", "id": eid1}],
        summary="Workload peaked at 11.8MB RSS (<16MB constraint).",
    )
    assert eid2.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>

    # Turn 2: Decider check -> CONTINUE
    engine.decide_turn(
        tid,
        verdict="CONTINUE",
        summary="RSS constraint satisfied; peer critique needed.",
    )

    # Turn 3: CRITIQUE
    eid3 = engine.record_turn(
        tid,
        action="CRITIQUE",
        links=[{"relation": "reviews", "id": eid1}],
        critique_type="ENDORSEMENT",
        summary="Empirical verification passes all constraints.",
    )
    assert eid3.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>

    # Turn 3: Decider check -> STOP (budget exhausted 3/3)
    dec_id3 = engine.decide_turn(
        tid,
        verdict="CONTINUE",  # Decider tries to continue, but mechanical stop forces STOP!
        summary="Target met.",
    )
    state = engine.get_blackboard_state(tid)
    assert state["last_decider_check"]["verdict"] == "STOP"
    assert "BUDGET_EXHAUSTED" in state["last_decider_check"]["summary"]
    assert state["halted_by_decider"] is True


def test_mechanical_hard_stops_evaluation(engine):
    tid = "t_stops"
    engine.declare_task(tid, title="Hard Stops Test", budget_max_turns=2)

    # 1. Target answered rule
    engine.record_turn(tid, action="PROPOSE", summary="Direct solution")
    check1 = engine.check_turn_stop_rules(tid, target_answered=True)
    assert check1["should_stop"] is True
    assert check1["rule"] == "TARGET_ANSWERED"
    assert check1["recommended_status"] == "RESOLVED"

    # Clean decider check to move to Turn 2
    engine.decide_turn(tid, verdict="CONTINUE", summary="Need Turn 2")

    # 2. Budget exhausted rule at Turn 2/2
    engine.record_turn(tid, action="SPIKE_RESULT", summary="Spike run")
    check2 = engine.check_turn_stop_rules(tid, target_answered=False)
    assert check2["should_stop"] is True
    assert check2["rule"] == "BUDGET_EXHAUSTED"
    assert check2["recommended_status"] == "BUDGET_LIMITED"


def test_stagnation_guard(engine):
    tid = "t_stag"
    engine.declare_task(tid, title="Stagnation Test", budget_max_turns=5)

    # Turn 1: Productive proposal
    engine.record_turn(tid, action="PROPOSE", summary="Initial idea")
    engine.decide_turn(tid, verdict="CONTINUE", summary="Proceed")

    # Turn 2: Non-productive repetition / critique without spike
    engine.record_turn(tid, action="CRITIQUE", summary="Just discussing, no new data")
    engine.decide_turn(tid, verdict="CONTINUE", summary="Proceed")

    # 1 stagnant turn so far
    check = engine.check_turn_stop_rules(tid, max_stagnant_turns=2)
    assert check["should_stop"] is False

    # Turn 3: Another non-productive critique
    engine.record_turn(tid, action="CRITIQUE", summary="Still discussing, no new data")
    check2 = engine.check_turn_stop_rules(tid, max_stagnant_turns=2)
    assert check2["should_stop"] is True
    assert check2["rule"] == "STAGNATION"

    # If decider runs with max_stagnant_turns=2, mechanical stop overrides
    engine.decide_turn(tid, verdict="CONTINUE", summary="Wants to chat", max_stagnant_turns=2)
    state = engine.get_blackboard_state(tid)
    assert state["last_decider_check"]["verdict"] == "STOP"
    assert state["last_decider_check"]["summary"] == "[Mechanical Stop: STAGNATION] Wants to chat"


def test_budget_governance_and_extension_r4(engine):
    tid = "t_gov"
    engine.declare_task(tid, title="Governance Test", budget_max_turns=1)

    engine.record_turn(tid, action="PROPOSE", summary="Idea")
    engine.decide_turn(tid, verdict="STOP", summary="Budget reached")

    # Task is halted: further turns are rejected
    with pytest.raises(TaskClosedError, match="is closed"):
        engine.record_turn(tid, action="PROPOSE", summary="Rogue proposal")

    # Regular agent cannot extend its own budget (R4)
    with pytest.raises(PermissionError, match=r"only a person \('human'\)"):
        engine.extend_task_budget(tid, additional_turns=1, author="worker-agent")

    # Authorized decider/human can extend budget
    engine.extend_task_budget(tid, additional_turns=2, summary="Approval by a person", author="human")
    state = engine.get_blackboard_state(tid)
    assert state["budget_max_turns"] == 3
    assert state["status"] == "EXPLORING"
    assert state["halted_by_decider"] is False

    # Now Turn 2 is allowed
    eid = engine.record_turn(tid, action="SPIKE_RESULT", summary="Second spike after extension")
    assert eid.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>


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
    engine.record_turn(tid, action="PROPOSE", summary="Idea")
    engine.tag_task(tid, add=["pending"])  # no TurnOrderError while awaiting the decider
    engine.decide_turn(tid, verdict="STOP", summary="Done")
    engine.resolve_task(tid, summary="Resolved")

    engine.tag_task(tid, add=["archived"])
    state = engine.get_blackboard_state(tid)
    assert state["tags"] == ["pending", "archived"]
    assert state["status"] == "RESOLVED"  # tagging never reopens a task


def test_checkpoint_and_bounded_turn_context_g4(engine):
    tid = "t_checkpoint"
    engine.declare_task(tid, title="Checkpoint Test", budget_max_turns=4)

    t1_id = engine.record_turn(tid, action="PROPOSE", summary="Proposal 1")
    with pytest.raises(TurnOrderError, match="awaiting a decision"):
        engine.checkpoint_task(tid, summary="Incomplete checkpoint")
    engine.decide_turn(tid, verdict="CONTINUE", summary="Ok")

    t2_id = engine.record_turn(tid, action="SPIKE_RESULT", summary="Spike 1")
    engine.decide_turn(tid, verdict="CONTINUE", summary="Ok")

    # Checkpoint turns 1-2 with a cumulative summary.
    c_id = engine.checkpoint_task(tid, summary="Turns 1-2: Proposal 1 verified by Spike 1.")
    assert c_id.startswith("t1.")  # readable ids: the task is numbered 1, entries are t1.<seq>

    # Turn 3 occurs after the checkpoint.
    t3_id = engine.record_turn(tid, action="CRITIQUE", summary="Critique after compaction")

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
    p_id = engine.record_turn(tid, action="PROPOSE", summary="Final candidate")
    engine.decide_turn(tid, verdict="STOP", summary="Target resolved")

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
    eid = engine.record_turn(tid, action="PROPOSE", summary="Idea to reference")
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
    engine.record_turn(tid, action="PROPOSE", summary="Clean idea")

    # Simulate process crash mid-write without trailing newline
    with open(engine.blackboard_file, "a") as f:
        f.write('{"task": "t_torn", "action": "SPIKE_')

    # M4: subsequent append must repair the newline so the new record is not lost
    engine.decide_turn(tid, verdict="CONTINUE", summary="Decider after crash")
    state = engine.get_blackboard_state(tid)
    assert state["last_decider_check"]["verdict"] == "CONTINUE"


def test_dashboard_replay_compatibility(engine):
    tid = "t_dash_compat"
    engine.declare_task(tid, title="Dashboard Compatibility", budget_max_turns=3)
    p_id = engine.record_turn(tid, action="PROPOSE", summary="Prop", refs=["refs/b_spec.md"])
    engine.decide_turn(tid, verdict="CONTINUE", summary="Next")
    engine.record_turn(tid, action="SPIKE_RESULT", links=[{"relation": "tests", "id": p_id}], summary="Spike")
    engine.decide_turn(tid, verdict="STOP", summary="Done")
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
    engine.record_turn(tid, action="PROPOSE", summary="Solution")
    engine.decide_turn(tid, verdict="STOP", summary="Done")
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
    p_id = engine.record_turn(tid, action="PROPOSE", summary="Candidate 1")
    engine.decide_turn(tid, verdict="STOP", summary="Close turn 1")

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
    engine.extend_task_budget(tid, additional_turns=1, author="human", summary="Need round 2")
    state_reopened = engine.get_blackboard_state(tid)
    assert state_reopened["status"] == "EXPLORING"
    assert state_reopened["halted_by_decider"] is False
    assert state_reopened["conclusion"] is None
    assert state_reopened["chosen_idea_id"] is None
    assert state_reopened["learning_ids"] == []

    # Turn 2 in round 2
    s_id = engine.record_turn(tid, action="SPIKE_RESULT", summary="Spike round 2")
    engine.decide_turn(tid, verdict="STOP", summary="Close turn 2")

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


def test_bb3_decide_turn_stagnation_guard_default_and_rem_clamping(engine):
    """BB3: decide_turn defaults to max_stagnant_turns=2 and clamps budget_remaining."""
    tid = "t_stag_default"
    engine.declare_task(tid, title="Stagnation Default", budget_max_turns=5)

    # Turn 1: Productive proposal
    engine.record_turn(tid, action="PROPOSE", summary="Original idea")
    engine.decide_turn(tid, verdict="CONTINUE", summary="Continue")

    # Turn 2: Non-productive critique (1 stagnant turn)
    engine.record_turn(tid, action="CRITIQUE", summary="Non-productive chat 1")
    engine.decide_turn(tid, verdict="CONTINUE", summary="Continue")

    # Turn 3: Non-productive critique (2 stagnant turns) -> triggers default stagnation guard
    engine.record_turn(tid, action="CRITIQUE", summary="Non-productive chat 2")
    engine.decide_turn(tid, verdict="CONTINUE", summary="Decider requested continue")

    state = engine.get_blackboard_state(tid)
    assert state["last_decider_check"]["verdict"] == "STOP"
    assert "STAGNATION" in state["last_decider_check"]["summary"]

    # Budget remaining clamping test
    tid_clamp = "t_rem_clamp"
    engine.declare_task(tid_clamp, title="Clamping Test", budget_max_turns=3)
    engine.record_turn(tid_clamp, action="PROPOSE", summary="Clamp idea")
    engine.decide_turn(tid_clamp, verdict="CONTINUE", summary="Ok", budget_remaining=99)
    state_clamp = engine.get_blackboard_state(tid_clamp)
    # 1 turn used out of 3 -> remaining must be clamped to 2, not 99
    assert state_clamp["last_decider_check"]["budget_remaining"] == 2



def test_summary_is_the_only_text_field(engine):
    tid = "t_summary"
    engine.declare_task(tid, title="Summary", budget_max_turns=3)
    with pytest.raises(ValueError, match="summary is required"):
        engine.record_turn(tid, "PROPOSE", "   ")
    with pytest.raises(ValueError, match="attached refs/ file"):
        engine.record_turn(tid, "PROPOSE", "x" * (SUMMARY_MAX_CHARS + 1))
    engine.record_turn(tid, "PROPOSE", "Use an LRU.\n\n- bounded\n- pure Python")
    engine.decide_turn(tid, "STOP", "Done.", target_answered=True)
    engine.resolve_task(tid, "Adopt the LRU.")
    entries = engine.get_blackboard_state(tid)["entries"]
    for rec in entries[1:]:
        assert not {"title", "content", "finding", "reason", "conclusion"} & rec.keys()
    assert entries[2]["summary"] == "[Mechanical Stop: TARGET_ANSWERED] Done."
    assert engine.get_blackboard_state(tid)["conclusion"] == "Adopt the LRU."


def test_auto_task_records_cap_and_refuses_turns(engine):
    engine.declare_task(None, title="Pick a cache", target="Choose and land a cache", auto=True)
    st = engine.get_blackboard_state("t1")
    assert st["auto"] is True and st["max_cost_usd"] == 5.0
    with pytest.raises(TurnOrderError, match="planner"):
        engine.record_turn("t1", "PROPOSE", "An idea.")
    engine.declare_task(None, title="x", max_cost_usd=2)                 # a cap for a task tagged auto later
    assert engine.get_blackboard_state("t2")["max_cost_usd"] == 2.0
    engine.declare_task(None, title="y", kind="manual")                  # manual tasks are capped by default
    assert engine.get_blackboard_state("t3")["max_cost_usd"] == 5.0
    engine.declare_task(None, title="z")                                 # a deliberation task has none
    assert engine.get_blackboard_state("t4")["max_cost_usd"] is None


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
    return engine.report_item(tid, key, summary, roles=ITEM_ROLES, **kw)


def test_declare_task_kind_and_approve(engine):
    engine.declare_task(None, title="Default")
    t = engine.get_blackboard_state("t1")
    assert (t["kind"], t["approve"]) == ("planned", "none")
    assert t["flow"] is None and "flow" not in t["entries"][0]
    engine.declare_task(None, title="Fixed", kind="fixed", approve="writes", flow="review")
    t = engine.get_blackboard_state("t2")
    assert (t["kind"], t["approve"], t["flow"]) == ("fixed", "writes", "review")
    assert t["entries"][0]["kind"] == "event" and t["entries"][0]["task_kind"] == "fixed"
    assert t["entries"][0]["flow"] == "review"
    with pytest.raises(ValueError, match="approve"):
        engine.declare_task(None, title="Bad", approve="some")


@pytest.mark.parametrize("kw,match", [
    ({"kind": "fixed"}, "needs a flow"),
    ({"flow": "review"}, "only a fixed task takes a flow"),
    ({"kind": "custom", "flow": "review"}, "only a fixed task takes a flow"),
    ({"kind": "fixed", "flow": "two words"}, "flow must be"),
    ({"kind": "Not A Kind"}, "kind must be"),
    ({"kind": ""}, "kind must be"),
])
def test_declare_task_refuses_a_bad_kind_or_flow(engine, kw, match):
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
    assert rec["keys"] == ["a", "b", "c"] and rec["reason"] == rec["summary"] == "Not needed."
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


def test_approve_only_an_item_waiting_for_approval(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("w", approve=True)], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="not waiting for approval"):
        engine.approve_item(tid, "a")
    engine.approve_item(tid, "w")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert (rec["action"], rec["item"], rec["summary"], rec["author"]) == ("APPROVE", "w", "approve w", "human")
    assert _patch(engine, tid) == {"w": {"state": "open", "approved": rec["id"],
                                         "resolved": {"by": "human", "how": "approved", "via": rec["id"]}}}
    with pytest.raises(ItemRejected, match="not waiting for approval"):
        engine.approve_item(tid, "w")  # already approved


def test_hold_and_release(engine):
    tid = _items_task(engine)
    with pytest.raises(ItemRejected, match="not held"):
        engine.release_task(tid)
    engine.hold_task(tid, "Looking at the plan.")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    # pausing is a setting: the file says so, the thread gets one informational event
    assert (rec["action"], rec["reason"], rec["changes"]) == ("TASK_SETTINGS", "Looking at the plan.", {"run": "paused"})
    assert read_settings(engine.blackboard_file, tid)["run"] == "paused" and engine.get_blackboard_state(tid)["run"] == "paused"
    with pytest.raises(ItemRejected, match="already held"):
        engine.hold_task(tid, "Again.")
    engine.release_task(tid, "Go on.")
    assert _acts(engine, tid, 1) == ["TASK_SETTINGS"] and engine.get_blackboard_state(tid)["run"] == "running"


def test_block_item_validate_callback_and_states(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b")], roles=ITEM_ROLES)
    before = _bytes(engine)
    seen = []
    assert engine.block_item(tid, "a", "No.", validate=lambda t: seen.append(t["task"]) or False) is None
    assert seen == [tid] and _bytes(engine) == before
    bid = engine.block_item(tid, "a", "No access.", validate=lambda t: True)
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["id"] == bid and (rec["item"], rec["reason"], rec["summary"]) == ("a", "No access.", "No access.")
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
    assert (rec["item"], rec["text"], rec["reject"], rec["summary"]) == ("q", "Use port 9443.", False, "Use port 9443.")
    assert rec["fresh"] is False and rec["refs"] == [] and rec["open"] is True
    assert item_state(t, "q") == "waiting"                      # a reply is a turn of the conversation
    assert _patch(engine, tid, rid) == {"q": {"comment": rid}}  # and changes no state
    engine.reply_task(tid, "And the pool size?", item="q")
    assert item_state(engine.get_blackboard_state(tid), "q") == "waiting"
    eid = engine.resolve_item(tid, "q", author="Chuan", via="claude")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert (rec["id"], rec["action"], rec["item"], rec["via"]) == (eid, "RESOLVE", "q", "claude")
    assert _patch(engine, tid, eid) == {"q": {"state": "done", "resolved": {"by": "Chuan", "how": "resolved", "via": eid}}}
    assert item_state(t, "q") == "done"
    with pytest.raises(ItemRejected, match="done"):
        engine.reply_task(tid, "Again.", item="q")
    with pytest.raises(ItemRejected, match="already done"):
        engine.resolve_item(tid, "q")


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
    engine.resolve_item(tid, "q")
    with pytest.raises(ItemRejected, match="done"):
        engine.retry_comment_turn(tid, "q")


def test_a_comment_turn_finishes_after_its_question_is_resolved(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("p", "planner")], roles=ITEM_ROLES, from_handler=True)
    engine.report_item(tid, "p", "Ask.", roles=ITEM_ROLES, items=[{"key": "q", "title": "Which?", "role": "human"}])
    engine.reply_task(tid, "A.", item="q")
    s = _comment_turn(engine, tid, "q")
    engine.resolve_item(tid, "q")
    fid = engine.finish_run(tid, s["id"], "ok", data={"result": "A it is.", "subtype": "success"})
    t = engine.get_blackboard_state(tid)
    assert t["entries"][-1]["id"] == fid and t["entries"][-1]["data"]["result"] == "A it is."
    assert item_state(t, "q") == "done"


def test_resolve_item_stores_the_persons_note(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("q", "human"), _it("r", "human")], roles=ITEM_ROLES)
    engine.resolve_item(tid, "q", note="  Use 9443; keep the pool at 10.  ")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert (rec["action"], rec["text"], rec["summary"]) == ("RESOLVE", "Use 9443; keep the pool at 10.",
                                                            "Use 9443; keep the pool at 10.")
    engine.resolve_item(tid, "r", note="  ")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert rec["summary"] == "resolve r" and "text" not in rec


def test_only_an_item_that_waits_for_a_person_is_resolved(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("q", "human"), _it("a")], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="does not wait for a person"):
        engine.resolve_item(tid, "a")
    engine.drop_items(tid, ["q"], "no longer needed")
    with pytest.raises(ItemRejected, match="dropped"):
        engine.resolve_item(tid, "q")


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


def test_reply_task_discusses_an_asked_item_and_open_false_answers_it(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    engine.ask_item(tid, "a", "A or B?")
    engine.reply_task(tid, "Why not C?", item="a", roles=ITEM_ROLES)
    assert engine.get_blackboard_state(tid)["entries"][-1]["open"] is True
    assert _reply_state(engine, tid, "a") == "waiting"            # a comment answers nothing
    rid = engine.reply_task(tid, "B.", item="a", roles=ITEM_ROLES, open=False)
    assert _patch(engine, tid, rid) == {"a": {"state": "open", "ask": None, "reply": rid,
                                              "resolved": {"by": "human", "how": "answered", "via": rid}}}
    assert "open" not in engine.get_blackboard_state(tid)["entries"][-1]
    assert _reply_state(engine, tid, "a") == "ready"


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


@pytest.mark.parametrize("gated", [{"role": "human"}, {"approve": True}])
def test_reply_task_reject_writes_blocked_in_the_same_append(engine, gated):
    tid = _items_task(engine)
    engine.add_items(tid, [Item(key="g", title="g", **{"role": "explorer", **gated})], roles=ITEM_ROLES)
    engine.reply_task(tid, "Not like this.", item="g", reject=True)
    t = engine.get_blackboard_state(tid)
    reply, blocked = t["entries"][-2:]
    assert reply["action"] == "HUMAN_REPLY" and reply["reject"] is True
    assert (blocked["action"], blocked["item"], blocked["reason"]) == ("BLOCKED", "g", "Not like this.")
    assert _patch(engine, tid, reply["id"]) == {}
    assert _patch(engine, tid, blocked["id"]) == {"g": {"state": "blocked", "block": blocked["id"]}}
    assert item_state(t, "g") == "blocked"


def test_reply_task_reject_needs_a_gated_item(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    with pytest.raises(ItemRejected, match="neither"):
        engine.reply_task(tid, "No.", item="a", reject=True)


def test_worker_report_marks_the_item_done(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    rid = _report(engine, tid, "a", "Found it.", refs=["refs/x.md"], author="claude-explorer")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert rec["id"] == rid and (rec["action"], rec["item"], rec["refs"]) == ("REPORT", "a", ["refs/x.md"])
    assert "items" not in rec and item_state(t, "a") == "done"
    assert _patch(engine, tid, rid) == {"a": {"state": "done", "result": rid}}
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
    assert a["approve"] is False and b["approve"] is False
    assert _patch(engine, tid, rep["id"]) == {p: {"state": "done", "result": rep["id"]}}
    assert _patch(engine, tid, b["id"]) == {"impl": {"state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0}}
    assert item_state(t, p) == "done" and item_state(t, "explore") == "ready"


def test_director_may_not_emit_a_director(engine):
    tid, p = _with_planner(engine)
    before = _bytes(engine)
    with pytest.raises(ItemRejected, match="may not emit an item with director role"):
        _report(engine, tid, p, items=[_it("next", "planner")])
    assert _bytes(engine) == before


@pytest.mark.parametrize("mode,gated", [("none", set()), ("writes", {"impl"}), ("all", {"explore", "impl", "q"})])
def test_approval_is_applied_by_the_engine(engine, mode, gated):
    tid, p = _with_planner(engine, approve=mode)
    # The caller asks for approval on nothing, or on the wrong item: the engine decides.
    _report(engine, tid, p, items=[_it("explore", approve=True), _it("impl", "implementer"), _it("q", "human")])
    items = items_of(engine.get_blackboard_state(tid)["entries"])
    assert {k for k, it in items.items() if it.approve} == gated


def test_items_a_person_adds_are_not_gated(engine):
    tid = _items_task(engine, approve="all")
    engine.add_items(tid, [_it("impl", "implementer")], roles=ITEM_ROLES, author="human")
    assert items_of(engine.get_blackboard_state(tid)["entries"])["impl"].approve is False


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
    engine.declare_task(None, title="W", worktree=True, kind="manual")
    engine.declare_task(None, title="P")
    assert engine.get_blackboard_state("t1")["worktree"] is True
    assert engine.get_blackboard_state("t2")["worktree"] is False


# -- roots: items that wait for a person (docs/design/question-thread-plan.md) -------------------

def test_a_reply_on_a_root_is_open_by_default_and_elsewhere_keeps_its_meaning(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b"), _it("p", approve=True)], roles=ITEM_ROLES)
    engine.ask_item(tid, "a", "A or B?")
    engine.reply_task(tid, "Why?", item="a")
    assert engine.get_blackboard_state(tid)["entries"][-1]["open"] is True
    engine.reply_task(tid, "Mind the cache.", item="b")                 # ready: adds to the brief
    assert "open" not in engine.get_blackboard_state(tid)["entries"][-1]
    engine.reply_task(tid, "Before you start...", item="p")              # approval before start: the brief
    assert "open" not in engine.get_blackboard_state(tid)["entries"][-1]
    _report(engine, tid, "p")
    engine.reply_task(tid, "Looks thin.", item="p")                      # reported, awaits approval
    t = engine.get_blackboard_state(tid)
    assert t["entries"][-1]["open"] is True and item_state(t, "p") == "waiting"


def test_resolve_approves_answers_or_closes_and_needs_a_note_to_answer(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("p", approve=True), _it("n", after=("p",)), _it("q", "human")],
                     roles=ITEM_ROLES)
    _report(engine, tid, "p")
    engine.ask_item(tid, "p", "v1 or v2?")                               # a proposal that ends with a question
    t = engine.get_blackboard_state(tid)
    assert item_state(t, "p") == "waiting" and item_state(t, "n") == "waiting"
    engine.resolve_item(tid, "p", note="v2.", author="Chuan")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert (rec["action"], rec["item"], rec["text"], rec["summary"]) == ("APPROVE", "p", "v2.", "v2.")
    assert _patch(engine, tid) == {"p": {"state": "done", "approved": rec["id"], "ask": None,
                                         "resolved": {"by": "Chuan", "how": "approved", "via": rec["id"]}}}
    assert item_state(t, "p") == "done" and item_state(t, "n") == "ready"

    engine.ask_item(tid, "a", "Which port?")
    with pytest.raises(ItemRejected, match="needs a note"):
        engine.resolve_item(tid, "a")
    engine.resolve_item(tid, "a", note="9443.")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert (rec["action"], rec["text"], rec["resolve"], rec.get("open")) == ("HUMAN_REPLY", "9443.", True, None)
    assert _patch(engine, tid) == {"a": {"state": "open", "ask": None, "reply": rec["id"],
                                         "resolved": {"by": "human", "how": "resolved", "via": rec["id"]}}}
    assert item_state(t, "a") == "ready"
    with pytest.raises(ItemRejected, match="does not wait for a person"):
        engine.resolve_item(tid, "a", note="again")
    assert engine.get_blackboard_state(tid)["entries"][-1]["id"] == rec["id"]
    engine.resolve_item(tid, "q")
    assert _acts(engine, tid, 1) == ["RESOLVE"]


def test_a_planner_item_that_asks_is_a_root(engine):
    tid, key = _with_planner(engine)
    with pytest.raises(ItemRejected, match="planner's"):
        engine.reply_task(tid, "Hi.", item=key, roles=ITEM_ROLES)        # not waiting for a person
    engine.ask_item(tid, key, "Split the work by module?")
    engine.reply_task(tid, "What are the modules?", item=key, roles=ITEM_ROLES)
    assert engine.get_blackboard_state(tid)["entries"][-1]["open"] is True
    engine.resolve_item(tid, key, note="Yes, by module.")
    assert item_state(engine.get_blackboard_state(tid), key) == "ready"


def test_retry_comment_turn_on_a_root_writes_a_comment_retry(engine):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    engine.ask_item(tid, "a", "Q?")
    engine.reply_task(tid, "Hm?", item="a")
    s = engine.claim_run(tid, "explorer", lambda t, ts: {"pid": None, "session_id": "s", "work": {"kind": "comment"}},
                         timeout=60, validate=lambda t: True, item="a")
    engine.finish_run(tid, s["id"], "error")
    engine.retry_comment_turn(tid, "a")
    t = engine.get_blackboard_state(tid)
    rec = t["entries"][-1]
    assert (rec["action"], rec["comment"]) == ("RETRY", True) and item_state(t, "a") == "waiting"
    assert _patch(engine, tid) == {"a": {"comment_seen": None, "comment_failed": None}}


def test_board_lines_hold_each_fact_once_and_reads_put_the_rest_back(engine):
    """An ASK / BLOCKED / reply line does not repeat its text as summary, and AGENT_FINISHED does not
    repeat its AGENT_STARTED's role, author and session; the engine and the dashboard read them whole."""
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b")], roles=ITEM_ROLES)
    s = engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s1"}, timeout=60, item="a")
    engine.ask_item(tid, "a", "A or B?", author="claude-explorer")
    engine.finish_run(tid, s["id"], "ok", cost_usd=0.1)
    engine.block_item(tid, "b", "No access to the repo.")
    engine.reply_task(tid, "B.", item="a", roles=ITEM_ROLES, open=False)

    lines = {r["action"]: r for r in map(json.loads, Path(engine.blackboard_file).read_text().splitlines())
             if r.get("task") == tid}
    assert "summary" not in lines["ASK"] and lines["ASK"]["question"] == "A or B?"
    assert "summary" not in lines["BLOCKED"] and lines["BLOCKED"]["reason"] == "No access to the repo."
    assert "summary" not in lines["HUMAN_REPLY"] and lines["HUMAN_REPLY"]["text"] == "B."
    fin = lines["AGENT_FINISHED"]
    assert not {"role", "author", "session_id"} & set(fin) and fin["outcome"] == "ok" and fin["cost_usd"] == 0.1

    whole = {r["action"]: r for r in engine.get_blackboard_state(tid)["entries"]}
    assert whole["ASK"]["summary"] == "A or B?" and whole["BLOCKED"]["summary"] == "No access to the repo."
    assert whole["HUMAN_REPLY"]["summary"] == "B."
    assert (whole["AGENT_FINISHED"]["role"], whole["AGENT_FINISHED"]["session_id"]) == ("explorer", "s1")
    assert whole["AGENT_FINISHED"]["author"] == whole["AGENT_STARTED"]["author"]
    task = next(t for t in replay_blackboard(Path(engine.blackboard_file))["tasks"] if t["id"] == tid)
    ev = {r["action"]: r for r in task["events"]}
    assert ev["AGENT_FINISHED"]["session_id"] == "s1" and ev["AGENT_FINISHED"]["role"] == "explorer"


# -- item state on the board (docs/design/item-state.md) ------------------------------------------

def _lines(engine):
    return [json.loads(line) for line in Path(engine.blackboard_file).read_text().splitlines()]


def test_each_item_write_is_followed_by_its_patch_and_the_fold_is_where_the_item_is(engine):
    from blast.core.items import fold
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a"), _it("b", after=("a",))], roles=ITEM_ROLES)
    s = engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s1"}, timeout=60, item="a")
    aid = engine.ask_item(tid, "a", "A or B?", author="claude-explorer")
    engine.finish_run(tid, s["id"], "ok", cost_usd=0.25)
    cid = engine.reply_task(tid, "Why not C?", item="a")
    lines = _lines(engine)
    for i, rec in enumerate(lines):  # a patch comes right after the record that caused it, by its author, at its time
        if rec["action"] == "ITEM_UPDATED":
            cause = next(r for r in reversed(lines[:i]) if r["action"] != "ITEM_UPDATED")
            assert (rec["cause"], rec["timestamp"]) == (cause["id"], cause["timestamp"])
            assert rec["author"] == cause.get("author", "agent")  # an AGENT_FINISHED line leaves its run's author out
    assert [r["action"] for r in lines[1:]] == ["ITEM", "ITEM_UPDATED", "ITEM", "ITEM_UPDATED", "AGENT_STARTED",
                                                "ITEM_UPDATED", "ASK", "ITEM_UPDATED", "AGENT_FINISHED",
                                                "ITEM_UPDATED", "HUMAN_REPLY", "ITEM_UPDATED"]
    t = engine.get_blackboard_state(tid)
    a = fold(t["entries"] + t["patches"])["a"]
    assert {k: a.get(k) for k in ("state", "ask", "run", "attempts", "turns", "cost_usd", "session", "comment")} == {
        "state": "asked", "ask": aid, "run": None, "attempts": 1, "turns": 1, "cost_usd": 0.25, "session": "s1",
        "comment": cid}
    assert fold(t["entries"] + t["patches"])["b"]["state"] == "open" and item_state(t, "b") == "waiting"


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


def test_a_message_whose_patch_was_torn_off_is_logged_by_replay(engine, caplog):
    tid = _items_task(engine)
    engine.add_items(tid, [_it("a")], roles=ITEM_ROLES)
    aid = engine.ask_item(tid, "a", "A or B?")
    path = Path(engine.blackboard_file)
    whole = path.read_text()
    with caplog.at_level("WARNING"):
        engine.get_blackboard_state(tid)
    assert "is missing" not in caplog.text
    lines = whole.splitlines(keepends=True)
    path.write_text("".join(lines[:-1]) + lines[-1][:25])  # the crash tore the batch's last line: the ASK's patch
    with caplog.at_level("WARNING"):
        t = engine.get_blackboard_state(tid)
    assert f"ASK {aid} changed item 'a' but its ITEM_UPDATED is missing" in caplog.text
    assert "skipping malformed line" in caplog.text
    # the message stands and readers go on; they read the stored fold, where the torn ASK patch was
    # never applied, so the item reads as it did before the ASK (``bb doctor`` would repair the patch)
    assert t["entries"][-1]["id"] == aid and item_state(t, "a") == "ready"
    engine.reply_task(tid, "B.", item="a", open=False)  # and so do writes, after the torn line
    assert item_state(engine.get_blackboard_state(tid), "a") == "ready"
    path.write_text(whole)  # the board as written, for the shadow check after the test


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
