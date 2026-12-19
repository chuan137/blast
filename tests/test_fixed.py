import time
"""The ``fixed`` task handler: walks a registered flow against the board, one branch point per idle.
Pure handler tests on hand-built boards, then end to end under the scheduler with fake agents."""
import pytest

from blast.agents import EXPLORER
from blast.core.items import Item, why_idle
from blast.flows import item, par, retry, seq, switch, when
from blast.harness.flowspec import FLOWS, next_items, reports_of
from blast.harness.handlers import Close, Wait
from coding_roles import reconcile_idle
from fakes import patches_for
from test_handlers import Board
from test_planned import _actions, _eng, _no_handler_errors, _scheduler, _status, _wait, home  # noqa: F401


def leaf(key, **kw):
    return item(key, EXPLORER, f"do {key}", **kw)


A, B, C, D, E = (leaf(k) for k in "abcde")
SAYS_YES = lambda r: (r.summary("a") or {}).get("title") == "yes"  # noqa: E731
BRANCHY = seq(A, when(SAYS_YES, B, C), D)
THEN_B, ELSE_C = "when.1.then/b", "when.1.else/c"


class FlowBoard(Board):
    """A fixed task's board: ``add_items`` writes what a handler returned, ``done`` its REPORTs."""

    def __init__(self, flow="f", **kw):
        super().__init__(**kw)
        self.flow = flow

    @property
    def task(self):
        return {"entries": self.entries, "patches": patches_for(self.entries), "max_cost_usd": self.max_cost_usd, "flow": self.flow}

    def add_items(self, items):
        for it in items:
            self.add("ITEM", **it.to_fields())
        return self

    def done(self, key, summary="done"):
        return self.add("REPORT", item=key, summary={"title": summary, "points": []})


def idle(flows, board):
    """What ``reconcile_idle`` makes of the board, with ``flows`` as the flow registry (None: the module's)."""
    task = board.task
    return reconcile_idle(task, why_idle(task), flows=flows)


def items_on(board):
    return [Item.from_record(e) for e in board.entries if e["action"] == "ITEM"]


def graph(items):
    return {it.key: it.after for it in items}


def fixed(flow):
    return {"f": flow}


# -- pure handler ------------------------------------------------------------------------------

def test_a_flow_task_reads_the_module_registry_by_default(monkeypatch):
    monkeypatch.setitem(FLOWS, "f", BRANCHY)
    assert [it.key for it in idle(None, FlowBoard())] == ["a"]


def test_start_returns_the_items_up_to_the_first_branch_point():
    first = idle(fixed(BRANCHY), FlowBoard())
    assert first == [Item(key="a", title="do a", role=EXPLORER)]
    assert graph(idle(fixed(seq(A, par(B, C), when(SAYS_YES, D))), FlowBoard())) == {
        "a": (), "par.1/b": ("a",), "par.1/c": ("a",)}


@pytest.mark.parametrize("says,branch", [("yes", THEN_B), ("no", ELSE_C)])
def test_the_branch_is_chosen_from_the_reports_and_d_waits_for_it(says, branch):
    h = fixed(BRANCHY)
    board = FlowBoard().add_items(idle(h, FlowBoard())).done("a", says)
    nxt = idle(h, board)
    assert graph(nxt) == {branch: (), "d": (branch,)}      # a is on the board: the batch names only itself
    board.add_items(nxt).done(branch).done("d")
    assert idle(h, board) == Close("RESOLVED", "Flow f is done.")


def test_a_flow_that_starts_with_a_branch_point_decides_it_on_start():
    h = fixed(seq(when(lambda r: len(r) == 0, A, B), C))
    assert graph(idle(h, FlowBoard())) == {"when.0.then/a": (), "c": ("when.0.then/a",)}


def test_a_false_when_without_otherwise_is_skipped_in_the_same_call():
    h = fixed(seq(A, when(SAYS_YES, B), when(SAYS_YES, C), D))
    board = FlowBoard().add_items(idle(h, FlowBoard())).done("a", "no")
    assert graph(idle(h, board)) == {"d": ()}
    nothing_after = fixed(seq(A, when(SAYS_YES, B)))
    board = FlowBoard().add_items(idle(nothing_after, FlowBoard())).done("a", "no")
    assert idle(nothing_after, board).outcome == "RESOLVED"


def test_a_skipped_branch_point_stays_decided_when_later_reports_would_flip_it():
    """``when(p, b)`` was false, so ``c, d`` were added; once ``c`` reports, ``p`` reads true. The
    items after the branch point are on the board, so the walk does not ask ``p`` again."""
    p = lambda r: r.report("c") is not None  # noqa: E731
    h = fixed(seq(A, when(p, B), C, D))
    board = FlowBoard().add_items(idle(h, FlowBoard())).done("a")
    nxt = idle(h, board)
    assert graph(nxt) == {"c": (), "d": ("c",)}
    board.add_items(nxt).done("c").done("d")
    assert idle(h, board).outcome == "RESOLVED"


