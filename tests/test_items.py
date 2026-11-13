"""Work items: item state, idle, why_idle and add validation as pure functions of the board."""
import pytest

from blast.core.common import AGENT_FINISHED, MESSAGE_ACTIONS
from blast.core.items import (
    Item, ItemLimits, ItemRejected, RoleTraits, dependants, held, idle, item_state, items_of,
    over_budget, ready, run_cost, validate_add, waits_on_person, why_idle,
)

ROLES = {
    "explorer": RoleTraits(),
    "implementer": RoleTraits(writes=True),
    "human": RoleTraits(),
    "planner": RoleTraits(directs="planned"),
    "pinned": RoleTraits(models=frozenset({"opus"})),
}


class Board:
    """Builds a task dict with the entries the engine would have written."""

    def __init__(self, max_cost_usd=None):
        self.entries = []
        self.max_cost_usd = max_cost_usd

    def add(self, action, **kw):
        self.entries.append({"id": f"t1.{len(self.entries) + 1}", "kind": "msg", "action": action, **kw})
        return self

    def item(self, key, role="explorer", after=(), **kw):
        return self.add("ITEM", key=key, title=key, role=role, after=list(after), **kw)

    def report(self, key):
        return self.add("REPORT", item=key, summary="done")

    def blocked(self, key, reason="no"):
        return self.add("BLOCKED", item=key, reason=reason)

    def cost(self, usd):
        self.entries.append({"id": f"t1#{len(self.entries) + 1}", "kind": "event", "action": AGENT_FINISHED,
                             "started": "x", "outcome": "ok", "cost_usd": usd})
        return self

    @property
    def task(self):
        return {"task": "t1", "entries": self.entries, "max_cost_usd": self.max_cost_usd}


def state(b, key, running=()):
    return item_state(b.task, key, running)


def keys(items):
    return [i.key for i in items]


def mk(key, role="explorer", **kw):
    return Item(key=key, title=key, role=role, **kw)


def add(b, *items, **kw):
    kw.setdefault("roles", ROLES)
    return validate_add(b.task, list(items), **kw)


# -- records --------------------------------------------------------------------------------

def test_new_actions_are_message_actions():
    assert {"ITEM", "DROP", "RETRY", "HOLD", "RELEASE", "APPROVE"} <= MESSAGE_ACTIONS


def test_items_of_reads_fields_in_board_order():
    b = Board().item("b", model="opus", after=["a"], final=True, payload={"x": 1}, group="g").item("a")
    got = items_of(b.entries)
    assert list(got) == ["b", "a"]
    assert got["b"] == Item(key="b", title="b", role="explorer", model="opus", after=("a",), final=True,
                            payload={"x": 1}, group="g")
    assert got["a"].after == () and got["a"].max_attempts == 3 and got["a"].approve is False


# -- item state: one test per row -------------------------------------------------------------

def test_state_done_by_report():
    assert state(Board().item("a").report("a"), "a") == "done"


def test_state_done_by_accepting_human_reply_only_for_human_items():
    b = Board().item("q", role="human").add("HUMAN_REPLY", item="q", text="yes", reject=False)
    assert state(b, "q") == "done"
    b = Board().item("q").add("HUMAN_REPLY", item="q", text="yes", reject=False)
    assert state(b, "q") == "ready"
    b = Board().item("q", role="human").add("HUMAN_REPLY", item="q", text="no", reject=True)
    assert state(b, "q") == "waiting"


def test_state_dropped():
    assert state(Board().item("a").add("DROP", keys=["a"], reason="r"), "a") == "dropped"


def test_state_blocked_until_retry():
    b = Board().item("a").blocked("a")
    assert state(b, "a") == "blocked"
    b.add("RETRY", item="a")
    assert state(b, "a") == "ready"
    b.blocked("a")
    assert state(b, "a") == "blocked"


def test_state_running_from_the_running_set():
    b = Board().item("a")
    assert state(b, "a", {"a"}) == "running"
    assert state(b, "a", set()) == "ready"


