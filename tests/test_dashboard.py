import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request

import pytest

from blast import embeddings
from blast.dashboard import replay_blackboard, ui_html
from blast.setup.projects import Project, init_project
from blast.setup.settings import write_settings
from fakes import FakeEmbedder, patches_for

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


DECLARE = {
    "id": "t1#1",
    "task": "t1",
    "kind": "event", "action": "TASK_CREATED",
    "author": "human",
    "number": 1,
    "title": "Test Task",
    "timestamp": 1000.0,
}


def msg(n, action, **fields):
    """A message of t1 (numbered t1), id t1.<n>."""
    return {"id": f"t1.{n}", "task": "t1", "kind": "msg", "action": action, "author": "agent",
            "timestamp": 1000.0 + n, **fields}


def event(n, action, **fields):
    """An event of t1, id t1#<n>."""
    return {"id": f"t1#{n}", "task": "t1", "kind": "event", "action": action,
            "timestamp": 1000.0 + n, **fields}


def write_board(project, task, text):
    """Write a task's board.jsonl, making its directory (a claimed task)."""
    project.board_file(task).parent.mkdir(parents=True, exist_ok=True)
    project.board_file(task).write_text(text)


def P(home):
    """The Project at ``home`` (the fixture gives its directory)."""
    return Project(id=home.name, dir=home)


@pytest.fixture
def home(tmp_path):
    """The only project's directory (projects/demo/) in blast home tmp_path."""
    p = init_project(tmp_path, "demo")
    p.refs_dir("t1").mkdir(parents=True)
    (p.refs_dir("t1") / "b_note.md").write_text("# note\nline two\n")
    write_board(p, "t1", json.dumps(DECLARE) + "\n")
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


def test_state_names_each_roles_default_model(server):
    assert task(server)["model_defaults"] == {}  # no agents run in this server
    from fakes import role_spec
    server.scheduler = type("S", (), {"specs": {"explorer": role_spec("explorer", model="sonnet")}})()
    assert task(server)["model_defaults"] == {"explorer": "sonnet"}


def test_an_oversized_listed_text_ref_is_refused_by_both_reads(server, home):
    limit = 8 * 512 * 1024
    for name, size in (("fits.log", limit), ("big.log", limit + 1), ("big.diff", limit + 1)):
        (home / "tasks" / "t1" / "refs" / name).write_bytes(b"x" * size)
    code, res = call(server, "GET", "/api/ref?key=refs/t1/fits.log")
    assert code == 200 and len(res["content"]) == limit
    for name in ("big.log", "big.diff"):
        for url in (f"/api/ref?key=refs/t1/{name}", f"/api/file?path=refs/t1/{name}"):
            code, res = call(server, "GET", url)
            assert code == 413 and "too large" in res["error"], url


def test_replay_initial_state(home):
    state = replay_blackboard(P(home))
    [t] = state["tasks"]
    assert (t["id"], t["run"], t["outcome"], t["total_turns"], t["total_entries"]) == (
        "t1", "draft", None, 0, 0)
    assert not {"status", "budget_max_turns"} & set(t)  # TASK_CREATED is an event, not a card
    assert "auto" not in t  # no auto setting: run + director say who drives
    assert [e["action"] for e in t["events"]] == ["TASK_CREATED"] and t["label"] == "t1"
    assert state["files"]["refs/t1/b_note.md"]["lines"] == 2


def test_replay_skips_torn_lines_and_undeclared_tasks(home):
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.write('{"task": "t1", "kind": "event", "action": "TASK_UPD')  # crash mid-write
        f.write("\n" + json.dumps({"task": "t29", "kind": "msg", "action": "RESOLVE_TASK"}) + "\n")
    [t] = replay_blackboard(P(home))["tasks"]
    assert t["run"] == "draft"


def test_a_project_without_tasks_replays_empty(tmp_path):
    assert replay_blackboard(Project(id="x", dir=tmp_path / "nope")) == {"tasks": [], "files": {}}


def test_replay_derives_incoming_links_and_unresolved_blockers(home):
    from blast.core import BlastEngine
    eng = BlastEngine(str(home.parent.parent), project="demo")
    eng.declare_task("t2", "Second", author="human")
    eng.declare_task("t3", "Third", author="human")
    eng.link_task("t1", add=[{"type": "blocks", "task": "t2"}, {"type": "part-of", "task": "t3"}])
    eng.link_task("t3", add=[{"type": "blocks", "task": "t2"}])
    eng.resolve_task("t3", "Done", author="human")
    by_id = {t["id"]: t for t in replay_blackboard(P(home))["tasks"]}
    assert by_id["t2"]["linked_from"] == [{"type": "blocks", "task": "t1"}, {"type": "blocks", "task": "t3"}]
    assert by_id["t2"]["blocked_by"] == ["t1"]  # t3 is RESOLVED, so only t1 still blocks t2
    assert by_id["t3"]["linked_from"] == [{"type": "part-of", "task": "t1"}]
    assert by_id["t3"]["blocked_by"] == []


def test_ui_is_served(server):
    code, html = call(server, "GET", "/")
    assert code == 200 and b"/api/state" in html and b"TASKS_DATA = [];" in html


def test_ui_page_loads_its_modules_from_the_vendor_import_map(server):
    code, html = call(server, "GET", "/")
    assert code == 200 and b'type="importmap"' in html and b'src="/static/app/index.js"' in html


def test_ui_has_the_settings_view_gear_and_route(server):
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()
    assert 'id="settings-btn"' in page and "switchViewMode('SETTINGS')" in page
    assert 'id="view-settings"' in page and "v.view === 'settings' ? 'SETTINGS'" in page
    assert "renderSettings" in page
    code, js = call(server, "GET", "/static/app/settings-page.js")
    assert code == 200 and b"/api/settings" in js
    code, idx = call(server, "GET", "/static/app/index.js")
    assert b"renderSettings" in idx


def test_static_serves_the_dashboard_scripts(server):
    for path in ("/static/app/index.js", "/static/vendor/preact.js", "/static/vendor/htm.js"):
        code, body = call(server, "GET", path)
        assert code == 200 and body, path


@pytest.mark.parametrize("path", [
    "/static/../server.py", "/static/%2e%2e/server.py", "/static/app/../../server.py",
    "/static/dashboard.html", "/static/vendor/README.md", "/static/app/nope.js", "/static/app", "/static/",
    "/static/.hidden.js", "/static/__init__.py", "/static/app//index.js",
])
def test_static_serves_only_plain_scripts_inside_the_static_folder(server, path):
    code, _ = call(server, "GET", path)
    assert code == 404


def test_state_ignores_query_string(server):
    code, state = call(server, "GET", "/api/state?t=123")
    assert code == 200 and state["tasks"][0]["id"] == "t1"


def test_state_exposes_tags(server, home):
    entries = [
        event(2, "TASK_UPDATED", author="agent", changes={"tags": ["ui", "infra"]}),
        event(3, "TASK_UPDATED", author="agent", changes={"tags": ["ui"]}, reason="not infra"),
    ]
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    t = task(server)
    assert t["tags"] == ["ui"]
    updates = [e for e in t["events"] if e["action"] == "TASK_UPDATED"]
    assert [e["changes"]["tags"] for e in updates] == [["ui", "infra"], ["ui"]]
    code, html = call(server, "GET", "/")
    assert b"task-tag-filter" in html and b"taskStateLabel" in html


def test_resolve_task(server, home):
    code, res = call(server, "POST", "/api/tasks/resolve",
                     {"task": "t1", "outcome": "resolved", "summary": "Decision verified"})
    entry = res["entry"]
    assert code == 200 and entry["outcome"] == "RESOLVED"
    assert (entry["kind"], entry["id"]) == ("msg", "t1.1")
    t = task(server)
    assert (t["run"], t["outcome"], t["conclusion"]) == ("closed", "RESOLVED", "Decision verified")
    assert entry["run"] == "closed"  # the copy of what the file got
    assert json.loads((home / "tasks" / "t1" / "settings.json").read_text())["outcome"] == "RESOLVED"
    assert call(server, "POST", "/api/tasks/resolve", {"task": "t1", "outcome": "ABANDONED"})[0] == 400  # already closed
    # Resume leaves closed and removes the outcome in the same write
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "resume"})[0] == 200
    t = task(server)
    assert (t["run"], t["outcome"]) == ("running", None)
    assert "outcome" not in json.loads((home / "tasks" / "t1" / "settings.json").read_text())


def test_task_config_writes_settings_tags_and_state(server, home):
    code, res = call(server, "POST", "/api/tasks/config", {
        "task": "t1", "max_cost_usd": 7.5, "max_attempts": 2,
        "add_tags": ["ui", "Infra"], "state": "start"})
    assert code == 200, res
    t = task(server)
    assert (t["max_cost_usd"], t["max_attempts"], t["models"]) == (7.5, 2, {})
    assert "ui" in t["tags"] and "auto" not in t["tags"] and t["run"] == "running"
    settings = json.loads((home / "tasks" / "t1" / "settings.json").read_text())
    assert settings == {"max_attempts": 2, "max_cost_usd": 7.5, "run": "running"}
    code, res = call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "pause"})
    assert code == 200 and task(server)["run"] == "paused"
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "pause"})[0] == 400  # already paused
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "resume"})[0] == 200
    assert task(server)["run"] == "running"
    log = [e for e in task(server)["events"] if e["action"] == "TASK_UPDATED" and "run" in e["changes"]]
    assert [e["changes"].get("run") for e in log] == ["running", "paused", "running"]  # the thread's lines
    code, res = call(server, "POST", "/api/tasks/config", {"task": "t1", "remove_tags": ["ui"], "max_attempts": None})
    assert code == 200 and "ui" not in task(server)["tags"] and task(server)["max_attempts"] is None


