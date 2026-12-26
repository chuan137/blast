"""Report checkpoints in real linked Git worktrees. No model or remote."""
import json
import shutil
import subprocess

import pytest

from blast.core import gittree
from blast.core.items import Item, ItemRejected, item_state, items_of
from blast.core.items.view import item_work
from blast.setup.projects import init_project
from blast.harness.worktree import ensure_worktree
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, text=True, capture_output=True).stdout.strip()


@pytest.fixture(scope="session")
def base_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("base")
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "commit.gpgsign", "false")
    (root / "a").write_text("original")
    git(root, "add", "a")
    git(root, "commit", "-qm", "base")
    return root


@pytest.fixture
def checkout(tmp_path, base_repo):
    # Copy before creating worktrees, whose metadata holds absolute paths.
    root = shutil.copytree(base_repo, tmp_path / "repo")
    init_project(tmp_path, TEST_PROJECT, roots=[str(root)])
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task("t1", title="Change a", auto=True, worktree=True)
    wt = ensure_worktree(str(root), "t1")
    return eng, root, wt


def add(e, **fields):
    e.add_items("t1", [Item("impl", "Change a", "implementer", form=fields or None)], roles=e.fleet().role_traits())


def start(e, wt, key="impl", role="implementer"):
    return e.start_run("t1", role, lambda *_: {"work": {"kind": "item"}, "base_tree": gittree.tree(str(wt)),
                                               "base_head": gittree.head(str(wt))}, timeout=60, item=key, cwd=str(wt))


def report(e, run, form=None, **kw):
    return e.report_item("t1", run["item"], "Change a\n- with evidence", roles=e.fleet().role_traits(),
                         form=form if form is not None else {"tests": "ok"},
                         agent_run={"run_id": run["id"], "item": run["item"]}, **kw)


def state(e):
    return e.get_blackboard_state("t1")


def finish(e, run):
    e.finish_run("t1", run["id"], "ok", data={"git": {"tree": gittree.tree(run["cwd"]),
                                                     "base_tree": run["base_tree"], "files": ["a"]}})


def test_commit_before_review_then_another_after_rework(checkout, legacy_coding_fleet):
    e, root, wt = checkout
    e.pin_task_fleet("t1", legacy_coding_fleet)
    add(e)
    parent = git(root, "rev-parse", "HEAD")
    for n, verdict in enumerate(["fail", "pass"]):
        run = start(e, wt)
        (wt / "a").write_text(str(n))
        (wt / "new").write_text("new")
        rid = report(e, run, refs=[{"type": "pr", "value": "#12"}])
        sha = git(wt, "rev-parse", "HEAD")
        assert git(wt, "rev-parse", "HEAD^") == parent
        assert git(wt, "rev-parse", f"refs/blast/t1/reports/{rid}") == sha
        assert git(wt, "show", "HEAD:new") == "new"
        assert git(wt, "status", "--porcelain") == ""
        assert git(wt, "log", "-1", "--format=%B") == (
            f"Change a\n- with evidence\n\nBlast-Task: t1\nBlast-Item: impl\nBlast-Report: {rid}")
        finish(e, run)
        t = state(e)
        review = items_of(t["entries"])["impl/review"]
        after = item_work(review, t)["after"][0]
        assert [r["value"] for r in after["refs"] if r["type"] == "commit"] == [sha]
        assert any(r["value"] == "#12" for r in after["refs"])
        rev = start(e, wt, "impl/review", "reviewer")
        report(e, rev, {"verdict": verdict, "findings": "check"})
        finish(e, rev)
        assert git(wt, "rev-parse", "HEAD") == sha
        parent = sha
    assert item_state(state(e), "impl") == "done"
    assert git(root, "show", "HEAD:a") == "original"
    assert git(root, "status", "--porcelain") == ""


def test_tester_and_implementer_get_separate_commits(checkout):
    e, root, wt = checkout
    from tests.test_tester import plan
    plan(e)
    run = start(e, wt, "red", "tester")
    (wt / "test.py").write_text("assert False")
    report(e, run, {"tests": "red", "red_reason": "not implemented", "criteria": "clear"})
    finish(e, run)
    run = start(e, wt)
    (wt / "new").write_text("code")
    report(e, run)
    assert git(wt, "diff", "--name-only", "HEAD^", "HEAD") == "new"
    assert git(wt, "diff", "--name-only", "HEAD^^", "HEAD^") == "test.py"


