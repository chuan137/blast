"""Work items: item state, idle, why_idle and add validation as pure functions of the board."""
import pytest

from blast.core.common import AGENT_FINISHED, AGENT_STARTED, MESSAGE_ACTIONS
from blast.core.items import (
    Item, ItemLimits, ItemRejected, RoleTraits, comment_due, comment_responder, comment_role, comment_work, thread_comments, comments_due, dependants,
    held, idle, item_state, items_of, open_reply, over_budget, ready, validate_add, waits_on_person, why_idle,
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

    def reply(self, key, text="more", **kw):
        return self.add("HUMAN_REPLY", item=key, text=text, reject=False, author="me", **kw)

    def start(self, key):
        self.entries.append({"id": f"t1#{len(self.entries) + 1}", "kind": "event", "action": AGENT_STARTED,
                             "item": key, "role": "explorer"})
        return self

    def finish(self, key, outcome="ok"):
        sid = [r["id"] for r in self.entries if r["action"] == AGENT_STARTED and r["item"] == key][-1]
        self.entries.append({"id": f"t1#{len(self.entries) + 1}", "kind": "event", "action": AGENT_FINISHED,
                             "started": sid, "item": key, "outcome": outcome})
        return self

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
    assert {"ITEM", "DROP", "RETRY"} <= MESSAGE_ACTIONS and not {"ASK", "APPROVE", "RESOLVE"} & MESSAGE_ACTIONS


def test_items_of_reads_fields_in_board_order():
    b = Board().item("b", model="opus", after=["a"], final=True, payload={"x": 1}, group="g").item("a")
    got = items_of(b.entries)
    assert list(got) == ["b", "a"]
    assert got["b"] == Item(key="b", title="b", role="explorer", model="opus", after=("a",), final=True,
                            payload={"x": 1}, group="g")
    assert got["a"].after == () and got["a"].max_attempts == 3


# -- item state: one test per row -------------------------------------------------------------

def test_state_ready_and_waiting_on_dependencies():
    b = Board().item("a").item("b", after=["a"])
    assert state(b, "a") == "ready" and state(b, "b") == "waiting"
    b.report("a")
    assert state(b, "b") == "ready"


def test_state_human_item_is_never_ready():
    b = Board().item("q", role="human")
    assert state(b, "q") == "waiting"
    assert ready(b.task) == []


def test_state_held_task_has_no_ready_items():
    b = Board().item("a").add("HOLD", reason="wait")
    assert state(b, "a") == "waiting" and ready(b.task) == []
    b.add("RELEASE", reason="go")
    assert state(b, "a") == "ready"


# -- replies (docs/design/item-threads.md, Derived state) ------------------------------------

def test_reply_on_a_done_item_waits_for_its_dependencies():
    b = Board().item("a").item("b", after=["a"]).start("b").report("b").finish("b")
    b.reply("b", "more")
    assert state(b, "b") == "waiting"


def test_open_reply_lists_the_earlier_unsettled_replies_since_the_last_run():
    b = Board().item("a").reply("a", "one").reply("a", "two").report("a").reply("a", "three").reply("a", "four")
    got = open_reply(b.task, "a")  # "one" and "two" were settled by the REPORT written outside a run
    assert got["ran"] is False and [e["text"] for e in got["earlier"]] == ["three"] and got["text"] == "four"
    b = Board().item("a").start("a").finish("a")
    for i in range(7):
        b.reply("a", f"r{i}", refs=["@a"] if i == 6 else [])
    got = open_reply(b.task, "a")
    assert [e["text"] for e in got["earlier"]] == ["r1", "r2", "r3", "r4", "r5"] and got["refs"] == ["@a"]


# -- comment turns on questions (docs/design/question-thread-plan.md) --------------------------

def _question():
    """Planner item ``p`` (done) asked question ``q``."""
    return Board().item("p", role="planner").start("p").report("p").finish("p").item("q", role="human", by="p")


def _comment(b, key="q", outcome=None):
    """A comment turn on ``key`` starts (and finishes with ``outcome``, if given)."""
    b.entries.append({"id": f"t1#{len(b.entries) + 1}", "kind": "event", "action": AGENT_STARTED, "item": key,
                      "role": "planner", "work": {"kind": "comment"}})
    return b.finish(key, outcome) if outcome else b


def test_a_reply_on_a_question_makes_one_comment_turn_due():
    b = _question()
    assert comment_role(b.entries, "q") == "planner" and not comment_due(b.task, "q")
    b.reply("q", "Use 9443.", open=True)
    assert comment_due(b.task, "q") and [it.key for it in comments_due(b.task)] == ["q"]
    assert not comment_due(b.task, "q", running={"q"})  # its turn is reserved or live
    _comment(b)
    assert not comment_due(b.task, "q") and not comment_due(b.task, "q", running={"q"})
    b.finish("q", "ok")
    assert not comment_due(b.task, "q") and comments_due(b.task) == []


def test_replies_written_during_a_turn_are_the_next_turns_batch():
    b = _question().reply("q", "one", open=True)
    _comment(b)
    b.reply("q", "two", open=True).reply("q", "three", open=True)
    assert not comment_due(b.task, "q", running={"q"})
    b.finish("q", "ok")
    assert comment_due(b.task, "q")
    work = comment_work(b.task, "q")
    assert {k: work[k] for k in ("kind", "item", "question", "by")} == {
        "kind": "comment", "item": "q", "question": "q", "by": "p"}
    assert work["reply"]["text"] == "three" and [e["text"] for e in work["reply"]["earlier"]] == ["two"]


def test_no_comment_turn_on_a_done_dropped_blocked_or_unasked_question():
    b = _question().reply("q", open=True)
    assert not comment_due(Board().item("q", role="human").reply("q", open=True).task, "q")  # no asking item
    assert not comment_due(_question().item("r", role="human", by="ghost").reply("r", open=True).task, "r")
    assert not comment_due(b.task, "p")  # not a question
    assert not comment_due(_question().reply("q", open=True).add("DROP", keys=["q"]).task, "q")
    rejected = _question().add("HUMAN_REPLY", item="q", text="no", reject=True).blocked("q")
    assert state(rejected, "q") == "blocked" and not comment_due(rejected.task, "q")


def test_a_question_no_item_asked_is_answered_by_the_default_role():
    b = Board().add("PROPOSE", summary="findings", refs=["refs/t1.1.md"]).item("deck", role="human", under="t1.1")
    b.reply("deck", "Short?", open=True)
    assert comment_role(b.entries, "deck") is None and not comment_due(b.task, "deck")
    assert comment_responder(b.entries, "deck", "planner") == "planner"
    assert comment_due(b.task, "deck", default_role="planner")
    assert [it.key for it in comments_due(b.task, default_role="planner")] == ["deck"]
    work = comment_work(b.task, "deck")
    assert (work["by"], work["under"], work["under_refs"]) == (None, "t1.1", ["refs/t1.1.md"])
    asked = _question().item("r", role="human", by="ghost")  # ``by`` names no item: no asker either
    assert comment_responder(asked.entries, "r", "planner") == "planner" and comment_work(asked.task, "r")["by"] is None
    assert comment_responder(asked.entries, "q", "other") == "planner"   # an asker's role wins
    assert comment_responder(asked.entries, "p", "other") == "planner"    # a runnable item answers in its own role
    assert comment_responder(asked.entries, "ghost", "planner") is None


# -- roots: items that wait for a person (asked, awaiting approval) -----------------------------

def _root_comment(b, key, outcome=None, role="explorer"):
    b.entries.append({"id": f"t1#{len(b.entries) + 1}", "kind": "event", "action": AGENT_STARTED, "item": key,
                      "role": role, "author": f"claude-{role}", "work": {"kind": "comment"}})
    if outcome:
        sid = b.entries[-1]["id"]
        b.entries.append({"id": f"t1#{len(b.entries) + 1}", "kind": "event", "action": AGENT_FINISHED,
                          "started": sid, "outcome": outcome, "data": {"result": "Pick B: it is smaller."}})
    return b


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


def test_over_budget_task_readies_only_final_items():
    b = Board(max_cost_usd=1).item("a").item("f", final=True).cost(1)
    assert keys(ready(b.task)) == ["f"]
    assert keys(ready(Board(max_cost_usd=1).item("a").item("f", final=True).task)) == ["a", "f"]


def test_ready_skips_running_items():
    b = Board().item("a").item("b")
    assert keys(ready(b.task, {"a"})) == ["b"]


# -- waiting on a person, idle ----------------------------------------------------------------

def test_waits_on_person_needs_dependencies_done():
    b = Board().item("a").item("q", role="human", after=["a"])
    assert not waits_on_person(b.task, "q")
    b.report("a")
    assert waits_on_person(b.task, "q")
    b.add("HUMAN_REPLY", item="q", text="ok", reject=False)
    assert not waits_on_person(b.task, "q")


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


@pytest.mark.parametrize("gated", [{"role": "human"}])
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
    # a custom role without a built-in template must specify template or form
    with pytest.raises(ItemRejected, match="no default form template"):
        add(Board(), mk("a", role="pinned", model="opus"))
    added = add(Board(), mk("a", role="pinned", model="opus", template="explorer"))
    assert keys(added) == ["a"] and added[0].template == "explorer@1"


def test_add_binds_default_template_and_validates_prefilled_form():
    [bound] = add(Board(), mk("impl", role="implementer", form={"files": ["a.py"]}))
    assert bound.template == "implementer@1" and bound.form == {"files": ["a.py"]}
    with pytest.raises(ItemRejected, match="invalid prefilled form values"):
        add(Board(), mk("bad", role="implementer", form={"bogus": "x"}))
    with pytest.raises(ItemRejected, match="invalid prefilled form values"):
        add(Board(), mk("bad2", role="implementer", form={"files": "not-a-list"}))


def test_add_skips_an_identical_item_already_on_the_board():
    b = Board().item("a", payload={"x": 1})
    same = Item.from_record(b.entries[0])
    assert add(b, same, mk("b")) == [mk("b", template="explorer@1")]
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
    it = mk("a", model="opus", after=("x",), final=True, payload=[1], group="g", max_attempts=2)
    assert Item.from_record(it.to_fields()) == it


def test_a_done_item_whose_run_is_still_open_keeps_the_task_from_idling():
    # its run wrote the REPORT but has not finished: its cost is not on the board yet
    b = Board().item("a").start("a").report("a")
    assert state(b, "a", {"a"}) == "done"
    assert not idle(b.task, {"a"}) and idle(b.task, ())


# -- record fields are not form fields (work-item-forms §4) -----------------------------------

def test_an_old_report_with_record_fields_in_its_form_folds_without_them():
    from blast.core.items import branch_returns, folded, item_result
    b = Board().item("p", role="human", next="done", parent="c")
    b.item("c", role=None)
    b.add("REPORT", item="p", summary="Use 8080.", refs=["refs/x.md"], next=["done"],
          form={"goal": "g", "summary": "Use 8080.", "refs": ["refs/x.md"], "port": 8080})
    b.entries[-1]["id"] = "t1.9"
    assert folded(b.task)["p"]["form_values"] == {"port": 8080}
    assert item_result(b.task, "p") == {"summary": "Use 8080.", "refs": ["refs/x.md"], "form": {"port": 8080}}
    assert branch_returns(b.task, "c") == {"p": {"summary": "Use 8080.", "refs": ["refs/x.md"], "form": {"port": 8080}}}


def test_a_question_without_fields_returns_its_answer_in_the_summary():
    from blast.core.items import branch_returns
    b = Board().item("c", role=None).item("q", role="human", parent="c", next="done")
    b.add("REPORT", item="q", summary="Port 9443.", form={}, next=["done"])
    assert branch_returns(b.task, "c") == {"q": {"summary": "Port 9443.", "refs": [], "form": {}}}


def test_a_container_keeps_its_returns_as_is_even_for_a_child_keyed_like_a_record_field():
    from blast.core.items import folded
    # returns are keyed by child item keys, not form fields: nothing in them is a record field
    rets = {"summary": {"summary": "Done.", "refs": [], "form": {}}, "x": {"summary": "Ok.", "refs": [], "form": {"n": 1}}}
    b = Board().item("c", role=None)
    b.add("REPORT", item="c", summary="c is complete: 2 branch(es) returned.", returns=rets)
    assert folded(b.task)["c"]["form_values"] == rets  # replayed from the REPORT
    b.add("ITEM_UPDATED", item="c", changes={"state": "done", "form_values": rets})
    assert folded(b.task)["c"]["form_values"] == rets  # read from the stored patch


def test_a_new_item_cannot_carry_a_record_field_in_its_form():
    from blast.core.items import bind_form
    for name in ("goal", "summary", "refs"):
        with pytest.raises(ItemRejected, match=f"{name}: reserved"):
            bind_form(mk("a", form={"fields": [{"name": name}]}))
        with pytest.raises(ItemRejected, match=f"{name}: reserved"):
            bind_form(mk("a", template="explorer", template_diff={"added": [{"name": name}]}))
        with pytest.raises(ItemRejected, match=f"{name}: reserved"):
            bind_form(mk("a", template="explorer", form={name: "x"}))
    assert bind_form(mk("a")).template == "explorer@1"


def test_an_old_item_with_record_fields_in_its_form_still_reads():
    from blast.core.items import item_schema
    old = mk("a", form={"fields": [{"name": "goal", "fill": "creator"}, {"name": "summary"}, {"name": "x"}]})
    assert [f.name for f in item_schema(old)] == ["x"]
    old = mk("a", template="explorer", template_diff={"added": [{"name": "refs", "type": "ref", "multi": True}]},
             form={"goal": "g", "findings": "f"})
    assert [f.name for f in item_schema(old)] == ["findings", "recommendation"]


def test_fold_drops_record_fields_from_old_form_values_patches():
    from blast.core.items import folded, item_result
    b = Board().item("a").report("a")
    b.add("ITEM_UPDATED", item="a", changes={"state": "done", "result": "t1.2", "form_values": {
        "goal": "g", "summary": "s", "refs": ["r"], "port": 8080}})
    assert folded(b.task)["a"]["form_values"] == {"port": 8080}
    assert item_result(b.task, "a")["form"] == {"port": 8080}
