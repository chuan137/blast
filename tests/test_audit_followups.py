"""Staging and audit follow-ups: a batch that cannot be written does not block the others, candidates
that duplicate each other are not all dropped, import refuses credentials anywhere in a row, appends
reach the disk, and prune leaves old pending candidates and unreadable lines (feature)."""
import json
import os
import time
from types import SimpleNamespace

import pytest

from audit_fakes import (FAKE_KEY, PROJECT, audit_home, audit_log, fake_claude, make_repo,  # noqa: F401
                         official_rows, run_cli, seed, staged_status, staging_dir)
from fakes import FakeEmbedder, bound_engine
from blast import BlastEngine
from blast.cli import main
from blast.memory.audit_watch import AuditWatcher
from blast.memory.staging import DAY, StagingStore
from blast.memory.staging_audit import check_batch, run_audit

pytestmark = pytest.mark.feature


@pytest.fixture
def world(audit_home, fake_claude, tmp_path):  # noqa: F811
    repo, _ = make_repo(tmp_path / "repo")
    eng = bound_engine(audit_home, FakeEmbedder())
    for task in ("t8", "t9"):
        eng.declare_task(task, title=task, goal="g")
        eng.resolve_task(task, summary="Done.")
    return SimpleNamespace(home=audit_home, repo=repo, fake=fake_claude, engine=eng)


def stage(world, turn, task):
    return seed(world.home, turn, f"Redis runs on port 6380, says {turn}.", cwd=world.repo, task=task,
                ended=time.time() + 60, user="Remember: redis runs on port 6380")


def answer(world, cid):
    world.fake.answer(json.dumps({"decisions": [{
        "ids": [cid], "action": "promote", "category": "constraint", "summary": f"Redis fact {cid}.",
        "index_line": "- Redis on 6380", "scope": [], "supersedes": [], "reason_code": None,
        "changes": "Later tasks that touch the Redis port must read src/app.py before they change it.", 
        "evidence": [{"kind": "turn", "ref": "x", "quote": "redis runs on port 6380"},
                     {"kind": "search", "ref": "6380", "quote": ""}]}]}))


def break_writes(monkeypatch, cid):
    """Writing ``cid`` as official memory fails, with a credential in the error."""
    real = BlastEngine.push_memory

    def push(self, *args, **kwargs):
        if kwargs.get("memory_id") == cid:
            raise OSError(f"disk refused {FAKE_KEY}")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(BlastEngine, "push_memory", push)
    return real


def written(world, cid):
    return [r for r in official_rows(world.home, "redis") if r["id"] == cid]


# -- 1. a batch that cannot be written -----------------------------------------------------------

def test_a_batch_that_keeps_failing_is_held_while_another_task_is_promoted(world, monkeypatch):
    bad, good = stage(world, "bad", "t8"), stage(world, "good", "t9")
    real = break_writes(monkeypatch, bad)
    answer(world, bad)
    first = run_audit(world.engine, task="t8")
    assert first["errors"] and staged_status(world.home, bad) == "pending"
    assert FAKE_KEY not in json.dumps(first)
    errors = [r for r in audit_log(world.home) if r["state"] == "error"]
    assert errors and FAKE_KEY not in json.dumps(errors)

    answer(world, good)
    run_audit(world.engine)  # every task: the failing write is tried again, the other one goes through
    assert staged_status(world.home, good) == "promoted"
    assert staged_status(world.home, bad) == "pending"
    assert StagingStore(world.home, PROJECT).get(good)["attempts"] == 0

    run_audit(world.engine, task="t8")
    assert staged_status(world.home, bad) == "held"
    assert world.fake.call_count() == 2, "a failed write is retried from the log, without the model"

    monkeypatch.setattr(BlastEngine, "push_memory", real)
    run_audit(world.engine, task="t8")
    assert written(world, bad) == [], "a held batch is not replayed by itself"
    run_audit(world.engine, task="t8", retry_held=True)
    run_audit(world.engine, task="t8", retry_held=True)
    assert staged_status(world.home, bad) == "promoted" and len(written(world, bad)) == 1
    assert world.fake.call_count() == 2


