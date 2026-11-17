"""`bb migrate-items` (docs/design/item-state.md, Migration): an old board (items, no patches)
gets one ITEM_UPDATED per item, matching the old derivation; a migrated board is left alone."""
import json

import pytest

import shadow
from blast.agents import EXPLORER
from blast.core.common import ITEM_UPDATED
from blast.core.items import Item, RoleTraits, fold, unmigrated, whole_state
from blast.core.items import _derived_state as item_state  # the old derivation, the migration oracle
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

ROLES = {EXPLORER: RoleTraits(), "human": RoleTraits(), "planner": RoleTraits(directs="planned")}


@pytest.fixture
def engine(tmp_path, embedder):
    return bound_engine(str(tmp_path), embedder=embedder)


def _it(key, role=EXPLORER, **kw):
    return Item(key=key, title=f"do {key}", role=role, **kw)


def _strip_patches(engine):
    """Rewrite the board without its ITEM_UPDATED records: a board from before patches."""
    path = engine.blackboard_file
    kept = [ln for ln in path.read_text().splitlines(keepends=True)
            if json.loads(ln).get("action") != ITEM_UPDATED]
    path.write_text("".join(kept))


def _patches(records):
    return [r for r in records if r.get("action") == ITEM_UPDATED]


def _old_board(engine, tid="t1"):
    """A task with a few items in assorted states, then stripped of its patches."""
    engine.declare_task(tid, title="Old")
    engine.add_items(tid, [_it("a"), _it("q", "human"), _it("b", after=("a",)), _it("c")], roles=ROLES)
    engine.report_item(tid, "a", "done a", roles=ROLES)
    engine.reply_task(tid, "Use 9443.", item="q")                 # settles the human item
    engine.ask_item(tid, "c", "Which size?")
    _strip_patches(engine)
    return tid


# -- an old board gets one patch per item, matching the old derivation ---------------------------

def test_an_old_board_gets_one_patch_per_item_matching_the_old_derivation(engine):
    tid = _old_board(engine)
    t = engine.get_blackboard_state(tid)
    assert _patches(t["entries"] + t["patches"]) == []            # no patches yet
    before = {k: item_state(t, k) for k in ("a", "q", "b", "c")}  # the old derivation

    written = engine.migrate_items()
    patches = written[tid]
    assert len(patches) == 4 and all(p.get("cause") is None for p in patches)
    assert sorted(p["item"] for p in patches) == ["a", "b", "c", "q"]
    assert all(p["author"] == "blast" for p in patches)

    t = engine.get_blackboard_state(tid)
    folded = fold(t["entries"] + t["patches"])
    expect = shadow.replay(t["entries"])                          # what the table gives
    for k in before:
        assert folded[k].get("state")                             # every item now has stored state
        # each patch carries the item's whole state, as the table gives it
        assert whole_state(folded[k]) == whole_state(expect[k])
        # and its derived state matches today's derivation
        assert item_state(t, k) == before[k]


def test_the_stored_state_matches_todays_derivation_for_every_item(engine):
    """After migration the shadow check (stored vs derived, autouse in conftest) must find no
    disagreement on the board, for every item and fact."""
    tid = _old_board(engine)
    engine.migrate_items()
    assert shadow.check_board(engine.blackboard_file) == []


# -- a migrated board is left untouched ----------------------------------------------------------

def test_a_migrated_board_is_left_untouched(engine):
    tid = _old_board(engine)
    engine.migrate_items()
    after_first = engine.blackboard_file.read_text()

    assert engine.migrate_items() == {}                           # nothing to migrate
    assert engine.blackboard_file.read_text() == after_first      # and nothing written


def test_dry_run_writes_nothing(engine):
    tid = _old_board(engine)
    before = engine.blackboard_file.read_text()

    would = engine.migrate_items(dry_run=True)
    assert sorted(p["item"] for p in would[tid]) == ["a", "b", "c", "q"]
    assert engine.blackboard_file.read_text() == before          # dry run wrote nothing
    assert unmigrated(engine.get_blackboard_state(tid)) == ["a", "q", "b", "c"]


def test_an_empty_board_has_nothing_to_migrate(engine):
    engine.declare_task("t1", title="No items")
    assert engine.migrate_items() == {}


