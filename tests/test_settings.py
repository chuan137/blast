"""A task's run settings file (core/settings.py): what it says is the task's state (run, and outcome
while closed); the board only keeps copies of it for the thread."""

import json

import pytest

from blast.core import TaskClosedError
from blast.core.items import ItemRejected
from blast.core.settings import (clean_settings, merge_settings, read_settings, settings_path, write_settings)
from fakes import FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _task(engine, **kw):
    engine.declare_task(None, title="T", goal="x", **kw)
    return "t1"


def test_the_file_is_rewritten_whole_and_unknown_or_bad_fields_are_ignored(engine):
    path = settings_path(engine.project_dir, "t1")
    assert path.parts[-3:] == ("tasks", "t1", "settings.json")
    write_settings(engine.project_dir, "t1", {"run": "running", "max_attempts": 2, "bogus": 1,
                                                  "models": {"explorer": "haiku", "": "x"}})
    assert read_settings(engine.project_dir, "t1") == {"run": "running", "max_attempts": 2,
                                                          "models": {"explorer": "haiku"}}
    path.write_text("not json")
    assert read_settings(engine.project_dir, "t1") == {}
    assert clean_settings({"run": "dancing", "max_cost_usd": -1, "max_attempts": 0, "models": []}) == {}
    assert merge_settings({"max_attempts": 2, "run": "paused"}, {"max_attempts": None, "run": "running"}) == {"run": "running"}
    with pytest.raises(ValueError):
        settings_path(engine.project_dir, "../x")


def test_declaring_with_auto_starts_it_through_the_file_not_a_tag(engine):
    tid = _task(engine, auto=True)
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["tags"]) == ("running", [])
    assert read_settings(engine.project_dir, tid)["run"] == "running"
    assert [e["action"] for e in t["entries"]] == ["TASK_CREATED"]  # declaring says it all: no extra line
    assert t["entries"][0]["run"] == "running"  # the starting settings are copied onto TASK_CREATED


def test_pause_and_resume_write_the_file_and_one_thread_line_each(engine):
    tid = _task(engine, auto=True)
    engine.set_task_settings(tid, {"run": "paused"}, note="Lunch.")
    t = engine.get_blackboard_state(tid)
    assert t["run"] == "paused" and read_settings(engine.project_dir, tid)["run"] == "paused"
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
    engine.set_task_settings(tid, {"run": "draft"})
    assert engine.get_blackboard_state(tid)["run"] == "draft"
    with pytest.raises(ValueError, match="run must be"):
        engine.set_task_settings(tid, {"run": "dancing"})


def test_declare_drafts_and_running_or_auto_starts(engine):
    tid = _task(engine, run="running")
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["auto"]) == ("running", False)
    assert read_settings(engine.project_dir, tid)["run"] == "running"
    assert "auto" not in read_settings(engine.project_dir, tid)
    engine.declare_task(None, title="Driven", auto=True)
    t2 = engine.get_blackboard_state("t2")
    assert (t2["run"], t2["auto"]) == ("running", True)
    engine.declare_task(None, title="Draft")
    assert engine.get_blackboard_state("t3")["run"] == "draft"


def test_auto_is_a_bool_setting_cleaned_checked_merged_and_described(engine):
    from blast.core.settings import apply_settings, check_changes, describe, merge_settings
    assert clean_settings({"auto": True}) == {"auto": True}
    assert clean_settings({"auto": "yes"}) == {}
    assert check_changes({"auto": False}) == {"auto": False}
    with pytest.raises(ValueError, match="auto must be"):
        check_changes({"auto": "on"})
    assert merge_settings({"run": "running"}, {"auto": True}) == {"run": "running", "auto": True}
    t = {}
    apply_settings(t, {"run": "running"})
    assert t["auto"] is False
    apply_settings(t, {"run": "running", "auto": True})
    assert t["auto"] is True
    assert describe({"auto": True}) == "auto: on" and describe({"auto": False}) == "auto: off"
    tid = _task(engine)
    eid = engine.set_task_settings(tid, {"auto": True})
    assert eid and engine.get_blackboard_state(tid)["auto"] is True
    assert engine.set_task_settings(tid, {"auto": True}) is None  # nothing changed
    engine.set_task_settings(tid, {"auto": False})
    assert engine.get_blackboard_state(tid)["auto"] is False


