"""Messages and events in one board (docs/design/board-messages-events.md).

Every record has a kind: "msg" (what agents and people say, tN.k) or "event" (task
metadata and runtime bookkeeping, tN#k). Readers filter on the kind: turn accounting,
agent prompts and `bb show` see messages only; `bb show --all` interleaves events."""
import json

import pytest

from blast.cli import main
from blast.core.common import new_record
from fakes import FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.refs_dir.mkdir(parents=True, exist_ok=True)
    (e.refs_dir / "note.md").write_text("plan")
    return e


@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_AUTHOR", raising=False)

    def _run(*argv):
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def _board(engine):
    return [json.loads(line) for line in engine.blackboard_file.read_text().splitlines()]


def _auto_task_with_a_running_step(engine):
    engine.declare_task(None, title="Auto", auto=True)
    pid = engine.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], stages=[{"id": "s1", "steps": [
        {"id": "look", "role": "explorer", "model": "haiku", "title": "Look", "target": "Find it"}]}])
    engine.claim_run("t1", "explorer", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60,
                     validate=lambda t: True, plan_id=pid, step_id="look", stage_id="s1", stage_index=0,
                     model="haiku")
    return pid


def test_every_record_has_a_kind_and_ids_follow_it(engine):
    pid = _auto_task_with_a_running_step(engine)
    engine.tag_task("t1", add=["x"])
    recs = _board(engine)
    assert [(r["kind"], r["action"], r["id"]) for r in recs] == [
        ("event", "TASK_CREATED", "t1#1"),
        ("msg", "PLAN", "t1.1"),
        ("event", "STEP_START", "t1#2"),
        ("event", "AGENT_STARTED", "t1#3"),
        ("event", "TASK_UPDATED", "t1#4"),
    ]
    assert pid == "t1.1"
    step, started = recs[2], recs[3]
    assert (step["plan"], step["step"], step["stage"], step["role"], step["model"]) == (pid, "look", "s1",
                                                                                         "explorer", "haiku")
    assert started["plan"] == pid and started["step"] == "look"
    assert all("entry_id" not in r and "plan_entry" not in r for r in recs)


def test_agent_finished_references_its_start_by_event_id(engine):
    _auto_task_with_a_running_step(engine)
    fid = engine.finish_run("t1", "t1#3", "error")
    assert fid == "t1#4"
    finished = _board(engine)[-1]
    assert finished["kind"] == "event" and finished["started"] == "t1#3" and "started_id" not in finished


def test_messages_and_events_cannot_be_written_as_the_other_kind():
    with pytest.raises(ValueError, match="PROPOSE is a msg, not a event"):
        new_record("event", "PROPOSE", "t1#1", "t1", author="a", summary="s")
    with pytest.raises(ValueError, match="STEP_START is a event, not a msg"):
        new_record("msg", "STEP_START", "t1.1", "t1", author="a", summary="s")
    with pytest.raises(ValueError, match="unknown action"):
        new_record("msg", "DECLARE_TASK", "t1.1", "t1", author="a", summary="s")
    with pytest.raises(ValueError, match="form tN#k"):  # an event id uses '#'
        new_record("event", "TASK_UPDATED", "t1.1", "t1", changes={"tags": []})
    with pytest.raises(ValueError, match="needs summary"):
        new_record("msg", "PROPOSE", "t1.1", "t1", author="a")
    with pytest.raises(ValueError, match="cannot change"):
        new_record("event", "TASK_UPDATED", "t1#2", "t1", changes={"entries": []})
    with pytest.raises(ValueError, match="set by the board"):
        new_record("msg", "PROPOSE", "t1.1", "t1", author="a", summary="s", id="t1.9")
    rec = new_record("event", "STEP_START", "t1#2", "t1", step="a", stage="s1", stage_index=0,
                     plan="t1.1", role="explorer")
    assert (rec["id"], rec["kind"], rec["action"]) == ("t1#2", "event", "STEP_START")


