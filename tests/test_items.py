"""Work items: item state, idle, why_idle and add validation as pure functions of the board."""
import pytest

from fakes import patches_for

from blast.core.common import AGENT_FINISHED, summary_of, AGENT_STARTED, MESSAGE_ACTIONS
from blast.core.items import (
    Item, ItemLimits, ItemRejected, RoleTraits, board, comment_due, comment_responder, comment_work, dependants, held,
    idle, item_state, items_of, open_reply, over_budget, ready, why_idle,
)
from blast.core.item_validate import validate_add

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
        if isinstance(kw.get("summary"), str):  # the engine's writers split text the same way
            kw["summary"] = summary_of(kw["summary"])
        self.entries.append({"id": f"t1.{len(self.entries) + 1}", "kind": "msg", "action": action, **kw})
        return self

    def item(self, key, role="explorer", after=(), **kw):
        return self.add("ITEM", key=key, title=key, role=role, after=list(after), **kw)

    def report(self, key):
        return self.add("REPORT", item=key, summary={"title": "done", "points": []})

    def blocked(self, key, reason="no"):
        return self.add("BLOCKED", item=key, summary={"title": reason, "points": []})

    def reply(self, key, text="more", **kw):
        return self.add("HUMAN_REPLY", item=key, summary={"title": text, "points": []}, reject=False, author="me", **kw)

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
        return {"task": "t1", "entries": self.entries, "patches": patches_for(self.entries),
                "max_cost_usd": self.max_cost_usd}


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
    b = Board().item("b", model="opus", after=["a"], final=True, goal="G", constraints=["c"], group="g").item("a")
    got = items_of(b.entries)
    assert list(got) == ["b", "a"]
    assert got["b"] == Item(key="b", title="b", role="explorer", model="opus", after=("a",), final=True,
                            goal="G", constraints=("c",), group="g")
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
    b = Board().item("a")
    paused = {**b.task, "run": "paused"}
    assert state(b, "a") == "ready"
    assert item_state(paused, "a") == "waiting" and ready(paused) == []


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
    assert comment_responder(b.entries, "q") == "planner" and not comment_due(b.task, "q")
    b.reply("q", "Use 9443.", open=True)
    assert comment_due(b.task, "q") and [k for k in items_of(b.entries) if comment_due(b.task, k)] == ["q"]
    assert not comment_due(b.task, "q", running={"q"})  # its turn is reserved or live
    _comment(b)
    assert not comment_due(b.task, "q") and not comment_due(b.task, "q", running={"q"})
    b.finish("q", "ok")
    assert not comment_due(b.task, "q") and [k for k in items_of(b.entries) if comment_due(b.task, k)] == []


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
    b = Board().add("CHECKPOINT", summary="findings", refs=["refs/t1.1.md"]).item("deck", role="human", under="t1.1")
    b.reply("deck", "Short?", open=True)
    assert comment_responder(b.entries, "deck") is None and not comment_due(b.task, "deck")
    assert comment_responder(b.entries, "deck", "planner") == "planner"
    assert comment_due(b.task, "deck", default_role="planner")
    assert [k for k in items_of(b.entries) if comment_due(b.task, k, default_role="planner")] == ["deck"]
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

def test_held_follows_the_run_setting():
    b = Board()
    assert not held(b.task)
    assert held({**b.task, "run": "paused"})
    assert not held({**b.task, "run": "running"})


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
    assert not board(b.task).on_person("q")
    b.report("a")
    assert board(b.task).on_person("q")
    b.add("HUMAN_REPLY", item="q", text="ok", reject=False)
    assert not board(b.task).on_person("q")


def test_idle_empty_task_and_busy_tasks():
    assert idle(Board().task)
    b = Board().item("a")
    assert not idle(b.task)  # a is ready
    assert not idle(b.task, {"a"})  # a is running


def test_idle_when_everything_is_finished():
    assert idle(Board().item("a").report("a").item("b").add("DROP", keys=["b"], reason="r").task)


def test_person_item_keeps_task_from_idle_once_dependencies_are_done():
    b = Board().item("a").report("a").item("q", role="human", after=["a"])
    assert not idle(b.task)