def test_a_task_without_a_run_in_its_file_is_a_draft(engine):
    tid = _task(engine)
    engine.tag_task(tid, add=["ui"])
    t = engine.get_blackboard_state(tid)
    assert engine.run_state(t) == "draft" and t["outcome"] is None
    engine.set_task_settings(tid, {"run": "running"})  # the file decides from here
    t = engine.get_blackboard_state(tid)
    assert engine.run_state(t) == "running"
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


# -- one task state: run, and outcome while closed (board-messages-events.md, Task state and settings) --

def _records(engine, task, action):
    return [json.loads(x) for x in engine.board_file(task).read_text().splitlines() if f'"{action}"' in x]


def test_closing_writes_run_closed_and_outcome_to_the_file_and_outcome_on_the_record(engine):
    tid = _task(engine, auto=True, max_cost_usd=5)
    rid = engine.resolve_task(tid, "Done.", outcome="BUDGET_LIMITED")
    assert read_settings(engine.project_dir, tid) == {"run": "closed", "outcome": "BUDGET_LIMITED", "max_cost_usd": 5.0,
                                                      "auto": True}
    [res] = _records(engine, tid, "RESOLVE_TASK")
    assert (res["id"], res["outcome"], res["run"]) == (rid, "BUDGET_LIMITED", "closed") and "status" not in res
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["outcome"]) == ("closed", "BUDGET_LIMITED") and "status" not in t


def test_set_run_running_on_a_closed_task_reopens_it_and_removes_the_outcome(engine):
    tid = _task(engine, auto=True)
    engine.resolve_task(tid, "Done.", outcome="ABANDONED")
    eid = engine.set_task_settings(tid, {"run": "running"}, note="reopened")
    assert read_settings(engine.project_dir, tid)["run"] == "running" and "outcome" not in read_settings(engine.project_dir, tid)
    assert [r for r in _records(engine, tid, "TASK_UPDATED") if r["id"] == eid][0]["changes"] == {"run": "running"}
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["outcome"]) == ("running", None)
    for run in ("paused", "draft"):  # any person's run state leaves closed
        engine.resolve_task(tid, "Again.")
        engine.set_task_settings(tid, {"run": run})
        assert engine.get_blackboard_state(tid)["run"] == run
        assert "outcome" not in read_settings(engine.project_dir, tid)


def test_set_run_closed_and_a_second_resolve_are_refused(engine):
    tid = _task(engine, auto=True)
    before = engine.board_file(tid).read_text()
    with pytest.raises(ValueError, match="resolving"):
        engine.set_task_settings(tid, {"run": "closed"})
    assert engine.board_file(tid).read_text() == before and read_settings(engine.project_dir, tid)["run"] == "running"
    engine.resolve_task(tid, "Done.")
    with pytest.raises(TaskClosedError, match="already closed"):
        engine.resolve_task(tid, "Twice.", outcome="ABANDONED")
    assert len(_records(engine, tid, "RESOLVE_TASK")) == 1
    assert read_settings(engine.project_dir, tid)["outcome"] == "RESOLVED"


def test_state_is_read_from_the_file_even_when_the_boards_copies_disagree(engine):
    tid = _task(engine, auto=True, max_cost_usd=5)
    engine.resolve_task(tid, "Done.")
    with open(engine.board_file(tid), "a") as f:  # copies on the board that say otherwise
        f.write(json.dumps({"id": f"{tid}#9", "task": tid, "kind": "event", "action": "TASK_UPDATED", "author": "human",
                            "changes": {"run": "idle", "max_cost_usd": 99.0}, "timestamp": 1.0}) + "\n")
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["outcome"], t["max_cost_usd"]) == ("closed", "RESOLVED", 5.0)
    write_settings(engine.project_dir, tid, {"run": "paused"})  # and the file alone moves it
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["outcome"]) == ("paused", None)


