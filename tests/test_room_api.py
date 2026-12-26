"""Rooms share a transcript across browser, CLI and project-scoped record references."""
import base64
import json
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from blast import embeddings
from blast.collab import room_files, rooms
from blast.setup.projects import init_project


@pytest.fixture
def api(start_server, tmp_path):
    project = init_project(tmp_path, "demo")
    init_project(tmp_path, "other")
    server = start_server(None)

    def request(body=None, query="", status=200, path="/api/rooms"):
        payload = json.dumps({"project": "demo", **body}).encode() if body is not None else None
        req = Request(server.url + path + query, data=payload, headers={"Content-Type": "application/json"})
        try:
            response = embeddings._DIRECT.open(req, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            data = response.read()
            assert response.status == status, data
            if response.getheader("Content-Type") == "application/octet-stream":
                assert response.getheader("Content-Disposition").startswith("attachment;")
                return data
            return json.loads(data)

    return project, request


def test_room_meeting_and_task_reference(api):
    project, request = api
    assert request(query="?project=demo") == {"rooms": []}
    meeting = request({"action": "create", "title": "Design"})
    assert meeting["id"] == "r1" and meeting["state"] == "live"
    assert request(query="?project=other") == {"rooms": []}
    member = {"room": "r1", "session": "human-browser"}
    request({**member, "action": "send", "text": "No membership"}, status=400)
    assert request({**member, "action": "join", "name": "Ada"})["me"] == "Ada"
    rooms.act(project, "r1", "join", name="agent", session="external")
    request({**member, "action": "send", "text": "@agent check"})
    assert rooms.poll(project, "r1", "external", 0)[0]["mentioned"]
    rooms.act(project, "r1", "send", session="external", text="Checked")
    view = request(query="?project=demo&room=r1&session=human-browser")
    assert view["me"] == "Ada" and view["events"][-1]["text"] == "Checked"
    event = request({**member, "action": "decision", "text": "Use polling"})["events"][-1]
    result = request({"title": "Implement polling", "refs": [event["id"]]}, path="/api/tasks/declare")
    linked = request({**member, "action": "link", "task": result["task"]})
    assert linked["tasks"] == [result["task"]]
    request({**member, "action": "minutes", "text": "# Summary"})
    assert request({**member, "action": "close"})["minutes"] == "# Summary"
    request({**member, "action": "send", "text": "Late"}, status=400)
    assert rooms.ref(project, event["id"])["text"] == "Use polling"


def test_attachment_is_an_immutable_room_copy(api, tmp_path):
    project, request = api
    rooms.create(project, "Review")
    source = tmp_path / "note.md"
    source.write_text("original")
    room_files.share(project, "r1", source, "agent")
    source.write_text("revised")
    assert request(query="?project=demo&room=r1&name=note.md", path="/api/rooms/file") == b"original"
    upload = {"action": "share", "room": "r1", "name": "note.md", "text": base64.b64encode(b"new").decode()}
    request(upload, status=400)
    request({**upload, "name": "../escape"}, status=400)
    request({**upload, "name": "other", "text": "??"}, status=400)
    request({**upload, "name": "新.md"})
    assert room_files.read(project, "r1", "新.md") == b"new"
    saved = rooms.directory(project, "r1") / "refs" / "note.md"
    saved.unlink()
    saved.symlink_to(source)
    with pytest.raises(FileNotFoundError):
        room_files.read(project, "r1", "note.md")
    rooms.act(project, "r1", "close")
    request({**upload, "name": "late"}, status=400)
    assert not (saved.parent / "late").exists()


def test_task_cards_follow_room_links_and_preserve_board(api):
    project, request = api
    first, second = [request({"title": name}, path="/api/tasks/declare")["task"] for name in ("One", "Two")]
    original = project.board_file(first).read_bytes()

    def cards():
        tasks = request(query="?project=demo", path="/api/state")["tasks"]
        return {task["id"]: task.get("rooms", []) for task in tasks}

    rooms.create(project, "Unrelated")
    assert cards() == {first: [], second: []}
    meeting = rooms.create(project, "Review", tasks=[first])
    room = meeting["id"]
    [card] = cards()[first]
    assert card["timestamp"] == meeting["created"] and card["state"] == "live"
    rooms.act(project, room, "join", name="Bob", session="one")
    rooms.act(project, room, "send", text="private to transcript", session="one")
    rooms.act(project, room, "decision", text="Proceed")
    link = rooms.act(project, room, "link", task=second)["events"][-1]
    rooms.act(project, room, "link", task=second)
    rooms.act(project, room, "minutes", text="Review completed")
    rooms.act(project, room, "close")
    result = cards()
    assert result[first][0]["timestamp"] == meeting["created"]
    [linked] = result[second]
    assert linked["timestamp"] == link["timestamp"] and linked["participants"] == 1
    assert linked["minutes"] == "Review completed" and linked["decision"] == "Proceed"
    assert linked["state"] == "closed" and "private to transcript" not in str(result)
    assert project.board_file(first).read_bytes() == original
