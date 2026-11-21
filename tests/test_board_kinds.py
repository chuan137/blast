"""Messages and events in one board (docs/design/board-messages-events.md).

Every record has a kind: "msg" (what agents and people say, tN.k) or "event" (task
metadata and runtime bookkeeping, tN#k). Readers filter on the kind: turn accounting,
agent prompts and `bb show` see messages only; `bb show --all` interleaves events."""
import json

import pytest

from blast.cli import main
from blast.core.common import new_record
from blast.core.items import Item, RoleTraits
from fakes import FakeEmbedder, bound_engine, legacy_decide, legacy_turn, reopen_task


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


def _auto_task_with_a_running_item(engine):
    engine.declare_task(None, title="Auto", auto=True)
    engine.add_items("t1", [Item("look", "Look", "explorer", model="haiku")], roles={"explorer": RoleTraits()})
    engine.claim_run("t1", "explorer", lambda t, ts: {"pid": 999999, "session_id": "s", "model": "haiku"},
                     timeout=60, validate=lambda t: True, item="look")


def test_every_record_has_a_kind_and_ids_follow_it(engine):
    _auto_task_with_a_running_item(engine)
    engine.tag_task("t1", add=["x"])
    recs = _board(engine)
    assert [(r["kind"], r["action"], r["id"]) for r in recs] == [
        ("event", "TASK_CREATED", "t1#1"),
        ("msg", "ITEM", "t1.1"),
        ("event", "ITEM_UPDATED", "t1#2"),  # item state: each record that changes an item is followed by its patch
        ("event", "AGENT_STARTED", "t1#3"),
        ("event", "ITEM_UPDATED", "t1#4"),
        ("event", "TASK_UPDATED", "t1#5"),
    ]
    assert recs[3]["item"] == "look" and recs[3]["role"] == "explorer"
    assert (recs[2]["cause"], recs[2]["changes"]["state"]) == ("t1.1", "open")
    assert (recs[4]["cause"], recs[4]["changes"]["state"], recs[4]["changes"]["run"]) == ("t1#3", "running", "t1#3")
    assert all("entry_id" not in r and "plan_entry" not in r for r in recs)


def test_agent_finished_references_its_start_by_event_id(engine):
    _auto_task_with_a_running_item(engine)
    fid = engine.finish_run("t1", "t1#3", "error")  # t1#2 and t1#4 are the item's state (ITEM_UPDATED)
    assert fid == "t1#5"
    finished = _board(engine)[-2]
    assert finished["kind"] == "event" and finished["started"] == "t1#3" and "started_id" not in finished
    assert _board(engine)[-1]["changes"] == {"state": "open", "run": None}


def test_messages_and_events_cannot_be_written_as_the_other_kind():
    with pytest.raises(ValueError, match="CHECKPOINT is a msg, not a event"):
        new_record("event", "CHECKPOINT", "t1#1", "t1", author="a", summary="s")
    # old boards hold these; nothing writes them any more
    for gone in ("PROPOSE", "DECIDER_CHECK", "HOLD", "COMPACT_SUMMARY"):
        with pytest.raises(ValueError, match="unknown action"):
            new_record("msg", gone, "t1.1", "t1", author="a", summary="s")
    for gone in ("HARNESS_STEP", "TASK_SETTINGS"):
        with pytest.raises(ValueError, match="unknown action"):
            new_record("event", gone, "t1#1", "t1", name="n", outcome="ok", changes={"run": "paused"})
    with pytest.raises(ValueError, match="AGENT_STARTED is a event, not a msg"):
        new_record("msg", "AGENT_STARTED", "t1.1", "t1", author="a", summary="s")
    with pytest.raises(ValueError, match="unknown action"):
        new_record("msg", "DECLARE_TASK", "t1.1", "t1", author="a", summary="s")
    with pytest.raises(ValueError, match="form tN#k"):  # an event id uses '#'
        new_record("event", "TASK_UPDATED", "t1.1", "t1", changes={"tags": []})
    with pytest.raises(ValueError, match="needs summary"):
        new_record("msg", "CHECKPOINT", "t1.1", "t1", author="a")
    with pytest.raises(ValueError, match="cannot change"):
        new_record("event", "TASK_UPDATED", "t1#2", "t1", changes={"entries": []})
    with pytest.raises(ValueError, match="set by the board"):
        new_record("msg", "CHECKPOINT", "t1.1", "t1", author="a", summary="s", id="t1.9")
    rec = new_record("event", "AGENT_STARTED", "t1#2", "t1", item="a", role="explorer")
    assert (rec["id"], rec["kind"], rec["action"]) == ("t1#2", "event", "AGENT_STARTED")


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
    reopen_task(engine, "hand", 2)
    t = engine.get_blackboard_state("hand")
    assert (t["tags"], t["budget_max_turns"]) == (["b", "c"], 6)
    last = _board(engine)[-1]
    assert last["changes"] == {"budget_max_turns": 6, "status": "EXPLORING"}


