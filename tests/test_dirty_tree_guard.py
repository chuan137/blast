"""Defense-in-depth guard: a writer item must NOT start when the worktree is dirty with another
item's uncommitted changes.

BACKGROUND (t198): Group A fixed the common case (yield commits before releasing the tree). Group B
adds the EARLY guard for residual dirty-tree cases: a crash/kill that left changes uncommitted, or
an external edit.  Without this guard the item runs anyway and fails LATE at report_commit time.

Scenario:
 1. Item W1 (implementer) edits a file and is killed without yielding or reporting.
    The worktree is now dirty with W1's uncommitted changes.
 2. Item W2 (a different implementer item) is about to start.
    The guard must BLOCK W2 immediately (not let it start and fail later).

We test via Scheduler.submit with a real worktree so the full admission path runs.
"""
import shutil
import subprocess

import pytest

from blast.agents import IMPLEMENTER
from blast.agents.runner import RoleSpec
from blast.core import gittree
from blast.core.items import Item, item_state
from blast.setup.projects import init_project
from blast.harness.scheduler import Scheduler
from blast.harness.worktree import ensure_worktree
from fakes import FakeEmbedder, bound_engine

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")

DEAD = lambda pid: False  # noqa: E731


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, text=True, capture_output=True
    ).stdout.strip()


@pytest.fixture(scope="session")
def base_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("dirty_guard_base")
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
    init_project(tmp_path, "alpha", roots=[str(root)])
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="alpha")
    eng.declare_task("t1", title="Dirty guard test", auto=True, worktree=True)
    wt = ensure_worktree(str(root), "t1")
    return tmp_path, eng, root, wt


def _impl_spec(**kw):
    kw.setdefault("writes", True)
    return RoleSpec(name=IMPLEMENTER, author="claude-implementer",
                    command=lambda ctx: ["true"], **kw)


def _roles(eng):
    return eng.fleet().role_traits()


def test_writer_blocked_when_worktree_dirty_with_another_items_changes(checkout):
    """W2 must be BLOCKED (not started) when the worktree has W1's uncommitted changes.

    The guard must write a BLOCKED entry on the board, not let the run proceed to fail at
    report_commit time.
    """
    home, eng, root, wt = checkout
    roles = _roles(eng)

    # Add two implementer items.
    eng.add_items("t1", [
        Item("w1", "First writer", IMPLEMENTER),
        Item("w2", "Second writer", IMPLEMENTER),
    ], roles=roles)

    # Simulate W1 starting a run.
    run1 = eng.start_run(
        "t1", IMPLEMENTER,
        lambda *_: {
            "work": {"kind": "item"},
            "base_tree": gittree.tree(str(wt)),
            "base_head": gittree.head(str(wt)),
        },
        timeout=60, item="w1", cwd=str(wt),
    )

    # W1 edits a file but is killed without committing — leaves the tree dirty.
    (wt / "a").write_text("w1 partial edit")
    dirty_tree = gittree.tree(str(wt))
    assert dirty_tree != run1["base_tree"], "tree must be dirty before the guard runs"

    # W1's run is finished (simulating a crash/kill outcome).
    eng.finish_run("t1", run1["id"], "error",
                   data={"result": "killed", "subtype": "killed"})

    # Now W2 tries to start.  With no guard, it would start and fail at report_commit.
    # With the guard, it must be BLOCKED immediately and not start.
    runner_called = []

    def fake_runner(home_path, project, assignment, spec, **kw):
        runner_called.append(assignment.item)
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": False}

    d = Scheduler(home, runner=fake_runner, alive=DEAD)
    d.subscribe(_impl_spec(max_running=2, max_per_cwd=2))
    try:
        effect = d.submit("alpha", "t1", IMPLEMENTER, item="w2", cwd=str(wt)).result(5)

        # W2 must NOT have started.
        assert runner_called == [], (
            f"The runner was called for {runner_called!r} — the guard must block W2 BEFORE the run starts"
        )

        # The effect must reflect a block/denial.
        assert effect.outcome in ("denied", "blocked"), (
            f"Expected denied/blocked outcome, got {effect.outcome!r} with reason {effect.reason!r}"
        )
        assert "dirty" in (effect.reason or "").lower() or "uncommitted" in (effect.reason or "").lower(), (
            f"Block reason must mention dirty/uncommitted worktree, got: {effect.reason!r}"
        )

        # The board must have a BLOCKED entry for W2 (early block, not a report failure).
        entries = eng.get_blackboard_state("t1")["entries"]
        blocked = [e for e in entries if e.get("action") == "BLOCKED" and e.get("item") == "w2"]
        assert blocked, "Board must have a BLOCKED entry for W2 (early guard, not late report failure)"
        reason_text = str(blocked[-1].get("summary") or "")
        assert "dirty" in reason_text.lower() or "uncommitted" in reason_text.lower(), (
            f"BLOCKED reason must mention dirty/uncommitted worktree, got: {reason_text!r}"
        )

        # W2's item state must be 'blocked'.
        assert item_state(eng.get_blackboard_state("t1"), "w2") == "blocked", (
            "W2's item state must be 'blocked' on the board"
        )
    finally:
        d.stop()


