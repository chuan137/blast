"""``reconcile_idle(task)``: a pure function from the idle task to Wake, Close or Wait (interactive-planner.md §3.3)."""
import json

import pytest

from blast.core.common import AGENT_FINISHED, summary_of
from blast.core.items import DEFAULT_LIMITS, Blocked, RoleTraits, Why, idle, item_state, items_of, ready, why_idle
from blast.harness.handlers import Close, Wait, Wake
from coding_roles import reconcile_idle
from fakes import FakeEmbedder, bound_engine, patches_for

ROLES = {"explorer": RoleTraits(), "implementer": RoleTraits(writes=True),
         "planner": RoleTraits(directs="planned"), "human": RoleTraits()}


class Board:
    """A task dict with the entries the engine would have written."""

    def __init__(self, max_cost_usd=None, director=None, auto=False):
        self.entries = [{"id": "t1#1", "kind": "event", "action": "TASK_CREATED"}]
        self.max_cost_usd = max_cost_usd
        # ``auto``: a directed task (its planner on duty); otherwise a person directs it (director none)
        self.director = director or (None if auto else "none")

    def add(self, action, **kw):
        n = sum(1 for e in self.entries if e["kind"] == "msg") + 1
        if isinstance(kw.get("summary"), str):  # the engine's writers split text the same way
            kw["summary"] = summary_of(kw["summary"])
        self.entries.append({"id": f"t1.{n}", "kind": "msg", "action": action, **kw})
        return self

    def planned(self):
        """Start as a planner-directed task: the planner item ran a turn and is done."""
        return self.item("planner", role="planner").report("planner")

    def wake(self, key="planner", kind="drained"):
        return self.add("WAKE", item=key, why={"kind": kind, "basis_id": self.entries[-1]["id"]},
                        summary={"title": "wake", "points": []})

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
                "max_cost_usd": self.max_cost_usd, "director": self.director,
                "run": "running"}


def fire(board, **kw):
    task = board.task
    return reconcile_idle(task, why_idle(task), **kw)


def auto():
    return Board(auto=True)


# -- auto: false (interactive): never closes, never wakes the planner ---------------------------

def test_interactive_start_waits_for_a_person():
    res = fire(Board())
    assert isinstance(res, Wait) and "message planner" in res.reason


def test_interactive_drained_waits_and_never_auto_closes():
    res = fire(Board().item("a").item("b", after=["a"]).report("a").report("b"))
    assert isinstance(res, Wait) and "All items done" in res.reason
    res = fire(Board().planned().item("a").report("a"))
    assert isinstance(res, Wait)  # a planner on the task is not woken either


def test_interactive_routes_done_waits_instead_of_closing():
    b = Board().item("a", next="b").item("b", after=["a"], next="done").item("spare", staged=True)
    b.add("REPORT", item="a", summary="ok", next=["b"]).add("REPORT", item="b", summary="ok", next=["done"])
    res = fire(b)
    assert isinstance(res, Wait) and "close" in res.reason


def test_interactive_waits_on_a_blocked_item():
    res = fire(Board().item("a").blocked("a", "needs a token"))
    assert isinstance(res, Wait) and "a: needs a token" in res.reason


def test_interactive_waits_on_a_dead_end():
    b = Board().item("review", role="reviewer", next={"pass": "merge", "fail": None}).item("merge", staged=True)
    b.add("REPORT", item="review", summary="fails", next=None, form={"verdict": "fail"})
    res = fire(b)
    assert isinstance(res, Wait) and "no next step after review" in res.reason


def test_interactive_waits_on_an_unanswered_challenge():
    b = Board().item("a").item("review", role="reviewer", after=["a"]).report("a")
    b.verdict("review", "CHALLENGE", "claim is false")
    res = fire(b)
    assert isinstance(res, Wait) and "claim is false" in res.reason


def test_interactive_over_budget_waits():
    res = fire(Board(max_cost_usd=1.0).item("a").cost(2.0))
    assert isinstance(res, Wait) and "cost cap" in res.reason


def test_a_blocked_director_waits_in_both_modes():
    for b in (Board(), auto()):
        b.item("planner", role="planner").blocked("planner", "cannot read the repo")
        res = fire(b)
        assert isinstance(res, Wait) and "Director blocked" in res.reason


def test_a_blocked_director_says_which_item_and_why_whatever_the_kind():
    b = auto().item("x").report("x").item("planner", role="planner").item("w")
    b.blocked("w", "worker").blocked("planner", "planner gave up.\nmore output")
    res = fire(b)
    assert isinstance(res, Wait) and "planner (planner): planner gave up." in res.reason
    assert "more output" not in res.reason  # only the first line; the report holds the rest
    for kind in ("start", "drained", "stuck", "over_budget"):  # over budget waits too: a person decides
        why = Why(kind, (Blocked("planner", "no", "planner"),), "t1.10")
        assert isinstance(reconcile_idle(b.task, why), Wait)


# -- auto: true: wakes the one planner item ---------------------------------------------------

