"""The patch test of docs/design/item-state.md: the stored item state (ITEM_UPDATED patches, as the
write paths append them) against the transition table. ``conftest.py`` runs the same check on every
board any test leaves behind; here are random walks through the write paths, and the case the
table's guard may refuse."""
import random

import pytest

import shadow
from blast.core.common import AGENT_FINISHED, AGENT_STARTED
from blast.core.items import Item, ItemRejected, RoleTraits, fold, item_state

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


ROLES = {"explorer": RoleTraits(), "human": RoleTraits(), "planner": RoleTraits(directs="planned")}


def _walk(engine, rng, steps):
    """``steps`` random writes on one task, through the engine's write paths; refused ones write nothing."""
    engine.declare_task(None, title="Walk")
    tid, keys, open_runs = "t1", [], []

    def add():
        key = f"k{len(keys)}"
        role = rng.choice(["explorer", "explorer", "explorer", "human"])
        after = tuple(rng.sample(keys, min(len(keys), rng.choice([0, 0, 1]))))
        engine.add_items(tid, [Item(key, key, role, after=after)], roles=ROLES)
        keys.append(key)

    def start(key):
        work = rng.choice([{"kind": "item"}, {"kind": "item"}, {"kind": "item", "reply": "t1.1"},
                           {"kind": "comment", "reply": "t1.1"}])
        if any(k == key for k, _, _ in open_runs) and work["kind"] == "item":
            return  # the scheduler runs an item once at a time
        fields = {"pid": None, "session_id": rng.choice(["s1", "s2", None]), "work": work}
        s = engine.claim_run(tid, "explorer", lambda t, ts: fields, timeout=60, validate=lambda t: True, item=key)
        open_runs.append((key, s["id"], work))

    def finish(key):
        mine = [r for r in open_runs if r[0] == key]
        if mine:
            open_runs.remove(mine[0])
            outcome = rng.choice(["ok", "ok", "error", "dropped"])
            engine.finish_run(tid, mine[0][1], outcome, cost_usd=rng.choice([None, 0.25, 1]),
                              session_id=rng.choice([None, "s3"]),
                              data={"billing_error": True} if outcome == "error" and rng.random() < 0.3 else None)

    def reply(key):
        engine.reply_task(tid, "text", item=key, open=rng.choice([None, None, True, False]),
                          fresh=rng.random() < 0.2, reject=rng.random() < 0.15, roles=ROLES)

    ops = [add, start, start, finish, finish, finish, reply, reply,
           lambda k: engine.block_item(tid, k, "no"),
           lambda k: engine.report_item(tid, k, "done", roles=ROLES), lambda k: engine.retry_item(tid, k),
           lambda k: engine.retry_comment_turn(tid, k), lambda k: engine.drop_items(tid, [k], "no")]
    add()
    for _ in range(steps):
        op = rng.choice(ops)
        try:
            op() if op is add else op(rng.choice(keys))
        except ItemRejected:
            pass
    return tid


# These ten walks cover all (old state, action, new state) triples and consecutive
# actions that patched the same item in the 60 recorded walks.
DEFAULT_SEEDS = {0, 1, 3, 11, 12, 25, 27, 32, 37, 45}


@pytest.mark.parametrize("seed", [
    seed if seed in DEFAULT_SEEDS else pytest.param(seed, marks=pytest.mark.extended)
    for seed in range(60)
])
@pytest.mark.feature
def test_random_walks_through_the_write_paths_agree(engine, seed):
    """Whatever order the write paths are called in, what they store is what the transition table gives."""
    tid = _walk(engine, random.Random(seed), 80)
    # The autouse shadow_check fixture replays this board after the walk.
    t = engine.get_blackboard_state(tid)
    assert all(it.get("state") for it in fold(t["entries"] + t["patches"]).values())


# -- the known case: a reply queued on a run that then reports or blocks -------------------------
# docs/design/item-state.md, Consistency. The stored state holds the reply "queued" until the
# run it was queued on ends.

def _records(*steps):
    """A board in memory: ("ITEM" | "REPORT" | "BLOCKED" | "reply" | "start" | "finish") for item a."""
    out, started = [], None
    for n, step in enumerate(steps, 1):
        if step == "start":
            started = f"t1#{n}"
            out.append({"id": started, "kind": "event", "action": AGENT_STARTED, "item": "a", "role": "explorer"})
        elif step == "finish":
            out.append({"id": f"t1#{n}", "kind": "event", "action": AGENT_FINISHED, "started": started, "outcome": "ok"})
        elif step == "reply":
            out.append({"id": f"t1.{n}", "kind": "msg", "action": "HUMAN_REPLY", "item": "a", "text": "and z",
                        "reject": False, "author": "me"})
        elif step == "ITEM":
            out.append({"id": f"t1.{n}", "kind": "msg", "action": "ITEM", "key": "a", "title": "a", "role": "explorer"})
        else:
            out.append({"id": f"t1.{n}", "kind": "msg", "action": step, "item": "a", "summary": "s", "reason": "s"})
    return out