def test_a_settings_change_is_copied_onto_the_board_before_the_file_is_written(engine, monkeypatch):
    tid = _task(engine, auto=True)
    seen = []
    import blast.core.blackboard as bb
    real = bb.write_settings
    monkeypatch.setattr(bb, "write_settings", lambda *a, **k: (seen.append(len(_records(engine, tid, "TASK_UPDATED"))), real(*a, **k)))
    engine.set_task_settings(tid, {"run": "paused"})
    assert seen == [1]  # the TASK_UPDATED was on the board when the file was written


def test_a_legacy_idle_run_in_the_file_reads_as_draft(engine):
    assert clean_settings({"run": "idle"}) == {"run": "draft"}
    tid = _task(engine)
    write_settings(engine.project_dir, tid, {"run": "idle"})
    assert engine.get_blackboard_state(tid)["run"] == "draft"
    with pytest.raises(ValueError, match="run must be"):
        engine.set_task_settings(tid, {"run": "idle"})  # only the CLI's word maps it


def _wakes(engine, tid):
    return [e for e in engine.get_blackboard_state(tid)["entries"] if e.get("action") == "WAKE"]


def test_starting_an_empty_draft_wakes_its_director_once(engine):
    tid = _task(engine)
    assert _wakes(engine, tid) == []
    engine.set_task_settings(tid, {"run": "running"})
    t = engine.get_blackboard_state(tid)
    [wake] = _wakes(engine, tid)
    assert (wake["item"], wake["why"]["kind"]) == ("planner", "start")
    assert (t["run"], t["auto"]) == ("running", False)
    engine.set_task_settings(tid, {"run": "draft"})
    engine.set_task_settings(tid, {"run": "running"})  # a second start writes no second wake
    assert len(_wakes(engine, tid)) == 1
    engine.set_task_settings(tid, {"run": "paused"})
    engine.set_task_settings(tid, {"run": "running"})  # resume is no start
    assert len(_wakes(engine, tid)) == 1


def test_the_start_wake_follows_the_director_setting(engine):
    tid = _task(engine)
    engine.set_task_settings(tid, {"run": "running", "director": "chair"})
    assert [w["item"] for w in _wakes(engine, tid)] == ["chair"]


def test_no_start_wake_with_items_a_flow_auto_or_no_director(engine):
    from blast.core.items import Item, RoleTraits
    engine.declare_task(None, title="With items")
    engine.add_items("t1", [Item(key="explore", title="Look", role="explorer")],
                     roles={"explorer": RoleTraits()}, author="human")
    engine.set_task_settings("t1", {"run": "running"})
    engine.declare_task(None, title="Flow", flow="review")
    engine.set_task_settings("t2", {"run": "running"})
    engine.declare_task(None, title="Driven")
    engine.set_task_settings("t3", {"run": "running", "director": None})
    for tid in ("t1", "t2", "t3"):
        assert _wakes(engine, tid) == [] and engine.get_blackboard_state(tid)["run"] == "running"
    engine.declare_task(None, title="Auto")
    engine.set_task_settings("t4", {"auto": True})  # auto on starts a draft; its on_idle wakes it
    t = engine.get_blackboard_state("t4")
    assert (t["run"], t["auto"]) == ("running", True) and _wakes(engine, "t4") == []


def test_a_message_starts_a_draft_without_auto(engine):
    tid = _task(engine)
    engine.message_planner(tid, "Plan the cache.")
    t = engine.get_blackboard_state(tid)
    assert (t["run"], t["auto"]) == ("running", False)
    assert read_settings(engine.project_dir, tid)["run"] == "running"
    started = [e for e in t["events"] if e["action"] == "TASK_UPDATED"]
    assert [e["changes"] for e in started] == [{"run": "running"}]
    assert _wakes(engine, tid) == []  # the message is the wake
    engine.message_planner(tid, "More.")  # already running: no second TASK_UPDATED
    assert len([e for e in engine.get_blackboard_state(tid)["events"] if e["action"] == "TASK_UPDATED"]) == 1