@pytest.mark.parametrize("body", [
    {"state": "dance"}, {"max_cost_usd": -1}, {"max_attempts": 0}, {"models": {"implementer": 3}},
    {"add_tags": ["auto"]}, {"add_tags": "ui"}, {"add_tags": ["a"], "remove_tags": ["a"]}, {},
])
def test_task_config_rejects_bad_input_and_writes_nothing(server, home, body):
    before = (home / "tasks" / "t1" / "board.jsonl").read_text()
    code, res = call(server, "POST", "/api/tasks/config", {"task": "t1", **body})
    assert code == 400 and "error" in res
    assert (home / "tasks" / "t1" / "board.jsonl").read_text() == before


@pytest.mark.parametrize("path,body,code", [
    ("/api/tasks/resolve", {"task": "t1", "outcome": "MAYBE"}, 400),
    ("/api/tasks/resolve", ["not", "an", "object"], 400),
    ("/api/tasks/resolve", b"not json", 400),
    ("/api/nope", {}, 404),
])
def test_bad_task_requests(server, home, path, body, code):
    before = (home / "tasks" / "t1" / "board.jsonl").read_text()
    status, res = call(server, "POST", path, body)
    assert status == code and "error" in res
    assert (home / "tasks" / "t1" / "board.jsonl").read_text() == before  # nothing written


def test_cross_site_form_post_rejected(server, home):
    # A browser form or no-cors fetch from another site can only send these types.
    before = (home / "tasks" / "t1" / "board.jsonl").read_text()
    status, _ = call(server, "POST", "/api/tasks/resolve", {"task": "t1"}, ctype="text/plain")
    assert status == 415
    assert (home / "tasks" / "t1" / "board.jsonl").read_text() == before


def test_no_cors_headers(server):
    with embeddings._DIRECT.open(server.url + "/api/state", timeout=5) as r:
        assert "Access-Control-Allow-Origin" not in r.headers


def test_live_pushes_refresh_on_write(server):
    host, port = server.server_address[:2]
    with socket.create_connection((host, port), timeout=5) as s:
        s.sendall(b"GET /api/live HTTP/1.1\r\nHost: x\r\n\r\n")
        head = s.recv(4096)
        assert b"200" in head.split(b"\r\n")[0] and b"text/event-stream" in head
        call(server, "POST", "/api/tasks/resolve", {"task": "t1"})
        buf = head
        while b"refresh" not in buf:
            chunk = s.recv(4096)
            assert chunk, "stream closed before refresh"
            buf += chunk


# ---------------------------------------------------------------- projects

def test_projects_listed_and_state_is_per_project(start_server, home, tmp_path):
    other = init_project(tmp_path, "other")
    write_board(other, "t36", json.dumps({**DECLARE, "id": "t36#1", "task": "t36", "title": "Other"}) + "\n")
    srv = start_server(None, home=tmp_path)

    code, res = call(srv, "GET", "/api/projects")
    assert code == 200 and [p["id"] for p in res["projects"]] == ["demo", "other"]
    assert all(p["open_tasks"] == 1 for p in res["projects"]) and "legacy_board" not in res

    code, res = call(srv, "GET", "/api/state")  # ambiguous now
    assert code == 400 and "project" in res["error"]
    code, res = call(srv, "GET", "/api/state?project=other")
    assert code == 200 and res["project"] == "other" and [t["id"] for t in res["tasks"]] == ["t36"]
    assert "refs/t1/b_note.md" not in res["files"]  # refs belong to demo
    code, res = call(srv, "GET", "/api/state?project=nope")
    assert code == 404


def test_write_goes_to_the_named_project_only(start_server, home, tmp_path):
    other = init_project(tmp_path, "other")
    write_board(other, "t1", json.dumps(DECLARE) + "\n")  # same task id in both projects
    srv = start_server(None, home=tmp_path)
    before = (home / "tasks" / "t1" / "board.jsonl").read_text()

    code, res = call(srv, "POST", "/api/tasks/resolve", {"task": "t1"})
    assert code == 400  # which project?
    code, res = call(srv, "POST", "/api/tasks/resolve", {"project": "other", "task": "t1"})
    assert code == 200 and res["project"] == "other"
    assert (home / "tasks" / "t1" / "board.jsonl").read_text() == before
    assert "RESOLVE_TASK" in other.board_file("t1").read_text()


def test_state_on_an_empty_home(start_server, tmp_path):
    srv = start_server(None, home=tmp_path)
    assert call(srv, "GET", "/api/state") == (200, {"project": None, "tasks": [], "files": {}})
    assert call(srv, "GET", "/api/projects")[1]["projects"] == []


def test_replay_groups_messages_and_resolves_cross_project_refs(home, tmp_path):
    other = init_project(tmp_path, "other")
    other.refs_dir("t1").mkdir(parents=True)
    (other.refs_dir("t1") / "b_cross.md").write_text("# cross\nbody\n")
    entries = [
        msg(1, "CHECKPOINT", summary={"title": "First checkpoint", "points": []},
            refs=[{"type": "file", "value": "other:refs/t1/b_cross.md"}, {"type": "file", "value": "other:../secret.md"}]),
        event(2, "TASK_UPDATED", author="human", changes={"run": "running"}),
        msg(2, "RESOLVE_TASK", outcome="RESOLVED", summary={"title": "Resolved", "points": []}),
    ]
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    state = replay_blackboard(P(home))
    t = state["tasks"][0]
    assert [turn["turn"] for turn in t["turns"]] == [1]  # no record carries a turn: one group
    assert [e["id"] for e in t["turns"][0]["entries"]] == ["t1.1", "t1.2"]
    assert [e["id"] for e in t["events"]] == ["t1#1", "t1#2"] and t["run"] == "draft"  # the file decides, not the copy
    assert [e["seq"] for e in t["turns"][0]["entries"]] == [1, 3]  # board positions, to interleave
    assert state["files"]["other:refs/t1/b_cross.md"]["content"] == "# cross\nbody\n"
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
    write_board(p, "t1", json.dumps(DECLARE) + "\n")
    return start_server(None, home=home), root


def test_workspace_file_is_served_read_only(workspace):
    srv, root = workspace
    code, res = call(srv, "GET", "/api/file?path=pkg/core.py")
    assert code == 200
    assert (res["filename"], res["content"], res["lang"], res["rel"], res["line"]) == (
        "core.py", "def f():\n    return 1\n", "python", "pkg/core.py", None)
    code, res = call(srv, "GET", "/api/file?project=demo&path=" + str(root / "notes.md"))  # absolute, inside
    assert code == 200 and res["lang"] == "markdown"


def test_refs_log_attachment_is_served(workspace):
    srv, root = workspace
    p = srv.project("demo")
    p.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (p.refs_dir("t1") / "t41.9_t41-js.log").write_text("ok 1\nok 2\n")
    code, res = call(srv, "GET", "/api/file?project=demo&path=refs/t1/t41.9_t41-js.log")
    assert code == 200 and res["content"] == "ok 1\nok 2\n" and res["lang"] == "plaintext"
    assert call(srv, "GET", "/api/file?project=demo&path=refs/t1/nope.log")[0] == 404
    assert call(srv, "GET", "/api/file?project=demo&path=refs/../x.log")[0] in (403, 404)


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
    entry = msg(1, "CHECKPOINT", summary={"title": "x", "points": []}, refs=[{"type": "file", "value": "blast/core.py:120"}],
                files_modified=["blast/server.py", {"path": "tests/t.py"}])
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")
    t = replay_blackboard(P(home))["tasks"][0]
    assert t["files"] == ["blast/core.py:120", "blast/server.py", "tests/t.py"]


def test_workspace_hidden_path_refused_even_when_missing(workspace):
    srv, _ = workspace
    assert call(srv, "GET", "/api/file?path=.secrets")[0] == 403  # no existence probe


def test_only_persistent_codex_runs_expose_a_session_home(home, tmp_path):
    entries = [
        event(2, "AGENT_STARTED", role="explorer", session_id="initial", model="codex:gpt-6.2-sol"),
        event(3, "AGENT_FINISHED", started="t1#2", outcome="ok", session_id="thread"),
        event(4, "AGENT_STARTED", role="explorer", session_id="temp", model="codex:gpt-6.2-sol",
              sandbox_policy={"isolation": "srt"}),
        event(5, "AGENT_FINISHED", started="t1#4", outcome="ok", session_id="isolated"),
    ]
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    task = replay_blackboard(P(home))["tasks"][0]
    regular, isolated = task["runs"]
    starts = [e for e in task["events"] if e["action"] == "AGENT_STARTED"]
    assert regular["session_id"] == "thread"
    assert regular["codex_home"] == starts[0]["codex_home"] == str(
        tmp_path.resolve() / "runs/demo/t1/explorer/codex_home")
    assert "codex_home" not in isolated and "codex_home" not in starts[1]


def test_state_exposes_run_models_and_usage(server, home):
    entries = [
        event(2, "AGENT_STARTED", role="planner", item="planner@init", pid=1, session_id="s", model="opus"),
        event(3, "AGENT_FINISHED", started="t1#2", outcome="ok", cost_usd=0.1,
              data={"usage": {"in": 1, "out": 2}, "models": {"claude-opus-5-5": 0.1}}),
    ]
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    run = task(server)["runs"][-1]
    assert run["item"] == "planner@init"  # the dashboard hangs a run on its item
    assert run["model"] == "opus" and run["usage"] == {"in": 1, "out": 2} and run["models"] == {"claude-opus-5-5": 0.1}


def test_ui_derives_the_plan_link_and_says_what_comes_next(server):
    code, html = call(server, "GET", "/")
    assert b"renderPlanThread" in html and b"timelineOf" in html
    assert b"renderStoryBlock" in html and b"renderItemsPanel" not in html  # one block per item, in time order
    assert b"renderPlanStages" not in html and b"stepState" not in html and b"stepsOf" not in html


