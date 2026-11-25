"""``on_idle(task)``: a pure function from the idle task to one planner item, Close or Wait (design §6.3)."""
import json

import pytest

from blast.core.common import AGENT_FINISHED, summary_of
from blast.core.items import (DEFAULT_LIMITS, Blocked, Item, ItemRejected, RoleTraits, Why, idle, item_state,
                              ready, validate_add, why_idle)
from blast.harness.handlers import Close, Wait, director_key, on_idle
from fakes import FakeEmbedder, bound_engine, patches_for

ROLES = {"explorer": RoleTraits(), "implementer": RoleTraits(writes=True),
         "planner": RoleTraits(directs="planned"), "human": RoleTraits()}


class Board:
    """A task dict with the entries the engine would have written."""

    def __init__(self, max_cost_usd=None, director=None):
        self.entries = [{"id": "t1#1", "kind": "event", "action": "TASK_CREATED"}]
        self.max_cost_usd = max_cost_usd
        self.director = director

    def add(self, action, **kw):
        n = sum(1 for e in self.entries if e["kind"] == "msg") + 1
        if isinstance(kw.get("summary"), str):  # the engine's writers split text the same way
            kw["summary"] = summary_of(kw["summary"])
        self.entries.append({"id": f"t1.{n}", "kind": "msg", "action": action, **kw})
        return self

    def planned(self):
        """Start as a planner-directed task: a finished ``planner@init`` is on the board."""
        return self.item("planner@init", role="planner").report("planner@init")

    def item(self, key, role="explorer", after=(), **kw):
        return self.add("ITEM", key=key, title=key, role=role, after=list(after), **kw)

    def report(self, key):
        return self.add("REPORT", item=key, summary={"title": "done", "points": []})

    def verdict(self, key, verdict, summary="review"):
        """A review's REPORT: its form says ``fail`` for a CHALLENGE, ``pass`` for an ENDORSE."""
        return self.add("REPORT", item=key, summary={"title": summary, "points": []},
                        form={"verdict": "fail" if verdict == "CHALLENGE" else "pass"})

    def blocked(self, key, reason="no way"):
        return self.add("BLOCKED", item=key, summary={"title": reason, "points": []})

    def cost(self, usd):
        n = sum(1 for e in self.entries if e["kind"] == "event") + 1
        self.entries.append({"id": f"t1#{n}", "kind": "event", "action": AGENT_FINISHED, "started": "x",
                             "outcome": "ok", "cost_usd": usd})
        return self

    @property
    def task(self):
        return {"task": "t1", "entries": self.entries, "patches": patches_for(self.entries),
                "max_cost_usd": self.max_cost_usd, "director": self.director}


def fire(board, **kw):
    task = board.task
    return on_idle(task, why_idle(task), **kw)


def test_start_adds_one_planner_item_keyed_init():
    [item] = fire(Board())
    assert item == Item(key="planner@init", title="Plan the task", role="planner", final=False,
                        why={"kind": "start", "blocked": [], "basis_id": "t1#1"})


def test_drained_adds_a_planner_to_re_plan():
    b = Board().planned().item("a").report("a")
    [item] = fire(b)
    assert item.key == "planner@replan-2" and item.role == "planner" and not item.final
    assert "Re-plan" in item.title
    assert item.why == {"kind": "drained", "blocked": [], "basis_id": "t1.4"}


def test_stuck_carries_the_blocked_items_in_its_why():
    b = Board().planned()
    b.item("a").item("b", after=["a"]).blocked("a", "needs a token")
    [item] = fire(b)
    assert item.key == "planner@unblock-2" and not item.final
    assert item.title == "Unblock the task: a"
    assert item.why == {"kind": "stuck", "basis_id": "t1.5",
                        "blocked": [{"key": "a", "reason": "needs a token", "role": "explorer"}]}
    json.dumps(item.why)  # plain data


