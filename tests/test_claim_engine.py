from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from blast.core import run_context
from blast.core.items import Item, ItemRejected, RoleTraits, item_state
from blast.core.runs import claim_digest, pair_runs
from fakes import bound_engine
from handoff_checks import note_path, parts, record_id


pytestmark = pytest.mark.real_run_lock
ROLES = {"explorer": RoleTraits()}
TOKEN = "secret-external-run-credential"


@pytest.fixture
def engine(tmp_path, reuse_coding_fleet):
    eng = bound_engine(str(tmp_path))
    eng.declare_task("t1", title="External claims")
    eng.add_items("t1", [Item("a", "Research", "explorer"),
                         Item("b", "Next", "explorer", after=["a"])], roles=ROLES)
    return eng


def claim(engine, key="a"):
    return engine.claim_run("t1", "explorer", lambda *_: {
        "external": True, "claim_digest": claim_digest(TOKEN), "session_id": "session-a",
    }, timeout=1800, item=key, validate=lambda t: True)


def identity(start):
    return {"run_id": start["id"], "item": start["item"], "claim_token": TOKEN}


def test_exclusive_claim_and_report(engine):
    barrier = Barrier(2)

    def competing_claim(_):
        barrier.wait()
        return claim(engine)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(competing_claim, range(2)))
    assert results.count(None) == 1
    start = next(s for s in results if s)
    assert engine.claim_run("t1", "explorer", lambda *_: pytest.fail("scheduled"),
                            timeout=60, item="a", validate=lambda t: True) is None
    assert engine.start_run("t1", "explorer", lambda *_: pytest.fail("started"),
                            timeout=60, item="a") is None
    with pytest.raises(ItemRejected):
        claim(engine, "b")
    for who in [None, {"item": "a"}, {"run_id": start["id"]}, dict(identity(start), claim_token="wrong")]:
        with pytest.raises(ItemRejected):
            engine.block_item("t1", "a", "Unauthorized", agent_run=who)
    run_context.record_run(engine, "t1", start["id"])
    owner = identity(start)
    with pytest.raises(ItemRejected):
        engine.report_item("t1", "a", "Invalid form", roles=ROLES, form={"missing": "x"}, agent_run=owner)
    assert item_state(engine.get_blackboard_state("t1"), "a") == "running"
    owner["git"] = lambda eng, task, run: {"turn_files": 0}
    engine.report_item("t1", "a", "Done", roles=ROLES, form={"findings": "OK"}, agent_run=owner)
    state = engine.get_blackboard_state("t1")
    assert item_state(state, "a") == "done"
    assert item_state(state, "b") == "ready"
    [run] = pair_runs(state["entries"])
    assert run["finished"]["data"]["context"]["refs_listed"] == 1
    assert run["finished"]["data"]["git"] == {"turn_files": 0}
    assert TOKEN not in engine.board_file("t1").read_text()
    with pytest.raises(ItemRejected):
        engine.report_item("t1", "a", "Duplicate", roles=ROLES, agent_run=owner)


def test_renew_expire_and_retry(engine, monkeypatch):
    start = claim(engine)
    run_id = start["id"]
    with pytest.raises(ItemRejected):
        engine.renew_claim("t1", run_id, "wrong")
    monkeypatch.setattr("time.time", lambda: start["timestamp"] + 600)
    expires = engine.renew_claim("t1", run_id, TOKEN)
    assert expires == pytest.approx(start["expires_at"] + 600, abs=0.01, rel=0)
    assert not engine.expire_claim("t1", run_id, now=start["expires_at"])
    monkeypatch.setattr("time.time", lambda: expires)
    with pytest.raises(ItemRejected, match="expired"):
        engine.renew_claim("t1", run_id, TOKEN)
    with pytest.raises(ItemRejected, match="expired"):
        engine.block_item("t1", "a", "Too late", agent_run=identity(start))
    engine.reply_task("t1", "Please follow up", item="a")
    assert engine.expire_claim("t1", run_id)
    assert not engine.expire_claim("t1", run_id)
    state = engine.get_blackboard_state("t1")
    assert item_state(state, "a") == "blocked"
    assert pair_runs(state["entries"])[0]["finished"]["outcome"] == "timeout"
    engine.retry_item("t1", "a")
    new = claim(engine)
    with pytest.raises(ItemRejected):
        engine.block_item("t1", "a", "Stale", agent_run=identity(start))
    engine.block_item("t1", "a", "Needs help", agent_run=identity(new))
    assert pair_runs(engine.get_blackboard_state("t1")["entries"])[-1]["finished"]["outcome"] == "ok"


def test_an_expired_claim_writes_the_note_with_its_blocked_reason_under_unresolved(engine):
    start = claim(engine)
    assert engine.expire_claim("t1", start["id"], now=start["expires_at"] + 1)
    state = engine.get_blackboard_state("t1")
    text = note_path(engine, "a").read_text()
    assert record_id(state, "BLOCKED", "a") in text
    reason = next(e for e in state["entries"] if e.get("action") == "BLOCKED" and e.get("item") == "a")
    assert reason["summary"]["title"] in parts(text)[1]
