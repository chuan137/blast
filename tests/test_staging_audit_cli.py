"""`blast mem audit`: no candidates, the project lock, --dry-run, --task and --lead, the open-task rule (feature).

Interface: see tests/audit_fakes.py. Exit codes: 0 done; 2 refused; 3 another audit of this project is
running. A refusal leaves the candidates and the model untouched.
"""
import fcntl
import json
import os
import time
from types import SimpleNamespace

import pytest

from audit_fakes import (audit_home, audit_log, fake_claude, make_repo, run_cli,  # noqa: F401
                         seed, staged_status, staging_dir)
from fakes import FakeEmbedder, bound_engine

pytestmark = pytest.mark.feature

DOC = "Redis runs on port 6380 in this repo."


@pytest.fixture
def world(audit_home, fake_claude, tmp_path):  # noqa: F811
    repo, head = make_repo(tmp_path / "repo")
    eng = bound_engine(audit_home, FakeEmbedder())
    return SimpleNamespace(home=audit_home, repo=repo, head=head, fake=fake_claude, engine=eng)


def promote(cid):
    return {"ids": [cid], "action": "promote", "category": "constraint", "summary": "Redis runs on port 6380 in this repo.",
            "index_line": "- Redis listens on 6380 in this repo", "scope": ["in this repo"],
            "supersedes": [], "reason_code": None,
            "changes": "Later tasks that touch the Redis port must read src/app.py before they change it.", 
            "evidence": [{"kind": "turn", "ref": f"x_{cid}", "quote": "redis runs on port 6380"},
                         {"kind": "search", "ref": "redis 6380", "quote": ""}]}


def answer_promote(fake, *ids):
    fake.answer(json.dumps({"decisions": [promote(i) for i in ids]}))


def stage_task(world, tid, task, summary="Redis runs on port 6380 in this repo."):
    return seed(world.home, tid, summary, cwd=world.repo, task=task, role="explorer" if task else None,
                ended=time.time() + 60, user="Remember: redis runs on port 6380 in this repo")


def stage_lead(world, tid):
    return stage_task(world, tid, None)


def close_task(world, task):
    world.engine.resolve_task(task, summary="done")  # a task is closed by resolving it, not by a setting


# -- nothing to review -----------------------------------------------------------------------------

def test_with_no_candidates_the_audit_calls_no_model_and_exits_normally(world, capsys):
    rc, _, _ = run_cli(world.home, capsys)
    assert rc == 0
    assert world.fake.call_count() == 0


# -- one audit per project at a time ----------------------------------------------------------------

def test_a_second_audit_of_the_same_project_exits_3_while_one_runs(world, capsys):
    c1 = stage_lead(world, "x_c1")
    answer_promote(world.fake, c1)
    lock = os.open(staging_dir(world.home) / "audit.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another audit holds the project
    try:
        rc, _, _ = run_cli(world.home, capsys)
    finally:
        os.close(lock)

    assert rc == 3
    assert world.fake.call_count() == 0
    assert staged_status(world.home, c1) == "pending"


# -- --dry-run changes nothing that is kept ---------------------------------------------------------

def test_dry_run_changes_no_memory_no_candidate_and_no_formal_log(world, capsys):
    c1 = stage_lead(world, "x_c1")
    answer_promote(world.fake, c1)
    events = world.home / "events.jsonl"
    before = events.read_bytes() if events.exists() else b""

    rc, _, _ = run_cli(world.home, capsys, "--lead", "--dry-run")

    assert rc == 0
    assert (events.read_bytes() if events.exists() else b"") == before, "official memory is not written"
    assert staged_status(world.home, c1) == "pending"
    assert audit_log(world.home) == [], "the formal audit log is not written by a dry run"


# -- --task and --lead audit only their own candidates ---------------------------------------------

def test_task_audits_only_that_tasks_candidates(world, capsys):
    world.engine.declare_task("t9", title="Explore")
    close_task(world, "t9")
    on_task = stage_task(world, "x_t9", "t9")
    lead = stage_lead(world, "x_lead")
    answer_promote(world.fake, on_task, lead)

    rc, _, _ = run_cli(world.home, capsys, "--task", "t9")

    assert rc == 0
    assert staged_status(world.home, on_task) == "promoted"
    assert staged_status(world.home, lead) == "pending", "a lead candidate is outside --task"
    sent = world.fake.stdin_of_all_calls()
    assert on_task in sent and lead not in sent


def test_lead_audits_only_lead_candidates(world, capsys):
    world.engine.declare_task("t9", title="Explore")
    close_task(world, "t9")
    on_task = stage_task(world, "x_t9", "t9")
    lead = stage_lead(world, "x_lead")
    answer_promote(world.fake, on_task, lead)

    rc, _, _ = run_cli(world.home, capsys, "--lead")

    assert rc == 0
    assert staged_status(world.home, lead) == "promoted"
    assert staged_status(world.home, on_task) == "pending", "a task's candidate is outside --lead"
    sent = world.fake.stdin_of_all_calls()
    assert lead in sent and on_task not in sent


# -- an open task may be audited only as a dry run --------------------------------------------------

def test_an_open_task_is_refused_unless_it_is_a_dry_run(world, capsys):
    world.engine.declare_task("t9", title="Still running")  # open: not closed
    c1 = stage_task(world, "x_t9", "t9")
    answer_promote(world.fake, c1)

    rc, _, _ = run_cli(world.home, capsys, "--task", "t9")
    assert rc != 0
    assert world.fake.call_count() == 0, "a refused audit calls no model"
    assert staged_status(world.home, c1) == "pending"

    before = world.fake.call_count()
    rc, _, _ = run_cli(world.home, capsys, "--task", "t9", "--dry-run")
    assert rc == 0
    assert world.fake.call_count() == before + 1, "a dry run of an open task is allowed"
    assert staged_status(world.home, c1) == "pending", "and changes nothing"

    close_task(world, "t9")
    rc, _, _ = run_cli(world.home, capsys, "--task", "t9")
    assert rc == 0
    assert staged_status(world.home, c1) == "promoted"
