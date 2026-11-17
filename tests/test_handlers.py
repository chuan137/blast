"""The ``planned`` task handler: a pure function from (task, why) to one planner item or Close."""
import json

import pytest

from blast.core.common import AGENT_FINISHED
from blast.core.items import (DEFAULT_LIMITS, Blocked, Item, ItemRejected, RoleTraits, Why, idle, item_state,
                              ready, validate_add, why_idle)
from blast.harness.handlers import TASK_HANDLERS, Close, Planned, director_key, task_handler
from fakes import FakeEmbedder, bound_engine

ROLES = {"explorer": RoleTraits(), "implementer": RoleTraits(writes=True),
         "planner": RoleTraits(directs="planned"), "human": RoleTraits()}


class Board:
    """A task dict with the entries the engine would have written."""

    def __init__(self, max_cost_usd=None):
        self.entries = [{"id": "t1#1", "kind": "event", "action": "TASK_CREATED"}]
        self.max_cost_usd = max_cost_usd

    def add(self, action, **kw):
        n = sum(1 for e in self.entries if e["kind"] == "msg") + 1
        self.entries.append({"id": f"t1.{n}", "kind": "msg", "action": action, **kw})
        return self

    def item(self, key, role="explorer", after=(), **kw):
        return self.add("ITEM", key=key, title=key, role=role, after=list(after), **kw)

    def report(self, key):
        return self.add("REPORT", item=key, summary="done")

    def verdict(self, key, verdict, summary="review"):
        return self.add("REPORT", item=key, summary=summary, verdict=verdict)

    def blocked(self, key, reason="no way"):
        return self.add("BLOCKED", item=key, reason=reason)

    def cost(self, usd):
        n = sum(1 for e in self.entries if e["kind"] == "event") + 1
        self.entries.append({"id": f"t1#{n}", "kind": "event", "action": AGENT_FINISHED, "started": "x",
                             "outcome": "ok", "cost_usd": usd})
        return self

    @property
    def task(self):
        return {"task": "t1", "entries": self.entries, "max_cost_usd": self.max_cost_usd}


def fire(board, handler=None):
    task = board.task
    return (handler or Planned()).on_idle(task, why_idle(task))


def test_planned_is_the_registered_handler_of_the_default_kind():
    assert isinstance(TASK_HANDLERS["planned"], Planned)
    assert task_handler({"kind": None}) is TASK_HANDLERS["planned"]
    assert Planned() == Planned(role="planner", max_directors=DEFAULT_LIMITS.directors)


def test_start_adds_one_planner_item_keyed_init():
    [item] = fire(Board())
    assert item == Item(key="planner@init", title="Plan the task", role="planner", final=False,
                        payload={"why": {"kind": "start", "blocked": [], "basis_id": "t1#1"}})


def test_drained_adds_a_planner_to_re_plan():
    b = Board().item("a").report("a")
    [item] = fire(b)
    assert item.key == "planner@replan" and item.role == "planner" and not item.final
    assert "Re-plan" in item.title
    assert item.payload == {"why": {"kind": "drained", "blocked": [], "basis_id": "t1.2"}}


def test_stuck_carries_the_blocked_items_in_the_payload():
    b = Board().item("a").item("b", after=["a"]).blocked("a", "needs a token")
    [item] = fire(b)
    assert item.key == "planner@unblock" and not item.final
    assert item.title == "Handle blocked items: a"
    assert item.payload == {"why": {"kind": "stuck", "basis_id": "t1.3",
                                    "blocked": [{"key": "a", "reason": "needs a token", "role": "explorer"}]}}
    json.dumps(item.payload)  # plain data


def test_over_budget_adds_a_final_planner_with_the_blocked_items():
    b = Board(max_cost_usd=1.0).item("a").item("b").blocked("b", "flaky").cost(2.0)
    [item] = fire(b)
    assert item.key == "planner@wrapup" and item.final
    assert "over budget" in item.title
    assert item.payload["why"] == {"kind": "over_budget", "basis_id": "t1#2",
                                   "blocked": [{"key": "b", "reason": "flaky", "role": "explorer"}]}


def test_a_blocked_planner_closes_the_task_abandoned_with_its_reason():
    b = Board().item("planner@t1#1", role="planner").blocked("planner@t1#1", "cannot read the repo")
    result = fire(b)
    assert isinstance(result, Close) and result.status == "ABANDONED"
    assert "planner@t1#1" in result.summary and "cannot read the repo" in result.summary