def _live(records):
    """The live reader's state of item a: ``item_state`` over the task with the patches the table
    gives (what the write paths store), the open run counted as running (docs/design/item-state.md,
    Reading). Since phase 3 the live readers consume the stored fold, so this is the stored reading."""
    rep = shadow.Replay().feed(records)
    patches = [{"kind": "event", "action": "ITEM_UPDATED", "item": p["item"], "changes": p["changes"]}
               for p in rep.patches]
    task = {"entries": records, "patches": patches}
    return item_state(task, "a", {"a"} if rep.items["a"].get("run") else ())


def _both(records):
    """(stored state, live reader): the live readers read the stored fold, so the two agree."""
    return shadow.Replay().feed(records).items["a"]["state"], _live(records)


@pytest.mark.unit
def test_known_case_a_reply_queued_on_a_run_that_then_reports_keeps_the_item_open():
    # docs/design/item-state.md, Consistency: a reply queued on a run that then reports. The stored
    # state (and the live reader) ignore that run's REPORT.
    queued = _records("ITEM", "start", "reply", "REPORT", "finish")
    assert _both(queued) == ("open", "ready") and shadow.queued_outcome(queued, "a")  # the REPORT closed nothing
    turn = queued + _records("start")[:1]
    turn[-1]["id"] = "t1#9"
    assert _both(turn) == ("running", "running")  # the live reader keeps the reply open; the run is its turn
    blocked = _records("ITEM", "start", "reply", "BLOCKED", "finish")
    assert _both(blocked) == ("open", "ready")
    assert _both(blocked + turn[-1:]) == ("running", "running")


@pytest.mark.unit
def test_known_case_a_report_after_the_queued_on_run_ended_counts_at_once():
    # The stored state counts a REPORT written after the queued-on run ended at once: the run ends
    # before the REPORT, so the item is done -- the reply is settled by it.
    records = _records("ITEM", "start", "reply", "finish", "REPORT")
    assert _both(records) == ("done", "done")
    assert shadow.Replay().feed(records).items["a"].get("reply") is None  # the reply is settled by the REPORT
    assert _both(_records("ITEM", "start", "reply", "finish", "BLOCKED")) == ("blocked", "blocked")


@pytest.mark.unit
def test_a_reply_written_outside_a_run_is_no_known_case():
    records = _records("ITEM", "start", "finish", "reply", "REPORT")
    assert not shadow.queued_outcome(records, "a") and _both(records) == ("done", "done")


# -- the check itself ---------------------------------------------------------------------------

@pytest.mark.feature
def test_the_check_reports_a_wrong_a_missing_and_a_disagreeing_patch(engine):
    engine.declare_task(None, title="T")
    engine.add_items("t1", [Item("a", "A", "explorer")], roles=ROLES)
    engine.block_item("t1", "a", "Q?")
    path = engine.board_file("t1")
    good = path.read_text()
    assert shadow.check_board(path) == []
    path.write_text(good.replace('"state": "blocked"', '"state": "done"'))
    assert any("the table gives" in line for line in shadow.check_board(path))
    path.write_text("".join(good.splitlines(keepends=True)[:-1]))  # the BLOCKED without its patch
    assert any("BLOCKED t1.2 changed item 'a' and wrote no patch" in line for line in shadow.check_board(path))
    path.write_text(good)  # the board as written, for the check after the test


@pytest.mark.unit
def test_the_check_reports_a_record_the_tables_guard_would_refuse():
    records = [{"id": "t1.1", "kind": "msg", "action": "ITEM", "key": "a", "title": "a", "role": "explorer"},
               {"id": "t1#1", "kind": "event", "action": "ITEM_UPDATED", "item": "a", "changes": {"state": "open"}},
               {"id": "t1.2", "kind": "msg", "action": "RETRY", "item": "a"}]
    assert shadow.refused(records) == ["RETRY t1.2 is on the board, the table refuses it: item 'a' is open, not blocked: "
                                       "only a blocked item can be retried"]