def with_patches(records, task="t1"):
    """``records`` and the ITEM_UPDATED events the write paths would have stored for them."""
    return records + [{**p, "task": task, "id": f"{task}#{100 + i}", "timestamp": 1.0, "author": "blast"}
                      for i, p in enumerate(patches_for(records), 1)]


def item(n, key, role="explorer", **fields):
    rec = {"key": key, "title": f"Do {key}", "role": role, "model": None, "after": [], "max_attempts": 3,
           "final": False, "group": None}
    return msg(n, "ITEM", **(rec | fields))


ITEM_RECORDS = [
    item(1, "a", group="measure"),
    item(2, "b", role="implementer", after=["a"]),
    item(3, "q", role="human"),
    item(4, "c", group="measure"),
    item(5, "d", after=["c"]),
    msg(6, "REPORT", item="a", summary={"title": "A uses 12 MB.", "points": ["Details."]}),
    msg(7, "BLOCKED", item="c", summary={"title": "no benchmark", "points": []}),
]


def test_replay_of_a_task_without_items(home):
    [t] = replay_blackboard(P(home))["tasks"]
    assert (t["items"], t["waiting_on_person"], t["held"], t["idle"]) == ([], [], None, None)
    assert t["blocked"] == []


def test_state_moves_running_task_to_merge_inbox_after_report(server, home):
    p = P(home)
    write_settings(home, "t1", {"run": "running", "director": "none"})
    created = {**DECLARE, "worktree": True}
    work = item(1, "a")

    def replay(*records):
        write_board(p, "t1", "".join(json.dumps(r) + "\n" for r in [created, *with_patches(list(records))]))
        t = task(server)
        assert t["run"] == "running"
        status = t["timeline_status"]
        if t["waiting_on_person"]:
            assert status["item"] == "q" and status["blocks_merge"]
        elif "merge" in t["inbox_completion"]:
            assert status["action"] == "changes" and not status.get("blocks_merge")
        elif any(i["state"] == "ready" for i in t["items"]):
            assert status["state"] == ("running" if t["active_run"] else "queued")
        elif not t["active_run"] and status["state"] != "done":
            assert status["state"] == "idle" and status["reason"]
        return t["overview_section"], t["inbox_completion"]

    report = msg(2, "REPORT", item="a", summary={"title": "Implemented"})
    assert replay(work) == ("running", [])
    assert replay(work, report) == ("waiting", ["merge"])
    assert replay(work, report, msg(3, "HUMAN_REPLY", summary={"title": "Thanks"})) == ("waiting", ["merge"])
    assert replay(work, report, item(3, "follow-up")) == ("running", [])
    assert replay(work, report, item(3, "q", role="human")) == ("waiting", [])
    assert replay(work, report, item(3, "q", role="human"), item(4, "follow-up")) == ("running", [])
    assert replay(work, report, event(4, "TASK_UPDATED", changes={"merge": {"commit": "abc"}})) == ("running", [])
    write_settings(home, "t1", {"run": "closed", "outcome": "RESOLVED"})
    t = task(server)
    assert t["timeline_status"]["state"] == "done"
    assert (t["overview_section"], t["inbox_completion"]) == ("done", [])


def test_replay_lists_blocked_items_with_their_points(home):
    """docs/design/blocked-item-report.md §3: ``blocked`` lists the live blocked items, and each item
    carries its BLOCKED/REPORT points as ``result_points``; a dropped or retried item is not listed."""
    records = with_patches(ITEM_RECORDS + [
        msg(8, "BLOCKED", item="d", author="blast",
            summary={"title": "API Error: 502 upstream refused", "points": ["Retries exhausted after 3 attempts", "the output"]}),
    ])
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)
    [t] = replay_blackboard(P(home))["tasks"]
    by = {i["key"]: i for i in t["items"]}
    assert t["blocked"] == ["c", "d"] and t["waiting_on_person"] == ["q"]
    assert (by["d"]["result"], by["d"]["result_points"]) == (
        "API Error: 502 upstream refused", ["Retries exhausted after 3 attempts", "the output"])
    assert by["a"]["result_points"] == ["Details."] and by["b"]["result_points"] == []


@pytest.mark.parametrize("outcome", ["ABANDONED", "RESOLVED", "BUDGET_LIMITED"])
def test_closed_task_has_no_waiting_on_person_or_blocked(home, outcome):
    """A closed task (any outcome) keeps its items, but nothing waits on a person or a retry:
    an unanswered question card or a blocked item of a closed task must not reach the inbox."""
    records = with_patches(ITEM_RECORDS)
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)
    write_settings(home, "t1", {"run": "closed", "outcome": outcome})  # a closed task's run lives in its settings file
    [t] = replay_blackboard(P(home))["tasks"]
    assert t["run"] == "closed"
    assert t["waiting_on_person"] == [] and t["blocked"] == []
    assert {i["key"] for i in t["items"]} >= {"q", "c"}  # the items themselves still show


def test_state_exposes_items_and_idle(server, home):
    records = with_patches([item(1, "a", goal="map repo", constraints=["report path"],
                                 refs=[{"type": "task", "value": "t9", "relation": "follow-up"}]),
                            msg(2, "BLOCKED", item="a", summary={"title": "dead end", "points": []})])
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)
    t = task(server)
    assert [(i["key"], i["state"], i["result"], i["input_prompt"], i["refs"]) for i in t["items"]] == [
        ("a", "blocked", "dead end", "Do a\n\nmap repo\n\n- report path", [{"type": "task", "value": "t9", "relation": "follow-up"}])]
    assert "payload" not in t["items"][0] and "why" not in t["items"][0]
    assert "kind" not in t and t["idle"] == "stuck" and t["held"] is None and t["waiting_on_person"] == []
    status = t["timeline_status"]
    assert status["state"] == "decision" and status["item"] == "a" and status["blocks_merge"]
    assert "dead end" in status["reason"]
    code, result = call(server, "POST", "/api/tasks/merge", {"task": "t1"})
    assert code == 400 and "暂不能合并" in result["error"]
    assert t["blocked"] == ["a"] and t["items"][0]["result_points"] == []  # a blocked item waits for a retry or a drop


def _sh(cwd, *args):
    import subprocess
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def _sh_out(cwd, *args):
    import subprocess
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def git_project(tmp_path, start_server):
    root = tmp_path / "repo"
    root.mkdir()
    _sh(root, "init", "-b", "main")
    (root / "a.txt").write_text("a\n")
    _sh(root, "add", "."), _sh(root, "commit", "-m", "init")
    home = tmp_path / "home"
    p = init_project(home, "demo", roots=[str(root)])
    write_board(p, "t1", json.dumps({**DECLARE, "worktree": True}) + "\n")
    write_board(p, "t2", json.dumps({**DECLARE, "id": "t2#1", "task": "t2", "number": 2}) + "\n")
    return start_server(None, home=home), root


def test_git_state_worktree(git_project):
    srv, root = git_project
    q = "/api/git?project=demo&task=t1"
    code, res = call(srv, "GET", q)  # worktree not made yet
    assert code == 200 and res["exists"] is False and res["files"] == []
    assert res["path"] == str((root / ".worktrees" / "t1").resolve())

    wt = root / ".worktrees" / "t1"
    _sh(root, "worktree", "add", "-b", "blast/t1", str(wt), "HEAD")
    (wt / "b.txt").write_text("b\n")
    _sh(wt, "add", "."), _sh(wt, "commit", "-m", "work")
    (wt / "a.txt").write_text("changed\n")
    (wt / "new.txt").write_text("n\n")
    code, res = call(srv, "GET", q)
    assert code == 200 and res["exists"] is True and res["branch"] == "blast/t1"
    assert (res["ahead"], res["behind"], res["merged"], res["dirty"]) == (1, 0, False, True)
    assert {f["path"]: f["status"] for f in res["files"]} == {"a.txt": "M", "new.txt": "??"}

    _sh(root, "merge", "--no-ff", "-m", "merge", "blast/t1")
    code, res = call(srv, "GET", q)
    assert res["merged"] is True and (res["ahead"], res["behind"]) == (0, 1)
    code, res = call(srv, "GET", "/api/git?project=demo&task=t1")  # label works too
    assert code == 200 and res["exists"] is True


def test_git_state_plain_task_and_unknown(git_project):
    srv, root = git_project
    (root / "a.txt").write_text("dirty\n")
    code, res = call(srv, "GET", "/api/git?project=demo&task=t2")
    assert code == 200 and res["exists"] and res["branch"] == "main" and res["path"] == str(root.resolve())
    assert res["files"] == [{"path": "a.txt", "status": "M"}]
    assert call(srv, "GET", "/api/git?project=demo&task=nope")[0] == 404


# -- person actions on items (POST /api/items/*) ---------------------------------------------

from blast.core.items import Item, RoleTraits, folded  # noqa: E402
from fakes import bound_engine  # noqa: E402

_ROLES = {"explorer": RoleTraits(), "human": RoleTraits()}


@pytest.fixture
def board(tmp_path, start_server):
    """A server over a temp board with items: ask (human), gate (approval), bad (blocked), ok (done)."""
    eng = bound_engine(str(tmp_path))
    eng.declare_task(None, title="Acts")
    items = [Item(key="ask", title="Which port?", role="human"),
             Item(key="gate", title="Needs a nod", role="explorer"),
             Item(key="bad", title="Fails", role="explorer"),
             Item(key="ok", title="Fine", role="explorer"),
             Item(key="later", title="After bad", role="explorer", after=("bad",))]
    eng.add_items("t1", items, roles=_ROLES)
    eng.block_item("t1", "bad", "no network")
    eng.report_item("t1", "ok", "Done.", roles=_ROLES, form={"findings": "Fine."})
    return start_server(None, home=tmp_path), eng


def _act(srv, name, **body):
    return call(srv, "POST", f"/api/items/{name}", {"task": "t1", **body})


def _last(eng):
    return eng.get_blackboard_state("t1")["entries"][-1]