@pytest.mark.parametrize("gated", [{"role": "human"}])
def test_person_item_with_blocked_dependency_does_not_keep_task_from_idle(gated):
    b = Board().item("a").blocked("a").item("g", after=["a"], **{"role": "explorer", **gated})
    assert state(b, "g") == "waiting" and not board(b.task).on_person("g")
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


def test_director_history_does_not_consume_worker_capacity():
    b = Board().item("p1", role="planner")
    for i in range(55):
        b.item(f"planner@{i}", role="planner")
    assert keys(add(b, mk("p2", role="planner"), from_handler=True)) == ["p2"]
    assert keys(add(b, mk("w"), limits=ItemLimits(items=1))) == ["w"]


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
        add(Board(), mk("a", role="pinned"))
    added = add(Board(), mk("a", role="pinned", template="explorer"))
    assert keys(added) == ["a"] and added[0].template == "explorer@1"


def test_add_binds_default_template_and_validates_prefilled_form():
    [bound] = add(Board(), mk("impl", role="implementer", form={"files": ["a.py"]}))
    assert bound.template == "implementer@3" and bound.form == {"files": ["a.py"]}
    with pytest.raises(ItemRejected, match="invalid prefilled form values"):
        add(Board(), mk("bad", role="implementer", form={"bogus": "x"}))
    with pytest.raises(ItemRejected, match="invalid prefilled form values"):
        add(Board(), mk("bad2", role="implementer", form={"files": "not-a-list"}))


def test_add_skips_an_identical_item_already_on_the_board():
    b = Board().item("a", goal="G")
    same = Item.from_record(b.entries[0])
    assert add(b, same, mk("b")) == [mk("b", template="explorer@1")]
    assert add(b, same) == []


def test_add_skips_an_identical_item_repeated_in_the_batch():
    assert keys(add(Board(), mk("a"), mk("a"))) == ["a"]


def test_add_rejects_same_key_with_different_content():
    b = Board().item("a")
    with pytest.raises(ItemRejected, match="different content"):
        add(b, mk("a", goal="other"))
    with pytest.raises(ItemRejected, match="different content"):
        add(Board(), mk("a"), Item(key="a", title="changed", role="explorer"))


def test_add_rejects_nothing_partially():
    b = Board()
    with pytest.raises(ItemRejected):
        add(b, mk("ok"), mk("bad:key"))
    assert items_of(b.entries) == {}


def test_item_round_trips_through_to_fields():
    it = mk("a", model="opus", after=("x",), final=True, goal="G", constraints=("c",), group="g", max_attempts=2,
            refs=({"type": "task", "value": "t2", "relation": "follow-up"},), why={"kind": "start"})
    back = Item.from_record(it.to_fields())
    assert back == it and back.refs == it.refs and back.why == it.why


def test_a_done_item_whose_run_is_still_open_keeps_the_task_from_idling():
    # its run wrote the REPORT but has not finished: its cost is not on the board yet
    b = Board().item("a").start("a").report("a")
    assert state(b, "a", {"a"}) == "done"
    assert not idle(b.task, {"a"}) and idle(b.task, ())


# -- record fields are not form fields (work-item-forms §4) -----------------------------------

def test_a_question_without_fields_returns_its_answer_in_the_summary():
    from blast.core.items import branch_returns
    b = Board().item("c", role=None).item("q", role="human", parent="c", next="done")
    b.add("REPORT", item="q", summary="Port 9443.", form={}, next=["done"])
    assert branch_returns(b.task, "c") == {"q": {"summary": {"title": "Port 9443.", "points": []}, "refs": [], "form": {}}}


def test_a_container_keeps_its_returns_as_is_even_for_a_child_keyed_like_a_record_field():
    from blast.core.items import folded
    # returns are keyed by child item keys, not form fields: nothing in them is a record field
    rets = {"summary": {"summary": "Done.", "refs": [], "form": {}}, "x": {"summary": "Ok.", "refs": [], "form": {"n": 1}}}
    b = Board().item("c", role=None)
    b.add("REPORT", item="c", summary="c is complete: 2 branch(es) returned.", returns=rets)
    assert folded(b.task)["c"]["form_values"] == rets  # replayed from the REPORT
    b.add("ITEM_UPDATED", item="c", changes={"state": "done", "form_values": rets})
    assert folded(b.task)["c"]["form_values"] == rets  # read from the stored patch


