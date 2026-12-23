"""Rooms shared by external sessions and cited by work items."""
import base64
import json

import pytest

from blast.cli import main
from blast.core.common import parse_ref
from fakes import bound_engine


@pytest.fixture
def cli(tmp_path, capsys, monkeypatch):
    eng = bound_engine(str(tmp_path))
    for key in ("BLAST_TASK", "BLAST_ITEM", "BLAST_RUN_ID", "BLAST_SESSION_ID", "BLAST_AUTHOR"):
        monkeypatch.delenv(key, raising=False)

    def call(*args, expected=0):
        status = main([*args, "--json"], engine=eng)
        output = capsys.readouterr()
        assert status == expected, output.err
        return output.err if status else json.loads(output.out)

    return eng, call


def test_meeting_to_board_and_back(cli, tmp_path):
    eng, call = cli
    assert call("room", "ls") == []
    meeting = call("room", "create", "讨论", "--draft")
    assert meeting["state"] == "draft" and meeting["tasks"] == []
    call("room", "start", "r1")
    decision = call("room", "decision", "r1", "Use polling")
    assert decision["id"] == "r1.3"
    eng.declare_task("t1", "Polling")
    eng.declare_task("t2", "Inbox")
    call("room", "link", "r1", "t1")
    call("room", "link", "r1", "t2")
    assert call("room", "link", "r1", "t1")["tasks"] == ["t1", "t2"]
    assert call("room", "create", "Review", "--task", "t1")["tasks"] == ["t1"]
    call("bb", "add", "t1", "Investigate", "--role", "explorer", "--key", "work", "--ref", "r1.3")
    entry = next(r for r in eng.get_blackboard_state("t1")["entries"] if r["action"] == "ITEM")
    assert entry["refs"] == [{"type": "record", "value": "r1.3"}]
    assert eng.resolve_ref(entry["refs"][0])["record"] == decision
    assert parse_ref("spec:r1.3") == {"type": "record", "relation": "spec", "value": "r1.3"}
    notes = tmp_path / "summary.md"
    notes.write_text("# Notes\nUse polling.")
    call("room", "minutes", "r1", "@" + str(notes))
    call("room", "share", "r1", str(notes))
    call("room", "close", "r1")
    assert call("room", "minutes", "r1") == notes.read_text()
    assert base64.b64decode(call("room", "read", "r1", notes.name)["base64"]) == notes.read_bytes()
    assert call("bb", "ref", "r1.3") == call("room", "ref", "r1.3") == decision
    assert "not found" in call("bb", "ref", "r1.99", expected=2)


def test_two_sessions(cli, monkeypatch):
    eng, call = cli
    call("room", "create", "讨论")
    monkeypatch.setenv("BLAST_SESSION_ID", "alice")
    bob = ("--session", "second")
    call("room", "join", "r1", "--name", "alice")
    call("room", "join", "r1", "--name", "bob", *bob)
    assert len(call("room", "members", "r1")) == 2
    message = call("room", "send", "r1", "@bob 请看")
    assert call("room", "join", "r1", "--name", "bob", *bob)["name"] == "bob"
    assert call("room", "poll", "r1", "--timeout", "0", *bob) == [{**message, "mentioned": True}]
    call("room", "pause", "r1")
    assert "paused" in call("room", "send", "r1", "hello", expected=2)
    call("room", "resume", "r1")
    call("room", "leave", "r1")
    assert len(call("room", "show", "r1")["members"]) == 1
    assert eng.task_ids() == []


def test_claimed_participant_uses_bound_session(cli, monkeypatch):
    from blast.core.items import Item
    from blast.core.runs import claim_digest

    eng, call = cli
    call("room", "create", "Room without a task link")
    eng.declare_task("t1", "Implementation")
    eng.add_items("t1", [Item("plan", "Plan", "explorer")], roles=eng.fleet().role_traits())
    start = eng.claim_run(
        "t1", "explorer",
        lambda *_: dict(external=True, session_id="alice", claim_digest=claim_digest("secret"),
                        sandbox_policy={"board_ops": ["chat"]}),
        timeout=1800, item="plan", validate=lambda t: True)
    monkeypatch.setenv("BLAST_SESSION_ID", "alice")
    monkeypatch.setenv("BLAST_RUN_ID", start["id"])
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_ITEM", "plan")
    monkeypatch.setenv("BLAST_CLAIM_TOKEN", "secret")
    call("room", "join", "r1", "--name", "alice")
    call("room", "send", "r1", "hello")
    assert call("room", "poll", "r1", "--timeout", "0") == []
    call("room", "poll", "r1", "--session", "other", "--timeout", "0", expected=3)
    call("room", "attend", "r1", "--session", "other", "--once", expected=3)
    from blast.collab import rooms
    rooms.act(eng.project, "r1", "decision", text="Continue")
    assert call("room", "attend", "r1", "--once")["events"][0]["text"] == "Continue"
    call("room", "close", "r1", expected=3)
    monkeypatch.setenv("BLAST_CLAIM_TOKEN", "wrong")
    call("room", "send", "r1", "forged", expected=3)


def test_attend_once_reply_and_resume(cli):
    _, call = cli
    call("room", "create", "讨论")
    agent = ("--session", "assistant")
    host = ("--session", "person")
    call("room", "join", "r1", "--name", "host", *host)
    message = call("room", "send", "r1", "@Ada 进展如何？", *host)
    attend = ("room", "attend", "r1", "--name", "Ada", "--once", *agent)
    assert call(*attend) == dict(room="r1", state="live", events=[{**message, "mentioned": True}])
    reply = call("room", "send", "r1", "已完成", *agent)
    assert call("room", "poll", "r1", "--timeout", "0", *host)[0]["id"] == reply["id"]
    call("room", "pause", "r1")
    batch = call(*attend)
    assert batch["state"] == "paused"
    assert [e["action"] for e in batch["events"]] == ["PAUSE"]
    call("room", "resume", "r1")
    call("room", "close", "r1")
    assert [e["action"] for e in call(*attend)["events"]] == ["RESUME", "CLOSE"]
    assert call(*attend) == dict(room="r1", state="closed", events=[])


def test_attend_stream_repolls_after_idle_and_stops_on_close(cli, monkeypatch, capsys):
    from blast.collab import rooms

    eng, call = cli
    call("room", "create", "Review")
    poll = rooms.poll_batch
    steps = iter([None, "decision", "close"])

    def next_batch(project, room, session):
        action = next(steps)
        if action:
            rooms.act(project, room, action, text="ok")
        return poll(project, room, session, timeout=0)

    monkeypatch.setattr(rooms, "poll_batch", next_batch)
    assert main(["room", "attend", "r1", "--session", "agent", "--name", "Ada", "--json"], engine=eng) == 0
    batches = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [b["state"] for b in batches] == ["live", "closed"]
    assert [b["events"][0]["action"] for b in batches] == ["DECISION", "CLOSE"]
