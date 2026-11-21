"""A task's run settings file (core/settings.py): what it says wins over the board, and a board
from before it still runs the old way."""
import json

import pytest

from blast.core.items import ItemRejected
from blast.core.settings import (clean_settings, merge_settings, read_settings, settings_path, write_settings)
from fakes import FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _task(engine, **kw):
    engine.declare_task(None, title="T", target="x", **kw)
    return "t1"


def test_the_file_is_rewritten_whole_and_unknown_or_bad_fields_are_ignored(engine):
    path = settings_path(engine.blackboard_file, "t1")
    assert path.parts[-3:] == ("tasks", "t1", "settings.json")
    write_settings(engine.blackboard_file, "t1", {"run": "running", "max_attempts": 2, "bogus": 1,
                                                  "models": {"explorer": "haiku", "": "x"}})
    assert read_settings(engine.blackboard_file, "t1") == {"run": "running", "max_attempts": 2,
                                                          "models": {"explorer": "haiku"}}
    path.write_text("not json")
    assert read_settings(engine.blackboard_file, "t1") == {}
    assert clean_settings({"run": "dancing", "max_cost_usd": -1, "max_attempts": 0, "models": []}) == {}
    assert merge_settings({"max_attempts": 2, "run": "paused"}, {"max_attempts": None, "run": "running"}) == {"run": "running"}
    with pytest.raises(ValueError):
        settings_path(engine.blackboard_file, "../x")


def test_declaring_with_auto_starts_it_through_the_file_not_a_tag(engine):
    tid = _task(engine, auto=True)
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["auto"], t["tags"]) == ("running", True, [])
    assert read_settings(engine.blackboard_file, tid) == {"run": "running"}
    assert [e["action"] for e in t["entries"]] == ["TASK_CREATED"]  # declaring says it all: no extra line


def test_pause_and_resume_write_the_file_and_one_thread_line_each(engine):
    tid = _task(engine, auto=True)
    engine.set_task_settings(tid, {"run": "paused"}, note="Lunch.")
    t = engine.get_blackboard_state(tid)
    assert t["run"] == "paused" and read_settings(engine.blackboard_file, tid)["run"] == "paused"
    line = t["entries"][-1]
    assert (line["action"], line["reason"], line["changes"]) == ("TASK_UPDATED", "Lunch.", {"run": "paused"})
    engine.set_task_settings(tid, {"run": "running"})
    assert engine.get_blackboard_state(tid)["run"] == "running"
    assert engine.set_task_settings(tid, {"run": "running"}) is None  # nothing differs: nothing written


def test_auto_is_a_setting_and_no_longer_a_tag(engine):
    tid = _task(engine)
    with pytest.raises(ValueError, match="not a tag"):
        engine.tag_task(tid, add=["auto", "ui"])
    assert engine.get_blackboard_state(tid)["tags"] == []
    engine.set_task_settings(tid, {"run": "running"})
    engine.set_task_settings(tid, {"run": "idle"})
    assert engine.get_blackboard_state(tid)["run"] == "idle"
    with pytest.raises(ValueError, match="run must be"):
        engine.set_task_settings(tid, {"run": "dancing"})


def test_a_board_from_before_the_file_runs_by_its_tag_and_its_holds(engine):
    tid = _task(engine)
    engine.tag_task(tid, add=["ui"])
    # the old mechanism, written by hand: the tag, then a HOLD
    with open(engine.blackboard_file, "a") as f:
        f.write(json.dumps({"id": "t1#9", "task": tid, "kind": "event", "action": "TASK_UPDATED", "author": "x",
                            "changes": {"tags": ["ui", "auto"]}, "timestamp": 5.0}) + "\n")
    assert engine.run_state(engine.get_blackboard_state(tid)) == "running" and "run" not in engine.get_blackboard_state(tid)
    with open(engine.blackboard_file, "a") as f:
        f.write(json.dumps({"id": "t1.9", "task": tid, "kind": "msg", "action": "HOLD", "author": "human",
                            "reason": "wait", "summary": "wait", "timestamp": 6.0}) + "\n")
    t = engine.get_blackboard_state(tid)
    assert (engine.run_state(t), t["auto"]) == ("paused", True)
    engine.set_task_settings(tid, {"run": "running"})  # the file takes over from here
    assert engine.get_blackboard_state(tid)["run"] == "running"
    assert engine.set_task_settings(tid, {"run": "running"}) is None


def test_the_file_overrides_cost_cap_attempts_and_models_of_the_board(engine):
    tid = _task(engine, auto=True, max_cost_usd=5)
    assert engine.get_blackboard_state(tid)["max_cost_usd"] == 5.0
    engine.set_task_settings(tid, {"max_cost_usd": 9.5, "max_attempts": 2, "models": {"implementer": "opus"}})
    t = engine.get_blackboard_state(tid)
    assert (t["max_cost_usd"], t["max_attempts"], t["models"]) == (9.5, 2, {"implementer": "opus"})
    engine.set_task_settings(tid, {"max_attempts": None})
    assert engine.get_blackboard_state(tid)["max_attempts"] is None


def test_director_is_a_setting_that_none_clears(engine):
    from blast.core.settings import check_changes
    assert clean_settings({"director": "chair"}) == {"director": "chair"}
    assert clean_settings({"director": "boss"}) == {}
    assert check_changes({"director": "none"}) == {"director": None}
    with pytest.raises(ValueError):
        check_changes({"director": "boss"})
    _task(engine)
    engine.set_task_settings("t1", {"director": "chair"})
    assert engine.get_blackboard_state()["tasks"]["t1"]["director"] == "chair"
    engine.set_task_settings("t1", {"director": None})
    assert not engine.get_blackboard_state()["tasks"]["t1"]["director"]