def test_state_ready_and_waiting_on_dependencies():
    b = Board().item("a").item("b", after=["a"])
    assert state(b, "a") == "ready" and state(b, "b") == "waiting"
    b.report("a")
    assert state(b, "b") == "ready"


def test_state_human_item_is_never_ready():
    b = Board().item("q", role="human")
    assert state(b, "q") == "waiting"
    assert ready(b.task) == []


def test_state_approve_item_needs_approval():
    b = Board().item("w", approve=True)
    assert state(b, "w") == "waiting"
    b.add("APPROVE", item="w")
    assert state(b, "w") == "ready"


def test_state_held_task_has_no_ready_items():
    b = Board().item("a").add("HOLD", reason="wait")
    assert state(b, "a") == "waiting" and ready(b.task) == []
    b.add("RELEASE", reason="go")
    assert state(b, "a") == "ready"


def test_state_first_match_wins():
    # done beats dropped, dropped beats blocked, blocked beats running, running beats ready
    b = Board().item("a").report("a").add("DROP", keys=["a"], reason="r")
    assert state(b, "a") == "done"
    b = Board().item("a").blocked("a").add("DROP", keys=["a"], reason="r")
    assert state(b, "a") == "dropped"
    b = Board().item("a").blocked("a")
    assert state(b, "a", {"a"}) == "blocked"
    b = Board().item("a").blocked("a").report("a")
    assert state(b, "a") == "done"
    b = Board().item("a", role="human").add("HUMAN_REPLY", item="a", text="x", reject=False).blocked("a")
    assert state(b, "a") == "done"


def test_unknown_key_is_a_key_error():
    with pytest.raises(KeyError):
        state(Board(), "nope")


# -- held, budget, ready ----------------------------------------------------------------------

def test_held_follows_last_hold_or_release():
    b = Board()
    assert not held(b.task)
    b.add("HOLD", reason="x")
    assert held(b.task)
    b.add("RELEASE", reason="x")
    assert not held(b.task)
    b.add("HOLD", reason="y")
    assert held(b.task)


def test_over_budget_reuses_run_cost():
    assert not over_budget(Board().cost(9).task)  # no cap
    b = Board(max_cost_usd=5).cost(2)
    assert not over_budget(b.task)
    b.cost(3)
    assert over_budget(b.task)


def test_run_cost_sums_only_numeric_costs_of_finished_runs():
    entries = [{"action": AGENT_FINISHED, "cost_usd": cost} for cost in (True, None, "1.5", 0.25, 0.5)]
    entries.append({"action": "AGENT_STARTED", "cost_usd": 9})
    assert run_cost(entries) == 0.75
    assert not over_budget({"entries": entries, "max_cost_usd": True})  # a bool cap is no cap


def test_over_budget_task_readies_only_final_items():
    b = Board(max_cost_usd=1).item("a").item("f", final=True).cost(1)
    assert keys(ready(b.task)) == ["f"]
    assert keys(ready(Board(max_cost_usd=1).item("a").item("f", final=True).task)) == ["a", "f"]


def test_ready_skips_running_items():
    b = Board().item("a").item("b")
    assert keys(ready(b.task, {"a"})) == ["b"]


# -- waiting on a person, idle ----------------------------------------------------------------

def test_waits_on_person_needs_dependencies_done():
    b = Board().item("a").item("q", role="human", after=["a"]).item("w", approve=True, after=["a"])
    assert not waits_on_person(b.task, "q") and not waits_on_person(b.task, "w")
    b.report("a")
    assert waits_on_person(b.task, "q") and waits_on_person(b.task, "w")
    b.add("APPROVE", item="w").add("HUMAN_REPLY", item="q", text="ok", reject=False)
    assert not waits_on_person(b.task, "q") and not waits_on_person(b.task, "w")


def test_idle_empty_task_and_busy_tasks():
    assert idle(Board().task)
    b = Board().item("a")
    assert not idle(b.task)  # a is ready
    assert not idle(b.task, {"a"})  # a is running
    assert not idle(Board().item("a").add("HOLD", reason="x").task)