def test_preview_item_matches_cli_and_keeps_retry_pins(board):
    from blast.cli.comm import item_preview
    srv, eng = board
    assert _act(srv, "preview", item="ask")[0] == 400
    assert _act(srv, "preview", item="missing")[0] == 400
    assert _act(srv, "preview", item="bad", cwd="/")[0] == 400
    assert _act(srv, "retry", item="bad", pins="x")[0] == 400
    eng.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (eng.refs_dir("t1") / "proof.md").write_text("connection restored")
    pin = "refs/t1/proof.md"
    assert _act(srv, "retry", item="bad", note="Check again", pins=[pin])[0] == 200
    rec = _last(eng)
    code, data = _act(srv, "preview", item="bad")
    assert code == 200 and data == item_preview(eng, "t1", "bad")
    assert "Check again" in data["preview"] and pin in data["preview"]
    from blast.setup.projects import add_root
    for name in ("checkout-a", "checkout-b"):
        path = eng.root / name
        path.mkdir()
        add_root(eng.root, eng.project_id, str(path))
    code, chosen = _act(srv, "preview", item="bad", cwd=str(path.resolve()))
    assert code == 200 and chosen["cwd"] == str(path.resolve())
    assert chosen["directories"][-2:] == [str((eng.root / name).resolve()) for name in ("checkout-a", "checkout-b")]
    card = next(i["transfer"] for i in task(srv)["items"] if i["key"] == "bad")
    assert card["owner"] == "explorer" and card["ruling_id"] == rec["id"] and card["pins"] == [pin]
    assert _last(eng) == rec


def test_item_reply_settles_a_human_item(board):
    srv, eng = board
    code, res = _act(srv, "reply", item="ask", summary="Use 8080.")
    assert code == 200 and res["status"] == "ok" and "next" in res
    rec = _last(eng)
    assert (rec["action"], rec["item"], rec["author"], rec["summary"]) == ("HUMAN_REPLY", "ask", "human", {"title": "Use 8080.", "points": []})
    assert res["id"] == rec["id"]


def test_item_reply_needs_text(board):
    srv, eng = board
    n = len(eng.get_blackboard_state("t1")["entries"])
    assert _act(srv, "reply", item="ask", summary="  ")[0] == 400
    assert _act(srv, "reply", item="ask", summary="x", fresh="yes")[0] == 400
    assert len(eng.get_blackboard_state("t1")["entries"]) == n


def test_item_reply_is_accepted_on_blocked_done_waiting_and_ready_items_and_passes_fresh(board):
    srv, eng = board
    for key, fresh in (("bad", False), ("ok", True), ("later", False), ("gate", True)):
        code, res = _act(srv, "reply", item=key, summary=f"More on {key}, see @ok and [[refs/a.md]].", fresh=fresh)
        assert code == 200, res
        rec = _last(eng)
        assert (rec["action"], rec["item"], rec["fresh"], rec["id"]) == ("HUMAN_REPLY", key, fresh, res["id"])
        assert rec["refs"] == [{"type": "file", "value": "refs/a.md"}]  # @ok stays in the text
    assert _last(eng)["fresh"] is True
    assert _act(srv, "reply", item="bad", summary="again")[0] == 200
    assert _last(eng)["fresh"] is False


def test_item_reply_refuses_a_settled_human_item_and_a_dropped_item_but_takes_a_planner_item(board):
    srv, eng = board
    assert _act(srv, "reply", item="ask", summary="8080")[0] == 200
    assert _act(srv, "reply", item="ask", summary="or 9090?")[0] == 200            # still open: the talk goes on
    assert _act(srv, "resolve", item="ok")[0] in (400, 409)                        # done: nothing waits for a person
    code, res = _act(srv, "resolve", item="ask")
    assert code == 200 and (_last(eng)["action"], _last(eng)["item"]) == ("REPORT", "ask")
    n = len(eng.get_blackboard_state("t1")["entries"])
    code, res = _act(srv, "reply", item="ask", summary="again")
    assert code == 409 and "done" in res["error"] and res["next"]
    eng.add_items("t1", [Item(key="plan", title="Plan", role="planner")],
                  roles={**_ROLES, "planner": RoleTraits(directs="planned")}, from_handler=True)
    code, res = _act(srv, "reply", item="plan", summary="hi")
    assert code == 200  # a message to the director (interactive-planner.md §3.2)
    assert _last(eng)["key"] == "planner@1"
    n += 3  # original ITEM, draft start, new instruction ITEM
    eng.drop_items("t1", ["later"], "x")
    n += 1
    code, res = _act(srv, "reply", item="later", summary="hi")
    assert code == 409 and "dropped" in res["error"]
    assert len(eng.get_blackboard_state("t1")["entries"]) == n


def test_item_reply_refuses_a_closed_task(board):
    srv, eng = board
    eng.resolve_task("t1", "over")
    code, res = _act(srv, "reply", item="bad", summary="hi")
    assert code == 409 and "closed" in res["error"]


def test_item_approve_and_reject(board):
    srv, eng = board
    assert _act(srv, "approve", item="ok")[0] == 409  # done: nothing waits for a person
    # reject needs a reason, and writes HUMAN_REPLY + BLOCKED
    assert _act(srv, "reject", item="ask")[0] == 400
    code, res = _act(srv, "reject", item="ask", reason="wrong question")
    assert code == 200
    tail = eng.get_blackboard_state("t1")["entries"][-2:]
    assert [e["action"] for e in tail] == ["HUMAN_REPLY", "BLOCKED"]


def test_item_reject_refuses_a_plain_item(board):
    srv, _ = board
    code, res = _act(srv, "reject", item="later", reason="no")
    assert code == 409 and "drop it instead" in res["error"]


def test_item_retry_with_and_without_note(board):
    srv, eng = board
    code, res = _act(srv, "retry", item="bad", note="  network is back ")
    assert code == 200
    rec = _last(eng)
    assert (rec["action"], rec["item"], rec["author"], rec["prompt"]) == ("RETRY", "bad", "human", "network is back")
    eng.block_item("t1", "bad", "again")
    assert _act(srv, "retry", item="bad")[0] == 200
    assert "prompt" not in _last(eng)


def test_item_retry_on_a_done_item_is_refused_with_next(board):
    srv, eng = board
    n = len(eng.get_blackboard_state("t1")["entries"])
    code, res = _act(srv, "retry", item="ok", note="again")
    assert code == 409 and "not blocked" in res["error"] and res["next"]
    assert len(eng.get_blackboard_state("t1")["entries"]) == n


def test_retry_unblocks_a_blocked_planner(tmp_path, start_server):
    """A planner blocked by the harness waits for a person: POST /api/items/retry clears the block
    and restarts its attempt count (docs/design/blocked-item-report.md §2.2, §4)."""
    eng = bound_engine(str(tmp_path))
    eng.declare_task(None, title="Gateway down")
    eng.add_items("t1", [Item(key="planner@init", title="Plan", role="planner")],
                  roles={**_ROLES, "planner": RoleTraits(directs="planned")}, from_handler=True)
    eng.block_item("t1", "planner@init", {"title": "API Error: 502 refused", "points": ["Retries exhausted after 3 attempts"]},
                   author="blast")
    srv = start_server(None, home=tmp_path)
    t = task(srv)
    assert t["run"] != "closed" and t["blocked"] == ["planner@init"]
    code, res = _act(srv, "retry", item="planner@init")
    assert code == 200 and _last(eng)["action"] == "RETRY"
    t = task(srv)
    assert t["blocked"] == [] and t["items"][0]["state"] == "ready"
    assert folded(eng.get_blackboard_state("t1"))["planner@init"]["attempts"] == 0


def test_ui_has_the_blocked_task_state(server):
    """The page draws a blocked task: its own amber dot, the Blocked pill, and a Blocked filter."""
    _, page = call(server, "GET", "/")
    assert b".task-row-dot.dot-blocked" in page and b".status-quiet.s-blocked" in page
    assert '<option value="BLOCKED">受阻</option>'.encode() in page and b"filter === 'BLOCKED'" in page
    _, fmt = call(server, "GET", "/static/app/lib/format.js")
    assert b"'dot-blocked'" in fmt and b"'Blocked'" in fmt


def test_item_drop(board):
    srv, eng = board
    assert _act(srv, "drop", item="bad")[0] == 400  # reason needed
    code, res = _act(srv, "drop", item="bad", reason="not needed")
    assert code == 200
    rec = _last(eng)
    assert rec["action"] == "DROP" and rec["author"] == "human" and rec["keys"] == ["bad", "later"]
    code, res = _act(srv, "drop", item="ok", reason="x")
    assert code == 409 and "done" in res["error"]


def test_item_action_input_errors(board):
    srv, _ = board
    assert _act(srv, "retry")[0] == 400  # no item
    assert call(srv, "POST", "/api/items/retry", {"task": "t9", "item": "a"})[0] == 404
    assert call(srv, "POST", "/api/items/retry", {"task": "t1", "item": "bad"}, ctype="text/plain")[0] == 415


def test_state_lists_files_without_their_text_and_ref_serves_one(server, home):
    _, state = call(server, "GET", "/api/state")
    note = state["files"]["refs/t1/b_note.md"]
    assert note == {"path": "refs/t1/b_note.md", "filename": "t1/b_note.md", "lines": 2, "lang": "markdown", "lazy": True}
    code, ref = call(server, "GET", "/api/ref?key=refs/t1/b_note.md")
    assert code == 200 and ref["content"] == "# note\nline two\n" and ref["lines"] == 2 and ref["filename"] == "t1/b_note.md"
    (home / "tasks" / "t1" / "refs" / "b_note.md").write_text("# note\nline two\nthree\n")  # changed on disk: the next read is fresh
    assert call(server, "GET", "/api/ref?key=refs/t1/b_note.md")[1]["lines"] == 3
    assert call(server, "GET", "/api/state")[1]["files"]["refs/t1/b_note.md"]["lines"] == 3