def test_a_blocked_planner_closes_the_task_whatever_the_kind():
    # Drained apart from the blocked planner is still `stuck`; a blocked worker beside it changes nothing.
    b = Board().item("x").report("x").item("planner@t1.2", role="planner").item("w")
    b.blocked("w", "worker").blocked("planner@t1.2", "planner gave up")
    result = fire(b)
    assert result.status == "ABANDONED" and "planner gave up" in result.summary
    # The handler reads why.blocked, not the board: any kind with a planner in it closes.
    for kind in ("start", "drained", "stuck"):
        why = Why(kind, (Blocked("planner@t1.9", "no", "planner"),), "t1.10")
        assert Planned().on_idle(b.task, why).status == "ABANDONED"


def test_a_blocked_final_planner_closes_budget_limited_instead_of_adding_another():
    b = Board(max_cost_usd=1.0).item("a").cost(2.0)
    b.item("planner@t1#2", role="planner", final=True).blocked("planner@t1#2", "crashed")
    result = fire(b)
    assert result == Close("BUDGET_LIMITED", result.summary)
    assert "planner@t1#2" in result.summary and "crashed" in result.summary


def test_the_planner_limit_closes_the_task():
    b = Board()
    for n in range(DEFAULT_LIMITS.directors):
        b.item(f"planner@p{n}", role="planner").report(f"planner@p{n}")
    result = fire(b)
    assert isinstance(result, Close) and result.status == "ABANDONED"
    assert f"limit of {DEFAULT_LIMITS.directors} planner items" in result.summary
    # ...before `add` would have rejected the next planner as a handler error:
    with pytest.raises(ItemRejected, match="at most"):
        validate_add(b.task, [Item("planner@next", "next", "planner")], roles=ROLES, from_handler=True)
    over = Board(max_cost_usd=0.5).item("planner@p", role="planner").report("planner@p").cost(1.0)
    assert fire(over, Planned(max_directors=1)).status == "BUDGET_LIMITED"


def test_one_below_the_limit_still_adds_a_planner():
    b = Board()
    for n in range(2):
        b.item(f"planner@p{n}", role="planner").report(f"planner@p{n}")
    assert isinstance(fire(b, Planned(max_directors=3)), list)
    assert isinstance(fire(b, Planned(max_directors=2)), Close)


def test_the_limit_counts_only_items_of_the_handlers_role():
    b = Board().item("decider@x", role="decider").report("decider@x").item("a").report("a")
    [item] = fire(b, Planned(max_directors=1))
    assert item.role == "planner"


@pytest.mark.parametrize("limit", [0, DEFAULT_LIMITS.directors + 1])
def test_the_planner_limit_may_not_exceed_what_add_allows(limit):
    with pytest.raises(ValueError, match="max_directors"):
        Planned(max_directors=limit)


def test_the_director_role_is_a_parameter():
    handler = Planned(role="lead", max_directors=1)
    [item] = handler.on_idle(Board().task, why_idle(Board().task))
    assert (item.key, item.role) == ("lead@init", "lead")
    b = Board().item("lead@t1#1", role="lead").blocked("lead@t1#1", "stuck")
    assert handler.on_idle(b.task, why_idle(b.task)).status == "ABANDONED"
    # A blocked `planner` is just a worker to a handler whose director is `lead`.
    b = Board().item("planner@x", role="planner").item("w").report("w").blocked("planner@x")
    [item] = Planned(role="lead").on_idle(b.task, why_idle(b.task))
    assert item.role == "lead"


def test_director_key_says_why_and_numbers_after_the_first():
    assert director_key("planner", "start", 1) == "planner@init"
    assert director_key("planner", "drained", 2) == "planner@replan-2"
    assert director_key("planner", "stuck", 3) == "planner@unblock-3"
    assert director_key("planner", "over_budget", 4) == "planner@wrapup-4"


def test_later_planners_are_numbered_and_unique():
    b = Board().item("planner@init", role="planner").report("planner@init").item("a").report("a")
    [item] = fire(b)
    assert item.key == "planner@replan-2"


def test_a_firing_replayed_after_the_add_returns_the_added_item():
    b = Board().item("a").report("a")
    why = why_idle(b.task)
    [first] = Planned().on_idle(b.task, why)
    b.add("ITEM", **first.to_fields())
    assert Planned().on_idle(b.task, why) == [first]
    assert validate_add(b.task, [first], roles=ROLES, from_handler=True) == []