def test_nested_branch_points_take_one_idle_each():
    q = lambda r: r.report("b") is not None  # noqa: E731
    h = fixed(seq(A, when(SAYS_YES, seq(B, when(q, C, E))), D))
    board = FlowBoard().add_items(idle(h, FlowBoard())).done("a", "yes")
    second = idle(h, board)
    assert graph(second) == {"when.1.then/b": ()}        # stops at the inner branch point
    board.add_items(second).done("when.1.then/b")
    third = idle(h, board)
    assert graph(third) == {"when.1.then/when.1.then/c": (), "d": ("when.1.then/when.1.then/c",)}
    board.add_items(third).done("when.1.then/when.1.then/c").done("d")
    assert idle(h, board).outcome == "RESOLVED"


def test_a_branch_inside_par_is_decided_when_the_other_arms_are_done():
    h = fixed(seq(par(seq(A, when(SAYS_YES, B)), C), D))
    first = idle(h, FlowBoard())
    assert graph(first) == {"par.0/seq.0/a": (), "par.0/c": ()}   # d waits for the branch: not yet
    board = FlowBoard().add_items(first).done("par.0/seq.0/a", "yes").done("par.0/c")
    second = idle(h, board)
    assert graph(second) == {"par.0/seq.0/when.1.then/b": (), "d": ("par.0/seq.0/when.1.then/b",)}


def test_switch_takes_the_matching_case_else_the_default_else_nothing():
    pick = lambda r: r.summary("a")["title"]  # noqa: E731

    def after_a(flow, says):
        h = fixed(flow)
        return idle(h, FlowBoard().add_items(idle(h, FlowBoard())).done("a", says))

    flow = seq(A, switch(pick, {"fast": B, "slow": C}, default=E), D)
    assert graph(after_a(flow, "slow")) == {"switch.1.slow/c": (), "d": ("switch.1.slow/c",)}
    assert graph(after_a(flow, "other")) == {"switch.1.default/e": (), "d": ("switch.1.default/e",)}
    assert graph(after_a(seq(A, switch(pick, {"fast": B}), D), "other")) == {"d": ()}


def test_retry_around_a_branch_sets_max_attempts_on_the_chosen_items():
    h = fixed(seq(A, retry(when(SAYS_YES, B), 5)))
    [b] = idle(h, FlowBoard().add_items(idle(h, FlowBoard())).done("a", "yes"))
    assert (b.key, b.max_attempts) == (THEN_B, 5)


def test_a_dropped_item_takes_the_flow_items_that_would_wait_for_it():
    """A person drops ``b`` while the flow runs. What the flow would add after ``b`` (the branch
    point, then ``e``) is dropped with it, as ``drop`` takes the dependants on the board."""
    h = fixed(seq(A, par(B, C), when(lambda r: True, D), E))
    board = FlowBoard().add_items(idle(h, FlowBoard()))
    assert graph(items_on(board)) == {"a": (), "par.1/b": ("a",), "par.1/c": ("a",)}
    board.add("DROP", keys=["par.1/b"], reason="not needed").done("a").done("par.1/c")
    assert idle(h, board).outcome == "RESOLVED"


def test_the_handler_is_a_function_of_the_board():
    h = fixed(BRANCHY)
    board = FlowBoard().add_items(idle(h, FlowBoard())).done("a", "yes")
    assert idle(h, board) == idle(fixed(seq(A, when(SAYS_YES, B, C), D)), board)


@pytest.mark.parametrize("make,status", [
    (lambda b: b.done("a", "yes").add_items([Item(key=THEN_B, title="do b", role=EXPLORER),
                                             Item(key="d", title="do d", role=EXPLORER, after=(THEN_B,))])
     .done(THEN_B).done("d"), "RESOLVED"),
    (lambda b: b.blocked("a", "no access"), "WAIT"),
    (lambda b: b.done("a", "yes").cost(2.0), "BUDGET_LIMITED"),
])
def test_close_status_follows_why(make, status):
    board = make(FlowBoard(max_cost_usd=1.0).add_items(idle(fixed(BRANCHY), FlowBoard())))
    result = idle(fixed(BRANCHY), board)
    if status == "WAIT":    # a blocked item stops the flow for a person, it no longer closes the task
        assert isinstance(result, Wait) and "a: no access" in result.reason
    else:
        assert isinstance(result, Close) and result.outcome == status


def test_unknown_flow_and_raising_predicate_raise():
    with pytest.raises(KeyError, match="nope"):
        idle({}, FlowBoard(flow="nope"))
    h = fixed(seq(A, when(lambda r: 1 / 0, B)))
    with pytest.raises(ZeroDivisionError):
        idle(h, FlowBoard().add_items(idle(h, FlowBoard())).done("a"))