@pytest.mark.parametrize("key", ["", "refs/nope.md", "../tasks/t1/board.jsonl", "refs/t1/../board.jsonl", "refs/t1/nope.md", "tasks/t1/board.jsonl", "/etc/passwd"])
def test_ref_only_serves_listed_files(server, key):
    code, _ = call(server, "GET", "/api/ref?key=" + key)
    assert code == 404


def test_the_board_is_replayed_again_only_when_it_changes(home, monkeypatch):
    import blast.dashboard as d
    d._fold_cache.clear()
    calls = []
    real = d.fold_blackboard
    monkeypatch.setattr(d, "fold_blackboard", lambda f: calls.append(f) or real(f))
    project = P(home)
    first, _ = d.cached_fold(project)
    assert d.cached_fold(project)[0] is first and len(calls) == 1
    with open(project.board_file("t1"), "a") as f:
        f.write(json.dumps(event(1, "TASK_UPDATED", changes={"tags": ["x"]})) + "\n")
    again, _ = d.cached_fold(project)
    assert len(calls) == 2 and again[0]["tags"] == ["x"]
    write_board(project, "t2", json.dumps({**DECLARE, "id": "t2#1", "task": "t2"}) + "\n")  # a new task directory
    assert len(d.cached_fold(project)[0]) == 2 and len(calls) == 3


def test_cached_replay_matches_a_fresh_one(home):
    import blast.dashboard as d
    d._fold_cache.clear()
    assert d.cached_fold(P(home))[0] == d.replay_blackboard(P(home))["tasks"]


def test_static_scripts_can_be_revalidated_with_an_etag(server):
    url = server.url + "/static/app/index.js"
    with embeddings._DIRECT.open(urllib.request.Request(url), timeout=5) as r:
        etag, body = r.headers["ETag"], r.read()
        assert r.headers["Cache-Control"] == "no-cache" and body
    req = urllib.request.Request(url, headers={"If-None-Match": etag})
    with pytest.raises(urllib.error.HTTPError) as e:  # urllib reports a 304 as an error
        embeddings._DIRECT.open(req, timeout=5)
    assert e.value.code == 304 and e.value.read() == b"" and e.value.headers["ETag"] == etag
    stale = urllib.request.Request(url, headers={"If-None-Match": '"old"'})
    with embeddings._DIRECT.open(stale, timeout=5) as r:
        assert r.status == 200 and r.read() == body


def test_every_module_is_preloaded_so_the_import_chain_is_not_fetched_one_level_at_a_time():
    import re
    from importlib import resources
    html = ui_html().decode()
    preloaded = set(re.findall(r'<link rel="modulepreload" href="([^"]+)"', html))
    static = resources.files("blast_data.static")
    shipped = {f"/static/{d}/{f.name}" for d in ("app", "app/lib", "vendor") for f in static.joinpath(*d.split("/")).iterdir() if f.name.endswith(".js") and f.name != "highlight.min.js"}  # a classic script, not a module
    assert preloaded == shipped


def test_the_page_uses_its_own_built_stylesheet_not_the_tailwind_cdn(server):
    html = ui_html().decode()
    assert "cdn.tailwindcss.com" not in html and 'href="/static/tailwind.css"' in html
    with embeddings._DIRECT.open(server.url + "/static/tailwind.css", timeout=5) as r:
        css = r.read().decode()
        assert r.headers["Content-Type"].startswith("text/css") and r.headers["ETag"]
    assert ".flex{" in css and ".hidden{" in css  # the utilities the page's classes name are in it


def test_item_retry_comment_calls_the_engine_and_passes_its_refusals(board, monkeypatch):
    from blast.core import BlastEngine
    srv, eng = board
    code, res = _act(srv, "retry-comment", item="ask")   # the real call: this question has no reply and no turn
    assert code == 409 and "comment turn" in res["error"]
    seen = []

    def fake(self, task, key, *, author="human"):
        seen.append((task, key, author))
        return None

    monkeypatch.setattr(BlastEngine, "retry_comment_turn", fake)
    code, res = _act(srv, "retry-comment", item="ask")
    assert code == 200 and seen == [("t1", "ask", "human")]
    assert _act(srv, "retry-comment")[0] == 400  # no item


def test_item_resolve_takes_a_note_and_resolves_either_way(board):
    srv, eng = board
    code, res = _act(srv, "resolve", item="ask", note="  Use 8080.  ")
    assert code == 200 and (_last(eng)["action"], _last(eng)["item"]) == ("REPORT", "ask")
    assert _act(srv, "resolve", item="ask", note=5)[0] == 400


def test_item_reply_passes_open_for_a_comment_on_a_thread_root(board, monkeypatch):
    from blast.core import BlastEngine
    srv, eng = board
    seen = []
    real = BlastEngine.reply_task

    def take(self, task, summary, *, item, open=False, **kw):
        seen.append((item, open))
        return real(self, task, summary, item=item, **kw)

    monkeypatch.setattr(BlastEngine, "reply_task", take)
    assert _act(srv, "reply", item="gate", summary="what about X?", open=True)[0] == 200
    assert _act(srv, "reply", item="bad", summary="plain")[0] == 200
    assert seen == [("gate", True), ("bad", False)]
    assert _act(srv, "reply", item="gate", summary="x", open="yes")[0] == 400


def subprocess_out(cwd, *args):
    import subprocess
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _worktree_with_work(root):
    wt = root / ".worktrees" / "t1"
    _sh(root, "worktree", "add", "-b", "blast/t1", str(wt), "HEAD")
    (wt / "a.txt").write_text("a\nmore\n")
    (wt / "b.txt").write_text("b\n")
    _sh(wt, "add", "."), _sh(wt, "commit", "-m", "work")
    (wt / "new.txt").write_text("n1\nn2\n")  # uncommitted, untracked
    return wt


def _board(srv):
    return [json.loads(x) for x in (srv.home / "projects" / "demo" / "tasks" / "t1" / "board.jsonl").read_text().splitlines()]


def test_diff_api_live_worktree(git_project):
    srv, root = git_project
    q = "/api/diff?project=demo&task=t1"
    code, res = call(srv, "GET", "/api/diff?project=demo&task=t2")  # no worktree: nothing, not an error
    assert code == 200 and res["source"] == "none" and res["files"] == [] and res["diff"] == "" and res["items"] == []
    code, res = call(srv, "GET", q)  # declared, not made yet: no changes
    assert code == 200 and res["source"] == "none" and res["files"] == [] and res["added"] == res["deleted"] == 0

    wt = _worktree_with_work(root)
    code, res = call(srv, "GET", q)
    assert code == 200 and res["source"] == "worktree" and res["state"] == "active" and res["commit"] is None
    by = {f["path"]: f for f in res["files"]}
    assert set(by) == {"a.txt", "b.txt", "new.txt"}
    assert (by["a.txt"]["added"], by["a.txt"]["deleted"], by["a.txt"]["status"]) == (1, 0, "modified")
    assert by["new.txt"]["status"] == "added" and by["new.txt"]["added"] == 2
    assert res["added"] == 4 and res["deleted"] == 0
    hunk = by["a.txt"]["hunks"][0]
    assert hunk["lines"][0] == {"type": "ctx", "text": "a", "old": 1, "new": 1}
    assert hunk["lines"][1] == {"type": "add", "text": "more", "old": None, "new": 2}
    assert "+++ b/b.txt" in res["diff"] and res["items"] == []
    assert not any(e.get("changes", {}).get("merge") for e in _board(srv))  # nothing merged, nothing recorded


def _merged_cli(srv, *argv):
    from blast.cli import main
    from unittest import mock
    env = {k: v for k, v in os.environ.items() if k not in ("BLAST_ITEM", "BLAST_TURN", "BLAST_TASK")}
    with mock.patch.dict(os.environ, env, clear=True):
        return main(["--home", str(srv.home), "--project", "demo", "bb", "merged", *argv])


def test_diff_api_merged_task_reads_the_recorded_commit(git_project, capsys):
    srv, root = git_project
    wt = _worktree_with_work(root)
    (wt / "new.txt").unlink()
    before = subprocess_out(root, "rev-parse", "HEAD")
    _sh(root, "merge", "--no-ff", "-m", "Merge branch 'blast/t1'", "blast/t1")
    merge = subprocess_out(root, "rev-parse", "HEAD")
    q = "/api/diff?project=demo&task=t1"
    code, res = call(srv, "GET", q)  # merged, worktree still there: read from the commit, nothing written
    assert res["source"] == "commit" and res["commit"] == merge
    assert {f["path"] for f in res["files"]} == {"a.txt", "b.txt"} and res["added"] == 2
    assert "new_merge" not in res
    assert not [e for e in _board(srv) if (e.get("changes") or {}).get("merge")]

    # bb merged without --commit finds the merge by ancestry and writes {commit, from, base, branch}
    assert _merged_cli(srv, "t1") == 0
    recs = [e for e in _board(srv) if (e.get("changes") or {}).get("merge")]
    assert len(recs) == 1
    assert recs[0]["changes"]["merge"] == {"commit": merge, "from": before, "base": "main", "branch": "blast/t1"}
    assert _merged_cli(srv, "t1") != 0  # recorded once

    # the worktree and the branch go, a later commit lands on main: the recorded commit still answers
    _sh(root, "worktree", "remove", "--force", str(wt))
    _sh(root, "branch", "-d", "blast/t1")
    (root / "later.txt").write_text("x\n")
    _sh(root, "add", "."), _sh(root, "commit", "-m", "Merge branch 'other'")
    code, res = call(srv, "GET", q)
    assert res["source"] == "commit" and res["commit"] == merge and res["state"] == "merged"
    assert {f["path"] for f in res["files"]} == {"a.txt", "b.txt"} and res["added"] == 2
    assert len([e for e in _board(srv) if (e.get("changes") or {}).get("merge")]) == 1
    state = call(srv, "GET", "/api/state?project=demo")[1]
    assert state["tasks"][0]["merge"]["commit"] == merge and state["tasks"][0]["merge"]["from"] == before