# -- is_container: new container-identity predicate (branch-routing-and-waterfall §3.3A) --------

def test_is_container_returns_true_for_director_role_item_with_flow_id_and_children():
    from blast.core.items import is_container
    items = {
        "grp": {"key": "grp", "role": "planner", "flow_id": "f1", "parent": None},
        "c1":  {"key": "c1",  "role": "explorer", "flow_id": "f1", "parent": "grp"},
    }
    assert is_container(items["grp"], items) is True


def test_is_container_returns_false_for_role_none_item():
    from blast.core.items import is_container
    items = {
        "grp": {"key": "grp", "role": None, "flow_id": "f1", "parent": None},
        "c1":  {"key": "c1",  "role": "explorer", "flow_id": "f1", "parent": "grp"},
    }
    assert is_container(items["grp"], items) is False


def test_is_container_returns_false_for_director_item_without_flow_id():
    """Real director turns have no flow_id."""
    from blast.core.items import is_container
    items = {
        "plan@1": {"key": "plan@1", "role": "planner", "flow_id": None, "parent": None},
    }
    assert is_container(items["plan@1"], items) is False


def test_is_container_returns_false_for_director_item_without_children():
    from blast.core.items import is_container
    items = {
        "grp": {"key": "grp", "role": "planner", "flow_id": "f1", "parent": None},
    }
    assert is_container(items["grp"], items) is False


def test_ready_containers_finds_director_role_container_with_done_child():
    """ready_containers must find a director-role flow container whose child has next:done."""
    from blast.core.items import board as mk_board
    b = Board()
    # Simulate a director-role container with flow_id and a done child
    b.entries.append({"action": "ITEM", "id": "r1", "key": "grp", "title": "Group",
                      "role": "planner", "flow_id": "f1", "parent": None, "after": [], "next": "done"})
    b.entries.append({"action": "ITEM", "id": "r2", "key": "c1", "title": "C1",
                      "role": "explorer", "flow_id": "f1", "parent": "grp", "after": [], "next": "done"})
    b.add("REPORT", item="c1", summary="Done.", next=["done"])
    brd = mk_board(b.task, (), director_roles=("planner",))
    containers = brd.ready_containers()
    assert len(containers) == 1 and containers[0].key == "grp"


def test_a_new_item_cannot_carry_a_record_field_in_its_form():
    from blast.core.items import bind_form
    for name in ("input_prompt", "summary", "refs"):
        with pytest.raises(ItemRejected, match=f"{name}: reserved"):
            bind_form(mk("a", form={"fields": [{"name": name}]}))
        with pytest.raises(ItemRejected, match=f"{name}: reserved"):
            bind_form(mk("a", template="explorer", template_diff={"added": [{"name": name}]}))
        with pytest.raises(ItemRejected, match=f"{name}: reserved"):
            bind_form(mk("a", template="explorer", form={name: "x"}))
    assert bind_form(mk("a")).template == "explorer@1"


# -- error_title: the title of a harness BLOCKED (docs/design/blocked-item-report.md §1.2) ------------------

def test_error_title_keeps_the_first_sentence_whole_and_never_cuts_at_a_colon():
    from blast.core.common import error_title
    t5 = ("API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>. This is a "
          "server-side issue, usually temporary — try again in a moment. If it persists, check your inference "
          "gateway (127.0.0.1:58321).")
    assert error_title(t5) == "API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>"
    assert error_title("API Error: 502 bad") == "API Error: 502 bad"
    assert summary_of(error_title(t5))["title"] == error_title(t5)  # summary_of leaves it untouched


