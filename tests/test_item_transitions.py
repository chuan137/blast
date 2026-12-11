"""The transition table of item state (docs/design/item-state.md, Transitions): ``next_state`` row
by row (the state an item is in, the record written, the ``changes`` of its ITEM_UPDATED), the
moves it refuses, and ``fold``."""
import pytest

from blast.core.common import AGENT_FINISHED, AGENT_STARTED, ITEM_UPDATED, new_record
from blast.core.items import ItemRejected, fold, item_changes, next_state, stored_state, unpatched, waits_how


def item(**fields):
    """An item as ``fold`` gives it: an explorer's, open, never run, unless ``fields`` say otherwise."""
    return {"key": "a", "title": "a", "role": "explorer", "model": None, "after": [], "max_attempts": 3,
            "final": False, "payload": None, "group": None,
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
BLOCKED = {"state": "blocked", "block": "t1.4"}
DONE = {"state": "done", "result": "t1.4"}
GATED = {"state": "open"}
HUMAN = {"role": "human"}
BY_ME = {"by": "me", "via": "t1.9"}

# (the row, the item, the record, an AGENT_FINISHED's AGENT_STARTED, the changes)
ROWS = [
    # ITEM (add)
    ("add", None, msg("ITEM", key="a", title="a", role="explorer"),
     None, {"state": "open", "attempts": 0, "turns": 0, "cost_usd": 0.0}),
    # run start
    ("run start", item(), start(), None,
     {"state": "running", "run": "t1#5", "session": "s1", "turns": 1, "attempts": 1}),
    ("run start, a restart", item(turns=1, attempts=1, session="s1"), start("t1#8", session_id="s2"), None,
     {"state": "running", "run": "t1#8", "session": "s2", "turns": 2, "attempts": 2}),
    ("run start, a reply turn: no attempt", item(turns=1, attempts=1, session="s1", reply="t1.7"),
     start("t1#8", work={"kind": "item", "reply": "t1.7"}), None, {"state": "running", "run": "t1#8", "turns": 2}),
    # run finish
    ("run finish, nothing written: open again", item(**RUNNING), finish(cost_usd=0.5), start(),
     {"state": "open", "run": None, "cost_usd": 0.5}),
    ("run finish after its REPORT", item(**{**RUNNING, **DONE}), finish(cost_usd=0.25), start(),
     {"run": None, "cost_usd": 0.25}),
    ("run finish after its BLOCKED", item(**{**RUNNING, **BLOCKED}), finish(), start(), {"run": None}),
    ("run finish in another session", item(**RUNNING), finish(session_id="s2"), start(),
     {"state": "open", "run": None, "session": "s2"}),
    ("run finish, a billing failure: no attempt", item(**RUNNING), finish(outcome="error", data={"billing_error": True}),
     start(), {"state": "open", "run": None, "attempts": 0}),
    ("run finish, abandoned: no attempt", item(**RUNNING), finish(outcome="abandoned"),
     start(), {"state": "open", "run": None, "attempts": 0}),
    ("run finish, timeout still burns the attempt", item(**RUNNING), finish(outcome="timeout"),
     start(), {"state": "open", "run": None}),
    ("run finish with a reply queued on it", item(**RUNNING, reply="t1.7", queued=True), finish(), start(),
     {"state": "open", "run": None, "queued": False}),
    ("run finish, dropped by the scheduler", item(**{**RUNNING, "state": "dropped"}), finish(outcome="dropped"),
     start(), {"run": None}),
    ("run finish of an older run: the open one stays", item(**{**RUNNING, "run": "t1#8"}), finish(cost_usd=1), start(),
     {"cost_usd": 1.0}),
    # REPORT
    ("REPORT in a run", item(**RUNNING), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT outside a run", item(), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT of an item that needs approval", item(**RUNNING),
     msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT settles the open reply", item(**RUNNING, reply="t1.7"), msg("REPORT"), None,
     {"state": "done", "result": "t1.9", "reply": None}),
    ("REPORT of the run a reply is queued on", item(**RUNNING, reply="t1.7", queued=True), msg("REPORT"), None, {}),
    ("REPORT of a blocked item", item(**BLOCKED), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    ("REPORT on a human item", item(**HUMAN), msg("REPORT"), None, {"state": "done", "result": "t1.9"}),
    # BLOCKED
    ("BLOCKED", item(), msg("BLOCKED"), None, {"state": "blocked", "block": "t1.9"}),
    ("BLOCKED in a run", item(**RUNNING), msg("BLOCKED"), None, {"state": "blocked", "block": "t1.9"}),
    ("BLOCKED settles the open reply", item(reply="t1.7"), msg("BLOCKED"), None,
     {"state": "blocked", "block": "t1.9", "reply": None}),
    ("BLOCKED of the run a reply is queued on", item(**RUNNING, reply="t1.7", queued=True), msg("BLOCKED"), None, {}),
    # replies
    ("reply on a blocked item", item(**BLOCKED), reply(), None, {"state": "open", "block": None, "reply": "t1.9"}),
    ("reply on a running item: queued", item(**RUNNING), reply(), None, {"reply": "t1.9", "queued": True}),
    ("reply on a done item: a follow-up", item(**DONE), reply(), None,
     {"state": "open", "result": None, "reply": "t1.9"}),
    ("reply on an open item: more brief", item(), reply(), None, {"reply": "t1.9"}),
    ("reply after a queued one whose run ended", item(reply="t1.7"), reply(), None, {"reply": "t1.9"}),
    ("reply without ``open`` on a human item (a person's plain reply): done", item(**HUMAN), reply(), None,
     {"state": "done", "reply": "t1.9", "resolved": {**BY_ME, "how": "answered"}}),
    ("comment on a human item", item(**HUMAN), reply(open=True), None, {"comment": "t1.9"}),
    ("comment on a blocked human item lifts the block", item(**{**HUMAN, **BLOCKED}), reply(open=True), None,
     {"state": "open", "block": None, "comment": "t1.9"}),
    # RETRY
    ("RETRY", item(**BLOCKED, attempts=3, turns=3), msg("RETRY"), None, {"state": "open", "block": None, "attempts": 0}),
    ("RETRY keeps the open reply", item(**BLOCKED, reply="t1.7", attempts=1), msg("RETRY"), None,
     {"state": "open", "block": None, "attempts": 0}),
    ("RETRY of a blocked human item: its comment turn too", item(**{**HUMAN, **BLOCKED}, comment="t1.7", comment_seen="t1.7"),
     msg("RETRY"), None, {"state": "open", "block": None, "comment_seen": None}),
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
    ("reply on a dropped item", item(**DROPPED), reply(), "dropped: there is nothing to reply to"),
    ("comment on a dropped item", item(**DROPPED), reply(open=True), "dropped: there is nothing to reply to"),
    ("reply on a done human item", item(**{**HUMAN, **DONE}), reply(), "done: there is nothing to reply to"),
    ("rejecting a done item", item(**DONE), reply(reject=True), "done: there is nothing to reply to"),
    ("rejecting a blocked item", item(**BLOCKED), reply(reject=True), "blocked: there is nothing to reply to"),
    ("rejecting an item that waits for no person", item(), reply(reject=True), "drop it instead"),
    ("RETRY of an open item", item(), msg("RETRY"), "open, not blocked"),
    ("RETRY of a done item", item(**DONE), msg("RETRY"), "done, not blocked"),
    ("comment RETRY of an item that waits for no person", item(), msg("RETRY", comment=True), "no comment turns"),
    ("comment RETRY of a blocked item", item(**BLOCKED), msg("RETRY", comment=True), "no comment turn to retry"),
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
    assert stored_state(item(block="t1.5", run="t1#5")) == "blocked"
    assert stored_state(item(run="t1#5")) == "running"
    assert stored_state(item(run="t1#5"), running=False) == "open"
    assert stored_state(item(**HUMAN, run="t1#5")) == "running"


def test_waits_how_names_the_root():
    assert waits_how(item(**HUMAN)) == "question"
    assert waits_how(item()) is None and waits_how(item(**DONE)) is None
    assert waits_how(item(**GATED, result="t1.4")) is None
    assert waits_how(item(**{**HUMAN, **BLOCKED})) is None and waits_how(item(**{**HUMAN, **DROPPED})) is None


# -- fold ---------------------------------------------------------------------------------------

def patch(n, changes, key="a", cause=None):
    return {"id": f"t1#{n}", "kind": "event", "action": ITEM_UPDATED, "item": key, "changes": changes,
            "cause": cause, "author": "blast"}


def test_fold_merges_the_patches_in_board_order():
    entries = [msg("ITEM", "t1.1", key="a", title="A", role="explorer", after=["z"]),
               patch(1, {"state": "open", "attempts": 0}),
               msg("ITEM", "t1.2", key="b", title="B", role="human"),
               patch(2, {"state": "running", "run": "t1#9", "attempts": 1}),
               patch(3, {"state": "open", "ask": "t1.3"}),
               msg("REPORT", "t1.4"),  # messages are not read: only the patches say where an item is
               patch(4, {"state": "open"}, key="b")]
    got = fold(entries)
    assert list(got) == ["a", "b"]
    assert got["a"] == {"key": "a", "input_prompt": "A", "role": "explorer", "model": None, "after": ["z"],
                        "max_attempts": 3, "final": False, "group": None,
                        "state": "open", "run": "t1#9", "attempts": 1, "ask": "t1.3"}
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
    assert got["a"]["later_field"] == {"x": 1} and got["a"]["input_prompt"] == "A" and got["a"]["state"] == "open"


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
               msg("ITEM", "t1.2", key="old", title="Old", role="explorer"),  # its ITEM patch was torn off: not looked at
               msg("REPORT", "t1.3", item="old"),
               msg("REPORT", "t1.4", item="a"),
               patch(2, {"state": "done", "result": "t1.4"}, cause="t1.4"),
               reply("t1.5", open=True)]
    assert [(rec["id"], key, changes) for rec, key, changes in unpatched(entries)] == [("t1.5", "a", {"comment": "t1.5"})]
    assert unpatched(entries + [patch(3, {"comment": "t1.5"}, cause="t1.5")]) == []
    assert unpatched(entries[:6] + [reply("t1.5", reject=True)]) == []  # a record that changes nothing owes no patch


# -- the persistent director item: WAKE and per-turn counters (interactive-planner.md §3.2) -----

def planner(**fields):
    return item(key="planner", title="Planner", role="planner", **fields)


def wake(rid="t1.20", final=False, **why):
    return {"id": rid, "kind": "msg", "action": "WAKE", "item": "planner", "author": "blast",
            "why": {"kind": "drained", "basis_id": "t1.19", **why}, "final": final,
            "summary": {"title": "Re-plan the task", "points": []}}


def test_a_wake_reopens_a_done_director_with_its_why_and_a_fresh_turn():
    before = planner(state="done", result="t1.10", reply="t1.8", yields=4, attempts=3, session="s1")
    changes = next_state(before, wake(final=True))
    assert changes == {"state": "open", "result": None, "reply": None, "yields": None, "attempts": 0,
                       "wake": {"kind": "drained", "basis_id": "t1.19"}, "final": True}
    assert "session" not in changes                       # the planner resumes its session


def test_a_wake_is_refused_on_a_worker_and_on_a_running_or_blocked_director():
    with pytest.raises(ItemRejected, match="no director"):
        next_state(item(state="done", result="t1.3"), {**wake(), "item": "a"})
    with pytest.raises(ItemRejected, match="running"):
        next_state(planner(state="running", run="t1#4"), wake())
    with pytest.raises(ItemRejected, match="blocked"):
        next_state(planner(state="blocked", block="t1.4"), wake())


def test_a_persons_message_starts_a_new_director_turn_and_resets_its_yields():
    before = planner(state="done", result="t1.10", yields=5, wake={"kind": "drained"}, final=True)
    changes = next_state(before, {**reply(), "item": "planner"})
    assert changes["state"] == "open" and changes["reply"] == "t1.9"
    assert changes["yields"] is None and changes["wake"] is None and changes["final"] is None
    # a worker's reply keeps its yields: only the director's turn budget is per turn
    assert "yields" not in next_state(item(state="done", result="t1.3", yields=2), reply())


def test_a_message_queued_behind_a_director_run_resets_the_turn_when_that_run_finishes():
    started = {**start("planner#5"), "item": "planner", "role": "planner"}
    running = planner(state="running", run="planner#5", yields=5, wake={"kind": "drained"}, final=True)
    queued = {**running, **next_state(running, {**reply(), "item": "planner"})}
    assert queued["queued"] is True and queued["yields"] == 5   # still the old turn's counters
    done = {**finish("planner#6", "planner#5"), "item": "planner"}
    changes = next_state(queued, done, started)
    assert changes["run"] is None and changes["queued"] is False
    assert changes["yields"] is None and changes["wake"] is None and changes["final"] is None
    # a worker's queued reply keeps its yields
    w = item(state="running", run="a#5", yields=2, queued=True)
    assert "yields" not in next_state(w, {**done, "item": "a"}, start("a#5"))


# -- stored ``yielding`` (docs/design/turn-continuations.md §3.1) -------------------------------

def test_yield_stores_yielding_and_the_resuming_run_clears_it():
    running = item(**RUNNING)
    yielded = {**running, **next_state(running, msg("YIELD", "t1.8"))}
    assert yielded["yielding"] == "t1.8" and yielded["yields"] == 1
    # the run that yielded finishes: the item waits on its children, still yielding
    after = {**yielded, **next_state(yielded, finish(), start())}
    assert after["yielding"] == "t1.8" and after["run"] is None
    # a comment turn does not consume the yield's return
    assert "yielding" not in next_state(after, start("t1#9", **COMMENT))
    # the resume does
    assert next_state(after, start("t1#10", work={"kind": "item", "yielded": ["c"]}))["yielding"] is None


@pytest.mark.parametrize("record", [msg("REPORT", "t1.12"), msg("BLOCKED", "t1.12", reason="x"),
                                    {"id": "t1.12", "kind": "msg", "action": "DROP", "keys": ["a"]}])
def test_a_terminal_record_clears_yielding_without_a_run_start(record):
    # a CLI ``/blast`` run: YIELD then REPORT with no AGENT_STARTED in between
    waiting = item(yielding="t1.8", yields=1)
    assert next_state(waiting, record, guard=False)["yielding"] is None


def test_a_report_of_the_run_a_reply_is_queued_on_keeps_yielding():
    running = item(**RUNNING, queued=True, reply="t1.7", yielding="t1.8")
    assert "yielding" not in next_state(running, msg("REPORT", "t1.12"))


def test_a_wake_clears_yielding():
    director = item(key="planner", role="planner", state="open", yielding="t1.8")
    wake = {"id": "t1.12", "kind": "msg", "action": "WAKE", "item": "a", "why": {"kind": "drained"}}
    assert next_state(director, wake, guard=False)["yielding"] is None


def test_a_queued_director_reply_keeps_yielding_when_the_run_finishes():
    started = {**start("planner#5"), "item": "planner", "role": "planner"}
    running = item(key="planner", role="planner", state="running", run="planner#5", queued=True,
                   reply="t1.7", yields=1, yielding="t1.8")
    changes = next_state(running, {**finish("planner#6", "planner#5"), "item": "planner"}, started)
    assert changes["yields"] is None and "yielding" not in changes