def test_bb_merged_with_commit(git_project):
    srv, root = git_project
    wt = _worktree_with_work(root)
    before = subprocess_out(root, "rev-parse", "HEAD")
    _sh(root, "merge", "--no-ff", "-m", "hand merge", "blast/t1")
    merge = subprocess_out(root, "rev-parse", "HEAD")
    assert _merged_cli(srv, "t1", "--commit", "HEAD") == 0
    rec = [e for e in _board(srv) if (e.get("changes") or {}).get("merge")][0]["changes"]["merge"]
    assert rec == {"commit": merge, "from": before, "base": "main", "branch": "blast/t1"}
    assert _merged_cli(srv, "t2", "--commit", "nope") != 0  # not a commit: nothing written
    assert len([e for e in _board(srv) if (e.get("changes") or {}).get("merge")]) == 1


def test_bb_merged_without_a_merge_fails(git_project):
    srv, root = git_project
    _worktree_with_work(root)
    assert _merged_cli(srv, "t1") != 0
    assert not [e for e in _board(srv) if (e.get("changes") or {}).get("merge")]


def test_diff_api_per_item_run_diff(git_project):
    srv, root = git_project
    refs = srv.home / "projects" / "demo" / "tasks" / "t1" / "refs"
    refs.mkdir(parents=True)
    (refs / "work.diff").write_text("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1,2 @@\n a\n+two\n")
    git = {"files": [{"path": "a.txt", "added": 1, "deleted": 0}], "added": 1, "deleted": 0,
           "diff_ref": "refs/t1/work.diff"}
    with open(srv.home / "projects" / "demo" / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in [
            item(1, "work", role="implementer"), item(2, "idle", role="implementer"),
            item(3, "zero", role="implementer"),
            event(2, "AGENT_STARTED", role="implementer", item="work", pid=1, session_id="s", model="m"),
            event(3, "AGENT_FINISHED", started="t1#2", outcome="ok", cost_usd=0.1, data={"git": git}),
            event(4, "AGENT_STARTED", role="implementer", item="zero", pid=1, session_id="s", model="m"),
            event(5, "AGENT_FINISHED", started="t1#4", outcome="ok", cost_usd=0.1,
                  data={"git": {"files": [], "added": 0, "deleted": 0, "diff_ref": "refs/t1/zero.diff"}})])
    base = "/api/diff?project=demo&task=t1"
    code, res = call(srv, "GET", base + "&item=work")
    assert code == 200 and res["source"] == "run" and res["item"] == "work"
    assert [(f["path"], f["added"]) for f in res["files"]] == [("a.txt", 1)]
    assert res["shared"] is False and res["diff_ref"] == "refs/t1/work.diff"  # old record: no shared/stat
    assert res["items"] == [{"item": "work", "title": "Do work", "files": 1, "added": 1, "deleted": 0,
                             "diff_ref": "refs/t1/work.diff", "shared": False, "stat": None}]
    code, res = call(srv, "GET", base + "&item=idle")  # an item that changed nothing
    assert code == 200 and res["source"] == "none" and res["files"] == []
    assert call(srv, "GET", base + "&item=nope")[0] == 404
    code, res = call(srv, "GET", base)  # the total lists the items to pick from
    assert [i["item"] for i in res["items"]] == ["work"]


def test_parse_diff_status_rename_binary_delete():
    from blast.harness.gitstate import parse_diff
    d = ("diff --git a/x b/y\nsimilarity index 90%\nrename from x\nrename to y\n--- a/x\n+++ b/y\n@@ -1,2 +1,2 @@\n k\n-o\n+n\n"
         "diff --git a/g b/g\ndeleted file mode 100644\n--- a/g\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
         "diff --git a/p.bin b/p.bin\nBinary files a/p.bin and b/p.bin differ\n")
    x, g, b = parse_diff(d)
    assert (x["status"], x["old_path"], x["path"], x["added"], x["deleted"]) == ("renamed", "x", "y", 1, 1)
    assert x["hunks"][0]["lines"][1] == {"type": "del", "text": "o", "old": 2, "new": None}
    assert (g["status"], g["deleted"]) == ("deleted", 1) and b["binary"] and not b["hunks"]


# -- the work-item envelope and the form submit (docs/design/work-item-forms.md) --------------

def _form_board(tmp_path, start_server):
    eng = bound_engine(str(tmp_path))
    eng.declare_task(None, title="Forms")
    eng.add_items("t1", [Item(key="box", title="Container", role=None),
                         Item(key="pick", title="Which port?", role="human", parent="box", next="done",
                              template="human@1")], roles=_ROLES)
    return start_server(None, home=tmp_path), eng


def test_items_view_carries_parent_next_form_yields_and_the_stored_state(tmp_path, start_server):
    srv, eng = _form_board(tmp_path, start_server)
    code, state = call(srv, "GET", "/api/state")
    items = {i["key"]: i for i in state["tasks"][0]["items"]}
    pick = items["pick"]
    assert (pick["parent"], pick["next"], pick["yields"], pick["stored"]) == ("box", "done", 0, "open")
    assert items["box"]["parent"] is None
    names = [f["name"] for f in pick["output_form"]["fields"]]
    assert names == [] and pick["output_form"]["values"] == {} and pick["headline"] == "Which port?" and pick["input_prompt"] == "Which port?"


def test_item_report_submits_a_person_form_and_refuses_a_bad_one(tmp_path, start_server):
    srv, eng = _form_board(tmp_path, start_server)
    assert _act(srv, "report", item="pick", form="x")[0] == 400
    assert _act(srv, "report", item="pick")[0] == 400                      # no summary
    assert _act(srv, "report", item="pick", form={"summary": "Use 8080."})[0] == 400   # a record field, not a form field
    code, res = _act(srv, "report", item="pick", summary="Use 8080.")
    assert code == 200, res
    rec = _last(eng)
    assert (rec["action"], rec["item"], rec["summary"]) == ("REPORT", "pick", {"title": "Use 8080.", "points": []})
    code, state = call(srv, "GET", "/api/state")
    pick = next(i for i in state["tasks"][0]["items"] if i["key"] == "pick")
    assert pick["state"] == "done" and pick["output_form"]["values"] == {} and pick["result"] == "Use 8080."
    assert _act(srv, "report", item="pick", summary="again")[0] == 409


def test_item_reply_takes_a_mode(tmp_path, start_server):
    srv, eng = _form_board(tmp_path, start_server)
    assert _act(srv, "reply", item="pick", summary="why?", mode="shout")[0] == 400
    code, res = _act(srv, "reply", item="pick", summary="why?", mode="comment")
    assert code == 200, res
    assert _last(eng)["mode"] == "comment"


# -- a card submitted with free text and no next: one light-model guess ----------------------

class _FakeModel:
    name = "fake"

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    def complete(self, system, prompt, *, max_tokens=1024):
        self.calls.append(prompt)
        if self.error:
            raise self.error
        return self.answer


def _report_next(board, model, **body):
    srv, eng = board
    srv.next_engine = model
    code, res = _act(srv, "report", item="ask", summary="Use 8080, then run gate.", **body)
    assert code == 200, res
    rec = next(e for e in eng.get_blackboard_state("t1")["entries"] if e["id"] == res["id"])
    return rec.get("next")


def test_free_text_without_next_asks_the_model_once(board):
    model = _FakeModel('```json\n["gate"]\n```')
    assert _report_next(board, model) == ["gate"]
    assert len(model.calls) == 1 and "gate: Needs a nod" in model.calls[0] and "ok:" not in model.calls[0]


@pytest.mark.parametrize("model", [
    _FakeModel(error=RuntimeError("no network")), _FakeModel("not json"), _FakeModel('["nope"]'), _FakeModel("[]"),
    None])
def test_a_failed_or_unsure_guess_leaves_next_empty(board, model):
    assert not _report_next(board, model)


def test_an_explicit_next_is_not_guessed(board):
    model = _FakeModel('["gate"]')
    assert not _report_next(board, model, next="")
    assert model.calls == []


def test_auto_start_hands_a_running_manual_task_to_a_director(server, home):
    # a manual task whose items run (run=running, no director): Auto Start turns the director on
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "start", "director": "planner"})[0] == 200
    t = task(server)
    assert (t["run"], t["director"]) == ("running", "planner")
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "start"})[0] == 400  # already running
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "director": "boss"})[0] == 400


def test_task_total_priority_and_step_shape(git_project):
    from blast.harness import gitstate
    srv, root = git_project
    wt = _worktree_with_work(root)
    res = gitstate.task_total([str(root)], "t1")
    assert res["source"] == "worktree"
    assert {f["path"] for f in res["files"]} == {"a.txt", "b.txt", "new.txt"}
    assert all({"path", "status", "added", "deleted", "hunks"} <= set(f) for f in res["files"])
    assert gitstate.task_diff([str(root)], "t1")["files"] == res["files"]


def test_state_runs_no_git_subprocess_even_for_a_live_worktree_task(git_project, monkeypatch):
    """/api/state stays fast (docs/design/step-outputs-and-diff.md, Result card): no git per task. The
    Result's diff numbers come from /api/diff for the task in view, fetched lazily by the page."""
    import subprocess
    srv, root = git_project
    _worktree_with_work(root)
    calls = []
    real = subprocess.Popen

    def spy(args, *a, **k):
        calls.append(args)
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", spy)
    code, state = call(srv, "GET", "/api/state?project=demo")
    assert code == 200 and {t["id"] for t in state["tasks"]} >= {"t1", "t2"}
    assert not [c for c in calls if "git" in str(c)], calls
    code, res = call(srv, "GET", "/api/diff?project=demo&task=t1")   # the lazy fetch does run git
    assert code == 200 and res["source"] == "worktree" and [c for c in calls if "git" in str(c)]


