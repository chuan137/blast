import json
import socket
import urllib.error
import urllib.request

import pytest

from blast import embeddings
from blast.dashboard import replay_blackboard
from fakes import FakeEmbedder

DECLARE = {
    "entry_id": "b_init1",
    "topic": "t_test1",
    "action": "DECLARE_TOPIC",
    "title": "Test Topic",
    "budget_max_turns": 3,
    "status": "EXPLORING",
    "timestamp": 1000.0,
}


@pytest.fixture
def home(tmp_path):
    (tmp_path / "refs").mkdir()
    (tmp_path / "refs" / "b_note.md").write_text("# note\nline two\n")
    (tmp_path / "blackboard.jsonl").write_text(json.dumps(DECLARE) + "\n")
    return tmp_path


@pytest.fixture(params=["with-model", "no-embed"])
def server(request, start_server, home):
    """Dashboard routes must work whether or not a model is loaded."""
    return start_server(FakeEmbedder() if request.param == "with-model" else None, home=home)


def call(srv, method, path, body=None, ctype="application/json"):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(srv.url + path, data=data, method=method,
                                 headers={"Content-Type": ctype} if data is not None else {})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            raw, code, headers = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        raw, code, headers = e.read(), e.code, e.headers
    if headers.get("Content-Type", "").startswith("application/json"):
        return code, json.loads(raw)
    return code, raw


def topic(srv):
    return call(srv, "GET", "/api/state")[1]["topics"][0]


def test_replay_initial_state(home):
    state = replay_blackboard(home / "blackboard.jsonl", home / "refs")
    [t] = state["topics"]
    assert (t["id"], t["budget_max_turns"], t["status"], t["total_turns"], t["total_entries"]) == (
        "t_test1", 3, "EXPLORING", 1, 1)
    assert state["files"]["refs/b_note.md"]["lines"] == 2


def test_replay_skips_torn_lines_and_undeclared_topics(home):
    with open(home / "blackboard.jsonl", "a") as f:
        f.write('{"topic": "t_test1", "action": "EXTEND_BU')  # crash mid-write
        f.write("\n" + json.dumps({"topic": "t_ghost", "action": "RESOLVE_TOPIC"}) + "\n")
    [t] = replay_blackboard(home / "blackboard.jsonl")["topics"]
    assert t["budget_max_turns"] == 3


def test_missing_blackboard(tmp_path):
    assert replay_blackboard(tmp_path / "nope.jsonl") == {"topics": [], "files": {}}


def test_ui_is_served(server):
    code, html = call(server, "GET", "/")
    assert code == 200 and b"/api/state" in html and b"TOPICS_DATA = [];" in html


def test_state_ignores_query_string(server):
    code, state = call(server, "GET", "/api/state?t=123")
    assert code == 200 and state["topics"][0]["id"] == "t_test1"


def test_extend_budget(server):
    code, res = call(server, "POST", "/api/topics/extend-budget",
                     {"topic": "t_test1", "additional_turns": 2, "summary": "Deep spike required"})
    assert code == 200 and res["entry"]["action"] == "EXTEND_BUDGET"
    assert topic(server)["budget_max_turns"] == 5


def test_resolve_topic(server):
    code, res = call(server, "POST", "/api/topics/resolve",
                     {"topic": "t_test1", "status": "resolved", "summary": "Decision verified"})
    assert code == 200 and res["entry"]["status"] == "RESOLVED"
    t = topic(server)
    assert (t["status"], t["conclusion"]) == ("RESOLVED", "Decision verified")


@pytest.mark.parametrize("path,body,code", [
    ("/api/topics/extend-budget", {"additional_turns": 1}, 400),
    ("/api/topics/extend-budget", {"topic": "t_test1", "additional_turns": "lots"}, 400),
    ("/api/topics/extend-budget", {"topic": "t_test1", "additional_turns": 0}, 400),
    ("/api/topics/extend-budget", {"topic": "t_nope"}, 404),
    ("/api/topics/resolve", {"topic": "t_test1", "status": "MAYBE"}, 400),
    ("/api/topics/resolve", ["not", "an", "object"], 400),
    ("/api/topics/resolve", b"not json", 400),
    ("/api/nope", {}, 404),
])
def test_bad_topic_requests(server, home, path, body, code):
    before = (home / "blackboard.jsonl").read_text()
    status, res = call(server, "POST", path, body)
    assert status == code and "error" in res
    assert (home / "blackboard.jsonl").read_text() == before  # nothing written


def test_cross_site_form_post_rejected(server, home):
    # A browser form or no-cors fetch from another site can only send these types.
    before = (home / "blackboard.jsonl").read_text()
    status, _ = call(server, "POST", "/api/topics/resolve", {"topic": "t_test1"}, ctype="text/plain")
    assert status == 415
    assert (home / "blackboard.jsonl").read_text() == before


def test_no_cors_headers(server):
    with embeddings._DIRECT.open(server.url + "/api/state", timeout=5) as r:
        assert "Access-Control-Allow-Origin" not in r.headers


def test_live_pushes_refresh_on_write(server):
    host, port = server.server_address[:2]
    with socket.create_connection((host, port), timeout=5) as s:
        s.sendall(b"GET /api/live HTTP/1.1\r\nHost: x\r\n\r\n")
        head = s.recv(4096)
        assert b"200" in head.split(b"\r\n")[0] and b"text/event-stream" in head
        call(server, "POST", "/api/topics/resolve", {"topic": "t_test1"})
        buf = head
        while b"refresh" not in buf:
            chunk = s.recv(4096)
            assert chunk, "stream closed before refresh"
            buf += chunk


def test_replay_folds_legacy_text_into_summary(home):
    legacy = [
        {"entry_id": "b_p1", "topic": "t_test1", "action": "PROPOSE", "turn": 1, "title": "Smoke",
         "summary": "Placeholder idea", "content": "Test-only proposal."},
        {"entry_id": "b_d1", "topic": "t_test1", "action": "DECIDER_CHECK", "turn": 1, "verdict": "STOP",
         "reason": "Works.", "summary": "Turn 1 Decider: STOP. Works."},
    ]
    with open(home / "blackboard.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in legacy)
    t = replay_blackboard(home / "blackboard.jsonl")["topics"][0]
    prop, dec = t["turns"][0]["entries"][1:]
    assert prop["summary"] == "Placeholder idea\n\nTest-only proposal." and "content" not in prop
    assert dec["summary"] == "Works." and "reason" not in dec
    assert t["turns"][0]["entries"][0]["title"] == "Test Topic"  # declare keeps its topic title
