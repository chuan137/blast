"""Boards written before topics were renamed to tasks still read the same.

Board files are never rewritten, so a record saying "topic" / DECLARE_TOPIC must come
back from every reader as "task" / DECLARE_TASK, and new writes must carry on from it.
"""
import json

from blast.core import upgrade_board_record
from blast.dashboard import replay_blackboard
from fakes import FakeEmbedder, bound_engine

OLD = "t_c971480b"

# Shapes taken from a real pre-rename board.
LEGACY_BOARD = [
    {"entry_id": "b_1997eafc", "topic": OLD, "action": "DECLARE_TOPIC", "author": "devops-agent",
     "title": "StrictSync DP volume orphan on replica delete", "target": "Find why volume-destroy fails",
     "budget_max_turns": 4, "status": "EXPLORING", "timestamp": 1792399700.0},
    {"entry_id": "b_0d15040f", "topic": OLD, "action": "PROPOSE", "author": "devops-agent", "turn": 1,
     "summary": "Audit logs confirm volume-destroy fails after the break.", "refs": [],
     "timestamp": 1792399768.0, "parent_id": None, "status": "PROPOSED"},
    {"entry_id": "b_a1acd0f4", "topic": OLD, "action": "DECIDER_CHECK", "author": "devops-agent",
     "verdict": "CONTINUE", "turn": 1, "budget_remaining": 3, "summary": "Open question remains.",
     "refs": [], "timestamp": 1792399777.0},
    {"entry_id": "b_5a5a5a5a", "topic": OLD, "action": "TAG_TOPIC", "author": "human", "add": ["netapp"],
     "remove": [], "timestamp": 1792399800.0},
    {"entry_id": "b_7acb38c5", "topic": OLD, "action": "RESOLVE_TOPIC", "author": "devops-agent",
     "status": "RESOLVED", "summary": "Root cause: no quiesce wait before delete.", "refs": [],
     "timestamp": 1792401229.0},
    {"entry_id": "b_6b6b6b6b", "action": "NUMBER_TOPICS", "numbers": {OLD: 1}, "timestamp": 1792401300.0},
]


def _write_legacy(engine):
    engine.blackboard_file.write_text("".join(json.dumps(r) + "\n" for r in LEGACY_BOARD))
    return engine.blackboard_file.read_bytes()


def test_upgrade_maps_key_and_actions_and_leaves_new_records_alone():
    rec = upgrade_board_record({"topic": "t1", "action": "DECLARE_TOPIC"})
    assert rec == {"task": "t1", "action": "DECLARE_TASK"}
    for old, new in (("RESOLVE_TOPIC", "RESOLVE_TASK"), ("TAG_TOPIC", "TAG_TASK"), ("NUMBER_TOPICS", "NUMBER_TASKS")):
        assert upgrade_board_record({"action": old})["action"] == new
    current = {"task": "t2", "action": "PROPOSE"}
    assert upgrade_board_record(dict(current)) == current


def test_engine_reads_an_old_board(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    _write_legacy(e)
    st = e.get_blackboard_state(OLD)
    assert st["title"] == "StrictSync DP volume orphan on replica delete"
    assert st["status"] == "RESOLVED"
    assert "netapp" in st.get("tags", [])
    assert e.find_task("t1") == OLD and e.find_task("StrictSync") == OLD


def test_dashboard_reads_an_old_board(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    _write_legacy(e)
    tasks = {t["id"]: t for t in replay_blackboard(e.blackboard_file)["tasks"]}
    assert tasks[OLD]["title"].startswith("StrictSync") and tasks[OLD]["number"] == 1


def test_new_writes_carry_on_from_an_old_board_without_rewriting_it(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    old_bytes = _write_legacy(e)
    entry = e.declare_task(None, title="After the rename")
    assert entry == "t2.0"  # numbering continues from the old NUMBER_TOPICS record
    data = e.blackboard_file.read_bytes()
    assert data.startswith(old_bytes)  # appended, never rewritten
    last = json.loads(data.splitlines()[-1])
    assert last["task"] == "t2" and last["action"] == "DECLARE_TASK" and "topic" not in last


def test_recover_learnings_reads_old_resolve_records(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    lid = e.deterministic_learning_id(f"{e.project_id}/{OLD}:b_7acb38c5", 0)
    rec = dict(LEGACY_BOARD[4], learnings=[{"id": lid, "summary": "Quiesce before delete"}], learning_ids=[lid])
    e.blackboard_file.write_text(json.dumps(LEGACY_BOARD[0]) + "\n" + json.dumps(rec) + "\n")
    assert e.recover_learnings() == 1
    assert e.resolve_ref(lid)["record"]["task_id"] == OLD
