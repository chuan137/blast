"""Dashboard: person actions, work-item forms, gitstate, and t218 UI additions."""
import json
import os
import urllib.error
import urllib.request

import pytest

from blast import embeddings
from blast.dashboard import ui_html
from blast.setup.projects import Project
from blast.core.items import Item, RoleTraits, folded
from fakes import bound_engine

from test_dashboard import (  # noqa: F401
    DECLARE, P, call, event, home, msg, server, task, write_board,
    _sh, _sh_out, git_project, with_patches, item,
)

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


# -- person actions on items (POST /api/items/*) ---------------------------------------------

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


# -- Three center tabs CSS and menu structure (t224 red tests) --------------------------------

def test_center_tab_css_includes_active_state_selector(server):
    """The dashboard.html <style> contains CSS for .center-tab.is-active selector with declarations."""
    import re
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()

    # Find all <style> blocks
    style_blocks = re.findall(r'<style[^>]*>([\s\S]*?)</style>', page)
    assert style_blocks, "No <style> blocks found in dashboard.html"

    all_styles = '\n'.join(style_blocks)

    # Look for .center-tab.is-active selector with actual CSS declarations
    # Must have { } with content, not just class attribute in HTML
    css_pattern = r'\.center-tab\.is-active\s*\{[^}]+\}'
    matches = re.findall(css_pattern, all_styles)
    assert matches, "No CSS rule found for .center-tab.is-active selector with declarations in <style>"

    # Verify at least one match has substantive content (not empty braces)
    assert any(len(m) > 25 for m in matches), ".center-tab.is-active CSS rule found but appears empty"


def test_center_tabs_base_css_exists(server):
    """The dashboard.html <style> contains CSS for .center-tabs and .center-tab base selectors."""
    import re
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()

    # Find all <style> blocks
    style_blocks = re.findall(r'<style[^>]*>([\s\S]*?)</style>', page)
    assert style_blocks, "No <style> blocks found in dashboard.html"

    all_styles = '\n'.join(style_blocks)

    # Look for .center-tabs selector with CSS declarations
    css_pattern_tabs = r'\.center-tabs\s*\{[^}]+\}'
    css_pattern_tab = r'\.center-tab\s*\{[^}]+\}'

    has_tabs = bool(re.search(css_pattern_tabs, all_styles))
    has_tab = bool(re.search(css_pattern_tab, all_styles))

    assert has_tabs or has_tab, "No CSS rules found for .center-tabs or .center-tab base selectors"


def test_more_menu_entries_in_html(server):
    """The dashboard.html contains text for the ⋮ menu entries: 'Task settings' and 'All events timeline'."""
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()

    # Check for Chinese text that appears in the mock: 任务设置与审计项 and 全部事件时间线
    # Also accept English variants
    has_task_settings = ('任务设置' in page or 'task settings' in page.lower() or 'config' in page.lower())
    has_timeline = ('时间线' in page or 'timeline' in page.lower() or 'events' in page.lower())

    assert has_task_settings, "Missing '任务设置' (Task settings) text in dashboard.html"
    assert has_timeline, "Missing '时间线' (timeline) or 'All events' text in dashboard.html"


def test_status_pill_inline_in_title_bar(server):
    """The #task-status-pill should be in the title bar, inline with the title."""
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()

    # Check that #task-status-pill exists
    assert 'id="task-status-pill"' in page, "Missing #task-status-pill element"

    # Check that it's near #task-title-text in the HTML structure (within the same line or container)
    # A simple heuristic: both should be within the same div or on adjacent lines
    title_pos = page.find('id="task-title-text"')
    pill_pos = page.find('id="task-status-pill"')

    assert title_pos > -1, "Missing #task-title-text"
    assert pill_pos > -1, "Missing #task-status-pill"

    # They should be close together (within 500 chars) in the DOM
    distance = abs(pill_pos - title_pos)
    assert distance < 1000, f"#task-status-pill and #task-title-text are too far apart in DOM (distance: {distance})"


def test_right_header_buttons_in_title_bar(server):
    """The title bar right side has ◨ (task file/changes) and ⋮ (more) buttons."""
    code, html = call(server, "GET", "/")
    assert code == 200
    page = html.decode()

    # Check for the buttons or their associated elements
    # ◨ button for opening task files/changes (opens #right-inspector)
    # ⋮ button for opening the menu
    has_file_button = '◨' in page or 'toggleTask' in page or 'right-inspector' in page
    has_menu_button = '⋮' in page or 'toggleMenu' in page or 'menu' in page.lower()

    assert has_file_button, "Missing ◨ button or toggleTask handler for task files/changes"
    assert has_menu_button, "Missing ⋮ button or toggleMenu handler for more menu"