def test_auto_start_wakes_the_planner():
    res = fire(auto())
    assert res == Wake(role="planner", why={"kind": "start", "blocked": [], "basis_id": "t1#1"},
                       final=False, summary="Plan the task")


def test_auto_drained_wakes_the_same_role():
    b = auto().planned().item("a").report("a")
    res = fire(b)
    assert isinstance(res, Wake) and res.role == "planner" and not res.final
    assert res.why == {"kind": "drained", "blocked": [], "basis_id": "t1.4"}
    assert "Re-plan" in res.summary


def test_auto_stuck_carries_the_blocked_items_in_its_why():
    b = auto().planned()
    b.item("a").item("b", after=["a"]).blocked("a", "needs a token")
    res = fire(b)
    assert isinstance(res, Wake) and not res.final and res.summary == "Unblock the task: a"
    assert res.why == {"kind": "stuck", "basis_id": "t1.5",
                       "blocked": [{"key": "a", "reason": "needs a token", "role": "explorer"}]}
    json.dumps(res.why)  # plain data


def test_auto_over_budget_wakes_a_final_turn():
    b = Board(max_cost_usd=1.0, auto=True).planned().item("a").item("b").blocked("b", "flaky").cost(2.0)
    res = fire(b)
    assert isinstance(res, Wake) and res.final and "Wrap up" in res.summary
    assert res.why == {"kind": "over_budget", "basis_id": "t1#2",
                       "blocked": [{"key": "b", "reason": "flaky", "role": "explorer"}]}


def test_auto_routes_done_waits_for_a_person_to_close():
    b = auto().item("a", next="b").item("b", after=["a"], next="done")
    b.add("REPORT", item="a", summary="ok", next=["b"]).add("REPORT", item="b", summary="ok", next=["done"])
    res = fire(b)
    assert isinstance(res, Wait) and "All routes finished" in res.reason


def test_auto_dead_end_wakes_the_planner_stuck():
    b = auto().planned().item("review", role="reviewer", next={"pass": "merge", "fail": None})
    b.item("merge", staged=True).add("REPORT", item="review", summary="fails", next=None, form={"verdict": "fail"})
    res = fire(b)
    assert res.why["kind"] == "stuck" and res.why["dead_ends"] == ["review"]
    assert res.summary == "Unblock the task: review"


def test_auto_wake_carries_the_unanswered_challenge():
    board = auto().planned().item("a").item("review", role="reviewer", after=["a"]).report("a")
    board.verdict("review", "CHALLENGE", "claim is false")
    assert fire(board).why["challenged"] == [{"item": "review", "summary": "claim is false"}]
    assert "challenged" not in fire(auto().planned().item("a").report("a")).why


def test_an_unanswered_challenge_stops_routes_done_from_parking():
    b = auto().planned().item("a", next="done").item("review", role="reviewer", after=["a"])
    b.add("REPORT", item="a", summary="ok", next=["done"]).verdict("review", "CHALLENGE", "nope")
    res = fire(b)
    assert isinstance(res, Wake) and res.why["challenged"]


def test_an_open_director_is_not_woken():
    # t195 realignment: under the new model a director turn that dispatched a child IS a
    # container.  A blocked child is a route stop → the planner is woken to handle it.
    # The old assertion ("planner is open" → Wait) assumed the old non-container turn model;
    # a director turn with no dispatched children (no container) still stays in queue → Wait.
    b = auto().item("planner", role="planner").item("c", parent="planner").blocked("c", "no")
    res = fire(b)
    # planner dispatched c, c is blocked → task is idle-stuck → Wake (not Wait)
    assert isinstance(res, Wake) and "c" in str(res.why.get("blocked") or [])

    # A standalone open director turn (no dispatched children) is still NOT wakeable
    # because it is in director_queue (open, children settled, deps done).
    b2 = auto().item("planner", role="planner")
    res2 = fire(b2)
    assert isinstance(res2, Wait) and "planner is open" in res2.reason


def test_the_wake_cap_waits_and_a_persons_message_resets_it():
    b = auto().planned().item("a").report("a")
    for _ in range(3):
        b.wake().report("planner")
    assert isinstance(fire(b, max_directors=4), Wake)
    assert isinstance(fire(b, max_directors=3), Wait)
    b.add("HUMAN_REPLY", item="planner", summary="go on", reject=False).report("planner")
    assert isinstance(fire(b, max_directors=3), Wake)
    over = Board(max_cost_usd=0.5, auto=True).planned().wake(kind="over_budget").report("planner").cost(1.0)
    assert fire(over, max_directors=1).outcome == "BUDGET_LIMITED"


@pytest.mark.parametrize("limit", [0, DEFAULT_LIMITS.directors + 1])
def test_the_wake_cap_may_not_exceed_what_add_allows(limit):
    with pytest.raises(ValueError, match="max_directors"):
        fire(Board(), max_directors=limit)


