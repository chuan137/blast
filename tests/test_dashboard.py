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
