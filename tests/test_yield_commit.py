"""WIP commit on YIELD: the yielding writer commits its dirty tree before releasing the worktree.

BUG (t197): yield_items did no git commit, leaving the tree dirty. The next writer (tester
reopened by the planner) started on that dirty tree and its report_commit.writer_run raised
"run started with uncommitted changes".

FIX: publish_wip in report_commit.py, wired atomically inside yield_items in blackboard.py.
"""
import shutil
import subprocess

import pytest

from blast.core import gittree, report_commit
from blast.core.items import Item, ItemRejected, item_state
from blast.setup.projects import init_project
from blast.harness.worktree import ensure_worktree
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, text=True, capture_output=True
    ).stdout.strip()


@pytest.fixture(scope="session")
def base_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("wip_base")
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
    root = shutil.copytree(base_repo, tmp_path / "repo")
    init_project(tmp_path, TEST_PROJECT, roots=[str(root)])
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task("t1", title="Yield WIP test", auto=True, worktree=True)
    wt = ensure_worktree(str(root), "t1")
    return eng, root, wt


ROLES = {
    "implementer": Item.__class__,  # replaced below by RoleTraits
}


def _roles(eng):
    return eng.fleet().role_traits()


def start_run(eng, wt, item, role):
    return eng.start_run(
        "t1", role,
        lambda *_: {
            "work": {"kind": "item"},
            "base_tree": gittree.tree(str(wt)),
            "base_head": gittree.head(str(wt)),
        },
        timeout=60, item=item, cwd=str(wt),
    )


def test_yield_commits_wip_so_next_writer_starts_clean(checkout):
    """After a yield with uncommitted changes:
    - blast/<task> HEAD tree == the dirty tree the writer left (WIP committed)
    - gittree.tree(cwd) matches HEAD tree (no uncommitted changes)
    - A second writer can start and writer_run does NOT raise 'uncommitted changes'
    """
    eng, root, wt = checkout
    roles = _roles(eng)
    # Add an implementer item that can yield to planner
    eng.add_items("t1", [Item("impl", "Change a", "implementer")], roles=roles)

    # Start a writer run (implementer)
    run = start_run(eng, wt, "impl", "implementer")

    # Dirty the tree (uncommitted changes)
    (wt / "a").write_text("wip edit")
    (wt / "new_file.txt").write_text("new content")
    dirty_tree = gittree.tree(str(wt))
    assert dirty_tree != run["base_tree"], "tree must be dirty before yield"

    # Yield to planner (the bug: before fix, this left the tree dirty)
    eng.yield_items(
        "t1", "impl",
        [Item(key="impl/ask", title="Need guidance", role="planner")],
        roles=roles,
        summary="impl yields to planner for guidance",
        agent_run={"run_id": run["id"], "item": "impl"},
    )

    # 1. The branch HEAD tree must equal the dirty tree the writer left (WIP committed)
    head_tree = git(wt, "rev-parse", "HEAD^{tree}")
    assert head_tree == dirty_tree, (
        f"Expected HEAD tree {dirty_tree!r} to equal dirty tree after yield, got {head_tree!r}"
    )

    # 2. The working tree must be clean vs HEAD (no uncommitted changes)
    current_tree = gittree.tree(str(wt))
    assert current_tree == dirty_tree, (
        f"Expected working tree {current_tree!r} to equal committed tree {dirty_tree!r}"
    )
    assert git(wt, "status", "--porcelain") == "", "worktree must be clean after yield"

    # 3. The WIP commit must have a sensible message (not a Blast-Report line)
    commit_msg = git(wt, "log", "-1", "--format=%B")
    assert "WIP" in commit_msg or "yield" in commit_msg.lower(), (
        f"WIP commit message should indicate a yield checkpoint, got: {commit_msg!r}"
    )
    assert "Blast-Report:" not in commit_msg, "WIP commit must not have a Blast-Report line"

    # 4. A second writer (the reopened tester or any other role that starts a new run) can
    #    start and writer_run does NOT raise "run started with uncommitted changes"
    eng.finish_run("t1", run["id"], "ok",
                   data={"git": {"tree": dirty_tree, "base_tree": run["base_tree"], "files": ["a", "new_file.txt"]}})

    # Reopen impl/ask (simulate planner answer) → tester or impl restarts
    # We start a fresh run on the same worktree as a different writer (simulating the tester)
    eng.add_items("t1", [Item("impl2", "Second writer", "implementer")], roles=roles)
    run2 = start_run(eng, wt, "impl2", "implementer")

    # Dirty the tree again for the second run
    (wt / "b").write_text("second writer edit")
    dirty_tree2 = gittree.tree(str(wt))

    # writer_run must not raise "run started with uncommitted changes"
    t_state = eng.get_blackboard_state("t1")
    result = report_commit.writer_run(
        t_state, "impl2", "implementer",
        eng._bound().roots,
        {"run_id": run2["id"], "item": "impl2"},
    )
    assert result is not None, "writer_run should return a run record for the second writer"
    # The base of the second run is the WIP commit's tree (== dirty_tree from first run)
    assert result["base_tree"] == dirty_tree, (
        f"Second writer's base_tree {result['base_tree']!r} should be the WIP commit tree {dirty_tree!r}"
    )


def test_yield_with_no_changes_does_not_create_extra_commit(checkout):
    """When the writer yields with a clean tree (no uncommitted changes), no extra commit is made."""
    eng, root, wt = checkout
    roles = _roles(eng)
    eng.add_items("t1", [Item("impl", "Clean yield", "implementer")], roles=roles)

    run = start_run(eng, wt, "impl", "implementer")
    head_before = git(wt, "rev-parse", "HEAD")

    # Yield WITHOUT any changes (tree is already clean)
    eng.yield_items(
        "t1", "impl",
        [Item(key="impl/ask", title="Question", role="planner")],
        roles=roles,
        summary="clean yield",
        agent_run={"run_id": run["id"], "item": "impl"},
    )

    head_after = git(wt, "rev-parse", "HEAD")
    assert head_after == head_before, (
        "A yield with no uncommitted changes must not create an extra commit"
    )
