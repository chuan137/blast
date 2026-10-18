import time

import pytest

from blast import BlastEngine, TaskExistsError
from fakes import ExplodingEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    # Task operations must never touch the embedder.
    return bound_engine(str(tmp_path), embedder=ExplodingEmbedder())


def test_claim_returns_running_task_with_lease(engine):
    engine.register_task("t1", "do it", metadata={"repo": "r"})
    before = time.time()

    task = engine.claim_task("w1", lease_secs=30)

    assert task["task_id"] == "t1"
    assert task["status"] == "RUNNING"
    assert task["assigned_to"] == "w1"
    assert before + 30 <= task["lease_until"] <= time.time() + 30
    assert task["metadata"] == {"repo": "r"}


def test_claim_empty_queue_returns_none(engine):
    assert engine.claim_task("w1") is None


def test_claims_in_registration_order_and_once(engine):
    for t in ("a", "b", "c"):
        engine.register_task(t, t)
    claimed = [engine.claim_task(f"w{i}")["task_id"] for i in range(3)]
    assert claimed == ["a", "b", "c"]
    assert engine.claim_task("w9") is None


def test_dependencies_block_until_completed(engine):
    engine.register_task("parent", "p")
    engine.register_task("child", "c", dependencies=["parent"])

    assert engine.claim_task("w1")["task_id"] == "parent"
    assert engine.claim_task("w2") is None  # child blocked, parent RUNNING

    assert engine.complete_task("parent", "w1", {"ok": True})
    assert engine.claim_task("w2")["task_id"] == "child"


def test_unknown_dependency_is_never_ready(engine):
    engine.register_task("orphan", "o", dependencies=["does-not-exist"])
    assert engine.claim_task("w1") is None


def test_register_duplicate_raises(engine):
    assert engine.register_task("t1", "d") is True
    with pytest.raises(TaskExistsError):
        engine.register_task("t1", "d")


def test_register_duplicate_exist_ok_does_not_reset(engine):
    engine.register_task("t1", "d")
    engine.claim_task("w1")
    engine.complete_task("t1", "w1", {"r": 1})

    assert engine.register_task("t1", "again", exist_ok=True) is False
    assert engine.claim_task("w2") is None  # still COMPLETED, not re-queued


def test_complete_only_by_holder_and_once(engine):
    engine.register_task("t1", "d")
    assert engine.complete_task("t1", "w1", {}) is False  # not claimed yet
    engine.claim_task("w1")

    assert engine.complete_task("nope", "w1", {}) is False
    assert engine.complete_task("t1", "intruder", {}) is False
    assert engine.complete_task("t1", "w1", {"r": 1}) is True
    assert engine.complete_task("t1", "w1", {"r": 2}) is False


def test_expired_lease_can_be_reclaimed(engine):
    engine.register_task("t1", "d")
    engine.claim_task("slow", lease_secs=0)
    time.sleep(0.01)

    task = engine.claim_task("fast")

    assert task["task_id"] == "t1" and task["assigned_to"] == "fast"
    assert engine.complete_task("t1", "slow", {}) is False  # lost its lease
    assert engine.complete_task("t1", "fast", {}) is True


def test_active_lease_is_not_reclaimed(engine):
    engine.register_task("t1", "d")
    engine.claim_task("w1", lease_secs=60)
    assert engine.claim_task("w2") is None


def test_filter_metadata(engine):
    engine.register_task("gpu", "g", metadata={"pool": "gpu"})
    engine.register_task("cpu", "c", metadata={"pool": "cpu"})

    assert engine.claim_task("w1", filter_metadata={"pool": "cpu"})["task_id"] == "cpu"
    assert engine.claim_task("w2", filter_metadata={"pool": "cpu"}) is None
    assert engine.claim_task("w3", filter_metadata={"pool": "gpu"})["task_id"] == "gpu"


def test_state_survives_new_engine_instance(tmp_path):
    first = bound_engine(str(tmp_path), embedder=ExplodingEmbedder())
    first.register_task("t1", "d")
    first.claim_task("w1")

    second = bound_engine(str(tmp_path), embedder=ExplodingEmbedder())
    assert second.claim_task("w2") is None
    assert second.complete_task("t1", "w1", {}) is True


def test_truncated_task_line_is_skipped(engine):
    engine.register_task("t1", "d")
    with open(engine.tasks_file, "a") as f:
        f.write('{"task_id": "broken", "sta')
    assert engine.claim_task("w1")["task_id"] == "t1"
    # M4: the RUNNING append must not be concatenated onto the torn line
    assert engine.claim_task("w2") is None
    assert engine.complete_task("t1", "w1", {"ok": True}) is True