def test_over_budget_adds_a_final_planner_with_the_blocked_items():
    b = Board(max_cost_usd=1.0).planned().item("a").item("b").blocked("b", "flaky").cost(2.0)
    [item] = fire(b)
    assert item.key == "planner@wrapup-2" and item.final
    assert "Wrap up" in item.title
    assert item.why == {"kind": "over_budget", "basis_id": "t1#2",
                                   "blocked": [{"key": "b", "reason": "flaky", "role": "explorer"}]}


def test_a_blocked_planner_waits_for_a_person_with_its_reason():
    b = Board().item("planner@t1#1", role="planner").blocked("planner@t1#1", "cannot read the repo")
    result = fire(b)
    assert isinstance(result, Wait)
    assert "waiting for a person to retry or drop it" in result.reason
    assert "planner@t1#1" in result.reason and "cannot read the repo" in result.reason


def test_a_blocked_planner_waits_whatever_the_kind():
    # Drained apart from the blocked planner is still `stuck`; a blocked worker beside it changes nothing.
    b = Board().item("x").report("x").item("planner@t1.2", role="planner").item("w")
    b.blocked("w", "worker").blocked("planner@t1.2", "planner gave up")
    result = fire(b)
    assert isinstance(result, Wait) and "planner gave up" in result.reason
    # The handler reads why.blocked, not the board: any kind but over budget with a planner in it waits.
    for kind in ("start", "drained", "stuck"):
        why = Why(kind, (Blocked("planner@t1.9", "no", "planner"),), "t1.10")
        assert isinstance(on_idle(b.task, why), Wait)
    over = Why("over_budget", (Blocked("planner@t1.9", "no", "planner"),), "t1.10")
    assert on_idle(b.task, over).outcome == "BUDGET_LIMITED"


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
    assert isinstance(result, Close) and result.outcome == "ABANDONED"
    assert f"limit of {DEFAULT_LIMITS.directors} planner items" in result.summary
    # ...before `add` would have rejected the next planner as a handler error:
    with pytest.raises(ItemRejected, match="at most"):
        validate_add(b.task, [Item("planner@next", "next", "planner")], roles=ROLES, from_handler=True)
    over = Board(max_cost_usd=0.5).item("planner@p", role="planner").report("planner@p").cost(1.0)
    assert fire(over, max_directors=1).outcome == "BUDGET_LIMITED"


def test_one_below_the_limit_still_adds_a_planner():
    b = Board()
    for n in range(2):
        b.item(f"planner@p{n}", role="planner").report(f"planner@p{n}")
    assert isinstance(fire(b, max_directors=3), list)
    assert isinstance(fire(b, max_directors=2), Close)


def test_the_limit_counts_only_items_of_the_handlers_role():
    b = Board().planned().item("decider@x", role="decider").report("decider@x").item("a").report("a")
    [item] = fire(b, max_directors=2)
    assert item.role == "planner"


@pytest.mark.parametrize("limit", [0, DEFAULT_LIMITS.directors + 1])
def test_the_planner_limit_may_not_exceed_what_add_allows(limit):
    with pytest.raises(ValueError, match="max_directors"):
        fire(Board(), max_directors=limit)


def test_the_director_role_is_a_parameter():
    lead = {"role": "lead", "max_directors": 1}
    [item] = fire(Board(), **lead)
    assert (item.key, item.role) == ("lead@init", "lead")
    b = Board().item("lead@t1#1", role="lead").blocked("lead@t1#1", "stuck")
    assert isinstance(fire(b, **lead), Wait)
    # A blocked `planner` is just a worker to a handler whose director is `lead`.
    b = Board().item("planner@x", role="planner").item("w").report("w").blocked("planner@x")
    b.item("lead@t1#9", role="lead").report("lead@t1#9")
    [item] = fire(b, role="lead")
    assert item.role == "lead"


def test_director_key_says_why_and_numbers_after_the_first():
    assert director_key("planner", "start", 1) == "planner@init"
    assert director_key("planner", "drained", 2) == "planner@replan-2"
    assert director_key("planner", "stuck", 3) == "planner@unblock-3"
    assert director_key("planner", "over_budget", 4) == "planner@wrapup-4"