def test_reports_map_full_keys_to_the_record_that_made_the_item_done():
    board = FlowBoard().add_items([Item(key="par.1/b", title="b", role=EXPLORER),
                                   Item(key="q", title="ask", role="human"), Item(key="z", title="z", role=EXPLORER)])
    board.done("par.1/b", "found it").add("HUMAN_REPLY", item="q", summary={"title": "go", "points": []}).add("DROP", keys=["z"], summary={"title": "x", "points": []})
    r = reports_of(board.task)
    assert set(r) == {"par.1/b", "q"} and r.dropped == {"z"}
    assert r.summary("b")["title"] == "found it" and r.summary("q")["title"] == "go" and r.report("missing") is None
    with pytest.raises(TypeError):
        r["q"]["text"] = "changed"


def test_next_items_is_empty_when_the_flow_is_behind_the_board():
    board = FlowBoard().add_items([Item(key="a", title="do a", role=EXPLORER)]).done("a")
    assert next_items(A, board.task) == []


# -- end to end under the scheduler -----------------------------------------------------------

def _declare(eng, flow="branchy", **kw):
    eng.declare_task(None, title="Fixed flow", auto=True, flow=flow, **kw)


@pytest.fixture
def branchy(monkeypatch):
    monkeypatch.setitem(FLOWS, "branchy", BRANCHY)
    return BRANCHY


@pytest.mark.parametrize("says,branch", [("yes", THEN_B), ("no", ELSE_C)])
def test_a_fixed_task_runs_its_flow_to_resolved(home, branchy, says, branch):
    eng = _eng(home)
    _declare(eng)

    def act(run):
        run.report(says if run.item == "a" else f"{run.item} done")

    d, agents = _scheduler(home, act)       # the default idle step reads the registry
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    assert agents.log == ["a", branch, "d"]
    assert [i["key"] for i in _actions(eng, "t1", "ITEM")] == ["a", branch, "d"]
    [resolved] = _actions(eng, "t1", "RESOLVE_TASK")
    assert resolved["summary"] == {"title": "Flow branchy is done.", "points": []} and resolved["author"] == "blast"
    assert _no_handler_errors(eng)


def test_a_blocked_item_stops_the_fixed_task_for_a_person(home, branchy):
    eng = _eng(home)
    _declare(eng)

    def act(run):
        run.block("the API is down")

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: len(_actions(eng, "t1", "BLOCKED")) == 1)
        time.sleep(0.3)
    finally:
        d.stop()
    assert agents.log == ["a"]
    assert _status(eng) == "OPEN" and not _actions(eng, "t1", "RESOLVE_TASK")   # it waits, nothing closes it
    assert _no_handler_errors(eng)


def test_an_over_budget_fixed_task_closes_budget_limited(home, branchy):
    eng = _eng(home)
    _declare(eng, max_cost_usd=1.0)

    def act(run):
        run.report("yes")
        return 2.0

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "BUDGET_LIMITED")
    finally:
        d.stop()
    assert agents.log == ["a"]
    assert _no_handler_errors(eng)


def test_an_unknown_flow_is_a_handler_error(home):
    eng = _eng(home)
    _declare(eng, flow="not_registered")
    d, agents = _scheduler(home, lambda run: run.report())
    try:
        assert d.scan() == []
    finally:
        d.stop()
    assert _actions(eng, "t1", "HARNESS_STEP") == [] and _status(eng) == "OPEN"  # logged, not written
    assert d.scan() == []  # and skipped until a newer record lands


def test_a_scheduler_restarted_mid_flow_continues_to_resolved(home, branchy):
    eng = _eng(home)
    _declare(eng)

    def act(run):
        run.report("no" if run.item == "a" else f"{run.item} done")

    first, early = _scheduler(home, act)
    try:
        assert first.scan() == [("alpha", "t1")]         # adds a and starts it; no further scans
        assert _wait(lambda: _actions(eng, "t1", "AGENT_FINISHED") and not first.running())
    finally:
        first.stop()
    assert early.log == ["a"] and [i["key"] for i in _actions(eng, "t1", "ITEM")] == ["a"]

    second, late = _scheduler(home, act)
    second.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        second.stop()
    assert late.log == [ELSE_C, "d"]
    assert [i["key"] for i in _actions(eng, "t1", "ITEM")] == ["a", ELSE_C, "d"]
    assert _no_handler_errors(eng)


def test_flow_items_share_the_canonical_declaration():
    legacy = item("scan", EXPLORER, "Scan", goal="Measure", constraints=["Read only"], form={"files": ["a"]})
    step = item("scan", EXPLORER, input_prompt="Scan\n\nMeasure\n\n- Read only",
                input_form={"values": {"files": ["a"]}})
    assert legacy == step
    result, = next_items(step, {"entries": []})
    assert result.input_prompt == step.input_prompt and result.input_form == step.input_form