def test_error_title_of_a_long_line_keeps_status_and_cause_with_balanced_brackets():
    from blast.core.common import SUMMARY_TITLE_MAX_CHARS, balanced, error_title
    detail = ", ".join(f"attempt {i} on node-{i:02d} [shard <{i}>]" for i in range(8))
    line = f"API Error: 500 upstream overloaded (request req_123, region eu-west-1, {detail}) after 3 tries: Connection reset"
    line = line[:line.index("(") + 1] + "x" * max(0, 300 - len(line)) + line[line.index("(") + 1:]
    assert len(line) >= 300
    title = error_title(line)
    assert len(title) <= SUMMARY_TITLE_MAX_CHARS
    assert title.startswith("API Error: 500") and title.endswith("Connection reset")
    assert " … " in title and balanced(title)
    for limit in range(40, SUMMARY_TITLE_MAX_CHARS + 1, 7):  # whatever the cut, the brackets stay balanced
        cut = error_title(line, limit)
        assert len(cut) <= limit and balanced(cut), (limit, cut)
# -- run vs auto, and the wake count (interactive-planner.md §3.1) -------------------------------

def test_runnable_and_directed_split_run_from_director():
    from blast.core.items import is_directed_task, is_runnable_task
    assert is_runnable_task({"run": "running"}) and is_directed_task({"run": "running"})
    assert is_directed_task({"run": "running", "director": "chair"})
    assert is_runnable_task({"run": "running", "director": "none"}) and not is_directed_task({"run": "running", "director": "none"})
    assert not is_directed_task({"run": "running", "flow": "f"})
    for run in ("draft", "paused", "closed"):
        assert not is_runnable_task({"run": run}) and not is_directed_task({"run": run})


def test_consecutive_auto_wakes_count_since_a_persons_message():
    from blast.core.items import consecutive_auto_wakes
    w = lambda key="planner": {"action": "WAKE", "item": key}  # noqa: E731
    entries = [w(), {"action": "REPORT", "item": "planner"}, w(), w("chair")]
    assert consecutive_auto_wakes(entries, "planner") == 2 and consecutive_auto_wakes(entries, "chair") == 1
    entries.append({"action": "HUMAN_REPLY", "item": "a"})           # unrelated replies do not reset it
    assert consecutive_auto_wakes(entries, "planner") == 2
    entries.append({"action": "HUMAN_REPLY", "item": "planner"})
    assert consecutive_auto_wakes(entries, "planner") == 0
    entries += [{"action": "HUMAN_REPLY", "item": "q", "agent": True}, w()]  # an agent's comment does not
    assert consecutive_auto_wakes(entries, "planner") == 1
    assert "WAKE" in MESSAGE_ACTIONS


# -- branch-scoped halt and staged auto-drop (t70) ---------------------------------------------

from blast.core.items import folded, is_halted, unreachable_staged  # noqa: E402


def _done(b, key, form=None, next_=None, activates=()):
    kw = {"form": form or {}, "next": next_}
    if activates:
        kw["activates"] = list(activates)
    return b.add("REPORT", item=key, summary={"title": "done", "points": []}, **kw)


def test_halted_after_failed_review_holds_its_dependants_but_not_a_parallel_branch():
    b = Board().item("rv").item("merge", after=["rv"]).item("par").item("tail", after=["par"])
    _done(b, "rv", {"verdict": "fail"}).report("par")
    assert is_halted(folded(b.task)["rv"])
    assert state(b, "merge") == "waiting" and state(b, "tail") == "ready"
    assert keys(ready(b.task)) == ["tail"]


def test_halted_after_a_review_routed_to_its_fix_opens_the_fix_and_holds_merge():
    b = (Board().item("rv", next={"pass": "merge2", "fail": "fix"})
         .item("fix", after=["rv"], staged=True).item("merge", after=["rv"]))
    _done(b, "rv", {"verdict": "fail"}, "fix", activates=["fix"])
    assert state(b, "fix") == "ready" and state(b, "merge") == "waiting"


@pytest.mark.parametrize("form,next_", [({"verdict": "fail"}, None), ({}, "")])
def test_halted_after_rework_stop_or_an_empty_chosen_next_holds_the_dependant(form, next_):
    b = Board().item("ex", role="reviewer", next="impl").item("impl", staged=True).item("w", after=["ex"])
    _done(b, "ex", form, next_)
    assert is_halted(folded(b.task)["ex"]) and state(b, "w") == "waiting"


