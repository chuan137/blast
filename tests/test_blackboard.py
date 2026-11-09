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


def test_headline_is_first_line_or_first_sentence():
    assert headline("Use an LRU.\n\nBecause it is bounded.") == "Use an LRU."
    assert headline("Use an LRU. Because it is bounded.") == "Use an LRU."
    assert headline("## Use v2.1 of the cache\nmore") == "Use v2.1 of the cache"
    assert headline("No full stop here") == "No full stop here"


def test_entry_text_is_the_summary_or_an_event_description():
    assert entry_text({"kind": "msg", "action": "PROPOSE", "summary": " Gist.\n\nMore. "}) == "Gist.\n\nMore."
    step = {"kind": "event", "action": "STEP_START", "step": "a", "stage": "s1", "role": "explorer",
            "model": "haiku", "plan": "t1.2"}
    assert entry_text(step) == "step a started (stage s1, explorer on haiku, plan t1.2)"
    assert entry_text({"kind": "event", "action": "TASK_UPDATED", "changes": {"tags": ["a", "b"]},
                       "reason": "triage"}) == "updated: tags=[a, b] (triage)"
