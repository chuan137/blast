import json
import socket
import urllib.error
import urllib.parse
import urllib.request

import pytest

from blast import embeddings
from blast.dashboard import replay_blackboard
from blast.core.projects import init_project
from fakes import FakeEmbedder

DECLARE = {
    "entry_id": "b_init1",
    "task": "t_test1",
    "action": "DECLARE_TASK",
    "title": "Test Task",
    "budget_max_turns": 3,
    "status": "EXPLORING",
    "timestamp": 1000.0,
}


@pytest.fixture
def home(tmp_path):
    """The only project's directory (projects/demo/) in blast home tmp_path."""
    p = init_project(tmp_path, "demo")
    (p.refs_dir / "b_note.md").write_text("# note\nline two\n")
    p.blackboard_file.write_text(json.dumps(DECLARE) + "\n")
    return p.dir


@pytest.fixture(params=["with-model", "no-embed"])
def server(request, start_server, home, tmp_path):
    """Dashboard routes must work whether or not a model is loaded."""
    return start_server(FakeEmbedder() if request.param == "with-model" else None, home=tmp_path)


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


def task(srv):
    return call(srv, "GET", "/api/state")[1]["tasks"][0]


def test_replay_initial_state(home):
    state = replay_blackboard(home / "blackboard.jsonl", home / "refs")
    [t] = state["tasks"]
    assert (t["id"], t["budget_max_turns"], t["status"], t["total_turns"], t["total_entries"]) == (
        "t_test1", 3, "EXPLORING", 1, 1)
    assert state["files"]["refs/b_note.md"]["lines"] == 2


def test_replay_skips_torn_lines_and_undeclared_tasks(home):
    with open(home / "blackboard.jsonl", "a") as f:
        f.write('{"task": "t_test1", "action": "EXTEND_BU')  # crash mid-write
        f.write("\n" + json.dumps({"task": "t_ghost", "action": "RESOLVE_TASK"}) + "\n")
    [t] = replay_blackboard(home / "blackboard.jsonl")["tasks"]
    assert t["budget_max_turns"] == 3


def test_missing_blackboard(tmp_path):
    assert replay_blackboard(tmp_path / "nope.jsonl") == {"tasks": [], "files": {}}


def test_ui_is_served(server):
    code, html = call(server, "GET", "/")
    assert code == 200 and b"/api/state" in html and b"TASKS_DATA = [];" in html


def test_state_ignores_query_string(server):
    code, state = call(server, "GET", "/api/state?t=123")
    assert code == 200 and state["tasks"][0]["id"] == "t_test1"


def test_extend_budget(server):
    code, res = call(server, "POST", "/api/tasks/extend-budget",
                     {"task": "t_test1", "additional_turns": 2, "summary": "Deep spike required"})
    assert code == 200 and res["entry"]["action"] == "EXTEND_BUDGET"
    assert task(server)["budget_max_turns"] == 5