def test_idle_when_everything_is_finished():
    assert idle(Board().item("a").report("a").item("b").add("DROP", keys=["b"], reason="r").task)


def test_person_item_keeps_task_from_idle_once_dependencies_are_done():
    b = Board().item("a").report("a").item("q", role="human", after=["a"])
    assert not idle(b.task)
    b = Board().item("a").report("a").item("w", approve=True, after=["a"])
    assert not idle(b.task)


@pytest.mark.parametrize("gated", [{"role": "human"}, {"approve": True}])
def test_person_item_with_blocked_dependency_does_not_keep_task_from_idle(gated):
    b = Board().item("a").blocked("a").item("g", after=["a"], **{"role": "explorer", **gated})
    assert state(b, "g") == "waiting" and not waits_on_person(b.task, "g")
    assert idle(b.task)
    assert why_idle(b.task).kind == "stuck"


def test_over_budget_task_with_only_nonfinal_ready_items_is_idle():
    b = Board(max_cost_usd=1).item("a").cost(2)
    assert idle(b.task)


# -- why_idle ---------------------------------------------------------------------------------

def test_why_start_for_a_task_without_items():
    b = Board().add("PROPOSE", summary="x")
    w = why_idle(b.task)
    assert (w.kind, w.blocked, w.basis_id) == ("start", (), "t1.1")


def test_why_drained():
    b = Board().item("a").report("a").item("b").add("DROP", keys=["b"], reason="r")
    w = why_idle(b.task)
    assert w.kind == "drained" and w.blocked == () and w.basis_id == b.entries[-1]["id"]


def test_why_stuck_lists_blocked_items_with_reasons():
    b = Board().item("a", role="planner").blocked("a", "boom").item("b", after=["a"])
    w = why_idle(b.task)
    assert w.kind == "stuck"
    assert [(x.key, x.reason, x.role) for x in w.blocked] == [("a", "boom", "planner")]


def test_why_over_budget_still_lists_blocked():
    b = Board(max_cost_usd=1).item("a").blocked("a", "bad").item("c").cost(5)
    w = why_idle(b.task)
    assert w.kind == "over_budget" and [x.key for x in w.blocked] == ["a"]


def test_why_over_budget_beats_stuck_and_drained():
    b = Board(max_cost_usd=1).item("a").report("a").cost(1)
    assert why_idle(b.task).kind == "over_budget"


def test_why_dependency_held_back_by_budget():
    b = Board(max_cost_usd=1).item("a").item("b", after=["a"]).cost(1)
    assert idle(b.task) and why_idle(b.task).kind == "over_budget"


def test_why_basis_id_is_the_last_entry_id():
    b = Board().item("a").blocked("a")
    assert why_idle(b.task).basis_id == "t1.2"
    b.add("RETRY", item="a")
    assert why_idle(b.task).basis_id == "t1.3"


# -- dependants -------------------------------------------------------------------------------

def test_dependants_are_transitive_and_exclude_the_keys():
    b = (Board().item("a").item("b", after=["a"]).item("c", after=["b"]).item("d", after=["a", "x0"])
         .item("e"))
    assert dependants(b.task, ["a"]) == {"b", "c", "d"}
    assert dependants(b.task, ["b"]) == {"c"}
    assert dependants(b.task, ["a", "b"]) == {"c", "d"}
    assert dependants(b.task, ["e"]) == set()


# -- validate_add -----------------------------------------------------------------------------

def test_add_returns_new_items():
    b = Board()
    got = add(b, mk("a"), mk("b", after=("a",)))
    assert keys(got) == ["a", "b"]


@pytest.mark.parametrize("key", ["a:b", "a@b", ""])
def test_add_rejects_bad_keys(key):
    with pytest.raises(ItemRejected, match="key"):
        add(Board(), mk(key))


