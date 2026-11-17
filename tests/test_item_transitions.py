"""The transition table of item state (docs/design/item-state.md, Transitions): ``next_state`` row
by row (the state an item is in, the record written, the ``changes`` of its ITEM_UPDATED), the
moves it refuses, and ``fold``."""
import pytest

from blast.core.common import AGENT_FINISHED, AGENT_STARTED, ITEM_UPDATED, new_record
from blast.core.items import ItemRejected, fold, item_changes, next_state, stored_state, unpatched, waits_how


def item(**fields):
    """An item as ``fold`` gives it: an explorer's, open, never run, unless ``fields`` say otherwise."""
    return {"key": "a", "title": "a", "role": "explorer", "model": None, "after": [], "max_attempts": 3,
            "final": False, "approve": False, "payload": None, "group": None,
            "state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0, **fields}


def msg(action, rid="t1.9", **fields):
    return {"id": rid, "kind": "msg", "action": action, "item": "a", "author": "me", **fields}


def reply(rid="t1.9", **fields):
    return msg("HUMAN_REPLY", rid, **{"text": "more", "reject": False, **fields})


def start(rid="t1#5", **fields):
    return {"id": rid, "kind": "event", "action": AGENT_STARTED, "item": "a", "role": "explorer",
            "session_id": "s1", "work": {"kind": "item"}, **fields}


def finish(rid="t1#6", started="t1#5", outcome="ok", **fields):
    return {"id": rid, "kind": "event", "action": AGENT_FINISHED, "started": started, "outcome": outcome,
            "session_id": "s1", **fields}


COMMENT = {"work": {"kind": "comment", "reply": "t1.7"}}
RUNNING = {"state": "running", "run": "t1#5", "session": "s1", "turns": 1, "attempts": 1}
ASKED = {"state": "asked", "ask": "t1.4", "session": "s1", "turns": 1, "attempts": 1}
BLOCKED = {"state": "blocked", "block": "t1.4"}
DONE = {"state": "done", "result": "t1.4"}
GATED = {"approve": True, "state": "approval"}
HUMAN = {"role": "human"}
BY_ME = {"by": "me", "via": "t1.9"}

# (the row, the item, the record, an AGENT_FINISHED's AGENT_STARTED, the changes)
ROWS = [
    # ITEM (add)
    ("add", None, msg("ITEM", key="a", title="a", role="explorer"),
     None, {"state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0}),
    ("add an item that needs approval", None, msg("ITEM", key="a", title="a", role="explorer", approve=True),
     None, {"state": "approval", "attempts": 0, "turns": 0, "cost_usd": 0.0}),
    # run start
    ("run start", item(), start(), None,
     {"state": "running", "run": "t1#5", "session": "s1", "turns": 1, "attempts": 1}),
    ("run start, a restart", item(turns=1, attempts=1, session="s1"), start("t1#8", session_id="s2"), None,
     {"state": "running", "run": "t1#8", "session": "s2", "turns": 2, "attempts": 2}),
    ("run start, a reply turn: no attempt", item(turns=1, attempts=1, session="s1", reply="t1.7"),
     start("t1#8", work={"kind": "item", "reply": "t1.7"}), None, {"state": "running", "run": "t1#8", "turns": 2}),
    ("run start, an answer turn of an old board: no attempt", item(turns=1, attempts=1, session="s1"),
     start("t1#8", work={"kind": "item", "answer": "t1.7"}), None, {"state": "running", "run": "t1#8", "turns": 2}),
    ("comment turn start: the state stays", item(**ASKED, comment="t1.7"), start("t1#8", **COMMENT), None,
     {"turns": 2, "comment_run": "t1#8", "comment_seen": "t1.7"}),
    # run finish
    ("run finish, nothing written: open again", item(**RUNNING), finish(cost_usd=0.5), start(),
     {"state": "open", "run": None, "cost_usd": 0.5}),
    ("run finish after its REPORT", item(**{**RUNNING, **DONE}), finish(cost_usd=0.25), start(),
     {"run": None, "cost_usd": 0.25}),
    ("run finish after its ASK", item(**RUNNING, ask="t1.4"), finish(), start(), {"state": "asked", "run": None}),
    ("run finish after its BLOCKED", item(**{**RUNNING, **BLOCKED}), finish(), start(), {"run": None}),
    ("run finish in another session", item(**RUNNING), finish(session_id="s2"), start(),
     {"state": "open", "run": None, "session": "s2"}),
    ("run finish, a billing failure: no attempt", item(**RUNNING), finish(outcome="error", data={"billing_error": True}),
     start(), {"state": "open", "run": None, "attempts": 0}),
    ("run finish with a reply queued on it", item(**RUNNING, reply="t1.7", queued=True), finish(), start(),
     {"state": "open", "run": None, "queued": False}),
    ("run finish, dropped by the scheduler", item(**{**RUNNING, "state": "dropped"}), finish(outcome="dropped"),
     start(), {"run": None}),
    ("run finish of an older run: the open one stays", item(**{**RUNNING, "run": "t1#8"}), finish(cost_usd=1), start(),
     {"cost_usd": 1.0}),
    ("comment turn finish", item(**ASKED, comment_run="t1#8"), finish("t1#9", "t1#8", cost_usd=0.1),
     start("t1#8", **COMMENT), {"comment_run": None, "cost_usd": 0.1}),
    ("comment turn finish, failed", item(**ASKED, comment_run="t1#8"), finish("t1#9", "t1#8", "error"),
     start("t1#8", **COMMENT), {"comment_run": None, "comment_failed": "t1#9"}),
    ("comment turn finish, ok after a failed one", item(**ASKED, comment_run="t1#8", comment_failed="t1#7"),
     finish("t1#9", "t1#8"), start("t1#8", **COMMENT), {"comment_run": None, "comment_failed": None}),
    # REPORT
    ("REPORT in a run", item(**RUNNING), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT outside a run", item(), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT of an item that needs approval", item(**{**RUNNING, "approve": True, "approved": "t1.2"}),
     msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT of an unapproved item: it waits", item(**RUNNING, approve=True), msg("REPORT"), None, {"result": "t1.9"}),
    ("REPORT settles the open reply", item(**RUNNING, reply="t1.7"), msg("REPORT"), None,
     {"state": "done", "result": "t1.9", "reply": None}),
    ("REPORT of the run a reply is queued on", item(**RUNNING, reply="t1.7", queued=True), msg("REPORT"), None, {}),
    ("REPORT of a blocked item", item(**BLOCKED), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT on a human item", item(**HUMAN), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    # ASK
    ("ASK in a run: asked at its finish", item(**RUNNING), msg("ASK"), None, {"ask": "t1.9"}),
    ("ASK outside a run", item(), msg("ASK"), None, {"state": "asked", "ask": "t1.9"}),
    ("ASK again: the last answer and thread are closed",
     item(**RUNNING, resolved={**BY_ME, "how": "resolved"}, comment="t1.6", comment_seen="t1.6"), msg("ASK"), None,
     {"ask": "t1.9", "resolved": None, "comment": None, "comment_seen": None}),
    # BLOCKED
    ("BLOCKED", item(), msg("BLOCKED"), None, {"state": "blocked", "block": "t1.9"}),
    ("BLOCKED in a run", item(**RUNNING), msg("BLOCKED"), None, {"state": "blocked", "block": "t1.9"}),
    ("BLOCKED settles the open reply", item(reply="t1.7"), msg("BLOCKED"), None,
     {"state": "blocked", "block": "t1.9", "reply": None}),
    ("BLOCKED of the run a reply is queued on", item(**RUNNING, reply="t1.7", queued=True), msg("BLOCKED"), None, {}),
    ("BLOCKED of an asked item (a rejecting reply's)", item(**ASKED), msg("BLOCKED"), None,
     {"state": "blocked", "block": "t1.9"}),
    # replies
    ("reply on an asked item", item(**ASKED), reply(), None,
     {"state": "open", "ask": None, "reply": "t1.9", "resolved": {**BY_ME, "how": "answered"}}),
    ("Resolve of an asked item", item(**ASKED), reply(resolve=True), None,
     {"state": "open", "ask": None, "reply": "t1.9", "resolved": {**BY_ME, "how": "resolved"}}),
    ("reply on a blocked item", item(**BLOCKED), reply(), None, {"state": "open", "block": None, "reply": "t1.9"}),
    ("reply on a running item: queued", item(**RUNNING), reply(), None, {"reply": "t1.9", "queued": True}),
    ("reply on a running item that asked", item(**RUNNING, ask="t1.4"), reply(), None,
     {"ask": None, "reply": "t1.9", "queued": True, "resolved": {**BY_ME, "how": "answered"}}),
    ("reply on a done item: a follow-up", item(**DONE), reply(), None,
     {"state": "open", "result": None, "reply": "t1.9"}),
    ("reply on an open item: more brief", item(), reply(), None, {"reply": "t1.9"}),
    ("reply after a queued one whose run ended", item(reply="t1.7"), reply(), None, {"reply": "t1.9"}),
    ("fresh reply: the next run starts a new session", item(**ASKED), reply(fresh=True), None,
     {"state": "open", "ask": None, "reply": "t1.9", "session": None, "resolved": {**BY_ME, "how": "answered"}}),
    ("reply on an unapproved item approves nothing", item(**GATED), reply(), None, {"reply": "t1.9"}),
    ("reply without ``open`` on a human item (an old board): done", item(**HUMAN), reply(), None,
     {"state": "done", "reply": "t1.9", "resolved": {**BY_ME, "how": "answered"}}),
    ("comment on an asked item: no state changes", item(**ASKED), reply(open=True), None, {"comment": "t1.9"}),
    ("comment on a reported item awaiting approval", item(**GATED, result="t1.4"), reply(open=True), None,
     {"comment": "t1.9"}),
    ("comment on a human item", item(**HUMAN), reply(open=True), None, {"comment": "t1.9"}),
    ("comment on a blocked human item lifts the block", item(**{**HUMAN, **BLOCKED}), reply(open=True), None,
     {"state": "open", "block": None, "comment": "t1.9"}),
    ("rejecting reply: its BLOCKED moves the item", item(**ASKED), reply(reject=True), None, {}),
    # Resolve / APPROVE
    ("APPROVE of a reported item", item(**GATED, result="t1.4"), msg("APPROVE"), None,
     {"state": "done", "approved": "t1.9", "resolved": {**BY_ME, "how": "approved"}}),
    ("APPROVE of an item that has not run", item(**GATED), msg("APPROVE"), None,
     {"state": "open", "approved": "t1.9", "resolved": {**BY_ME, "how": "approved"}}),
    ("APPROVE closes the question a reported item also asked", item(**GATED, result="t1.4", ask="t1.3"),
     msg("APPROVE"), None, {"state": "done", "approved": "t1.9", "ask": None, "resolved": {**BY_ME, "how": "approved"}}),
    ("RESOLVE of a human item", item(**HUMAN), msg("RESOLVE"), None,
     {"state": "done", "resolved": {**BY_ME, "how": "resolved"}}),
    # RETRY
    ("RETRY", item(**BLOCKED, attempts=3, turns=3), msg("RETRY"), None, {"state": "open", "block": None, "attempts": 0}),
    ("RETRY closes the question", item(**BLOCKED, ask="t1.3"), msg("RETRY"), None,
     {"state": "open", "block": None, "ask": None}),
    ("RETRY keeps the open reply", item(**BLOCKED, reply="t1.7", attempts=1), msg("RETRY"), None,
     {"state": "open", "block": None, "attempts": 0}),
    ("RETRY of a blocked human item: its comment turn too", item(**{**HUMAN, **BLOCKED}, comment="t1.7", comment_seen="t1.7"),
     msg("RETRY"), None, {"state": "open", "block": None, "comment_seen": None}),
    ("comment RETRY: the turn is due again, nothing else", item(**ASKED, comment="t1.7", comment_seen="t1.7", comment_failed="t1#8"),
     msg("RETRY", comment=True), None, {"comment_seen": None, "comment_failed": None}),
    # DROP
    ("DROP", item(), msg("DROP", item=None, keys=["a"]), None, {"state": "dropped"}),
    ("DROP of a running item", item(**RUNNING), msg("DROP", item=None, keys=["a"]), None, {"state": "dropped"}),
    ("DROP of a blocked item", item(**BLOCKED), msg("DROP", item=None, keys=["a"]), None, {"state": "dropped"}),
]


@pytest.mark.parametrize("row,before,event,started,changes", ROWS, ids=[r[0] for r in ROWS])
def test_transition(row, before, event, started, changes):
    assert next_state(before, event, started) == changes


DROP = msg("DROP", item=None, keys=["a"])
DROPPED = {"state": "dropped"}
# (the move, the item, the record, what the refusal says)
ILLEGAL = [
    ("REPORT of a done item", item(**DONE), msg("REPORT"), "already done"),
    ("REPORT of a dropped item", item(**DROPPED), msg("REPORT"), "already dropped"),
    ("BLOCKED of a blocked item", item(**BLOCKED), msg("BLOCKED"), "already blocked"),
    ("BLOCKED of a done item", item(**DONE), msg("BLOCKED"), "already done"),
    ("ASK of a blocked item", item(**BLOCKED), msg("ASK"), "already blocked"),
    ("ASK of a done item", item(**DONE), msg("ASK"), "already done"),
    ("ASK on a human item", item(**HUMAN), msg("ASK"), "already a question"),
    ("ASK twice", item(**ASKED), msg("ASK"), "already asked"),
    ("reply on a dropped item", item(**DROPPED), reply(), "dropped: there is nothing to reply to"),
    ("comment on a dropped item", item(**DROPPED), reply(open=True), "dropped: there is nothing to reply to"),
    ("reply on a done human item", item(**{**HUMAN, **DONE}), reply(), "done: there is nothing to reply to"),
    ("rejecting a done item", item(**DONE), reply(reject=True), "done: there is nothing to reply to"),
    ("rejecting a blocked item", item(**BLOCKED), reply(reject=True), "blocked: there is nothing to reply to"),
    ("rejecting an item that waits for no person", item(), reply(reject=True), "drop it instead"),
    ("RESOLVE of a done human item", item(**{**HUMAN, **DONE}), msg("RESOLVE"), "already done"),
    ("RESOLVE of an agent's item", item(**ASKED), msg("RESOLVE"), "closes only those"),
    ("APPROVE of an item that needs none", item(), msg("APPROVE"), "not waiting for approval"),
    ("APPROVE twice", item(approve=True, approved="t1.2"), msg("APPROVE"), "not waiting for approval"),
    ("APPROVE of a blocked item", item(**{**GATED, **BLOCKED}), msg("APPROVE"), "not waiting for approval"),
    ("RETRY of an open item", item(), msg("RETRY"), "open, not blocked"),
    ("RETRY of a done item", item(**DONE), msg("RETRY"), "done, not blocked"),
    ("RETRY of an asked item", item(**ASKED), msg("RETRY"), "asked, not blocked"),
    ("comment RETRY of an item that waits for no person", item(), msg("RETRY", comment=True), "no comment turns"),
    ("comment RETRY of a blocked item", item(**BLOCKED), msg("RETRY", comment=True), "no comment turn to retry"),
    ("comment RETRY while the turn runs", item(**ASKED, comment_run="t1#8"), msg("RETRY", comment=True), "is running"),
    ("DROP of a done item", item(**DONE), DROP, "cannot be dropped"),
    ("DROP twice", item(**DROPPED), DROP, "cannot be dropped"),
    ("run start on a done item", item(**DONE), start(), "is done"),
    ("run start on a blocked item", item(**BLOCKED), start(), "is blocked"),
    ("run start on a dropped item", item(**DROPPED), start(), "is dropped"),
]


@pytest.mark.parametrize("move,before,event,says", ILLEGAL, ids=[r[0] for r in ILLEGAL])
def test_illegal_move_is_refused(move, before, event, says):
    with pytest.raises(ItemRejected, match=says):
        next_state(before, event)
    next_state(before, event, guard=False)  # replay applies a record that is already on the board


def test_a_dropped_item_stays_dropped_whatever_comes_after():
    dropped = item(**{**RUNNING, **DROPPED})
    assert next_state(dropped, finish(outcome="dropped"), start()) == {"run": None}
    assert next_state(item(**DROPPED), msg("RETRY"), guard=False) == {}
    assert "state" not in next_state(item(**DROPPED), reply(), guard=False)


def test_stored_state_first_match_wins():
    assert stored_state(item(result="t1.4", block="t1.5", run="t1#5")) == "done"
    assert stored_state(item(**DROPPED, block="t1.5", run="t1#5")) == "dropped"
    assert stored_state(item(block="t1.5", run="t1#5", ask="t1.4")) == "blocked"
    assert stored_state(item(run="t1#5", ask="t1.4")) == "running"
    assert stored_state(item(run="t1#5", ask="t1.4"), running=False) == "asked"
    assert stored_state(item(approve=True, result="t1.4", ask="t1.3")) == "approval"  # Resolve approves its REPORT
    assert stored_state(item(approve=True, ask="t1.3")) == "asked"
    assert stored_state(item(approve=True)) == "approval"
    assert stored_state(item(**HUMAN, run="t1#5")) == "running" and stored_state(item(**HUMAN, ask="t1.3")) == "open"


def test_waits_how_names_the_root():
    assert waits_how(item(**ASKED)) == "asked" and waits_how(item(run="t1#5", ask="t1.4")) == "asked"
    assert waits_how(item(**GATED, result="t1.4")) == "approval"
    assert waits_how(item(**GATED)) is None  # not reported: it has no thread yet
    assert waits_how(item(**HUMAN)) == "question"
    assert waits_how(item()) is None and waits_how(item(**DONE)) is None
    assert waits_how(item(**{**ASKED, **BLOCKED})) is None and waits_how(item(**{**ASKED, **DROPPED})) is None


# -- fold ---------------------------------------------------------------------------------------

def patch(n, changes, key="a", cause=None):
    return {"id": f"t1#{n}", "kind": "event", "action": ITEM_UPDATED, "item": key, "changes": changes,
            "cause": cause, "author": "blast"}


def test_fold_merges_the_patches_in_board_order():
    entries = [msg("ITEM", "t1.1", key="a", title="A", role="explorer", after=["z"]),
               patch(1, {"state": "open", "attempts": 0}),
               msg("ITEM", "t1.2", key="b", title="B", role="human"),
               patch(2, {"state": "running", "run": "t1#9", "attempts": 1}),
               patch(3, {"state": "asked", "ask": "t1.3"}),
               msg("REPORT", "t1.4"),  # messages are not read: only the patches say where an item is
               patch(4, {"state": "open"}, key="b")]
    got = fold(entries)
    assert list(got) == ["a", "b"]
    assert got["a"] == {"key": "a", "title": "A", "role": "explorer", "model": None, "after": ["z"],
                        "max_attempts": 3, "final": False, "approve": False, "payload": None, "group": None,
                        "state": "asked", "run": "t1#9", "attempts": 1, "ask": "t1.3"}
    assert got["b"]["state"] == "open" and got["b"]["role"] == "human"


def test_fold_null_clears_a_field():
    entries = [msg("ITEM", "t1.1", key="a", title="A", role="explorer"),
               patch(1, {"state": "running", "run": "t1#9", "queued": True}),
               patch(2, {"state": "open", "run": None, "queued": False, "ask": None})]
    got = fold(entries)["a"]
    assert "run" not in got and "ask" not in got and got["queued"] is False and got["state"] == "open"


def test_fold_keeps_fields_it_does_not_know_and_skips_what_names_no_item():
    entries = [patch(1, {"state": "done"}, key="ghost"),  # before any ITEM of that key
               msg("ITEM", "t1.1", key="a", title="A", role="explorer"),
               patch(2, {"state": "open", "later_field": {"x": 1}}),
               patch(3, {"state": "blocked"}, key="nobody"),
               patch(4, "not an object"),
               msg("ITEM", "t1.2", key="a", title="again", role="human")]  # the first ITEM of a key wins
    got = fold(entries)
    assert list(got) == ["a"]
    assert got["a"]["later_field"] == {"x": 1} and got["a"]["title"] == "A" and got["a"]["state"] == "open"


def test_fold_of_an_item_without_patches_has_no_state():
    assert "state" not in fold([msg("ITEM", "t1.1", key="a", title="A", role="explorer")])["a"]


def test_item_changes_names_every_item_a_record_moves_and_leaves_unpatched_items_alone():
    items = {"a": item(), "b": item(key="b", **BLOCKED), "old": {"key": "old", "role": "explorer"}}
    assert item_changes(items, msg("DROP", item=None, keys=["a", "b", "old", "nobody"])) == {
        "a": {"state": "dropped"}, "b": {"state": "dropped"}}
    assert item_changes(items, msg("REPORT", item="old")) == {} and item_changes(items, msg("REPORT", item="x")) == {}
    assert item_changes(items, msg("CHECKPOINT")) == {}  # no item record
    assert item_changes(items, finish(cost_usd=2), start()) == {"a": {"cost_usd": 2.0, "session": "s1"}}  # its run's item
    assert item_changes(items, finish(), None) == {}  # a finish of no known run
    assert item_changes({}, msg("ITEM", key="n", title="n", role="explorer"))["n"]["state"] == "open"
    assert item_changes(items, msg("ITEM", key="a", title="a", role="explorer")) == {}  # already there
    with pytest.raises(ItemRejected):
        item_changes(items, msg("RETRY"))
    assert item_changes(items, msg("RETRY"), guard=False) == {}


def test_item_updated_is_an_event_with_item_changes_and_author():
    rec = new_record("event", ITEM_UPDATED, "t1#2", "t1", item="a", changes={"state": "open"}, author="blast",
                     cause="t1.1")
    assert (rec["kind"], rec["item"], rec["cause"]) == ("event", "a", "t1.1")
    assert new_record("event", ITEM_UPDATED, "t1#2", "t1", item="a", changes={"ask": None}, author="blast")
    for missing in ("item", "changes", "author"):
        fields = {"item": "a", "changes": {"state": "open"}, "author": "blast"}
        del fields[missing]
        with pytest.raises(ValueError, match=f"needs {missing}"):
            new_record("event", ITEM_UPDATED, "t1#2", "t1", **fields)
    for empty in ({}, ["state"], "open"):
        with pytest.raises(ValueError, match="non-empty changes object"):
            new_record("event", ITEM_UPDATED, "t1#2", "t1", item="a", changes=empty, author="blast")
    with pytest.raises(ValueError, match="is a event, not a msg"):
        new_record("msg", ITEM_UPDATED, "t1.2", "t1", item="a", changes={"state": "open"}, author="blast", summary="s")


def test_unpatched_finds_the_record_whose_patch_is_missing():
    entries = [msg("ITEM", "t1.1", key="a", title="A", role="explorer"),
               patch(1, {"state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0}, cause="t1.1"),
               msg("ITEM", "t1.2", key="old", title="Old", role="explorer"),  # never patched: not looked at
               msg("REPORT", "t1.3", item="old"),
               msg("ASK", "t1.4"),
               patch(2, {"state": "asked", "ask": "t1.4"}, cause="t1.4"),
               reply("t1.5", open=True)]
    assert [(rec["id"], key, changes) for rec, key, changes in unpatched(entries)] == [("t1.5", "a", {"comment": "t1.5"})]
    assert unpatched(entries + [patch(3, {"comment": "t1.5"}, cause="t1.5")]) == []
    assert unpatched(entries[:6] + [reply("t1.5", reject=True)]) == []  # a record that changes nothing owes no patch