def test_a_failed_write_is_retried_and_written_once(world, monkeypatch):
    cid = stage(world, "bad", "t8")
    real = break_writes(monkeypatch, cid)
    answer(world, cid)
    run_audit(world.engine, task="t8")
    monkeypatch.setattr(BlastEngine, "push_memory", real)
    run_audit(world.engine, task="t8")
    assert staged_status(world.home, cid) == "promoted" and len(written(world, cid)) == 1
    assert world.fake.call_count() == 1


def test_the_watcher_holds_a_batch_after_three_failed_writes_and_not_before(world, monkeypatch):
    cid = stage(world, "bad", "t8")
    break_writes(monkeypatch, cid)
    answer(world, cid)
    now = [time.time() + 3600]
    watch = AuditWatcher(world.home, clock=lambda: now[0])
    for wait, status in ((0, "pending"), (6 * 60, "pending"), (31 * 60, "held")):
        now[0] += wait
        watch.scan()
        assert staged_status(world.home, cid) == status, wait
    assert world.fake.call_count() == 1


# -- 2. candidates that are duplicates of each other ---------------------------------------------

@pytest.mark.parametrize("refs, dropped", [
    ({"a": "b", "b": "a"}, []),
    ({"a": "b", "b": "c", "c": "a"}, []),
    ({"a": "b"}, ["a"]),
    ({"a": "b", "b": "c"}, ["a", "b"]),
    ({"a": "b", "b": "a", "c": "a"}, ["c"]),
], ids=["pair", "ring-of-three", "one-way", "chain", "into-a-ring"])
def test_duplicates_that_form_a_ring_stay_pending(tmp_path, refs, dropped):
    candidates = [{"id": i, "excerpt": {}} for i in "abc"]
    raw = json.dumps({"decisions": [{"ids": [i], "action": "drop", "reason_code": "duplicate",
                                     "evidence": [{"kind": "memory", "ref": r}]} for i, r in refs.items()]})
    checked = check_batch(raw, candidates, {}, tmp_path)
    assert [i for d in checked["accepted"] for i in d["ids"]] == dropped
    assert checked["pending"] == [i for i in "abc" if i not in dropped]


# -- 3. import -----------------------------------------------------------------------------------

@pytest.mark.parametrize("field, value", [("id", FAKE_KEY), ("category", FAKE_KEY), ("supersedes", [FAKE_KEY])])
def test_import_refuses_a_credential_in_any_field_without_printing_it(audit_home, tmp_path, capsys,  # noqa: F811
                                                                      field, value):
    row = {"id": "e_bad", "turn_id": "x_imp", "project": PROJECT, "summary": "A port.", field: value}
    mems, turns = tmp_path / "m.jsonl", tmp_path / "t.jsonl"
    mems.write_text(json.dumps(row) + "\n" + json.dumps({**row, field: None, "id": "e_ok"}) + "\n")
    turns.write_text(json.dumps({"turn_id": "x_imp", "user": "u", "transcript": "t"}) + "\n")

    assert not main(["--home", str(audit_home), "--project", PROJECT, "mem", "staging", "import", str(mems),
                     "--turns", str(turns)])

    io = capsys.readouterr()
    assert FAKE_KEY not in io.out + io.err
    assert f"{mems}:1" in io.err and "refused 1" in io.out
    assert [r["id"] for r in StagingStore(audit_home, PROJECT).records()] == ["e_ok"]


# -- 4. durability, and what prune keeps ----------------------------------------------------------

def _candidate(cid, created):
    return {"id": cid, "summary": cid, "created": created}


def test_an_append_is_synced_before_it_returns(tmp_path, monkeypatch):
    synced = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(os.fstat(fd).st_size) or real(fd))
    store = StagingStore(tmp_path, PROJECT)
    store.add(_candidate("a", 0))
    assert synced == [store.path.stat().st_size], "the whole line is in the file when it is synced"


def test_prune_keeps_old_pending_candidates_and_unreadable_lines(tmp_path):
    store = StagingStore(tmp_path, PROJECT)
    now = time.time()
    store.add(_candidate("old-pending", now - 100 * DAY))
    store.add(_candidate("old-dropped", now - 100 * DAY))
    store.decide("old-dropped", "dropped", at=now - 60 * DAY)
    with store.path.open("ab") as f:
        f.write(b"{torn line\n")

    assert store.prune(apply=True)["expired"] == ["old-dropped"]

    assert [r["id"] for r in store.records()] == ["old-pending"]
    assert b"{torn line\n" in store.path.read_bytes()