def test_add_allows_at_sign_only_from_handler():
    assert keys(add(Board(), mk("planner@t1.4", role="planner"), from_handler=True)) == ["planner@t1.4"]
    with pytest.raises(ItemRejected, match="@"):
        add(Board(), mk("planner@t1.4"), from_handler=False)


def test_add_still_rejects_colon_from_handler():
    with pytest.raises(ItemRejected, match=":"):
        add(Board(), mk("a:b"), from_handler=True)


def test_add_rejects_unknown_after():
    with pytest.raises(ItemRejected, match="unknown item 'ghost'"):
        add(Board(), mk("a", after=("ghost",)))


def test_add_accepts_after_on_the_board_or_in_the_batch():
    b = Board().item("a")
    assert keys(add(b, mk("c", after=("b", "a")), mk("b"))) == ["c", "b"]


def test_add_rejects_dropped_after():
    b = Board().item("a").add("DROP", keys=["a"], reason="r")
    with pytest.raises(ItemRejected, match="dropped"):
        add(b, mk("b", after=("a",)))


def test_add_rejects_cycles():
    with pytest.raises(ItemRejected, match="cycle"):
        add(Board(), mk("a", after=("b",)), mk("b", after=("a",)))
    with pytest.raises(ItemRejected, match="cycle|itself"):
        add(Board(), mk("a", after=("a",)))
    with pytest.raises(ItemRejected, match="cycle"):
        add(Board(), mk("a", after=("c",)), mk("b", after=("a",)), mk("c", after=("b",)))


def test_add_rejects_over_the_item_limit():
    b = Board().item("a").item("b")
    assert keys(add(b, mk("c"), limits=ItemLimits(items=3))) == ["c"]
    with pytest.raises(ItemRejected, match="at most 3 items"):
        add(b, mk("c"), mk("d"), limits=ItemLimits(items=3))


def test_add_rejects_over_the_director_limit():
    b = Board().item("p1", role="planner")
    with pytest.raises(ItemRejected, match="director"):
        add(b, mk("p2", role="planner"), from_handler=True, limits=ItemLimits(directors=1))
    assert keys(add(b, mk("w"), limits=ItemLimits(directors=1))) == ["w"]


def test_default_limits_are_50_and_10():
    assert ItemLimits() == ItemLimits(items=50, directors=10)


def test_add_rejects_director_roles_unless_from_handler():
    with pytest.raises(ItemRejected, match="director"):
        add(Board(), mk("p", role="planner"))
    assert keys(add(Board(), mk("p", role="planner"), from_handler=True)) == ["p"]


def test_add_rejects_unknown_role_and_disallowed_model():
    with pytest.raises(ItemRejected, match="unknown role"):
        add(Board(), mk("a", role="wizard"))
    with pytest.raises(ItemRejected, match="model"):
        add(Board(), mk("a", role="pinned", model="haiku"))
    assert keys(add(Board(), mk("a", role="pinned", model="opus"))) == ["a"]


def test_add_skips_an_identical_item_already_on_the_board():
    b = Board().item("a", payload={"x": 1})
    same = Item.from_record(b.entries[0])
    assert add(b, same, mk("b")) == [mk("b")]
    assert add(b, same) == []


def test_add_skips_an_identical_item_repeated_in_the_batch():
    assert keys(add(Board(), mk("a"), mk("a"))) == ["a"]


def test_add_rejects_same_key_with_different_content():
    b = Board().item("a")
    with pytest.raises(ItemRejected, match="different content"):
        add(b, mk("a", payload="other"))
    with pytest.raises(ItemRejected, match="different content"):
        add(Board(), mk("a"), Item(key="a", title="changed", role="explorer"))


def test_add_rejects_nothing_partially():
    b = Board()
    with pytest.raises(ItemRejected):
        add(b, mk("ok"), mk("bad:key"))
    assert items_of(b.entries) == {}


def test_item_round_trips_through_to_fields():
    it = mk("a", model="opus", after=("x",), final=True, approve=True, payload=[1], group="g", max_attempts=2)
    assert Item.from_record(it.to_fields()) == it