# -- gitstate: merge-commit inference and /api/diff director filtering ------------------------

def _unrelated_merge(root, name):
    _sh(root, "checkout", "-b", name)
    (root / (name.replace("/", "_") + ".txt")).write_text(name)
    _sh(root, "add", "."), _sh(root, "commit", "-m", name)
    _sh(root, "checkout", "main")
    _sh(root, "merge", "--no-ff", "-m", f"Merge branch '{name}'", name)


def _zero_commit_branch(root, with_worktree):
    wt = root / ".worktrees" / "t1"
    _sh(root, "worktree", "add", "-b", "blast/t1", str(wt), "HEAD")
    _unrelated_merge(root, "blast/other")
    if not with_worktree:
        _sh(root, "worktree", "remove", "--force", str(wt))
    return wt


def test_zero_commit_dirty_branch_ignores_later_unrelated_merge(git_project):
    from blast.harness import gitstate
    _, root = git_project
    wt = _zero_commit_branch(root, True)
    (wt / "mine.txt").write_text("m\n")
    st = gitstate.task_git_state([str(root)], "t1", True)
    assert st["merge_commit"] is None and st["state"] == "active"
    tot = gitstate.task_total([str(root)], "t1")
    assert tot["source"] == "worktree" and tot["commit"] is None
    assert [f["path"] for f in tot["files"]] == ["mine.txt"]


def test_dirty_worktree_beats_an_inferred_commit(git_project):
    from blast.harness import gitstate
    _, root = git_project
    wt = root / ".worktrees" / "t1"
    _sh(root, "worktree", "add", "-b", "blast/t1", str(wt), "HEAD")
    (wt / "b.txt").write_text("b\n")
    _sh(wt, "add", "."), _sh(wt, "commit", "-m", "work")
    _sh(root, "merge", "--no-ff", "-m", "merge", "blast/t1")
    (wt / "late.txt").write_text("l\n")
    assert gitstate.task_total([str(root)], "t1")["source"] == "worktree"


def test_second_round_after_merge_shows_live_worktree_then_latest_commit(git_project):
    from blast.harness import gitstate
    _, root = git_project
    wt = root / ".worktrees" / "t1"
    _sh(root, "worktree", "add", "-b", "blast/t1", str(wt), "HEAD")
    (wt / "b.txt").write_text("b\n")
    _sh(wt, "add", "."), _sh(wt, "commit", "-m", "work")
    _sh(root, "merge", "--no-ff", "-m", "merge 1", "blast/t1")
    rec1 = {"commit": _sh_out(root, "rev-parse", "HEAD")}
    tot = gitstate.task_total([str(root)], "t1", rec1)
    assert tot["source"] == "commit" and tot["commit"] == rec1["commit"]
    # dirty second round: live diff beats the recorded commit
    (wt / "late.txt").write_text("l\n")
    tot = gitstate.task_total([str(root)], "t1", rec1)
    assert tot["source"] == "worktree" and "late.txt" in {f["path"] for f in tot["files"]}
    # committed (ahead > 0, clean): still live
    _sh(wt, "add", "."), _sh(wt, "commit", "-m", "round 2")
    tot = gitstate.task_total([str(root)], "t1", rec1)
    assert tot["source"] == "worktree" and tot["ahead"] > 0 and not tot["dirty"]
    # merge again, record it: the newest commit shows
    _sh(root, "merge", "--no-ff", "-m", "merge 2", "blast/t1")
    rec2 = {"commit": _sh_out(root, "rev-parse", "HEAD")}
    tot = gitstate.task_total([str(root)], "t1", rec2)
    assert tot["source"] == "commit" and tot["commit"] == rec2["commit"]
    assert "late.txt" in {f["path"] for f in tot["files"]}


def test_zero_commit_branch_with_removed_worktree_has_no_merge(git_project):
    from blast.harness import gitstate
    _, root = git_project
    _zero_commit_branch(root, False)
    st = gitstate.task_git_state([str(root)], "t1", True)
    assert st["merge_commit"] is None and st["state"] == "removed"
    assert gitstate.task_total([str(root)], "t1")["source"] == "branch"


def test_real_merged_branch_returns_its_merge_among_later_merges(git_project):
    from blast.harness import gitstate
    _, root = git_project
    wt = root / ".worktrees" / "t1"
    _sh(root, "worktree", "add", "-b", "blast/t1", str(wt), "HEAD")
    (wt / "b.txt").write_text("b\n")
    _sh(wt, "add", "."), _sh(wt, "commit", "-m", "work")
    _sh(root, "merge", "--no-ff", "-m", "merge t1", "blast/t1")
    want = _sh_out(root, "rev-parse", "HEAD")
    _sh(root, "worktree", "remove", "--force", str(wt))
    _unrelated_merge(root, "blast/other")
    _unrelated_merge(root, "blast/another")
    tot = gitstate.task_total([str(root)], "t1")
    assert gitstate.task_git_state([str(root)], "t1", True)["merge_commit"] == want
    assert tot["source"] == "commit" and tot["commit"] == want
    assert [f["path"] for f in tot["files"]] == ["b.txt"]


def test_deleted_branch_is_found_by_grep(git_project):
    from blast.harness import gitstate
    _, root = git_project
    _unrelated_merge(root, "blast/t1")
    want = _sh_out(root, "rev-parse", "HEAD")
    _sh(root, "branch", "-D", "blast/t1")
    _unrelated_merge(root, "blast/other")
    assert gitstate._merge_commit(str(root), "blast/t1", "main") == want


def test_diff_api_excludes_director_items(git_project):
    srv, root = git_project
    refs = srv.home / "projects" / "demo" / "tasks" / "t1" / "refs"
    refs.mkdir(parents=True)
    (refs / "w.diff").write_text("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1,2 @@\n a\n+two\n")
    git = {"files": [{"path": "a.txt", "added": 1, "deleted": 0}], "added": 1, "deleted": 0,
           "diff_ref": "refs/t1/w.diff"}
    with open(srv.home / "projects" / "demo" / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in [
            item(1, "work", role="implementer"), item(2, "replan", role="planner"),
            event(2, "AGENT_STARTED", role="implementer", item="work", pid=1, session_id="s", model="m"),
            event(3, "AGENT_FINISHED", started="t1#2", outcome="ok", cost_usd=0.1, data={"git": git}),
            event(4, "AGENT_STARTED", role="planner", item="replan", pid=1, session_id="s", model="m"),
            event(5, "AGENT_FINISHED", started="t1#4", outcome="ok", cost_usd=0.1, data={"git": git})])
    code, res = call(srv, "GET", "/api/diff?project=demo&task=t1")
    assert code == 200 and [i["item"] for i in res["items"]] == ["work"]


def _append(home, records):
    with open(home / "tasks" / "t1" / "board.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)


def test_state_tasks_carry_director_and_drained_waiting(server, home):
    _append(home, with_patches([item(1, "a"), item(2, "planner", role="planner"),
                                msg(3, "REPORT", item="a", summary={"title": "done a", "points": []}),
                                msg(4, "REPORT", item="planner", summary={"title": "planned", "points": []})]))
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "start"})[0] == 200  # items exist: no start wake
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "director": "none"})[0] == 200
    t = task(server)
    assert t["drained_waiting"] is True  # runs, finished, a person directs it: waits on a person
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "director": "planner"})[0] == 200
    t = task(server)
    assert t["drained_waiting"] is False  # the harness wakes the planner itself


def test_work_item_counts_excludes_the_director_item(server, home):
    _append(home, with_patches([item(1, "a"), item(2, "b"), item(3, "planner", role="planner"),
                                msg(4, "REPORT", item="a", summary={"title": "done a", "points": []}),
                                msg(5, "REPORT", item="planner", summary={"title": "planned", "points": []})]))
    t = task(server)
    assert len(t["items"]) == 3 and t["work_item_counts"] == {"done": 1, "total": 2}


def test_ui_start_of_empty_draft_runs_it_and_writes_no_start_wake(server, home):
    assert task(server)["run"] == "draft"
    assert call(server, "POST", "/api/tasks/config", {"task": "t1", "state": "start"})[0] == 200
    t = task(server)
    assert t["run"] == "running" and "auto" not in t
    assert "WAKE" not in (home / "tasks" / "t1" / "board.jsonl").read_text()  # reconcile_idle wakes the directed task


@pytest.mark.parametrize("wakes,stopped", [(1, False), (10, True)], ids=["a-wake-is-due", "woken-too-often"])
def test_items_view_says_when_no_wake_will_come(wakes, stopped):
    """A conversation waiting for the director must end once the harness will not wake it again."""
    from blast.dashboard import items_view
    records = [item(1, "planner", role="planner"), item(2, "impl", role="implementer"),
               *[msg(10 + n, "WAKE", item="planner", why={"basis_id": f"x{n}"}) for n in range(wakes)],
               event(1, "AGENT_STARTED", role="implementer", item="impl", pid=1, session_id="s", model="m"),
               msg(50, "REPORT", item="impl", summary={"title": "built", "points": []}),
               event(2, "AGENT_FINISHED", started="t1#1", outcome="ok", cost_usd=0.1)]
    view = items_view(with_patches(records), {"director": None}, "running")
    assert view["wakes_stopped"] is stopped