def test_empty_and_rejected_reports_do_not_commit(checkout):
    e, root, wt = checkout
    add(e)
    run = start(e, wt)
    (wt / "a").write_text("edited")
    with pytest.raises(ItemRejected, match="tests"):
        report(e, run, {})
    path = e.resolve_ref_path("refs/t1/impl.tests.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"tree": run["base_tree"]}))
    with pytest.raises(ItemRejected, match="test evidence"):
        report(e, run, {"tests": "tests: refs/t1/impl.tests.json"})
    (wt / "a").write_text("original")
    report(e, run)
    assert git(wt, "rev-parse", "HEAD") == run["base_head"]
    assert not next(r for r in state(e)["entries"] if r["action"] == "REPORT")["refs"]


def test_append_failure_restores_git_without_losing_edits(checkout, monkeypatch):
    e, root, wt = checkout
    add(e)
    run = start(e, wt)
    (wt / "a").write_text("edited")
    def fail(*args):
        raise OSError("no space")
    with monkeypatch.context() as m:
        m.setattr(e, "_commit_many", fail)
        with pytest.raises(OSError, match="no space"):
            report(e, run)
    assert git(wt, "rev-parse", "HEAD") == run["base_head"]
    assert git(wt, "write-tree") == run["base_tree"]
    assert git(wt, "for-each-ref", "refs/blast/t1/reports") == ""
    assert (wt / "a").read_text() == "edited"
    report(e, run)
    assert git(wt, "rev-list", "--count", "HEAD") == "2"


@pytest.mark.parametrize("case", ["shared", "manual", "wrong-branch", "wrong-path", "dirty", "staged"])
def test_only_owned_changes_in_the_task_worktree(checkout, case):
    e, root, wt = checkout
    if case == "shared":
        e.declare_task("t2", title="Shared", auto=True, worktree=False)
        e.add_items("t2", [Item("edit", "Edit", "implementer")], roles=e.fleet().role_traits())
        e.start_run("t2", "implementer", lambda *_: {"base_tree": gittree.tree(str(root))},
                    timeout=60, cwd=str(root), item="edit")
        (root / "a").write_text("edited")
        e.report_item("t2", "edit", "Done", roles=e.fleet().role_traits(), form={"tests": "ok"})
        assert git(root, "rev-list", "--count", "HEAD") == "1"
        return
    add(e)
    if case == "dirty":
        (wt / "unrelated").write_text("leave me alone")
    if case == "wrong-branch":
        git(wt, "switch", "-c", "other")
    if case == "staged":
        (wt / "a").write_text("staged")
        git(wt, "add", "a")
        (wt / "a").write_text("original")
    if case == "manual":
        (wt / "a").write_text("edited")
        e.report_item("t1", "impl", "Manual", roles=e.fleet().role_traits(), form={"tests": "ok"})
    else:
        run = start(e, root if case == "wrong-path" else wt)
        (wt / "a").write_text("edited")
        with pytest.raises(ItemRejected, match="report commit"):
            report(e, run)
        assert not any(r["action"] == "REPORT" for r in state(e)["entries"])
    assert git(wt, "rev-list", "--count", "HEAD") == "1"
    assert (wt / "a").read_text() == "edited"


def test_fast_forward_preserves_whole_task_diff_and_pins(checkout):
    from blast.harness.gitstate import merge_task, task_total
    e, root, wt = checkout
    roots = [str(root)]
    add(e)
    run = start(e, wt)
    (wt / "a").write_text("first")
    rid = report(e, run)
    finish(e, run)
    e.add_items("t1", [Item("second", "Another change", "implementer")],
                roles=e.fleet().role_traits())
    run = start(e, wt, "second")
    (wt / "b").write_text("second")
    report(e, run)
    finish(e, run)
    before = git(root, "rev-parse", "HEAD")
    rec = merge_task(roots, "t1", True, home=e.root)
    assert rec["from"] == before
    assert {f["path"] for f in task_total(roots, "t1", rec)["files"]} == {"a", "b"}
    assert git(root, "show", f"refs/blast/t1/reports/{rid}:a") == "first"


def test_runner_cli_report_snapshots_the_reported_tree(checkout):
    import os
    import sys
    from blast.agents.runner import RoleSpec, RunAssignment, run
    e, root, wt = checkout
    add(e)
    script = """
import json, sys
from pathlib import Path
from blast.cli import main
Path('a').write_text('accepted')
from contextlib import redirect_stdout
with redirect_stdout(sys.stderr):
    code = main(['bb', 'report', '--summary', 'Recorded the new contents', '--field', 'tests=ok', '--field', 'output_lang=en'])
if code:
    sys.exit(code)
Path('a').write_text('later edit')
print(json.dumps({'session_id': 'test', 'total_cost_usd': 0.01}))
"""
    spec = RoleSpec(name="implementer", author="test", writes=True,
                    command=lambda ctx: [sys.executable, "-c", script],
                    env=lambda ctx: {**os.environ, "BLAST_HOME": str(e.root), "BLAST_PROJECT": TEST_PROJECT,
                                     "BLAST_TASK": "t1", "BLAST_ITEM": "impl"})
    result = run(e.root, TEST_PROJECT, RunAssignment(task="t1", cwd=str(wt), work={"kind": "item"}, item="impl"), spec)
    assert result["ok"], result.get("result")
    assert git(wt, "show", "HEAD:a") == "accepted"
    assert (wt / "a").read_text() == "later edit"
    snapshot = state(e)["entries"][-1]["data"]["git"]
    assert snapshot["tree"] == git(wt, "rev-parse", "HEAD^{tree}")
    for path in [snapshot["turn_diff_ref"], snapshot["diff_ref"]]:
        text = e.resolve_ref_path(path).read_text()
        assert "+accepted" in text and "later edit" not in text


@pytest.mark.parametrize("case", ["moved", "pin-conflict"])
def test_failed_publication_preserves_checkout(checkout, case):
    e, root, wt = checkout
    add(e)
    run = start(e, wt)
    (wt / "a").write_text("pending")
    if case == "moved":
        git(wt, "commit", "--allow-empty", "-qm", "external")
    else:
        git(wt, "update-ref", "refs/blast/t1/reports", "HEAD")
    head = git(wt, "rev-parse", "HEAD")
    with pytest.raises(ItemRejected, match="HEAD changed" if case == "moved" else "update-ref"):
        report(e, run)
    assert git(wt, "rev-parse", "HEAD") == head
    assert git(wt, "write-tree") == run["base_tree"]
    assert (wt / "a").read_text() == "pending"
    assert not any(r["action"] == "REPORT" for r in state(e)["entries"])


def test_interrupted_writer_can_resume_its_own_changes(checkout):
    e, root, wt = checkout
    add(e)
    run = start(e, wt)
    (wt / "a").write_text("pending")
    e.finish_run("t1", run["id"], "error", data={"git": {
        "tree": gittree.tree(str(wt)), "base_tree": run["base_tree"], "files": ["a"]}})
    assert git(wt, "rev-parse", "HEAD") == run["base_head"]
    retry = start(e, wt)
    (wt / "b").write_text("fix")
    report(e, retry)
    assert git(wt, "show", "HEAD:a") == "pending"
    assert git(wt, "show", "HEAD:b") == "fix"
    assert git(wt, "rev-parse", "HEAD^") == run["base_head"]



# -- the stalled commit chain after an approved test change (t180) ------------------------------------

def stall_after_a_frozen_edit(e, wt, *, also=None):
    """The tester commits test.py. The writer's edit to it is refused. The test then changes outside any run,
    and the writer's next round changes nothing: its record keeps the tree from before the external change."""
    from tests.test_tester import plan
    plan(e)
    tester = start(e, wt, "red", "tester")
    (wt / "test.py").write_text("assert False")
    report(e, tester, {"tests": "red", "red_reason": "not implemented", "criteria": "clear"})
    e.finish_run("t1", tester["id"], "ok", data={"git": {
        "tree": gittree.tree(str(wt)), "base_tree": tester["base_tree"], "files": [{"path": "test.py"}]}})
    w1 = start(e, wt)
    (wt / "test.py").write_text("assert True")
    with pytest.raises(ItemRejected, match="froze"):
        report(e, w1)
    stale = gittree.tree(str(wt))
    e.finish_run("t1", w1["id"], "error", data={"git": {"tree": stale, "base_tree": w1["base_tree"],
                                                       "files": [{"path": "test.py"}]}})
    (wt / "test.py").write_text("external rewrite")
    if also:
        (wt / also).write_text("external change")
    w2 = start(e, wt)
    e.yield_items("t1", "impl", [Item(key="impl/design", title="the tests look wrong", role="planner")],
                  roles=e.fleet().role_traits(), author="claude-implementer", summary="needs a direction",
                  agent_run={"run_id": w2["id"], "item": "impl"})
    e.finish_run("t1", w2["id"], "ok", session_id="s-impl", data={"git": {
        "tree": stale, "base_tree": stale, "files": []}})  # no change: the record carries the old tree
    return tester


def planner_approves(e, paths):
    e.wake_director("t1", "planner", {"kind": "guidance", "basis_id": "g"})
    wake = [r["key"] for r in state(e)["entries"] if r.get("action") == "ITEM" and r.get("why")][-1]
    run = e.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item=wake)
    e.report_item("t1", wake, "approved the test change", roles=e.fleet().role_traits(), answer=["impl/design"],
                  unfreeze=list(paths), agent_run={"run_id": run["id"], "item": wake})
    e.finish_run("t1", run["id"], "ok")


def test_an_approved_test_change_closes_the_stalled_commit_chain(checkout):
    e, root, wt = checkout
    tester = stall_after_a_frozen_edit(e, wt)
    tester_record = [r for r in state(e)["entries"] if r.get("item") == "red"]
    planner_approves(e, ["test.py"])
    run = start(e, wt)
    (wt / "a").write_text("ok")
    report(e, run)
    assert git(wt, "show", "HEAD:test.py") == "external rewrite"  # the commit carries the approved test
    assert git(wt, "show", "HEAD:a") == "ok"
    assert [r for r in state(e)["entries"] if r.get("item") == "red"] == tester_record  # the tester's record is unchanged
    assert git(wt, "status", "--porcelain") == ""


def test_an_unapproved_path_in_the_gap_still_refuses_the_commit(checkout):
    e, root, wt = checkout
    stall_after_a_frozen_edit(e, wt, also="a")
    head = git(wt, "rev-parse", "HEAD")
    planner_approves(e, ["test.py"])
    run = start(e, wt)
    (wt / "a").write_text("ok")
    with pytest.raises(ItemRejected, match="started with uncommitted changes"):
        report(e, run)
    assert git(wt, "rev-parse", "HEAD") == head