def test_state_exposes_tags(server, home):
    entries = [
        {"entry_id": "b_redecl", "task": "t_test1", "action": "DECLARE_TASK", "tags": ["infra"]},
        {"entry_id": "b_tag1", "task": "t_test1", "action": "TAG_TASK", "add": ["ui", "infra"], "remove": []},
        {"entry_id": "b_tag2", "task": "t_test1", "action": "TAG_TASK", "add": [], "remove": ["infra"],
         "summary": "Tags -infra"},
    ]
    with open(home / "blackboard.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    t = task(server)
    assert t["tags"] == ["ui"]
    tag_entries = [e for tn in t["turns"] for e in tn["entries"] if e["action"] == "TAG_TASK"]
    assert [(e["add"], e["remove"]) for e in tag_entries] == [(["ui", "infra"], []), ([], ["infra"])]
    code, html = call(server, "GET", "/")
    assert b"task-tag-filter" in html and b"TAG_TASK" in html


def test_resolve_task(server):
    code, res = call(server, "POST", "/api/tasks/resolve",
                     {"task": "t_test1", "status": "resolved", "summary": "Decision verified"})
    assert code == 200 and res["entry"]["status"] == "RESOLVED"
    t = task(server)
    assert (t["status"], t["conclusion"]) == ("RESOLVED", "Decision verified")


@pytest.mark.parametrize("path,body,code", [
    ("/api/tasks/extend-budget", {"additional_turns": 1}, 400),
    ("/api/tasks/extend-budget", {"task": "t_test1", "additional_turns": "lots"}, 400),
    ("/api/tasks/extend-budget", {"task": "t_test1", "additional_turns": 0}, 400),
    ("/api/tasks/extend-budget", {"task": "t_nope"}, 404),
    ("/api/tasks/resolve", {"task": "t_test1", "status": "MAYBE"}, 400),
    ("/api/tasks/resolve", ["not", "an", "object"], 400),
    ("/api/tasks/resolve", b"not json", 400),
    ("/api/nope", {}, 404),
])
def test_bad_task_requests(server, home, path, body, code):
    before = (home / "blackboard.jsonl").read_text()
    status, res = call(server, "POST", path, body)
    assert status == code and "error" in res
    assert (home / "blackboard.jsonl").read_text() == before  # nothing written


def test_cross_site_form_post_rejected(server, home):
    # A browser form or no-cors fetch from another site can only send these types.
    before = (home / "blackboard.jsonl").read_text()
    status, _ = call(server, "POST", "/api/tasks/resolve", {"task": "t_test1"}, ctype="text/plain")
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
        call(server, "POST", "/api/tasks/resolve", {"task": "t_test1"})
        buf = head
        while b"refresh" not in buf:
            chunk = s.recv(4096)
            assert chunk, "stream closed before refresh"
            buf += chunk


def test_replay_folds_legacy_text_into_summary(home):
    legacy = [
        {"entry_id": "b_p1", "task": "t_test1", "action": "PROPOSE", "turn": 1, "title": "Smoke",
         "summary": "Placeholder idea", "content": "Test-only proposal."},
        {"entry_id": "b_d1", "task": "t_test1", "action": "DECIDER_CHECK", "turn": 1, "verdict": "STOP",
         "reason": "Works.", "summary": "Turn 1 Decider: STOP. Works."},
    ]
    with open(home / "blackboard.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in legacy)
    t = replay_blackboard(home / "blackboard.jsonl")["tasks"][0]
    prop, dec = t["turns"][0]["entries"][1:]
    assert prop["summary"] == "Placeholder idea\n\nTest-only proposal." and "content" not in prop
    assert dec["summary"] == "Works." and "reason" not in dec
    assert t["turns"][0]["entries"][0]["title"] == "Test Task"  # declare keeps its task title


# ---------------------------------------------------------------- projects

def test_projects_listed_and_state_is_per_project(start_server, home, tmp_path):
    other = init_project(tmp_path, "other")
    other.blackboard_file.write_text(json.dumps({**DECLARE, "task": "t_other", "title": "Other"}) + "\n")
    srv = start_server(None, home=tmp_path)

    code, res = call(srv, "GET", "/api/projects")
    assert code == 200 and [p["id"] for p in res["projects"]] == ["demo", "other"]
    assert all(p["open_tasks"] == 1 for p in res["projects"]) and res["legacy_board"] is None

    code, res = call(srv, "GET", "/api/state")  # ambiguous now
    assert code == 400 and "project" in res["error"]
    code, res = call(srv, "GET", "/api/state?project=other")
    assert code == 200 and res["project"] == "other" and [t["id"] for t in res["tasks"]] == ["t_other"]
    assert "refs/b_note.md" not in res["files"]  # refs belong to demo
    code, res = call(srv, "GET", "/api/state?project=nope")
    assert code == 404


def test_write_goes_to_the_named_project_only(start_server, home, tmp_path):
    other = init_project(tmp_path, "other")
    other.blackboard_file.write_text(json.dumps(DECLARE) + "\n")  # same task id in both projects
    srv = start_server(None, home=tmp_path)
    before = (home / "blackboard.jsonl").read_text()

    code, res = call(srv, "POST", "/api/tasks/resolve", {"task": "t_test1"})
    assert code == 400  # which project?
    code, res = call(srv, "POST", "/api/tasks/resolve", {"project": "other", "task": "t_test1"})
    assert code == 200 and res["project"] == "other"
    assert (home / "blackboard.jsonl").read_text() == before
    assert "RESOLVE_TASK" in other.blackboard_file.read_text()


def test_state_on_an_empty_home(start_server, tmp_path):
    srv = start_server(None, home=tmp_path)
    assert call(srv, "GET", "/api/state") == (200, {"project": None, "tasks": [], "files": {}})
    assert call(srv, "GET", "/api/projects")[1]["projects"] == []


def test_replay_buckets_unturned_records_and_cross_project_refs(home, tmp_path):
    other = init_project(tmp_path, "other")
    (other.refs_dir / "b_cross.md").write_text("# cross\nbody\n")
    entries = [
        {"entry_id": "b_t2", "task": "t_test1", "action": "PROPOSE", "turn": 2,
         "summary": "Turn 2 proposal", "refs": ["other:refs/b_cross.md", "other:../secret.md"]},
        {"entry_id": "b_ext", "task": "t_test1", "action": "EXTEND_BUDGET",
         "additional_turns": 2, "turn": None, "summary": "Extend in turn 2"},
        {"entry_id": "b_res", "task": "t_test1", "action": "RESOLVE_TASK",
         "status": "RESOLVED", "summary": "Resolved in turn 2"},
    ]
    with open(home / "blackboard.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    state = replay_blackboard(home / "blackboard.jsonl", home / "refs")
    t = state["tasks"][0]
    assert [turn["turn"] for turn in t["turns"]] == [1, 2]
    assert [e["entry_id"] for e in t["turns"][1]["entries"]] == ["b_t2", "b_ext", "b_res"]
    assert state["files"]["other:refs/b_cross.md"]["content"] == "# cross\nbody\n"
    assert "other:../secret.md" not in state["files"]


# ---------------------------------------------------------------- workspace files

@pytest.fixture
def workspace(start_server, tmp_path):
    """A project with one root holding a few files, and a server over its home."""
    home = tmp_path / "home"
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "core.py").write_text("def f():\n    return 1\n")
    (root / "notes.md").write_text("# Notes\n")
    (root / ".env").write_text("SECRET=1\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (root / "blob.bin").write_bytes(b"\x00\x01\x02")
    (root / "big.txt").write_text("x" * (512 * 1024 + 1))
    (tmp_path / "outside.txt").write_text("outside\n")
    (root / "escape.txt").symlink_to(tmp_path / "outside.txt")
    p = init_project(home, "demo", roots=[str(root)])
    p.blackboard_file.write_text(json.dumps(DECLARE) + "\n")
    return start_server(None, home=home), root


def test_workspace_file_is_served_read_only(workspace):
    srv, root = workspace
    code, res = call(srv, "GET", "/api/file?path=pkg/core.py")
    assert code == 200
    assert (res["filename"], res["content"], res["lang"], res["rel"], res["line"]) == (
        "core.py", "def f():\n    return 1\n", "python", "pkg/core.py", None)
    code, res = call(srv, "GET", "/api/file?project=demo&path=" + str(root / "notes.md"))  # absolute, inside
    assert code == 200 and res["lang"] == "markdown"


@pytest.mark.parametrize("suffix", [":2", ":2-3", "#L2", "#L2-L3"])
def test_workspace_file_line_suffix(workspace, suffix):
    srv, _ = workspace
    code, res = call(srv, "GET", "/api/file?path=pkg/core.py" + urllib.parse.quote(suffix))
    assert code == 200 and res["line"] == 2 and res["path"] == "pkg/core.py" + suffix


@pytest.mark.parametrize("path, code", [
    ("", 400),
    ("missing.py", 404),
    ("../outside.txt", 403),      # traversal out of the root
    ("escape.txt", 403),          # symlink out of the root
    (".env", 403),                # hidden
    (".git/config", 403),
    ("blob.bin", 415),
    ("big.txt", 413),
    ("pkg", 400),                 # a directory
])
def test_workspace_file_refusals(workspace, path, code):
    srv, _ = workspace
    got, res = call(srv, "GET", "/api/file?path=" + urllib.parse.quote(path))
    assert got == code and "error" in res


def test_workspace_file_absolute_outside_roots(workspace, tmp_path):
    srv, _ = workspace
    got, _ = call(srv, "GET", "/api/file?path=" + urllib.parse.quote(str(tmp_path / "outside.txt")))
    assert got == 404


def test_workspace_file_without_roots(server):
    got, res = call(server, "GET", "/api/file?path=README.md")
    assert got == 404 and "roots" in res["error"]


def test_replay_lists_cited_and_modified_workspace_files(home):
    entry = {"entry_id": "b_p", "task": "t_test1", "action": "PROPOSE", "summary": "x",
             "refs": ["blast/core.py:120"], "files_modified": ["blast/server.py", {"path": "tests/t.py"}]}
    with open(home / "blackboard.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")
    t = replay_blackboard(home / "blackboard.jsonl", home / "refs")["tasks"][0]
    assert t["files"] == ["blast/core.py:120", "blast/server.py", "tests/t.py"]


def test_workspace_hidden_path_refused_even_when_missing(workspace):
    srv, _ = workspace
    assert call(srv, "GET", "/api/file?path=.secrets")[0] == 403  # no existence probe


def test_state_links_plan_steps_to_their_parent(server, home):
    entries = [
        {"entry_id": "t1.0", "task": "t1", "action": "DECLARE_TASK", "title": "Auto", "tags": ["auto"]},
        {"entry_id": "t2.0", "task": "t2", "action": "DECLARE_TASK", "title": "Diagnose",
         "plan": {"parent": "t1", "step": "diag", "role": "explorer", "stage": "s1"}},
    ]
    with open(home / "blackboard.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    code, body = call(server, "GET", "/api/state")
    tasks = {t["id"]: t for t in body["tasks"]}
    assert tasks["t2"]["parent"] == "t1" and tasks["t2"]["step"] == "diag" and tasks["t2"]["role"] == "explorer"
    assert tasks["t1"]["parent"] is None
    code, html = call(server, "GET", "/")
    assert b"toggleParent" in html
    assert b"renderPlanThread" in html and b"planBadge" in html


def test_state_exposes_run_models_and_usage(server, home):
    entries = [
        {"entry_id": "t_test1.9", "task": "t_test1", "action": "AGENT_STARTED", "role": "planner", "pid": 1,
         "session_id": "s", "model": "opus", "timestamp": 1.0},
        {"entry_id": "t_test1.10", "task": "t_test1", "action": "AGENT_FINISHED", "started_id": "t_test1.9",
         "outcome": "ok", "cost_usd": 0.1, "timestamp": 2.0,
         "data": {"usage": {"in": 1, "out": 2}, "models": {"claude-opus-5-5": 0.1}}},
    ]
    with open(home / "blackboard.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    run = task(server)["runs"][-1]
    assert run["model"] == "opus" and run["usage"] == {"in": 1, "out": 2} and run["models"] == {"claude-opus-5-5": 0.1}


def test_ui_derives_the_plan_link_and_says_what_comes_next(server):
    code, html = call(server, "GET", "/")
    assert b"withPlanLink" in html and b"planNext" in html