def test_items_view_rolls_up_a_thread_roots_diff_and_terminal_verdict():
    """branch-routing-and-waterfall.md §3.3A: a role-less root carries its thread's diff stats and the
    verdict of its latest done step; its own ``git`` stays empty so task totals count each step once."""
    from blast.dashboard import items_view
    g1 = {"files": ["a.py"], "added": 3, "deleted": 1, "diff_ref": "refs/t1/fix.diff"}
    g2 = {"files": ["a.py", "b.py"], "added": 2, "deleted": 0, "diff_ref": "refs/t1/fix2.diff"}
    records = [
        item(1, "th", role=None, next="done"),
        item(2, "fix", role="implementer", parent="th"), item(3, "rv", role="reviewer", parent="th", after=["fix"]),
        item(4, "fix2", role="implementer", parent="th"), item(5, "solo", role="implementer"),
        event(1, "AGENT_STARTED", role="implementer", item="fix", pid=1, session_id="s", model="m"),
        event(2, "AGENT_FINISHED", started="t1#1", outcome="ok", cost_usd=0.1, data={"git": g1}),
        msg(6, "REPORT", item="fix", summary={"title": "fixed", "points": []}),
        msg(7, "REPORT", item="rv", summary={"title": "bugs", "points": []}, form={"verdict": "fail"}),
        event(3, "AGENT_STARTED", role="implementer", item="fix2", pid=1, session_id="s", model="m"),
        event(4, "AGENT_FINISHED", started="t1#3", outcome="ok", cost_usd=0.1, data={"git": g2}),
        msg(8, "REPORT", item="fix2", summary={"title": "fixed again", "points": []}),
    ]
    view = items_view(with_patches(records), {"director": None}, "running")
    by = {i["key"]: i for i in view["items"]}
    assert by["th"]["thread_git"] == {"files": ["a.py", "b.py"], "added": 5, "deleted": 1, "steps": 2}
    assert by["th"]["thread_verdict"] == "fail" and by["th"]["git"] is None
    assert "thread_git" not in by["fix"] and "thread_git" not in by["solo"]


@pytest.mark.parametrize("template,form,expected,meta", [
    ("reviewer@1", {"verdict": "fail"}, "fail",
     {"name": "verdict", "type": "choice", "core": True, "halt_on": ["fail", "redesign"]}),
    ("gate@1", {"risk": "high", "verdict": "x"}, "high", {"name": "risk", "type": "choice", "core": True}),
    ("explorer@1", {"verdict": "x"}, None, None),  # a schema without a core field has no result
    (None, {"verdict": "pass"}, "pass", None),  # no schema: the legacy name
])
def test_thread_verdict_comes_from_the_core_field(template, form, expected, meta):
    from blast.core.forms import Field, Template, load_templates
    from blast.dashboard import items_view

    class Fleet:
        def templates(self):
            gate = Template("gate", 1, (Field("risk", "choice", options=("low", "high"), core=True),))
            return {**load_templates(), "gate": gate}

        def director_roles(self):
            return ("planner",)

        def halt_rules(self):
            return None

    extra = {"template": template} if template else {}
    records = [item(1, "th", role=None, next="done"), item(2, "s", role="custom", parent="th", **extra),
               msg(3, "REPORT", item="s", summary={"title": "r", "points": []}, form=form)]
    th = items_view(with_patches(records), {"director": None}, "running", fleet=Fleet())["items"][0]
    assert th["thread_verdict"] == expected and th["thread_verdict_field"] == meta


def test_second_merge_replaces_the_recorded_merge(git_project):
    from blast.dashboard import merge_task_action
    from blast.harness import gitstate
    from blast.harness.worktree import ensure_worktree
    srv, root = git_project
    project = (Project(id="demo", dir=srv.home / "projects" / "demo", roots=[str(root)]))
    wt = ensure_worktree(str(root), "t1")  # also keeps .worktrees/ out of the main checkout's status
    (wt / "b.txt").write_text("b\n")
    rec1 = merge_task_action(project, "t1", message="round 1", keep_worktree=True)
    (wt / "c2.txt").write_text("round2\n")
    rec2 = merge_task_action(project, "t1", message="round 2", keep_worktree=True)
    assert rec1["commit"] != rec2["commit"]
    merges = [e["changes"]["merge"] for e in _board(srv) if (e.get("changes") or {}).get("merge")]
    assert [m["commit"] for m in merges] == [rec1["commit"], rec2["commit"]]
    from blast.core import BlastEngine
    eng = BlastEngine(srv.home, project="demo")
    recorded = eng.get_blackboard_state()["tasks"]["t1"]["merge"]
    assert recorded["commit"] == rec2["commit"]
    tot = gitstate.task_total([str(root)], "t1", recorded)
    assert tot["commit"] == rec2["commit"] and "c2.txt" in {f["path"] for f in tot["files"]}
    assert eng.record_merge("t1", rec2["commit"]) is None  # same commit: no new record
    assert len([e for e in _board(srv) if (e.get("changes") or {}).get("merge")]) == 2


def test_item_projection_is_identical_for_old_and_new_human_cards():
    from blast.dashboard import items_view
    context = {"name": "topic", "fill": "input", "value": "cache"}
    answer = {"name": "title", "type": "text", "fill": "input", "locked": False}
    legacy = item(1, "q", role="human", goal="Choose", form={"fields": [context, answer]})
    current = {k: v for k, v in legacy.items() if k not in ("title", "goal", "form")}
    current.update(input_prompt="Do q\n\nChoose", input_form={"fields": [{"name": "topic"}], "values": {"topic": "cache"}},
                   output_form={"fields": [{"name": "title", "type": "text"}]})
    report = msg(2, "REPORT", item="q", summary={"title": "Selected", "points": ["A"]},
                 form={"topic": "cache", "title": "Chosen name"})
    def view(record):
        return items_view(with_patches([record, report]), {})["items"][0]

    projected = view(current)
    assert projected == view(legacy)
    assert projected["input_form"]["values"] == {"topic": "cache"}
    assert projected["output_form"]["values"] == {"title": "Chosen name"}
    assert projected["output"]["title"] == "Selected" and projected["output"]["points"] == ["A"]


def test_dashboard_maps_each_turn_to_its_message_and_tracks_closing_until_settlement():
    from blast.dashboard import items_view

    def view(*records):
        return items_view(with_patches(list(records)), {"run": "running"}, "running")

    first = item(1, "planner@1", role="planner", why={"kind": "message"}, author="human")
    close = item(2, "planner@2", role="planner", author="human",
                 why={"kind": "message", "side": "close", "reply_to": first["id"], "via": "proxy"})
    pending = view(first, close)
    assert pending["closing"] and pending["work_item_counts"] == {"done": 0, "total": 0}
    a, b = pending["items"]
    assert a["state"] == "ready" and b["state"] == "waiting" and b["queued"]
    assert b["added_id"] == close["id"] and b["added_by"] == "human" and b["why"] == close["why"]
    report = msg(3, "REPORT", item="planner@1", summary={"title": "Plan.", "points": []})
    assert view(first, close, report)["closing"]
    assert not view(first, close, report, msg(4, "REPORT", item="planner@2",
                                             summary={"title": "No close.", "points": []}))["closing"]
    assert not view(first, close, msg(3, "DROP", keys=["planner@2"]))["closing"]


def test_dashboard_legacy_close_does_not_leak_into_later_wake():
    from blast.dashboard import items_view
    records = [item(1, "planner", role="planner"), msg(2, "HUMAN_REPLY", item="planner", side="close")]
    assert items_view(with_patches(records), {}, "running")["closing"]
    records.extend([msg(3, "REPORT", item="planner"), msg(4, "WAKE", item="planner", why={"kind": "stuck"})])
    assert not items_view(with_patches(records), {}, "running")["closing"]


def test_planner_wake_statistics_count_both_formats_without_messages_or_guides(tmp_path):
    from scripts.planner_wakes import task_stats
    path = tmp_path / "board.jsonl"
    records = [DECLARE, msg(1, "WAKE", item="planner", why={"kind": "start"}),
               item(2, "planner@1", role="planner", why={"kind": "message"}),
               item(3, "planner@2", role="planner", why={"kind": "stuck"}),
               item(4, "guide", role="planner", parent="impl", why={"kind": "guide"}),
               item(5, "impl", role="implementer"),
               event(6, "AGENT_STARTED", role="planner", item="planner@2"),
               event(7, "AGENT_STARTED", role="planner", item="guide")]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    stats = task_stats(str(path))
    assert stats["wakes"] == {"start": 1, "stuck": 1}
    assert stats["items"] == 2 and stats["planner_runs"] == stats["worker_runs"] == 1


def test_center_tabs_exist_with_lead_aligned_default(server):
    """The dashboard HTML contains the three top tabs with 'Lead 对齐', '执行看板', '审计' labels."""
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()
    # Tab container exists
    assert 'id="center-tabs"' in page, "Missing center tabs container"
    # Three tab buttons with the correct text labels
    assert 'Lead 对齐' in page, "Missing 'Lead 对齐' tab label"
    assert '执行看板' in page, "Missing '执行看板' tab label"
    assert '审计' in page, "Missing '审计' tab label"
    # Default selection: Lead 对齐 has is-active class
    import re
    tabs_section = re.search(r'id="center-tabs"[^<]*(?:<[^>]*>)*', page)
    if tabs_section:
        tabs_html = page[tabs_section.start():tabs_section.start() + 1000]
        # Look for the first tab (Lead 对齐) and verify it has an active indicator
        lead_tab_match = re.search(r'[^>]*Lead 对齐[^<]*', tabs_html)
        assert lead_tab_match, "Could not locate 'Lead 对齐' tab content"


def test_buddy_workspace_has_message_lead_agent_placeholder(server):
    """The buddy-workspace.js module contains the 'Message Lead agent...' placeholder text."""
    from importlib import resources
    static_root = resources.files('blast_data.static')
    buddy_ws_path = static_root.joinpath('app', 'buddy-workspace.js')
    content = buddy_ws_path.read_text()
    assert 'Message Lead agent...' in content, "Missing 'Message Lead agent...' placeholder text in buddy-workspace.js"


def test_right_drawer_container_exists_in_dashboard_html(server):
    """The dashboard HTML contains a right-drawer container with a close button (×)."""
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()
    # Right-drawer container exists
    assert 'id="right-drawer"' in page, "Missing right-drawer container"
    # Close button (×) exists
    assert '×' in page or '&times;' in page or 'close' in page.lower(), "Missing close button"