def test_turn_context_for_prompts_has_messages_only(engine):
    engine.declare_task(None, title="Turns", budget_max_turns=3)
    engine.tag_task("t1", add=["x"])
    engine.start_run("t1", "explorer", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60)
    legacy_turn(engine, "t1", "PROPOSE", "Use an LRU.")
    reopen_task(engine, "t1")
    ctx = engine.get_task_turn_context("t1")
    assert [e["id"] for e in ctx["subsequent_entries"]] == ["t1.1"]
    assert all(e["kind"] == "msg" for e in ctx["subsequent_entries"])
    assert ctx["checkpoint"] == {} and ctx["latest_summary"] == ctx["target"]
    assert (ctx["turns_used"], ctx["budget_max_turns"], ctx["tags"]) == (1, 4, ["x"])
    legacy_decide(engine, "t1", "CONTINUE", "go on")
    engine.checkpoint_task("t1", "So far: LRU.")
    engine.tag_task("t1", add=["y"])
    ctx = engine.get_task_turn_context("t1")
    assert ctx["checkpoint"]["id"] == "t1.3" and ctx["subsequent_entries"] == []


def test_bb_show_hides_events_and_all_shows_them(run, engine):
    _auto_task_with_a_running_item(engine)
    engine.tag_task("t1", add=["x"])
    code, out, _ = run("bb", "show", "t1")
    assert code == 0
    # the item is listed in the items block; its ITEM record only with --full
    assert "look" in out and not any(line.startswith("t1.1 ") for line in out.splitlines())
    code, full, _ = run("bb", "show", "t1", "--full")
    assert any(line.startswith("t1.1 ") and " ITEM " in line for line in full.splitlines())
    assert "AGENT_STARTED" not in out and "TASK_UPDATED" not in out
    assert "t1#" not in out

    code, out, _ = run("bb", "show", "t1", "--all")
    assert code == 0
    lines = out.splitlines()
    assert any(line.startswith("t1#1 ") and "TASK_CREATED" in line and "created: Auto" in line for line in lines)
    assert any(line.startswith("t1#3 ") and "AGENT_STARTED" in line and "explorer run started" in line
               and "item look" in line for line in lines)
    assert any(line.startswith("t1#5 ") and "TASK_UPDATED" in line and "tags=[x]" in line for line in lines)
    order = [line.split()[0] for line in lines if line.startswith("t1")]
    assert order == ["t1#1", "t1.1", "t1#3", "t1#5"]  # board order; item state (t1#2, t1#4) is not shown


def test_bb_show_json_all_includes_events(run, engine):
    _auto_task_with_a_running_item(engine)
    code, out, _ = run("bb", "show", "t1", "--json")
    assert {e["kind"] for e in json.loads(out)["subsequent_entries"]} == {"msg"}
    code, out, _ = run("bb", "show", "t1", "--json", "--all")
    assert {e["kind"] for e in json.loads(out)["subsequent_entries"]} == {"msg", "event"}


def test_turn_context_carries_declare_summary(engine):
    engine.declare_task(None, title="Desc", target="Fix it", summary="Background: slug.py drops dashes.")
    ctx = engine.get_task_turn_context("t1")
    assert ctx["description"] == "Background: slug.py drops dashes."
    assert ctx["latest_summary"] == "Background: slug.py drops dashes."