# -- per item, not per task ----------------------------------------------------------------------

def test_a_task_with_new_and_old_items_only_patches_the_old_ones(engine):
    """Since phase 1 a new item on an old task already has its patches; migration touches only the
    items that have none."""
    tid = "t1"
    engine.declare_task(tid, title="Mixed")
    engine.add_items(tid, [_it("old1"), _it("old2")], roles=ROLES)
    _strip_patches(engine)                                        # old1, old2 lose their patches
    engine.add_items(tid, [_it("new1")], roles=ROLES)            # new1 is written with its patch

    t = engine.get_blackboard_state(tid)
    assert unmigrated(t) == ["old1", "old2"]                      # new1 is already migrated

    patches = engine.migrate_items()[tid]
    assert sorted(p["item"] for p in patches) == ["old1", "old2"]  # new1 is not re-patched

    t = engine.get_blackboard_state(tid)
    assert unmigrated(t) == []
    assert len([p for p in t["patches"] if p["item"] == "new1" and p.get("cause") is None]) == 0


def test_closed_and_multiple_tasks_migrate(engine):
    engine.declare_task("t1", title="One")
    engine.add_items("t1", [_it("x")], roles=ROLES)
    engine.declare_task("t2", title="Two")
    engine.add_items("t2", [_it("y"), _it("z")], roles=ROLES)
    _strip_patches(engine)

    written = engine.migrate_items()
    assert sorted(written) == ["t1", "t2"]
    assert len(written["t1"]) == 1 and len(written["t2"]) == 2


# -- the legacy-board fixtures the design moves here (docs/design/item-state.md, ~301, ~345) ------
# They predate the ``open`` flag and the stored state; migration must still derive and store the
# same state the old code read. Kept here as migration fixtures; the originals stay where they are
# (phase 2 adds, it does not break existing tests).

def test_a_reply_written_before_replies_stayed_open_still_settles_a_human_item_migrates(engine):
    """A board from older code: the reply has no ``open`` flag and settled the human item. The old
    derivation reads it ``done``; migration stores that."""
    tid = "t1"
    engine.declare_task(tid, title="Legacy human")
    engine.add_items(tid, [_it("q", "human")], roles=ROLES)
    engine.reply_task(tid, "Use port 9443.", item="q")
    path = engine.blackboard_file
    path.write_text(path.read_text().replace('"open": true', '"open": false'))
    _strip_patches(engine)

    assert item_state(engine.get_blackboard_state(tid), "q") == "done"
    engine.migrate_items()
    t = engine.get_blackboard_state(tid)
    assert fold(t["entries"] + t["patches"])["q"]["state"] == "done"


def test_old_board_answer_runs_are_not_attempts_migrates(engine):
    """An old answer run (``work.answer`` on the launch) is no attempt; migration stores
    ``attempts`` the old derivation counts."""
    from blast.harness.runs import attempts_for_item

    tid = "t1"
    engine.declare_task(tid, title="Legacy answer", auto=True)
    engine.add_items(tid, [_it("work")], roles=ROLES, author="human")
    s = engine.claim_run(tid, EXPLORER, lambda t, ts: {"pid": None, "session_id": "s-old",
                                                        "work": {"kind": "item"}},
                         timeout=60, validate=lambda t: True, item="work")
    engine.ask_item(tid, "work", "Q?")
    engine.finish_run(tid, s["id"], "ok", session_id="s-old")
    rid = engine.reply_task(tid, "A.", item="work")
    s = engine.claim_run(tid, EXPLORER, lambda t, ts: {"pid": None, "session_id": "s-old",
                                                       "work": {"kind": "item", "answer": rid}},
                         timeout=60, validate=lambda t: True, item="work")
    engine.report_item(tid, "work", "done", roles=ROLES)
    engine.finish_run(tid, s["id"], "ok", session_id="s-old")
    _strip_patches(engine)

    t = engine.get_blackboard_state(tid)
    assert attempts_for_item(t["entries"], "work") == 1 and item_state(t, "work") == "done"

    engine.migrate_items()
    t = engine.get_blackboard_state(tid)
    stored = fold(t["entries"] + t["patches"])["work"]
    assert stored["state"] == "done" and stored["attempts"] == 1
