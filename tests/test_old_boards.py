"""Old boards still load and render (docs/design/item-state.md): a board from before item patches (items,
no ITEM_UPDATED) reads as the transition table gives it, with no migration written. `bb migrate-items`
is gone; the readers fold ``replay`` for an item without stored state."""
import json

import pytest

import shadow
from blast.agents import EXPLORER
from blast.core.common import ITEM_UPDATED
from blast.core.items import Item, RoleTraits, folded, whole_state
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
    path = engine.board_file("t1")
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
    _strip_patches(engine)
    return tid


# -- an old board reads as the table gives it ---------------------------------------------------

def test_a_reply_written_before_replies_stayed_open_still_settles_a_human_item(engine):
    """A board from older code: the reply has no ``open`` flag and settled the human item. The old
    derivation reads it ``done``; the reader gives that."""
    tid = "t1"
    engine.declare_task(tid, title="Legacy human")
    engine.add_items(tid, [_it("q", "human")], roles=ROLES)
    engine.reply_task(tid, "Use port 9443.", item="q")
    path = engine.board_file("t1")
    path.write_text(path.read_text().replace('"open": true', '"open": false'))
    _strip_patches(engine)

    assert item_state(engine.get_blackboard_state(tid), "q") == "done"
    assert folded(engine.get_blackboard_state(tid))["q"]["state"] == "done"


