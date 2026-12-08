"""Side tasks (t140): one registry for comment / close / checkpoint / commit_draft, a structured
close request on the planner's HUMAN_REPLY, and the task-level ``closing`` flag folded from the board."""
import pytest

from blast.core.items import Item, RoleTraits
from blast.dashboard import replay_blackboard
from fakes import FakeEmbedder, bound_engine

ROLES = {
    "explorer": RoleTraits(),
    "human": RoleTraits(),
    "planner": RoleTraits(directs="planned"),
}


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _task(engine):
    engine.declare_task("t1", title="Side tasks", goal="land one")
    return "t1"


def _closing(engine, tid="t1"):
    [t] = [x for x in replay_blackboard(engine.project)["tasks"] if x["id"] == tid]
    return t["closing"]


def _record(engine, tid, rid):
    return next(e for e in engine.get_blackboard_state(tid)["entries"] if e["id"] == rid)


# -- the registry (blast/core/sidetask.py) ----------------------------------

def test_registry_registers_the_four_side_task_kinds():
    from blast.core import sidetask
    assert set(sidetask.SIDE_TASKS) == {"comment", "close", "checkpoint", "commit_draft"}


# -- a structured close request ----------------------------------------------

def test_a_close_request_is_a_human_reply_with_side_close(engine):
    tid = _task(engine)
    rid = engine.message_planner(tid, "Wrap it up.", side="close")
    rec = _record(engine, tid, rid)
    assert (rec["action"], rec["side"], rec["item"]) == ("HUMAN_REPLY", "close", "planner")


def test_a_plain_message_carries_no_side(engine):
    tid = _task(engine)
    rid = engine.message_planner(tid, "Close this task as RESOLVED")
    assert _record(engine, tid, rid).get("side") is None


# -- fold: task.closing ------------------------------------------------------

def test_closing_is_false_without_a_request(engine):
    tid = _task(engine)
    engine.message_planner(tid, "Plan the cache.")
    assert _closing(engine, tid) is False


def test_closing_is_true_after_a_close_request(engine):
    tid = _task(engine)
    engine.message_planner(tid, "Wrap it up.", side="close")
    assert _closing(engine, tid) is True


def test_a_plain_reply_titled_like_the_old_close_request_does_not_close(engine):
    tid = _task(engine)
    engine.message_planner(tid, "Close this task as RESOLVED")
    assert _closing(engine, tid) is False


def test_closing_clears_when_the_planner_writes_a_close_report(engine):
    tid = _task(engine)
    engine.message_planner(tid, "Wrap it up.", side="close")
    engine.add_items(tid, [Item(key="planner", title="Planner", role="planner")], roles=ROLES, from_handler=True)
    engine.report_item(tid, "planner", "Closing.", roles=ROLES, author="claude-planner", close="ABANDONED",
                       form={"lang": "en", "output_lang": "en"})
    assert _closing(engine, tid) is False


def test_closing_clears_when_the_task_is_resolved_directly(engine):
    tid = _task(engine)
    engine.message_planner(tid, "Wrap it up.", side="close")
    assert _closing(engine, tid) is True
    engine.resolve_task(tid, summary="Done by a person.")
    assert _closing(engine, tid) is False


# -- only the close request carries side=close --------------------------------

def test_only_the_close_request_carries_side_close_on_the_board(engine):
    tid = _task(engine)
    engine.message_planner(tid, "Plan it.")
    engine.message_planner(tid, "Wrap it up.", side="close")
    entries = engine.get_blackboard_state(tid)["entries"]
    assert [e.get("side") for e in entries if e["action"] == "HUMAN_REPLY"] == [None, "close"]
    assert _closing(engine, tid) is True