def test_later_planners_are_numbered_and_unique():
    b = Board().planned().item("a").report("a")
    [item] = fire(b)
    assert item.key == "planner@replan-2"


def test_a_firing_replayed_after_the_add_returns_the_added_item():
    b = Board().planned().item("a").report("a")
    why = why_idle(b.task)
    [first] = on_idle(b.task, why)
    b.add("ITEM", **first.to_fields())
    assert on_idle(b.task, why) == [first]
    assert validate_add(b.task, [first], roles=ROLES, from_handler=True) == []


def test_a_new_task_with_only_its_creation_record_yields_a_valid_key(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    task = eng.declare_task(None, title="Fresh", auto=True)
    state = eng.get_blackboard_state()["tasks"]["t1"]
    assert [e["action"] for e in state["entries"]] == ["TASK_CREATED"]
    why = why_idle(state)
    assert why.kind == "start" and why.basis_id == task
    [item] = on_idle(state, why)
    assert item.key == "planner@init"
    [bound] = validate_add(state, [item], roles=ROLES, from_handler=True)
    assert bound.key == item.key and bound.template == "planner@1"
    assert eng.add_items("t1", [item], roles=ROLES, author="blast", from_handler=True) == [item.key]


# -- the routes: next = done closes, an empty next calls the planner --------------------------

def test_every_route_at_done_closes_resolved_and_staged_items_do_not_count():
    b = Board().item("a", next="b").item("b", after=["a"], next="done").item("spare", staged=True)
    b.add("REPORT", item="a", summary="ok", next=["b"]).add("REPORT", item="b", summary="ok", next=["done"])
    res = fire(b)
    assert isinstance(res, Close) and res.outcome == "RESOLVED"


def test_route_close_summary_is_the_latest_non_logic_report():
    b = Board().item("a", next="b").item("b", after=["a"], next="done")
    b.add("REPORT", item="a", summary="first", next=["b"]).add("REPORT", item="b", summary="Real conclusion.", next=["done"])
    res = fire(b)
    assert isinstance(res, Close) and res.summary == "Real conclusion."


def test_a_done_item_whose_next_came_out_empty_calls_the_planner():
    b = Board().planned().item("review", role="reviewer", next={"pass": "merge", "fail": None})
    b.item("merge", staged=True).add("REPORT", item="review", summary="fails", next=None, form={"verdict": "fail"})
    [item] = fire(b)
    assert item.key == "planner@unblock-2" and item.why["dead_ends"] == ["review"]
    assert item.title == "Unblock the task: review"


def test_a_done_item_that_never_had_a_next_is_no_dead_end():
    b = Board().planned().item("a").report("a")
    [item] = fire(b)
    assert item.key == "planner@replan-2"      # older boards: the planner judges the reports


def test_a_flow_task_waits_instead_of_closing_abandoned_on_a_blocked_item():
    b = Board().item("a").blocked("a", "no access")
    task = {**b.task, "flow": "f"}
    res = on_idle(task, why_idle(task), flows={"f": object()})
    assert isinstance(res, Wait) and "a: no access" in res.reason


def test_a_flow_task_over_budget_closes_budget_limited():
    b = Board(max_cost_usd=1.0).item("a").cost(2.0)
    task = {**b.task, "flow": "f"}
    assert on_idle(task, why_idle(task), flows={"f": object()}).outcome == "BUDGET_LIMITED"


# -- replies (docs/design/item-threads.md) ---------------------------------------------------

def test_a_follow_up_reopens_only_its_item_not_its_done_dependants():
    b = Board().planned().item("a").item("b", after=["a"]).item("c", after=["b"])
    b.report("a").report("b").report("c")
    assert idle(b.task, frozenset())
    b.add("HUMAN_REPLY", item="a", text="one more thing", reject=False)
    assert [it.key for it in ready(b.task)] == ["a"] and not idle(b.task, frozenset())
    assert item_state(b.task, "b") == "done" and item_state(b.task, "c") == "done"
    b.report("a")  # the follow-up's REPORT supersedes the first; b and c stay done
    assert [item_state(b.task, k) for k in "abc"] == ["done"] * 3 and ready(b.task) == []
    [item] = fire(b)  # drained again: a new planner judges the new report
    assert item.key == "planner@replan-2" and item.why["basis_id"] == b.entries[-1]["id"]


def test_a_reply_on_a_blocked_item_takes_it_out_of_stuck():
    b = Board().item("a").item("b", after=["a"]).blocked("a", "Retries exhausted")
    assert why_idle(b.task).kind == "stuck"
    b.add("HUMAN_REPLY", item="a", text="the port is 8443", reject=False)
    assert [it.key for it in ready(b.task)] == ["a"] and not idle(b.task, frozenset())


def test_a_retried_review_answers_its_challenge():
    from blast.harness.handlers import challenges
    board = (Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
             .verdict("review", "CHALLENGE", "criterion not met"))
    board.add("RETRY", item="review", summary="retry review")
    assert challenges(board.entries) == []  # the retry answers it: a re-review is pending


def test_planned_why_carries_the_unanswered_challenge():
    board = Board().planned().item("a").item("review", role="reviewer", after=["a"]).report("a")
    board.verdict("review", "CHALLENGE", "claim is false")
    [item] = fire(board)
    assert item.why["challenged"] == [{"item": "review", "summary": "claim is false"}]
    ok = Board().planned().item("a").report("a")
    assert "challenged" not in fire(ok)[0].why


# -- human-seeded tasks: items added by a person, no planner item (never spawn one) ------------

def test_a_human_seeded_task_resolves_when_every_item_is_done():
    res = fire(Board().item("a").item("b", after=["a"]).report("a").report("b"))
    assert isinstance(res, Close) and res.outcome == "RESOLVED"
    assert res.summary.startswith("Every item is done or dropped.") and "- a (done)" in res.summary


def test_a_human_seeded_task_waits_on_a_blocked_item():
    res = fire(Board().item("a").blocked("a", "needs a token"))
    assert isinstance(res, Wait) and "a: needs a token" in res.reason


def test_a_human_seeded_task_waits_on_a_dead_end():
    b = Board().item("review", role="reviewer", next={"pass": "merge", "fail": None}).item("merge", staged=True)
    b.add("REPORT", item="review", summary="fails", next=None, form={"verdict": "fail"})
    res = fire(b)
    assert isinstance(res, Wait) and "no next step after review" in res.reason


def test_a_human_seeded_task_waits_on_an_unanswered_challenge():
    b = Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
    b.verdict("review", "CHALLENGE", "claim is false")
    res = fire(b)
    assert isinstance(res, Wait) and "CHALLENGEd" in res.reason and "claim is false" in res.reason


def test_a_human_seeded_task_waits_on_a_form_fail_verdict_without_next():
    b = Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
    b.add("REPORT", item="review", summary="claim is false", form={"verdict": "fail", "findings": "bad"})
    res = fire(b)
    assert isinstance(res, Wait) and "claim is false" in res.reason


def test_a_human_seeded_task_over_budget_closes_budget_limited():
    b = Board(max_cost_usd=1.0).item("a").cost(2.0)
    assert fire(b) == Close("BUDGET_LIMITED", "The task is over budget.")


def test_an_unanswered_challenge_stops_a_planned_task_closing_via_routes_done():
    b = Board().planned().item("a", next="done").item("review", role="reviewer", after=["a"])
    b.add("REPORT", item="a", summary="ok", next=["done"]).verdict("review", "CHALLENGE", "nope")
    [item] = fire(b)
    assert item.key.startswith("planner@") and item.why["challenged"]


# -- a director setting hands a manual task to a planner or chair -------------------------------

def test_a_task_with_a_director_setting_escalates_to_it_instead_of_a_person():
    [item] = fire(Board(director="chair").item("a").report("a"))
    assert item.role == "chair" and item.key.startswith("chair@")
    [item] = fire(Board(director="planner").item("a").report("a"))
    assert item.role == "planner"


def test_a_chair_item_without_a_planner_makes_the_chair_the_director():
    [item] = fire(Board().item("c", role="chair").report("c"))
    assert item.role == "chair"