def test_tags_and_budget_are_replayed_from_task_updated(engine):
    engine.declare_task("hand", title="Hand", tags=["a"], budget_max_turns=2)
    with open(engine.blackboard_file, "a") as f:
        for n, changes in ((2, {"tags": ["a", "b"]}), (3, {"budget_max_turns": 4}),
                           (4, {"tags": ["b"], "title": "Renamed"})):
            f.write(json.dumps({"id": f"t1#{n}", "task": "hand", "kind": "event", "action": "TASK_UPDATED",
                                "author": "human", "changes": changes, "timestamp": 1.0}) + "\n")
    t = engine.get_blackboard_state("hand")
    assert (t["tags"], t["budget_max_turns"], t["title"], t["budget_remaining"]) == (["b"], 4, "Renamed", 4)
    assert t["messages"] == [] and t["turns_used"] == 0
    # The CLI's writes are TASK_UPDATED events with the new values
    engine.tag_task("hand", add=["c"])
    engine.extend_task_budget("hand", 2, author="human", summary="more room")
    t = engine.get_blackboard_state("hand")
    assert (t["tags"], t["budget_max_turns"]) == (["b", "c"], 6)
    last = _board(engine)[-1]
    assert last["changes"] == {"budget_max_turns": 6, "status": "EXPLORING"} and last["reason"] == "more room"


def test_turn_context_for_prompts_has_messages_only(engine):
    engine.declare_task(None, title="Turns", budget_max_turns=3)
    engine.tag_task("t1", add=["x"])
    engine.start_run("t1", "explorer", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60)
    engine.record_turn("t1", "PROPOSE", "Use an LRU.")
    engine.extend_task_budget("t1", 1, author="human")
    ctx = engine.get_task_turn_context("t1")
    assert [e["id"] for e in ctx["subsequent_entries"]] == ["t1.1"]
    assert all(e["kind"] == "msg" for e in ctx["subsequent_entries"])
    assert ctx["checkpoint"] == {} and ctx["latest_summary"] == ctx["target"]
    assert (ctx["turns_used"], ctx["budget_max_turns"], ctx["tags"]) == (1, 4, ["x"])
    engine.decide_turn("t1", "CONTINUE", "go on")
    engine.checkpoint_task("t1", "So far: LRU.")
    engine.tag_task("t1", add=["y"])
    ctx = engine.get_task_turn_context("t1")
    assert ctx["checkpoint"]["id"] == "t1.3" and ctx["subsequent_entries"] == []


def test_bb_show_hides_events_and_all_shows_them(run, engine):
    _auto_task_with_a_running_step(engine)
    engine.tag_task("t1", add=["x"])
    code, out, _ = run("bb", "show", "t1")
    assert code == 0
    assert any(line.startswith("t1.1 ") and " PLAN " in line for line in out.splitlines())
    assert "STEP_START" not in out and "AGENT_STARTED" not in out and "TASK_UPDATED" not in out
    assert "t1#" not in out

    code, out, _ = run("bb", "show", "t1", "--all")
    assert code == 0
    lines = out.splitlines()
    step = next(line for line in lines if " STEP_START " in line)
    assert step.startswith("t1#2 ")
    assert "step look started (stage s1, explorer on haiku, plan t1.1)" in step
    assert any(line.startswith("t1#1 ") and "TASK_CREATED" in line and "created: Auto" in line for line in lines)
    assert any(line.startswith("t1#3 ") and "AGENT_STARTED" in line and "explorer run started" in line
               for line in lines)
    assert any(line.startswith("t1#4 ") and "TASK_UPDATED" in line and "tags=[auto, x]" in line for line in lines)
    order = [line.split()[0] for line in lines if line.startswith("t1")]
    assert order == ["t1#1", "t1.1", "t1#2", "t1#3", "t1#4"]  # board order


def test_bb_show_json_all_includes_events(run, engine):
    _auto_task_with_a_running_step(engine)
    code, out, _ = run("bb", "show", "t1", "--json")
    assert {e["kind"] for e in json.loads(out)["subsequent_entries"]} == {"msg"}
    code, out, _ = run("bb", "show", "t1", "--json", "--all")
    assert {e["kind"] for e in json.loads(out)["subsequent_entries"]} == {"msg", "event"}


def test_turn_context_carries_declare_summary(engine):
    engine.declare_task(None, title="Desc", target="Fix it", summary="Background: slug.py drops dashes.")
    ctx = engine.get_task_turn_context("t1")
    assert ctx["description"] == "Background: slug.py drops dashes."
    assert ctx["latest_summary"] == "Background: slug.py drops dashes."