def test_halted_after_a_blocked_item_and_not_after_a_pass_or_a_done_route():
    b = Board().item("bl").item("w1", after=["bl"]).item("rv", next={"pass": "done", "fail": "fix"})
    b.item("fix", staged=True).item("w2", after=["rv"]).blocked("bl")
    _done(b, "rv", {"verdict": "pass"}, "done")
    f = folded(b.task)
    assert is_halted(f["bl"]) and not is_halted(f["rv"])
    assert state(b, "w1") == "waiting" and state(b, "w2") == "ready"


def test_dependants_follow_next_only_to_an_exclusive_staged_target():
    b = (Board().item("a", next="x").item("x", staged=True).item("y", after=["x"])
         .item("c", next="z").item("d", next="z").item("z", staged=True))
    assert dependants(b.task, ["a"]) == {"x", "y"}
    assert dependants(b.task, ["c"]) == set()                   # d can still activate z
    assert dependants(b.task, ["c", "d"]) == {"z"}


def test_staged_autodrop_finds_the_unreachable_tail_as_a_fixpoint():
    b = (Board().item("rv", next={"pass": "merge", "fail": None}).item("merge", staged=True, next="deploy")
         .item("deploy", staged=True).item("note", after=["merge"], staged=True)
         .item("free", staged=True).item("other", next="keep").item("keep", staged=True))
    assert unreachable_staged(folded(b.task)) == []
    _done(b, "rv", {"verdict": "fail"})
    # merge: its only activator settled without choosing it; deploy and note follow; free has no
    # activator (a later report may still choose it); keep's activator has not run
    assert unreachable_staged(folded(b.task)) == ["merge", "deploy", "note"]


def test_is_halted_reads_only_halt_rules_and_defaults_to_the_coding_fleet():
    def done(**form):
        return {"result": "t1.1", "form_values": form}

    rules = {"risk": ("critical",)}
    assert is_halted(done(risk="Critical"), rules) and not is_halted(done(risk="low"), rules)
    assert not is_halted(done(verdict="fail"), rules) and not is_halted(done(verdict="fail"), {})
    # a historical record without a schema or rules
    assert is_halted(done(verdict="fail"))
    assert not is_halted(done(risk="critical"))


def test_item_prompt_migration_preserves_markdown_and_enforces_only_new_write_limits():
    from blast.core.common import item_headline, validate_input_prompt
    old = Item.from_record({"key": "a", "title": "Measure", "goal": "G" * 4100, "constraints": ["One", "Two"]})
    assert old.input_prompt == "Measure\n\n" + "G" * 4100 + "\n\n- One\n- Two"
    assert item_headline("\n  ## - Measure\nmore", "a") == "Measure"
    assert item_headline("1. " + "x" * 121, "a") == "x" * 120
    assert item_headline("###", "a") == "a"
    assert validate_input_prompt("a" * 4000) == "a" * 4000
    for invalid in ("   ", "a" * 4001, None):
        with pytest.raises(ValueError, match="input_prompt"):
            validate_input_prompt(invalid)


def test_old_and_new_item_inputs_must_agree():
    old = {"title": "A", "goal": "G", "form": {"fields": [{"name": "title"}]}}
    item = Item("a", **old, input_prompt="A\n\nG", output_form={"fields": [{"name": "title"}]})
    assert item == Item.from_record(item.to_fields())
    with pytest.raises(ItemRejected, match="conflicts"):
        Item("a", **old, input_prompt="B")
    with pytest.raises(ItemRejected, match="conflicts"):
        Item("a", **old, input_form={"values": {"lang": "en"}})


def test_a_flow_item_keeps_its_flow_id_through_serialization():
    item = Item("impl", input_prompt="impl brief", role="implementer", flow_id="f42", next="done")
    fields = item.to_fields()
    assert fields["flow_id"] == "f42"
    assert Item.from_record(fields) == item
    assert Item.from_record(fields).flow_id == "f42"


def test_an_item_without_a_flow_serializes_as_before():
    item = Item("impl", input_prompt="impl brief", role="implementer")
    assert "flow_id" not in item.to_fields()
    assert Item.from_record(item.to_fields()) == item


# -- t195: is_container as pure director-role+children predicate (no flow_id requirement) ----