def test_a_new_task_with_only_its_creation_record_yields_a_valid_key(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    task = eng.declare_task(None, title="Fresh", auto=True)
    state = eng.get_blackboard_state()["tasks"]["t1"]
    assert [e["action"] for e in state["entries"]] == ["TASK_CREATED"]
    why = why_idle(state)
    assert why.kind == "start" and why.basis_id == task
    [item] = Planned().on_idle(state, why)
    assert item.key == "planner@init"
    assert validate_add(state, [item], roles=ROLES, from_handler=True) == [item]
    assert eng.add_items("t1", [item], roles=ROLES, author="blast", from_handler=True) == [item.key]


# -- the manual handler ---------------------------------------------------------------------

def test_manual_waits_for_items_and_for_a_person_on_a_blocked_item():
    from blast.harness.handlers import Manual, Wait
    assert isinstance(fire(Board(), Manual()), Wait)
    stuck = fire(Board().item("a").blocked("a", "no access"), Manual())
    assert isinstance(stuck, Wait) and "a: no access" in stuck.reason


def test_manual_resolves_when_drained_and_lists_report_headlines():
    from blast.harness.handlers import Manual
    board = Board().item("a").item("b", after=["a"]).report("a").report("b")
    res = fire(board, Manual())
    assert isinstance(res, Close) and res.status == "RESOLVED"
    assert "- a: done" in res.summary and "- b: done" in res.summary


def test_manual_closes_budget_limited_over_budget():
    from blast.harness.handlers import Manual
    res = fire(Board(max_cost_usd=1.0).item("a").cost(2.0), Manual())
    assert isinstance(res, Close) and res.status == "BUDGET_LIMITED"


def test_manual_is_registered():
    from blast.harness.handlers import Manual
    assert isinstance(task_handler({"kind": "manual"}), Manual)


# -- replies (docs/design/item-threads.md) ---------------------------------------------------

def test_a_follow_up_reopens_only_its_item_not_its_done_dependants():
    b = Board().item("a").item("b", after=["a"]).item("c", after=["b"]).report("a").report("b").report("c")
    assert idle(b.task, frozenset())
    b.add("HUMAN_REPLY", item="a", text="one more thing", reject=False)
    assert [it.key for it in ready(b.task)] == ["a"] and not idle(b.task, frozenset())
    assert item_state(b.task, "b") == "done" and item_state(b.task, "c") == "done"
    b.report("a")  # the follow-up's REPORT supersedes the first; b and c stay done
    assert [item_state(b.task, k) for k in "abc"] == ["done"] * 3 and ready(b.task) == []
    [item] = fire(b)  # drained again: a new planner judges the new report
    assert item.key == "planner@replan" and item.payload["why"]["basis_id"] == b.entries[-1]["id"]


def test_a_reply_on_a_blocked_item_takes_it_out_of_stuck():
    b = Board().item("a").item("b", after=["a"]).blocked("a", "Retries exhausted")
    assert why_idle(b.task).kind == "stuck"
    b.add("HUMAN_REPLY", item="a", text="the port is 8443", reject=False)
    assert [it.key for it in ready(b.task)] == ["a"] and not idle(b.task, frozenset())


def test_manual_waits_for_a_person_on_a_challenge_instead_of_resolving():
    from blast.harness.handlers import Manual, Wait
    board = Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
    board.verdict("review", "CHALLENGE", "criterion not met")
    res = fire(board, Manual())
    assert isinstance(res, Wait) and "review: criterion not met" in res.reason


def test_manual_resolves_after_an_endorse_and_after_a_challenge_was_answered():
    from blast.harness.handlers import Manual
    ok = Board().item("a").item("review", role="reviewer", after=["a"]).report("a").verdict("review", "ENDORSE")
    assert fire(ok, Manual()).status == "RESOLVED"
    fixed = (Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
             .verdict("review", "CHALLENGE").item("fix").report("fix"))
    assert fire(fixed, Manual()).status == "RESOLVED"


def test_manual_resolves_when_a_retried_review_endorses():
    from blast.harness.handlers import Manual, challenges
    board = (Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
             .verdict("review", "CHALLENGE", "criterion not met"))
    board.add("RETRY", item="review", summary="retry review")
    assert challenges(board.entries) == []  # the retry answers it: a re-review is pending
    board.verdict("review", "ENDORSE")
    assert fire(board, Manual()).status == "RESOLVED"


def test_planned_payload_carries_the_unanswered_challenge():
    board = Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
    board.verdict("review", "CHALLENGE", "claim is false")
    [item] = fire(board)
    assert item.payload["why"]["challenged"] == [{"item": "review", "summary": "claim is false"}]
    ok = Board().item("a").report("a")
    assert "challenged" not in fire(ok)[0].payload["why"]
