"""External session leases coexist with scheduler-managed child processes."""

import subprocess

from blast.agents import gitsnap
from blast.agents.runner import external_git
from blast.agents.runs import external_writer, last_session, reconcile_runs, running_keys, runs_summary
from blast.core.items import Item, RoleTraits, item_state
from blast.core.runs import claim_digest, pair_runs
from blast.harness.scheduler import Scheduler


def _claim(engine, cwd, **fields):
    engine.declare_task("t1", title="External")
    engine.add_items("t1", [Item("work", "Work", "implementer")],
                     roles={"implementer": RoleTraits(writes=True)}, author="human")
    return engine.claim_run(
        "t1", "implementer",
        lambda t, tasks: dict(external=True, session_id="codex-a", claim_digest=claim_digest("secret"),
                              writes=True, **fields),
        cwd=str(cwd), item="work", timeout=60, validate=lambda t: True,
    )


def test_external_lease_expiry_and_session_boundary(tmp_path, engine):
    started = _claim(engine, tmp_path)
    deadline = started["expires_at"]
    entries = engine.get_blackboard_state("t1")["entries"]
    assert running_keys(entries, now=deadline - 1, alive=lambda pid: False) == {"work"}
    assert runs_summary(entries, now=deadline)[0]["active"] is False
    assert external_writer(tmp_path, str(tmp_path))
    assert reconcile_runs(engine, "t1", now=deadline) == 1
    state = engine.get_blackboard_state("t1")
    assert item_state(state, "work") == "blocked"
    assert last_session(state["entries"], "implementer", str(tmp_path), failed=True) is None
    assert external_writer(tmp_path, str(tmp_path)) is None


def test_scheduler_reconciles_draft_without_dispatch(tmp_path, engine, monkeypatch):
    started = _claim(engine, tmp_path)
    monkeypatch.setattr("time.time", lambda: started["expires_at"] + 1)
    scheduler = Scheduler(tmp_path)
    assert scheduler._reconcile(project_id=None, task_id=None, cwd_override=str(tmp_path)) == []
    assert item_state(engine.get_blackboard_state("t1"), "work") == "blocked"


def test_external_diff_evidence_at_terminal_write(tmp_path, engine):
    cwd = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(cwd)], check=True)
    started = _claim(engine, cwd, base_tree=gitsnap.tree(str(cwd)))
    (cwd / "change").write_text("new content\n")
    engine.block_item("t1", "work", {"title": "needs review", "points": []}, author="codex",
                      agent_run={"run_id": started["id"], "claim_token": "secret", "git": external_git})
    finished = pair_runs(engine.get_blackboard_state("t1")["entries"])[0]["finished"]
    diff = engine.resolve_ref_path(finished["data"]["git"]["diff_ref"]).read_text()
    assert "+new content" in diff