def test_the_director_role_is_a_parameter():
    res = fire(auto(), role="lead", director_roles=("lead",))
    assert res.role == "lead"
    b = auto().item("lead", role="lead").blocked("lead", "stuck")
    assert isinstance(fire(b, role="lead", director_roles=("lead",)), Wait)
    # A blocked `planner` is just a worker to a handler whose director is `lead`.
    b = auto().item("planner", role="planner").item("w").report("w").blocked("planner")
    b.item("lead", role="lead").report("lead")
    assert fire(b, role="lead", director_roles=("lead",)).role == "lead"


def test_a_task_with_a_director_setting_wakes_it():
    board = Board(director="lead", auto=True).item("a").report("a")
    assert fire(board, director_roles=("planner", "lead")).role == "lead"
    assert fire(Board(director="planner", auto=True).item("a").report("a")).role == "planner"


def test_an_item_of_another_director_role_without_a_planner_item_keeps_it_the_director():
    board = auto().item("c", role="lead").report("c")
    assert fire(board, director_roles=("planner", "lead")).role == "lead"


def test_a_new_auto_task_wakes_its_planner_on_the_board(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    task = eng.declare_task(None, title="Fresh", auto=True)
    state = eng.get_blackboard_state()["tasks"]["t1"]
    assert [e["action"] for e in state["entries"]] == ["TASK_CREATED"]
    why = why_idle(state)
    assert why.kind == "start" and why.basis_id == task
    res = reconcile_idle(state, why)
    assert isinstance(res, Wake) and res.role == "planner"
    wid = eng.wake_director("t1", res.role, res.why, final=res.final, summary=res.summary)
    state = eng.get_blackboard_state()["tasks"]["t1"]
    assert [e["action"] for e in state["entries"]][1:] == ["ITEM"]
    assert [it.key for it in ready(state)] == ["planner@1"]
    assert items_of(state["entries"])["planner@1"].template == "planner@1"
    # the same basis wakes nothing twice
    assert eng.wake_director("t1", res.role, res.why) is None and wid


# -- flows --------------------------------------------------------------------------------------

def test_a_flow_task_waits_instead_of_closing_abandoned_on_a_blocked_item():
    b = Board().item("a").blocked("a", "no access")
    task = {**b.task, "flow": "f"}
    res = reconcile_idle(task, why_idle(task), flows={"f": object()})
    assert isinstance(res, Wait) and "a: no access" in res.reason


def test_a_flow_task_over_budget_closes_budget_limited():
    b = Board(max_cost_usd=1.0).item("a").cost(2.0)
    task = {**b.task, "flow": "f"}
    assert reconcile_idle(task, why_idle(task), flows={"f": object()}).outcome == "BUDGET_LIMITED"


# -- replies (docs/design/item-threads.md) ---------------------------------------------------

def test_a_follow_up_reopens_only_its_item_not_its_done_dependants():
    b = auto().planned().item("a").item("b", after=["a"]).item("c", after=["b"])
    b.report("a").report("b").report("c")
    assert idle(b.task, frozenset())
    b.add("HUMAN_REPLY", item="a", text="one more thing", reject=False)
    assert [it.key for it in ready(b.task)] == ["a"] and not idle(b.task, frozenset())
    assert item_state(b.task, "b") == "done" and item_state(b.task, "c") == "done"
    b.report("a")  # the follow-up's REPORT supersedes the first; b and c stay done
    assert [item_state(b.task, k) for k in "abc"] == ["done"] * 3 and ready(b.task) == []
    res = fire(b)  # drained again: the planner judges the new report
    assert isinstance(res, Wake) and res.why["basis_id"] == b.entries[-1]["id"]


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
    assert challenges(board.task) == []  # the retry answers it: a re-review is pending


def test_challenges_follow_custom_halt_rules():
    from blast.harness.handlers import challenges
    board = Board().item("audit")
    board.add("REPORT", item="audit", summary={"title": "leak", "points": []}, form={"risk": "critical"})
    assert challenges(board.task, {"risk": ("critical",)}) == [{"item": "audit", "summary": "leak"}]
    assert challenges(board.task) == []


# -- branch-level wake: wake_reasons / reconcile_stops (branch-routing-and-waterfall.md §3.3B) -------

from coding_roles import reconcile_stops, wake_reasons  # noqa: E402


def _ran(board, key="planner"):
    """The director's run: AGENT_STARTED then AGENT_FINISHED, then its REPORT."""
    n = sum(1 for e in board.entries if e["kind"] == "event") + 1
    sid = f"t1#{n}"
    board.entries.append({"id": sid, "kind": "event", "action": "AGENT_STARTED", "item": key, "work": {}})
    board.entries.append({"id": f"t1#{n + 1}", "kind": "event", "action": AGENT_FINISHED, "started": sid,
                          "outcome": "ok", "cost_usd": 0.0})
    return board.report(key)


def _two_threads():
    """A directed task: the planner ran, then filed ``ex`` (next: null) and a slow ``slow``."""
    b = _ran(auto().item("planner", role="planner"))
    return b.item("ex").item("slow")


def test_a_stop_while_a_sibling_runs_wakes_the_director_at_once():
    b = _two_threads().report("ex")
    stop_id = b.entries[-1]["id"]
    task = b.task
    assert not idle(task)                                            # slow is still ready
    assert wake_reasons(task) == [{"key": "ex", "id": stop_id, "kind": "stopped"}]
    w = reconcile_stops(task)
    assert isinstance(w, Wake) and w.role == "planner" and not w.final
    assert w.why["kind"] == "route_stop" and w.why["basis_id"] == stop_id
    assert w.why["stops"] == [{"key": "ex", "kind": "stopped"}]


def test_a_stop_the_director_already_saw_does_not_wake_it_again():
    b = _ran(_two_threads().report("ex"))                              # the planner ran after the stop
    assert wake_reasons(b.task) == [] and reconcile_stops(b.task) is None


def test_blocked_and_failed_reviews_are_stops_but_a_consumed_step_is_not():
    b = _ran(auto().item("planner", role="planner"))
    b.item("a").item("b", after=["a"]).item("rv", role="explorer").item("bl").item("slow")
    b.report("a").verdict("rv", "CHALLENGE").blocked("bl")
    kinds = {s["key"]: s["kind"] for s in wake_reasons(b.task)}
    assert kinds == {"rv": "challenged", "bl": "blocked"}             # a is consumed by b's after
    w = reconcile_stops(b.task)
    assert w.why["challenged"][0]["item"] == "rv" and [x["key"] for x in w.why["blocked"]] == ["bl"]


def test_a_step_in_an_open_thread_root_is_a_stop_but_a_yield_child_is_not():
    b = _ran(auto().item("planner", role="planner"))
    b.item("th", role=None).item("ex", parent="th").item("p").item("kid", parent="p").item("slow")
    b.report("ex").report("kid")
    assert [s["key"] for s in wake_reasons(b.task)] == ["ex"]


def test_route_stop_waits_for_a_busy_or_absent_director_and_skips_person_directed_and_idle_tasks():
    person = Board()                                                   # director none
    _ran(person.item("planner", role="planner")).item("ex").item("slow").report("ex")
    assert reconcile_stops(person.task) is None
    busy = _two_threads().report("ex").wake()                          # the planner is open again
    assert reconcile_stops(busy.task) is None
    assert reconcile_stops(_two_threads().report("ex").task, running=["planner"]) is None
    drained = _ran(auto().item("planner", role="planner")).item("ex").report("ex")
    assert idle(drained.task) and reconcile_stops(drained.task) is None  # reconcile_idle has an idle task


# -- branch-scoped halt (t70) ------------------------------------------------------------------

def test_halted_after_a_rework_with_a_waiter_is_a_stop_and_the_parallel_branch_runs():
    b = _ran(auto().item("planner", role="planner"))
    b.item("ex", role="reviewer", next="fix").item("fix").item("merge", after=["ex"]).item("slow")
    b.add("REPORT", item="ex", summary={"title": "fail", "points": []}, form={"verdict": "fail"},
          next="fix")
    task = b.task
    assert item_state(task, "merge") == "waiting" and item_state(task, "slow") == "ready"
    assert not idle(task)
    stops = wake_reasons(task)
    assert stops == [{"key": "ex", "id": b.entries[-1]["id"], "kind": "halted"}]
    w = reconcile_stops(task)
    assert isinstance(w, Wake) and w.why["stops"] == [{"key": "ex", "kind": "halted"}]


def test_halted_after_a_passing_report_with_a_waiter_is_no_stop():
    b = _ran(auto().item("planner", role="planner"))
    b.item("ex", role="reviewer", next="fix").item("fix").item("merge", after=["ex"]).item("slow")
    b.add("REPORT", item="ex", summary={"title": "ok", "points": []}, form={"verdict": "pass"},
          next="fix")
    assert wake_reasons(b.task) == [] and item_state(b.task, "merge") == "ready"


def _dead_end_board():
    b = auto().planned().item("review", role="reviewer", next={"pass": "merge", "fail": None})
    b.item("merge", staged=True).add("REPORT", item="review", summary="fails", next=None, form={"verdict": "fail"})
    return b


def test_answered_dead_end_by_planner_report_does_not_wake_stuck():  # t82
    b = _dead_end_board().wake("planner", "stuck").report("planner")
    res = fire(b)
    assert not (isinstance(res, Wake) and res.why.get("dead_ends"))


def test_answered_dead_end_by_human_reply_does_not_list_it():
    b = _dead_end_board().add("HUMAN_REPLY", item="planner", summary="skip it", reject=False)
    res = fire(b)
    assert not (isinstance(res, Wake) and res.why.get("dead_ends"))


def test_new_dead_end_after_the_answer_still_wakes():
    b = _dead_end_board().wake("planner", "stuck").report("planner")
    b.item("review2", role="reviewer", next={"pass": "merge", "fail": None})
    b.add("REPORT", item="review2", summary="fails", next=None, form={"verdict": "fail"})
    res = fire(b)
    assert isinstance(res, Wake) and res.why["dead_ends"] == ["review2"]


def test_closed_task_on_idle_does_not_wake():
    b = auto().planned().item("a").report("a")
    task = {"entries": b.entries, "director": b.director, "run": "closed"}
    assert isinstance(reconcile_idle(task, role="planner"), Wait)


# -- t94: observation cursor — no new worker input, no planner wake ----------------------------

def _start(board, outcome="ok", key="planner"):
    n = sum(1 for e in board.entries if e["kind"] == "event") + 1
    sid = f"t1#{n}"
    board.entries.append({"id": sid, "kind": "event", "action": "AGENT_STARTED", "item": key, "work": {}})
    if outcome:
        board.entries.append({"id": f"t1#{n + 1}", "kind": "event", "action": AGENT_FINISHED, "started": sid,
                              "outcome": outcome, "cost_usd": 0.0})
    return board




def test_t94_drained_by_the_planners_own_drop_does_not_wake_again():
    b = auto().item("planner", role="planner").item("impl", role="implementer").item("review", after=["impl"])
    _start(b).report("planner")
    b.add("DROP", keys=["impl", "review"], reason="not yet")
    assert why_idle(b.task).kind == "drained"
    for _ in range(3):  # repeated scans: still no wake
        assert isinstance(fire(b), Wait)


def test_t94_a_new_worker_report_or_block_wakes_after_the_planners_turn():
    b = auto().planned().item("a")
    _start(b).report("planner").report("a")
    assert isinstance(fire(b), Wake)
    b2 = auto().planned().item("a")
    _start(b2).report("planner").blocked("a")
    assert isinstance(fire(b2), Wake)


def test_t94_a_report_before_the_planners_turn_is_observed():
    b = auto().planned().item("a").report("a")
    _start(b).report("planner")
    assert isinstance(fire(b), Wait)


def test_t94_a_failed_planner_run_does_not_consume_the_input():
    b = auto().planned().item("a").report("a")
    _start(b, outcome="error")
    assert isinstance(fire(b), Wake)
    b = auto().planned().item("a").report("a")
    _start(b, outcome=None)  # started, never finished
    assert isinstance(fire(b), Wait)


def test_t94_a_report_landing_during_the_planners_run_stays_pending():
    b = auto().planned().item("a")
    _start(b, outcome=None)
    b.report("a")
    n = sum(1 for e in b.entries if e["kind"] == "event")
    b.entries.append({"id": f"t1#{n + 1}", "kind": "event", "action": AGENT_FINISHED, "started": f"t1#{n}",
                      "outcome": "ok", "cost_usd": 0.0})
    b.report("planner")
    assert isinstance(fire(b), Wake)


def test_t94_over_budget_still_wakes_a_final_turn_without_new_input():
    b = Board(max_cost_usd=1.0, auto=True).planned().item("a").report("a")
    _start(b).report("planner").cost(2.0)
    res = fire(b)
    assert isinstance(res, Wake) and res.final


def _approval(b, answer_next):
    """approve-a: a top-level human item (mount_approval) answered; ``answer_next`` None is a ``no``."""
    b.item("a", staged=True).item("approve-a", role="human", next={"yes": "a", "no": None})
    return b.add("REPORT", item="approve-a", summary={"title": "no", "points": []}, next=answer_next,
                 form={"approved": "no"})


def test_t94_a_single_approval_answered_no_wakes_the_planner_exactly_once():
    b = auto().planned()
    _start(b)  # planner's last ok run, then the person answers
    _approval(b, None)
    res = fire(b)
    assert isinstance(res, Wake) and res.why["kind"] == "stuck"
    _start(b).report("planner")  # the planner took the turn
    for _ in range(3):
        assert isinstance(fire(b), Wait)


def test_t94_a_yielded_human_child_does_not_wake_on_idle():
    b = auto().item("planner", role="planner")
    _start(b)
    b.item("q", role="human", parent="planner").report("q")
    b.report("planner")
    for _ in range(3):
        assert isinstance(fire(b), Wait)


def test_t94_a_report_after_the_prompt_snapshot_is_left_for_the_next_turn():
    b = auto().planned().item("a").item("b")
    b.report("a")
    _start(b).report("planner")   # snapshot boundary = this start; "a" was before it
    assert isinstance(fire(b), Wait)
    b.report("b")                 # appended after the snapshot
    assert isinstance(fire(b), Wake)
    _start(b).report("planner")   # the next turn takes it exactly once
    for _ in range(3):
        assert isinstance(fire(b), Wait)


def test_t94_failed_start_then_retry_wakes_until_one_ok_turn_consumes_it():
    b = auto().planned().item("a").report("a")
    _start(b, outcome="timeout")
    assert isinstance(fire(b), Wake)
    _start(b, outcome="error")
    assert isinstance(fire(b), Wake)   # nothing swallowed by the failures
    _start(b).report("planner")
    assert isinstance(fire(b), Wait)


def test_t94_a_yield_return_arriving_during_the_run_does_not_add_a_wake():
    b = auto().item("planner", role="planner")
    _start(b, outcome=None)
    sid = next(e["id"] for e in b.entries if e.get("action") == "AGENT_STARTED")
    b.item("q", role="human", parent="planner").report("q")  # returned via yield_return
    n = sum(1 for e in b.entries if e["kind"] == "event")
    b.entries.append({"id": f"t1#{n + 1}", "kind": "event", "action": AGENT_FINISHED, "started": sid,
                      "outcome": "ok", "cost_usd": 0.0})
    b.report("planner")
    for _ in range(3):
        assert isinstance(fire(b), Wait)


def test_t94_a_waiting_report_after_a_drained_wake_does_not_wake_again():
    b = auto().planned().item("a").report("a")
    assert isinstance(fire(b), Wake)
    _start(b).report("planner")  # the planner's text-only waiting REPORT
    for _ in range(5):
        assert isinstance(fire(b), Wait)


def test_a_director_turn_is_not_replacement_work_for_a_failed_review():
    from blast.harness.handlers import challenges

    b = auto().item("review", role="reviewer").add("REPORT", item="review", summary="fix", form={"verdict": "fail"})
    b.item("planner@1", role="planner")
    assert [c["item"] for c in challenges(b.task)] == ["review"]
    b.item("fix", role="implementer")
    assert challenges(b.task) == []


def test_human_review_does_not_hide_an_older_block():
    b = _ran(_two_threads().blocked("ex"))
    b.add("BLOCKED", item="slow", summary="needs human", review_state="human")
    assert not wake_reasons(b.task)
    wake = fire(b)
    assert isinstance(wake, Wake)
    assert [item["key"] for item in wake.why["blocked"]] == ["ex"]


def test_human_review_keeps_the_other_stop_in_the_idle_wake():
    b = _two_threads().report("ex")
    stop_id = b.entries[-1]["id"]
    b.add("BLOCKED", item="slow", summary="needs human", review_state="human")
    wake = fire(b)
    assert isinstance(wake, Wake)
    assert wake.why["kind"] == "route_stop" and wake.why["basis_id"] == stop_id
    assert wake.why["stops"] == [{"key": "ex", "kind": "stopped"}]
    assert wake.why["blocked"] == [] and "ex" in wake.summary
    assert isinstance(fire(_ran(b)), Wait)


# -- Phase 0: a stop inside an open container routes to the director (declarative-flows-plan.md Phase 0) --

def _t176_board():
    """t176's shape: an open container ``srt`` whose ``runtime`` step is done and whose ``select`` step
    reported with no next, so nothing routed it. The planner already ran: the task is directed."""
    b = _ran(auto().item("planner", role="planner"))
    b.item("srt", role=None)
    b.item("runtime", role="implementer", parent="srt")
    b.add("REPORT", item="runtime", summary="ok", next=["done"])
    b.item("select", role="implementer", parent="srt")
    return b.report("select")


def test_t176_select_stop_in_an_empty_container_wakes_the_planner_with_the_thread_scope():
    from blast.core.items import folded
    from blast.core.transfer import project
    b = _t176_board()
    stop_id = b.entries[-1]["id"]
    res = fire(b)
    assert isinstance(res, Wake) and res.role == "planner"
    assert res.why["kind"] == "route_stop" and res.why["basis_id"] == stop_id
    assert res.why["stops"] == [{"key": "select", "kind": "stopped"}]
    assert res.why["scope"] == "srt"
    # the wake's changes reach the thread: its projection is the srt thread root
    items = folded(b.task)
    items["planner"] = {**items["planner"], "why": res.why}
    assert project(b.task, items)["planner"]["scopes"] == ["srt"]


def test_director_role_container_is_the_thread_scope_root_for_stops():
    """thread_root() stops at (and includes) a director-role container, not just role=None containers."""
    from blast.core.items import folded
    from blast.core.transfer import thread_root
    b = _ran(auto().item("planner", role="planner"))
    # Director-role container: role="planner", flow_id="f1"
    b.entries.append({"id": "r-grp", "kind": "msg", "action": "ITEM",
                      "key": "grp", "title": "Group", "role": "planner", "flow_id": "f1",
                      "parent": None, "after": [], "next": "done"})
    b.entries.append({"id": "r-sel", "kind": "msg", "action": "ITEM",
                      "key": "sel", "title": "sel", "role": "implementer", "flow_id": "f1",
                      "parent": "grp", "after": [], "next": None})
    items = folded(b.task)
    # thread_root of a child inside a director-role container is the container itself
    assert thread_root(b.task, "sel", items) == "grp"


def test_each_stopped_thread_root_gets_its_own_scope():
    b = _ran(auto().item("planner", role="planner"))
    b.item("srt", role=None).item("select", role="implementer", parent="srt")
    b.item("ui", role=None).item("panel", role="implementer", parent="ui")
    b.report("select").report("panel")
    res = fire(b)
    assert isinstance(res, Wake) and res.why["kind"] == "route_stop"
    assert [s["key"] for s in res.why["stops"]] == ["select", "panel"]
    assert res.why["scopes"] == ["srt", "ui"] and "scope" not in res.why


def test_a_container_stop_the_director_already_saw_does_not_wake_it_again():
    b = _ran(_t176_board())                                    # the planner ran after the stop
    res = fire(b)
    assert not (isinstance(res, Wake) and res.why.get("kind") == "route_stop")


def test_a_human_review_inside_the_container_stays_out_of_the_wake_but_the_stop_routes():
    b = _ran(auto().item("planner", role="planner"))
    b.item("srt", role=None)
    b.item("gate", role="implementer", parent="srt")
    b.add("BLOCKED", item="gate", summary="needs human", review_state="human")
    b.item("select", role="implementer", parent="srt").report("select")
    res = fire(b)
    assert isinstance(res, Wake) and res.why["kind"] == "route_stop"
    assert res.why["stops"] == [{"key": "select", "kind": "stopped"}]
    assert "gate" not in [x["key"] for x in res.why["blocked"]]


def test_a_stop_inside_a_director_role_container_wakes_the_planner():
    """Children of a director-role flow container (new model) are unrouted stops, same as role=None."""
    b = _ran(auto().item("planner", role="planner"))
    # Director-role container: role="planner", flow_id="f1"
    b.entries.append({"id": "r-grp", "kind": "msg", "action": "ITEM",
                      "key": "grp", "title": "Group", "role": "planner", "flow_id": "f1",
                      "parent": None, "after": [], "next": "done"})
    b.entries.append({"id": "r-sel", "kind": "msg", "action": "ITEM",
                      "key": "sel", "title": "sel", "role": "implementer", "flow_id": "f1",
                      "parent": "grp", "after": [], "next": None})
    b.report("sel")  # stopped with no next_chosen
    stop_id = b.entries[-1]["id"]
    res = fire(b)
    assert isinstance(res, Wake) and res.why["kind"] == "route_stop"
    assert res.why["basis_id"] == stop_id
    assert any(s["key"] == "sel" for s in res.why["stops"])


# -- t195: director turn as container: stays DONE after dispatching, not harness-closed ------

def test_director_turn_container_stays_done_after_children_done():
    """When all children of a director turn container are done, the container stays DONE
    (its own REPORT/Deliverable preserved), not harness-closed, and not in ready_containers.
    The reconcile_idle mechanism creates a NEW wake turn for the planner."""
    from blast.core.items import board as mk_board, folded, stored_state
    b = auto()
    # planner@2 item
    b.entries.append({"id": "r-plan2", "kind": "msg", "action": "ITEM",
                      "key": "planner@2", "title": "dispatch", "role": "planner",
                      "parent": None, "after": [], "next": None, "flow_id": None})
    # Planner runs and reports (dispatching turn)
    n = sum(1 for e in b.entries if e["kind"] == "event") + 1
    sid = f"t1#{n}"
    b.entries.append({"id": sid, "kind": "event", "action": "AGENT_STARTED",
                      "item": "planner@2", "work": {}})
    b.entries.append({"id": f"t1#{n+1}", "kind": "event", "action": AGENT_FINISHED,
                      "started": sid, "outcome": "ok", "cost_usd": 0.0})
    b.entries.append({"id": "r-plan2-report", "kind": "msg", "action": "REPORT",
                      "item": "planner@2", "summary": {"title": "dispatching", "points": []}})
    # Child added under planner@2 (planner@2 stays DONE - not reopened)
    b.entries.append({"id": "r-impl", "kind": "msg", "action": "ITEM",
                      "key": "impl", "title": "impl", "role": "explorer",
                      "parent": "planner@2", "after": [], "next": "done", "flow_id": None})
    # Child is done with next_chosen=["done"]
    b.entries.append({"id": "r-impl-done", "kind": "msg", "action": "REPORT",
                      "item": "impl", "summary": {"title": "impl done", "points": []},
                      "next": ["done"]})
    task = b.task
    items = folded(task)
    # planner@2 must stay DONE (has its own REPORT - Deliverable preserved)
    assert stored_state(items["planner@2"]) == "done", \
        f"planner@2 must stay DONE but got stored_state={stored_state(items['planner@2'])!r}"
    brd = mk_board(task, (), director_roles=("planner",))
    # _close_containers must NOT find planner@2 (it's a director item, excluded from ready_containers)
    assert not any(it.key == "planner@2" for it in brd.ready_containers()), \
        "planner@2 must not appear in ready_containers (no harness close for director turns)"
    # reconcile_idle can create a new wake turn (planner@2 is DONE, not in director_queue)
    assert brd.can_wake("planner"), \
        "can_wake must be True when planner@2 is DONE and all workers done"


# -- t195 §step1: container ready wakes planner branch-level (not waiting for global idle) --------

def _container_ready_board():
    """A director-turn container ``planner@2`` whose child ``impl`` is done (next_chosen=['done']),
    but the container's OWN ``next='approve'`` gate has not been executed (next_chosen empty).
    A parallel ``slow`` item is still ready, so the task is NOT globally idle."""
    b = _ran(auto().item("planner", role="planner"))
    # planner@2: second director turn acting as container; next gate not yet executed
    n_ev = sum(1 for e in b.entries if e["kind"] == "event") + 1
    sid = f"t1#{n_ev}"
    b.entries.append({"id": "r-p2", "kind": "msg", "action": "ITEM",
                      "key": "planner@2", "title": "dispatch", "role": "planner",
                      "parent": None, "after": [], "next": "approve", "flow_id": None})
    b.entries.append({"id": sid, "kind": "event", "action": "AGENT_STARTED",
                      "item": "planner@2", "work": {}})
    b.entries.append({"id": f"t1#{n_ev + 1}", "kind": "event", "action": AGENT_FINISHED,
                      "started": sid, "outcome": "ok", "cost_usd": 0.0})
    b.entries.append({"id": "r-p2-rpt", "kind": "msg", "action": "REPORT",
                      "item": "planner@2", "summary": {"title": "dispatching", "points": []}})
    # child 'impl' under planner@2, done and already routed its own next
    b.entries.append({"id": "r-impl", "kind": "msg", "action": "ITEM",
                      "key": "impl", "title": "impl", "role": "explorer",
                      "parent": "planner@2", "after": [], "next": None, "flow_id": None})
    b.entries.append({"id": "r-impl-done", "kind": "msg", "action": "REPORT",
                      "item": "impl", "summary": {"title": "done", "points": []},
                      "next": ["done"]})
    # 'slow': a parallel item still open (makes task non-idle)
    b.entries.append({"id": "r-slow", "kind": "msg", "action": "ITEM",
                      "key": "slow", "title": "slow", "role": "explorer",
                      "parent": None, "after": [], "next": None, "flow_id": None})
    return b


def test_container_ready_wakes_planner_when_task_non_idle():
    """Container children all settled, container next gate not yet executed, task non-idle
    → wake_reasons yields kind='ready' and reconcile_stops returns Wake (not waiting for idle)."""
    from blast.core.items import idle as _idle
    b = _container_ready_board()
    task = b.task
    assert not _idle(task), "slow must keep the task non-idle"
    stops = wake_reasons(task)
    assert any(s["key"] == "planner@2" and s["kind"] == "ready" for s in stops), \
        f"expected a kind='ready' stop for planner@2, got: {stops}"
    w = reconcile_stops(task)
    assert isinstance(w, Wake), f"expected Wake, got {w!r}"
    assert w.role == "planner"
    ready_stops = [s for s in w.why.get("stops", []) if s["key"] == "planner@2"]
    assert any(s["kind"] == "ready" for s in ready_stops), \
        f"expected planner@2 kind=ready in why.stops, got: {w.why}"


def test_container_with_running_child_does_not_emit_ready():
    """When the container still has a running/open child, no ready is emitted."""
    b = _ran(auto().item("planner", role="planner"))
    n_ev = sum(1 for e in b.entries if e["kind"] == "event") + 1
    sid = f"t1#{n_ev}"
    b.entries.append({"id": "r-p2", "kind": "msg", "action": "ITEM",
                      "key": "planner@2", "title": "dispatch", "role": "planner",
                      "parent": None, "after": [], "next": "approve", "flow_id": None})
    b.entries.append({"id": sid, "kind": "event", "action": "AGENT_STARTED",
                      "item": "planner@2", "work": {}})
    b.entries.append({"id": f"t1#{n_ev + 1}", "kind": "event", "action": AGENT_FINISHED,
                      "started": sid, "outcome": "ok", "cost_usd": 0.0})
    b.entries.append({"id": "r-p2-rpt", "kind": "msg", "action": "REPORT",
                      "item": "planner@2", "summary": {"title": "dispatching", "points": []}})
    # one child done
    b.entries.append({"id": "r-impl", "kind": "msg", "action": "ITEM",
                      "key": "impl", "title": "impl", "role": "explorer",
                      "parent": "planner@2", "after": [], "next": None, "flow_id": None})
    b.entries.append({"id": "r-impl-done", "kind": "msg", "action": "REPORT",
                      "item": "impl", "summary": {"title": "done", "points": []},
                      "next": ["done"]})
    # one child still open (running)
    b.entries.append({"id": "r-impl2", "kind": "msg", "action": "ITEM",
                      "key": "impl2", "title": "impl2", "role": "explorer",
                      "parent": "planner@2", "after": [], "next": None, "flow_id": None})
    stops = wake_reasons(task=b.task)
    assert not any(s["key"] == "planner@2" and s["kind"] == "ready" for s in stops), \
        f"must NOT emit ready when a child is still open: {stops}"


def test_container_ready_not_re_emitted_after_director_saw_it():
    """Director ran after all children settled → observed_cursor is after the child's done
    record → wake_reasons must NOT re-emit kind='ready'."""
    b = _container_ready_board()
    # Director runs again after the child is done (simulates planner seeing the ready)
    _ran(b, key="planner")  # run planner's NEXT turn AFTER the board was built
    stops = wake_reasons(task=b.task)
    assert not any(s["key"] == "planner@2" and s["kind"] == "ready" for s in stops), \
        f"must NOT re-emit ready after director saw it: {stops}"
