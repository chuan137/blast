import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from blast.collab import rooms
from blast.setup.projects import init_project
from fakes import bound_engine


@pytest.fixture
def project(tmp_path):
    eng = bound_engine(str(tmp_path))
    eng.declare_task("t1", "One")
    eng.declare_task("t2", "Two")
    return eng.project


def test_independent_lifecycle_and_refs(project, tmp_path):
    assert rooms.list_rooms(project) == []
    detail = rooms.create(project, "Discuss", draft=True)
    assert detail["state"] == "draft" and detail["tasks"] == []
    assert rooms.list_rooms(init_project(tmp_path, "other")) == []
    with pytest.raises(ValueError):
        rooms.act(project, "r1", "decision", text="Too soon")
    rooms.act(project, "r1", "start")
    rooms.act(project, "r1", "decision", text="Review both tasks")
    for task in ("t1", "t2", "t1"):
        rooms.act(project, "r1", "link", task=task)
    rooms.act(project, "r1", "pause")
    rooms.act(project, "r1", "minutes", text="# Summary")
    rooms.act(project, "r1", "resume")
    rooms.act(project, "r1", "close")
    assert rooms.ref(project, "r1.3")["text"] == "Review both tasks"
    assert rooms.list_rooms(project)[0]["tasks"] == ["t1", "t2"]
    path = rooms.directory(project, "r1")
    assert (path / "minutes.md").read_text() == "# Summary"
    assert rooms.show(project, "r1")["minutes"] == "# Summary"
    before = (path / "events.jsonl").read_bytes()
    for action in ("resume", "link", "minutes", "join"):
        with pytest.raises(ValueError, match="closed"):
            rooms.act(project, "r1", action, session="s", name="name")
    assert before == (path / "events.jsonl").read_bytes()
    assert rooms.create(project, "Another", tasks=["t1"])["id"] == "r2"


def test_members_poll_and_resume(project, monkeypatch):
    rooms.create(project, "Meeting")
    rooms.act(project, "r1", "join", session="first-secret", name="Alice")
    rooms.act(project, "r1", "join", session="second-secret", name="Bob")
    with pytest.raises(ValueError):
        rooms.act(project, "r1", "join", session="other", name="Bob")
    rooms.act(project, "r1", "send", text="@Bob 你好", session="first-secret")
    assert not rooms.poll(project, "r1", "first-secret", 0)
    assert rooms.show(project, "r1", session="second-secret")["me"] == "Bob"
    assert rooms.show(project, "r1", session="stranger")["me"] is None
    [message] = rooms.poll(project, "r1", "second-secret", 0)
    assert message["mentioned"] and "sender" not in message
    rooms.act(project, "r1", "leave", session="second-secret")
    rooms.act(project, "r1", "send", text="Back?", session="first-secret")
    rooms.act(project, "r1", "join", session="second-secret", name="Bob")
    [message] = rooms.poll(project, "r1", "second-secret", 0)
    assert message["text"] == "Back?"
    detail = rooms.show(project, "r1")
    assert len(detail["events"]) == 7
    assert "secret" not in json.dumps(detail)
    latest = max(m["last_seen"] for m in detail["members"])
    monkeypatch.setattr(rooms.time, "time", lambda: latest + 130)
    rooms.show(project, "r1", session="second-secret")
    assert [m["online"] for m in rooms.show(project, "r1")["members"]] == [False, True]
    rooms.act(project, "r1", "close")
    [event] = rooms.poll(project, "r1", "second-secret", 0)
    assert event["action"] == "CLOSE"


def test_concurrent_meetings_and_sends(project):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda n: rooms.create(project, str(n))["id"], range(8)))
        assert len(set(ids)) == 8
        rooms.act(project, "r1", "join", session="a", name="Alice")
        rooms.act(project, "r1", "join", session="b", name="Bob")
        list(pool.map(lambda n: rooms.act(project, "r1", "send", session="a", text=str(n)), range(12)))
        polls = list(pool.map(lambda n: rooms.poll(project, "r1", "b", 0), range(2)))
        assert sorted(map(len, polls)) == [0, 12]
        assert [e["id"] for e in rooms.show(project, "r1")["events"]] == [f"r1.{n}" for n in range(1, 16)]


def test_long_poll_releases_lock(project, monkeypatch):
    rooms.create(project, "Test")
    rooms.act(project, "r1", "join", session="a", name="Alice")
    waiting = Event()
    sleep = rooms.time.sleep

    def wait(seconds):
        waiting.set()
        sleep(seconds)

    monkeypatch.setattr(rooms.time, "sleep", wait)
    with ThreadPoolExecutor() as pool:
        reader = pool.submit(rooms.poll, project, "r1", "a", 3)
        assert waiting.wait(1)
        rooms.act(project, "r1", "decision", text="Go")
        [received] = reader.result(timeout=2)
        assert received["text"] == "Go"


def test_invalid_paths(project, tmp_path):
    with pytest.raises(ValueError):
        rooms.create(project, "Meeting", tasks=["t999"])
    rooms.create(project, "Meeting")
    for room in ("../r1", "r0", "r999", "/"):
        with pytest.raises(ValueError):
            rooms.show(project, room)
    with pytest.raises(ValueError):
        rooms.act(project, "r1", "share", text="../escape")
    with pytest.raises(ValueError):
        rooms.ref(project, "r1.2")
    path = rooms.directory(project, "r1")
    (path / "members.json").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError):
        rooms.act(project, "r1", "join", name="Alice", session="one")