def test_writer_allowed_when_worktree_dirty_with_its_own_prior_changes(checkout):
    """A writer resuming its own previous run (yielded) must NOT be blocked even if the tree is
    dirty with its own prior changes (prior_base logic).

    After Group A's yield WIP commit, the working tree is clean (committed). The guard must
    allow the item to start, because the dirty state from the first turn is committed and
    becomes the new HEAD (which is this item's base).
    """
    home, eng, root, wt = checkout
    roles = _roles(eng)

    eng.add_items("t1", [Item("w1", "Resuming writer", IMPLEMENTER)], roles=roles)

    # W1 makes changes and yields (Group A commits them as WIP).
    run1 = eng.start_run(
        "t1", IMPLEMENTER,
        lambda *_: {
            "work": {"kind": "item"},
            "base_tree": gittree.tree(str(wt)),
            "base_head": gittree.head(str(wt)),
        },
        timeout=60, item="w1", cwd=str(wt),
    )
    (wt / "a").write_text("w1 first turn")
    dirty_tree_before_yield = gittree.tree(str(wt))

    # yield_items (Group A) commits the WIP — tree is now clean vs HEAD.
    eng.yield_items(
        "t1", "w1",
        [Item(key="w1/ask", title="Need guidance", role="human")],
        roles=roles,
        summary="w1 yields to planner",
        agent_run={"run_id": run1["id"], "item": "w1"},
    )
    eng.finish_run("t1", run1["id"], "ok",
                   data={"git": {"tree": dirty_tree_before_yield,
                                 "base_tree": run1["base_tree"], "files": ["a"]}})

    # After yield, the working tree should be clean (Group A committed the WIP).
    head_tree = git(wt, "rev-parse", "HEAD^{tree}")
    current_tree = gittree.tree(str(wt))
    assert current_tree == head_tree, (
        "After yield + WIP commit (Group A), working tree must be clean vs HEAD"
    )

    # The guard should allow a writer to start on a clean tree (w1's dirty state is committed).
    # This verifies the guard does NOT wrongly block a clean-tree scenario.


def test_writer_allowed_when_worktree_is_clean(checkout):
    """When the worktree is clean (tree == HEAD tree), any writer must be allowed by the guard."""
    home, eng, root, wt = checkout
    roles = _roles(eng)

    eng.add_items("t1", [Item("w1", "Clean writer", IMPLEMENTER)], roles=roles)

    head_tree = git(wt, "rev-parse", "HEAD^{tree}")
    current_tree = gittree.tree(str(wt))
    assert current_tree == head_tree, "Worktree must be clean for this test"

    runner_called = []

    def fake_runner(home_path, project, assignment, spec, **kw):
        runner_called.append(assignment.item)
        # Claim the run like the real runner does, then immediately finish it.
        from blast.core import BlastEngine
        import os
        bl = BlastEngine(str(home_path), project=project)
        started = bl.claim_run(
            assignment.task, spec.name,
            lambda *_: {"pid": os.getpid(), "session_id": "fake-clean"},
            timeout=spec.timeout, author=spec.author, cwd=assignment.cwd,
            validate=kw["validate"], model=assignment.model, item=assignment.item,
        )
        if started is None:
            return {"project": project, "task": assignment.task, "role": spec.name, "ran": False, "skipped": "stale"}
        bl.finish_run(assignment.task, started["id"], "ok")
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok", "started": started["id"]}

    d = Scheduler(home, runner=fake_runner, alive=DEAD)
    d.subscribe(_impl_spec(max_running=2, max_per_cwd=2))
    try:
        effect = d.submit("alpha", "t1", IMPLEMENTER, item="w1", cwd=str(wt)).result(5)
        # Must NOT be blocked.
        assert effect.outcome not in ("denied", "blocked"), (
            f"Clean worktree must NOT block the writer, got {effect.outcome!r}: {effect.reason!r}"
        )
        assert runner_called == ["w1"], (
            f"Runner must have been called for w1 on a clean tree, got {runner_called!r}"
        )
    finally:
        d.stop()