def test_is_container_true_for_director_turn_with_children_and_no_flow_id():
    """planner@2 dispatched children → it IS a container even though it has no flow_id."""
    from blast.core.items import is_container
    items = {
        "planner@2": {"key": "planner@2", "role": "planner", "flow_id": None, "parent": None},
        "impl":      {"key": "impl",      "role": "explorer", "flow_id": "f1",  "parent": "planner@2"},
    }
    assert is_container(items["planner@2"], items) is True


def test_is_container_false_for_director_turn_without_children():
    """A director turn with no children is never a container."""
    from blast.core.items import is_container
    items = {
        "planner@1": {"key": "planner@1", "role": "planner", "flow_id": None, "parent": None},
    }
    assert is_container(items["planner@1"], items) is False


def test_is_container_still_true_for_legacy_flow_id_group_card():
    """Multi-direction review group cards (have flow_id + director role + children) remain containers."""
    from blast.core.items import is_container
    items = {
        "grp": {"key": "grp", "role": "planner", "flow_id": "f1", "parent": None},
        "c1":  {"key": "c1",  "role": "explorer", "flow_id": "f1", "parent": "grp"},
    }
    assert is_container(items["grp"], items) is True


def test_is_container_false_for_role_none_even_with_children():
    """Old role=None shells no longer qualify as containers."""
    from blast.core.items import is_container
    items = {
        "shell": {"key": "shell", "role": None, "flow_id": None, "parent": None},
        "c1":    {"key": "c1",   "role": "explorer", "flow_id": None, "parent": "shell"},
    }
    assert is_container(items["shell"], items) is False


def test_director_turn_container_not_reopened_when_child_added():
    """A DONE director turn does NOT reopen when a child is added.
    It stays DONE (preserving its own REPORT/Deliverable). Children can still be added
    under it via the is_container/root exemption in validate_add."""
    from blast.core.items import item_changes, stored_state
    # Build folded items: planner@2 is DONE (has result), child impl being added
    items = {
        "planner@2": {"key": "planner@2", "role": "planner", "state": "done", "result": "r1",
                      "parent": None, "flow_id": None, "attempts": 1, "turns": 1,
                      "cost_usd": 0.0},
    }
    # ITEM record for a new child with parent=planner@2
    new_child_rec = {"action": "ITEM", "id": "r2", "key": "impl", "role": "explorer",
                     "title": "Implement it", "parent": "planner@2", "after": []}
    changes = item_changes(items, new_child_rec, director_roles=("planner",))
    # planner@2 must NOT be reopened (stays DONE, has its own Deliverable)
    assert "planner@2" not in changes, \
        "director turn must NOT reopen when a child is added; it stays DONE"
    # impl itself is added normally
    assert "impl" in changes


def test_director_turn_container_not_in_ready_containers():
    """A director turn (no flow_id) is NEVER returned by ready_containers even when children are done.
    _close_containers must not auto-close it."""
    from blast.core.items import board as mk_board
    b = Board()
    # planner@2 is an open director turn that dispatched a child
    b.entries.append({"action": "ITEM", "id": "r1", "key": "planner@2", "title": "plan",
                      "role": "planner", "flow_id": None, "parent": None, "after": [], "next": None})
    b.entries.append({"action": "ITEM", "id": "r2", "key": "impl", "title": "impl",
                      "role": "explorer", "flow_id": None, "parent": "planner@2", "after": [], "next": "done"})
    # Child done with next_chosen=["done"]
    b.add("REPORT", item="impl", summary="Done.", next=["done"])
    brd = mk_board(b.task, (), director_roles=("planner",))
    # ready_containers must NOT include planner@2 (it's a director item, not a harness-closable container)
    keys = [it.key for it in brd.ready_containers()]
    assert "planner@2" not in keys, \
        f"planner@2 must not be in ready_containers (no harness close for director turns), got {keys}"


def test_approval_items_count_toward_the_task_item_limit():
    approved = [Item("impl", input_prompt="impl brief", role="implementer", staged=True),
                Item("approve-impl", input_prompt="Approve impl", role="human", next={"yes": "impl", "no": None})]
    assert len(validate_add({"entries": []}, approved, roles=ROLES, limits=ItemLimits(items=2))) == 2
    with pytest.raises(ItemRejected, match="at most 1 items"):
        validate_add({"entries": []}, approved, roles=ROLES, limits=ItemLimits(items=1))
