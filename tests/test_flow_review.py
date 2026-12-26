"""Phase 2a: FLOW records and batch persistence on the board (docs/design/declarative-flows.md §3.1).

Contract under test, through the engine's public methods only:

    engine.report_item(task, key, summary, *, roles, flow=<declarative spec>, retry=..., items=..., author=...)

- ``flow`` is an internal parameter: the director's report carries a declarative flow, which is compiled
  under the board lock and written as one batch (FLOW record, REPORT with ``flow_id``, ITEM records).
- A batch is visible only when complete. A cut anywhere inside it (between lines, inside a line, or with the
  end marker missing) must replay as if the batch was never written.
- An identical retry of a committed flow report returns the committed result and writes nothing.
- A conflicting retry is refused, and so is a non-director's ``flow`` (zero bytes written).
- Boards with no FLOW records keep reading as before.

Each test runs against a real board under ``tmp_path``. Torn writes are made by truncating the board file
at byte offsets inside the bytes the batch appended.
"""
import pytest

from fakes import FakeEmbedder, bound_engine, TEST_PROJECT

from blast.core.common import ACTIONS_BY_KIND
from blast.core.items import Item, ItemRejected, RoleTraits, item_state, items_of, ready
from coding_roles import reconcile_idle, reconcile_stops, wake_reasons
from blast.dashboard import replay_blackboard
from blast.setup.projects import load_project

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")

ROLES = {
    "explorer": RoleTraits(),
    "implementer": RoleTraits(writes=True),
    "reviewer": RoleTraits(),
    "human": RoleTraits(),
    "planner": RoleTraits(directs="planned"),
}
PLANNER = "planner@t1#1"
PLANNER2 = "planner@t1#2"


# -- flow specs -----------------------------------------------------------------------------------------

def step(key, role="explorer"):
    return {"type": "step", "key": key, "role": role, "input_prompt": f"{key} brief"}


def seq(*steps):
    return {"type": "seq", "steps": list(steps)}


# A -> B: one root (A), one successor that waits for A.
CHAIN = seq(step("A"), step("B", "implementer"))
# A rework batch after a block: a new root A2, plus a retry of A.
REWORK = seq(step("A2", "implementer"))
# A review gate over A: a reviewer item and a gate that releases nothing extra.
GATED = {"type": "review", "key": "g", "work": step("R", "implementer")}


@pytest.fixture
def home(tmp_path):
    return tmp_path


@pytest.fixture
def engine(home):
    return bound_engine(str(home), embedder=FakeEmbedder())


def _flow_task(engine, approve="none"):
    """A running task with its director (planner@t1#1) ready to report."""
    engine.declare_task(None, title="Flow", approve=approve)
    tid = "t1"
    engine.set_task_settings(tid, {"run": "running"})
    engine.add_items(tid, [Item(key=PLANNER, title="plan", role="planner")], roles=ROLES, from_handler=True)
    return tid


def _submit(engine, tid, flow=CHAIN, key=PLANNER, **kw):
    return engine.report_item(tid, key, "Plan.", roles=ROLES, author="claude-planner", flow=flow, **kw)


def _states(st):
    """{item key: state} of a replayed task. A torn batch must leave this map exactly as it was."""
    return {k: item_state(st, k) for k in items_of(st["entries"])}


def _flows(st):
    return [r for r in st["entries"] if r.get("action") == "FLOW"]


@pytest.mark.parametrize("flow", [step("map"), seq(step("first"), step("map"))])
def test_director_observes_completed_flow_once(engine, flow):
    from blast.harness.handlers import Wait, Wake
    from coding_roles import drained_waiting

    tid = _flow_task(engine)
    _submit(engine, tid, flow)
    if flow["type"] == "seq":
        _work(engine, tid, "first", diff=False)
    _work(engine, tid, "map", diff=False)
    state = engine.get_blackboard_state(tid)
    assert folded(state)["map"]["next_chosen"] == ["done"]
    wake = reconcile_idle(state)
    assert isinstance(wake, Wake) and wake.why["kind"] == "drained"
    assert not drained_waiting(state)
    assert isinstance(reconcile_idle(dict(state, director="none")), Wait)

    engine.add_items(tid, [Item(PLANNER2, "Re-plan", "planner", why=wake.why)], roles=ROLES, from_handler=True)
    started = engine.start_run(tid, "planner", lambda t, ts: {"pid": os.getpid(), "session_id": "p"},
                               timeout=60, item=PLANNER2)
    engine.report_item(tid, PLANNER2, "Awaiting decision.", roles=ROLES, author="claude-planner")
    engine.finish_run(tid, started["id"], "ok")
    state = engine.get_blackboard_state(tid)
    assert isinstance(reconcile_idle(state), Wait)
    assert drained_waiting(state)


def _bytes(engine, tid):
    return engine.board_file(tid).read_bytes()


def _cuts(before, full):
    """Every cut inside the batch ``full[len(before):]``: before each line, and inside each line (a torn tail).

    Yields (label, bytes): the board as a crash would leave it."""
    batch = full[len(before):]
    lines = batch.splitlines(keepends=True)
    offset = 0
    for i, line in enumerate(lines):
        yield f"before line {i + 1} of {len(lines)}", before + batch[:offset]
        yield f"torn inside line {i + 1} of {len(lines)}", before + batch[:offset + max(1, len(line) // 2)]
        offset += len(line)
    assert offset == len(batch) and lines, "the batch must append whole lines"


def _replayed_with(engine, tid, data):
    """The task's replayed state with ``data`` as the board file, then the board is put back."""
    path = engine.board_file(tid)
    good = path.read_bytes()
    try:
        path.write_bytes(data)
        return engine.get_blackboard_state(tid)
    finally:
        path.write_bytes(good)


# -- registry ------------------------------------------------------------------------------------------

def test_flow_and_flow_loop_are_registered_record_actions():
    registered = set().union(*ACTIONS_BY_KIND.values())
    assert {"FLOW", "FLOW_LOOP"} <= registered


# -- criterion 1: a first batch and a rework batch are seen whole or not at all -----------------------

def test_a_torn_first_flow_batch_is_invisible_at_every_cut(engine):
    tid = _flow_task(engine)
    before = _bytes(engine, tid)
    baseline = _states(engine.get_blackboard_state(tid))

    _submit(engine, tid)
    full = _bytes(engine, tid)
    complete = _states(engine.get_blackboard_state(tid))
    assert complete["A"] == "ready" and complete["B"] == "staged" and complete[PLANNER] == "done"
    assert len(_flows(engine.get_blackboard_state(tid))) == 1

    for label, data in _cuts(before, full):
        st = _replayed_with(engine, tid, data)
        assert _states(st) == baseline, label
        assert _flows(st) == [], label

    assert _states(_replayed_with(engine, tid, full)) == complete


def test_a_torn_rework_batch_leaves_the_first_batch_and_the_block_visible(engine):
    tid = _flow_task(engine)
    _submit(engine, tid)
    engine.add_items(tid, [Item(key=PLANNER2, title="rework", role="planner")], roles=ROLES, from_handler=True)
    engine.block_item(tid, "A", "Flaky.")
    before = _bytes(engine, tid)
    baseline = _states(engine.get_blackboard_state(tid))
    assert baseline["A"] == "blocked" and baseline[PLANNER] == "done" and baseline[PLANNER2] == "ready"

    _submit(engine, tid, flow=REWORK, key=PLANNER2, retry=["A"])
    full = _bytes(engine, tid)
    complete = _states(engine.get_blackboard_state(tid))
    assert complete["A2"] == "ready" and complete["A"] == "ready" and complete[PLANNER2] == "done"

    for label, data in _cuts(before, full):
        st = _replayed_with(engine, tid, data)
        assert _states(st) == baseline, label
        assert len(_flows(st)) == 1, label  # only the first batch's FLOW

    assert _states(_replayed_with(engine, tid, full)) == complete


# -- criterion 2: a retried batch does not repeat items, rounds or exits ------------------------------

@pytest.mark.parametrize("flow", [CHAIN, GATED], ids=["chain", "review-gate"])
def test_an_identical_retry_returns_the_committed_result_and_writes_nothing(engine, flow):
    tid = _flow_task(engine)
    first = _submit(engine, tid, flow=flow)
    committed = _bytes(engine, tid)
    st = engine.get_blackboard_state(tid)

    # the response was lost after the commit: the director sends the same request again
    again = _submit(engine, tid, flow=flow)

    assert again == first
    assert _bytes(engine, tid) == committed
    assert _states(engine.get_blackboard_state(tid)) == _states(st)
    assert len(_flows(engine.get_blackboard_state(tid))) == 1


def test_a_retry_after_a_torn_batch_creates_each_item_once(engine):
    tid = _flow_task(engine)
    before = _bytes(engine, tid)
    _submit(engine, tid)
    full = _bytes(engine, tid)

    # crash mid-batch: the tail is torn, then the director retries the same request
    torn = before + full[len(before):len(before) + max(1, (len(full) - len(before)) // 2)]
    engine.board_file(tid).write_bytes(torn)
    _submit(engine, tid)

    st = engine.get_blackboard_state(tid)
    assert _states(st) == {"A": "ready", "B": "staged", PLANNER: "done"}
    assert [r["key"] for r in st["entries"] if r.get("action") == "ITEM"].count("A") == 1
    assert len(_flows(st)) == 1


def test_a_conflicting_retry_is_refused_and_writes_nothing(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=CHAIN)
    committed = _bytes(engine, tid)

    with pytest.raises(ItemRejected):
        _submit(engine, tid, flow=seq(step("X"), step("Y")))
    assert _bytes(engine, tid) == committed


# -- criterion 4: only the director may send a flow ---------------------------------------------------

def test_a_worker_may_not_send_a_flow_and_nothing_is_written(engine):
    tid = _flow_task(engine)
    engine.add_items(tid, [Item(key="w", title="w", role="explorer")], roles=ROLES)
    before = _bytes(engine, tid)

    with pytest.raises(ItemRejected, match="director"):
        engine.report_item(tid, "w", "Done.", roles=ROLES, author="agent", form={"findings": "Done."},
                           flow=CHAIN)
    assert _bytes(engine, tid) == before

    # control: the same worker report without a flow is accepted, so the refusal is the flow's
    engine.report_item(tid, "w", "Done.", roles=ROLES, author="agent", form={"findings": "Done."})
    assert item_state(engine.get_blackboard_state(tid), "w") == "done"


def test_a_flow_may_not_come_with_items_in_one_report(engine):
    tid = _flow_task(engine)
    before = _bytes(engine, tid)
    with pytest.raises(ItemRejected):
        _submit(engine, tid, items=[Item(key="Z", title="z", role="explorer")])
    assert _bytes(engine, tid) == before


# -- the committed batch's shape ----------------------------------------------------------------------

def test_a_committed_flow_keeps_its_roots_gate_and_flow_id(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=GATED)
    st = engine.get_blackboard_state(tid)

    [flow] = _flows(st)
    assert flow["root_keys"] == ["R"]  # the review's work step is the only root on submission
    assert "g" in flow["review_gates"] and flow["review_gates"]["g"]["reviewer"]
    report = next(r for r in st["entries"] if r.get("action") == "REPORT" and r.get("item") == PLANNER)
    ids = {i.flow_id for i in items_of(st["entries"]).values() if i.flow_id}
    assert ids == {report["flow_id"]}


# -- criterion 3: boards with no FLOW records read as before ----------------------------------------

def test_a_board_without_flow_records_reads_as_before_and_keeps_a_torn_batch_invisible(engine, home):
    tid = _flow_task(engine)
    engine.add_items(tid, [Item(key="LA", title="LA", role="explorer"),
                           Item(key="LB", title="LB", role="implementer", after=["LA"])], roles=ROLES)
    legacy = _bytes(engine, tid)
    legacy_states = _states(engine.get_blackboard_state(tid))
    assert {"LA", "LB"} <= set(legacy_states)
    assert not _flows(engine.get_blackboard_state(tid))

    # a fresh reader of the same board file sees the same records
    fresh = bound_engine(str(home), embedder=FakeEmbedder())
    assert _states(fresh.get_blackboard_state(tid)) == legacy_states

    # then a flow batch after the legacy records, torn: the legacy records stay, the batch does not
    _submit(engine, tid)
    full = _bytes(engine, tid)
    for label, data in _cuts(legacy, full):
        assert _states(_replayed_with(engine, tid, data)) == legacy_states, label


# -- the batch reader refuses a broken middle ---------------------------------------------------------

def test_a_damaged_line_inside_a_committed_batch_is_an_error_not_a_partial_batch(engine):
    tid = _flow_task(engine)
    before = _bytes(engine, tid)
    _submit(engine, tid)
    full = _bytes(engine, tid)
    batch = full[len(before):].splitlines(keepends=True)
    assert len(batch) >= 3
    damaged = before + b"".join(batch[:1]) + b"{not json\n" + b"".join(batch[2:])

    with pytest.raises(ValueError):
        _replayed_with(engine, tid, damaged)


# -- every reader of the board sees the same batch --------------------------------------------------

def test_the_dashboard_and_the_engine_agree_on_a_torn_batch(engine, home):
    tid = _flow_task(engine)
    before = _bytes(engine, tid)
    _submit(engine, tid)
    full = _bytes(engine, tid)
    cut = before + full[len(before):len(before) + max(1, (len(full) - len(before)) // 2)]

    path = engine.board_file(tid)
    path.write_bytes(cut)
    try:
        project = load_project(home, TEST_PROJECT)
        [task] = [x for x in replay_blackboard(project)["tasks"] if x["id"] == tid]
        dashboard_keys = {i["key"] for i in task["items"]}
        assert dashboard_keys == set(items_of(engine.get_blackboard_state(tid)["entries"]))
        assert "A" not in dashboard_keys and "B" not in dashboard_keys
    finally:
        path.write_bytes(full)



# -- Phase 2b: the review state machine, folded and scheduled (docs/design/declarative-flows.md §3.2) -----------
#
# Each row drives the engine's public write paths and reads the folded state. A reviewer's verdict is a
# REPORT of its ``<gate>/review`` item (several steps: ``g/review``; one step: ``A/review``). A work item that
# changed files records its diff on a finished run (``data.git.diff_ref``), as the harness does. Gates with an
# exit are followed by a step ``C``, which is the exit's successor.

import contextlib
import os

from blast.core.items import folded


def _work(engine, tid, key, *, files=("a.py",), diff=True):
    """A finished run of item ``key`` that changed ``files`` (or none), then its report."""
    started = engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"},
                               timeout=60, item=key)
    data = None
    if diff:
        name = key.replace("/", "_") + ".diff"
        path = engine.refs_dir(tid)
        path.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("diff\n", encoding="utf-8")
        data = {"git": {"diff_ref": f"refs/{tid}/{name}", "files": [{"path": f} for f in files],
                        "added": 1, "deleted": 0}}
    engine.finish_run(tid, started["id"], "ok", data=data)
    writer = items_of(engine.get_blackboard_state(tid)["entries"])[key].role == "implementer"
    return engine.report_item(tid, key, f"{key} done.", roles=ROLES, author="agent",
                              form={"tests" if writer else "findings": f"{key} done."})


def _verdict(engine, tid, key, verdict, **form):
    """The reviewer's REPORT for ``key`` (a ``.../review`` item)."""
    return engine.report_item(tid, key, f"{verdict}.", roles=ROLES, author="agent",
                              form={"verdict": verdict, "findings": "Finding.", **form})


def _view(st):
    """{item key: (state, review_state)} of the folded task."""
    return {k: (item_state(st, k), v.get("review_state")) for k, v in folded(st).items()}


def _loops(st):
    return [r for r in st["entries"] if r.get("action") == "FLOW_LOOP"]


def _gate(work, key="g", **kw):
    return {"type": "review", "key": key, "work": work, **kw}


def _ab(**kw):
    """review(seq(A, B), key='g') followed by C: the exit of the gate."""
    return seq(_gate(seq(step("A"), step("B")), **kw), step("C"))


def _par(**kw):
    return _gate({"type": "par", "branches": [step("A"), step("B")]}, **kw)


# -- ruling 1: the on_fail policies and the single-step rule ------------------------------------------------

@pytest.mark.parametrize("policy", ["route_or_last", "last", "planner"])
def test_on_fail_accepts_the_three_policies(engine, policy):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_par(on_fail=policy))
    assert "g" in _flows(engine.get_blackboard_state(tid))[0]["review_gates"]


def test_on_fail_human_is_not_a_policy_and_writes_nothing(engine):
    tid = _flow_task(engine)
    before = _bytes(engine, tid)
    with pytest.raises(ItemRejected, match="on_fail"):
        _submit(engine, tid, flow=_par(on_fail="human"))
    assert _bytes(engine, tid) == before


def test_a_review_of_one_step_is_one_item_with_no_container(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A")), key="g"))
    keys = set(items_of(engine.get_blackboard_state(tid)["entries"]))
    assert {"A", "A/review"} <= keys and "g" not in keys


# -- ruling 2: the gate root projects blocked, and a person's retry carries a note -------------------------

def test_a_fail_at_the_round_limit_stops_for_the_planner_on_the_gate_root(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=1))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")
    st = engine.get_blackboard_state(tid)
    view = _view(st)
    assert view["g"] == ("blocked", "planner")         # the root projects its gate state
    assert view["A"][0] == "done" and view["B"][0] == "done"  # sub-steps keep their own state
    assert view["C"][0] == "staged"                    # the exit is held
    assert _loops(st)[-1]["gate_key"] == "g" and _loops(st)[-1]["rounds"] == 1


def test_a_fail_under_the_limit_reopens_the_work_and_keeps_the_gate_running(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")
    st = engine.get_blackboard_state(tid)
    view = _view(st)
    assert view["g/review"][0] == "staged"
    assert view["g"][1] not in ("planner", "human")
    assert _loops(st)[-1]["rounds"] == 1


def test_a_repeated_verdict_does_not_count_a_second_round(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")
    assert _loops(engine.get_blackboard_state(tid))[-1]["rounds"] == 1
    with contextlib.suppress(ItemRejected):  # the same REPORT again: refused, or answered with the committed one
        _verdict(engine, tid, "g/review", "fail")
    assert _loops(engine.get_blackboard_state(tid))[-1]["rounds"] == 1


def test_a_blocked_reviewer_stops_for_the_planner_and_counts_no_round(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    engine.block_item(tid, "g/review", "Reviewer crashed.")
    st = engine.get_blackboard_state(tid)
    assert _view(st)["g"] == ("blocked", "planner")
    assert all(r.get("rounds", 0) == 0 for r in _loops(st))


def test_a_pass_releases_the_exit_once(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    view = _view(engine.get_blackboard_state(tid))
    assert view["C"][0] == "staged"                    # the exit waits for the pass
    _verdict(engine, tid, "g/review", "pass")
    view = _view(engine.get_blackboard_state(tid))
    assert view["g/review"][0] == "done" and view["C"][0] == "ready"


def test_a_done_work_with_no_diff_and_no_finding_skips_the_reviewer_and_releases_the_exit(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A", diff=False)
    _work(engine, tid, "B", diff=False)
    view = _view(engine.get_blackboard_state(tid))
    assert view["g/review"][0] == "dropped"            # the waiting reviewer is dropped
    assert view["C"][0] == "ready"                     # and the exit is released


# -- ruling 3: serial local rework is ordered, and the downstream item waits -----------------------------------

def test_fix_targets_reopen_only_the_listed_items_and_hold_the_later_one(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A"), step("B"), step("C")), max_rounds=2))
    for k in ("A", "B", "C"):
        _work(engine, tid, k)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A", "C"])
    view = _view(engine.get_blackboard_state(tid))
    assert view["A"][0] == "ready"                     # reopened
    assert view["B"][0] == "done"                      # kept
    assert view["C"][0] not in ("ready", "running")    # held until A's rework is reported
    _work(engine, tid, "A")
    view = _view(engine.get_blackboard_state(tid))
    assert view["C"][0] == "ready"                     # released by A's rework report


def test_route_or_last_reopens_only_the_last_item_of_a_serial_work(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A"), step("B"), step("C")), max_rounds=2))
    for k in ("A", "B", "C"):
        _work(engine, tid, k)
    _verdict(engine, tid, "g/review", "fail")
    view = _view(engine.get_blackboard_state(tid))
    assert view["C"][0] == "ready" and view["A"][0] == "done" and view["B"][0] == "done"


def test_route_or_last_hands_a_parallel_work_to_the_planner(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_par(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")
    view = _view(engine.get_blackboard_state(tid))
    assert view["g"] == ("blocked", "planner")
    assert view["A"][0] == "done" and view["B"][0] == "done"


def test_on_fail_last_reopens_the_last_declared_item_of_a_parallel_work(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_par(max_rounds=2, on_fail="last"))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")
    view = _view(engine.get_blackboard_state(tid))
    assert view["B"][0] == "ready" and view["A"][0] == "done"


@pytest.mark.parametrize("fix", [["Z"], ["A", "A"], []], ids=["outside", "duplicate", "empty"])
def test_illegal_fix_targets_are_refused_and_write_nothing(engine, fix):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    before = _bytes(engine, tid)
    with pytest.raises(ItemRejected, match="fix_targets"):  # the validation, not a reviewer that is not ready yet
        _verdict(engine, tid, "g/review", "fail", fix_targets=fix)
    assert _bytes(engine, tid) == before


def test_a_partial_drop_of_a_gate_member_or_reviewer_is_refused_and_writes_nothing(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    before = _bytes(engine, tid)
    with pytest.raises(ItemRejected):
        engine.drop_items(tid, ["A"], "Not needed.")
    with pytest.raises(ItemRejected):
        engine.drop_items(tid, ["g/review"], "Not needed.")
    assert _bytes(engine, tid) == before


# -- plan row: seq(A, par(B,C), D) is independent of the order of B and C ----------------------------------

@pytest.mark.parametrize("order", [("B", "C"), ("C", "B")])
def test_a_parallel_middle_gives_the_same_states_in_either_order(engine, order):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=seq(step("A"), {"type": "par", "branches": [step("B"), step("C")]}, step("D")))
    _work(engine, tid, "A")
    for k in order:
        assert _view(engine.get_blackboard_state(tid))["D"][0] not in ("ready", "running", "done")
        _work(engine, tid, k)
    assert _view(engine.get_blackboard_state(tid))["D"][0] == "ready"


# -- plan row: fail at the limit → planner → finish → human; a person's note resets the budget ------

def test_a_person_restarts_the_review_budget_after_planner_finish(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail", fix_targets=["B"])
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")          # R2 at the limit: the planner
    assert _view(engine.get_blackboard_state(tid))["g"][1] == "planner"

    engine.add_items(tid, [Item(key="planner@t1#2", title="retry", role="planner")], roles=ROLES,
                     from_handler=True)
    engine.report_item(tid, "planner@t1#2", "Retry A.", roles=ROLES, author="claude-planner", retry=["A"])
    _work(engine, tid, "A")
    _verdict(engine, tid, "g/review", "fail")          # R3 in finish: the person's turn
    assert _view(engine.get_blackboard_state(tid))["g"][1] == "human"

    with pytest.raises(ItemRejected, match="note"):    # no note, no allowance
        engine.retry_item(tid, "g", author="human", human=True)
    engine.retry_item(tid, "g", author="human", prompt="Fix the parser only.", human=True)
    assert _loops(engine.get_blackboard_state(tid))[-1]["rounds"] == 0
    _work(engine, tid, "A")
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    st = engine.get_blackboard_state(tid)
    assert _view(st)["A"][0] == "ready" and _loops(st)[-1]["rounds"] == 1
    _work(engine, tid, "A")
    _verdict(engine, tid, "g/review", "fail")
    st = engine.get_blackboard_state(tid)
    assert _view(st)["g"][1] == "planner" and _loops(st)[-1]["rounds"] == 2


# -- plan row: seq(A, branch(...)) reporting stop drops the whole unchosen subtree, one planner stop ------------

_ROUTE = {"fields": [{"name": "route", "type": "choice", "label": "Route", "options": ["proceed", "stop"],
                      "required": True, "fill": "output"}]}


def _branching():
    work = _gate(seq(step("B"), step("C")), key="G")
    return seq({**step("A"), "output_form": _ROUTE},
               {"type": "branch", "from": "A", "on": {"proceed": work, "stop": None}})


def _approve(engine, tid, key):
    return engine.report_item(tid, f"approve-{key}", "yes.", roles=ROLES, author="human", form={"approved": "yes"})


def _drops(st):
    return [r for r in st["entries"] if r.get("action") == "DROP"]


def test_a_stop_choice_drops_the_whole_unchosen_subtree_and_stops_for_the_planner_once(engine):
    tid = _flow_task(engine, approve="all")
    _submit(engine, tid, flow=_branching())
    _approve(engine, tid, "A")
    subtree = {"G", "G/review", "B", "C", "approve-B", "approve-C"}
    assert subtree <= set(items_of(engine.get_blackboard_state(tid)["entries"]))

    engine.report_item(tid, "A", "Stop here.", roles=ROLES, author="agent", form={"route": "stop"})

    st = engine.get_blackboard_state(tid)
    [drop] = _drops(st)                                # one DROP for the whole subtree
    assert set(drop["keys"]) == subtree
    assert {k: item_state(st, k) for k in subtree} == dict.fromkeys(subtree, "dropped")
    assert [r for r in _loops(st) if r.get("stage") in ("reviewing", "stopped")] == []

    stops = wake_reasons(st)
    assert [s["key"] for s in stops] == ["A"]
    wake = reconcile_idle(st)
    assert engine.wake_director(tid, "planner", wake.why) is not None
    assert engine.wake_director(tid, "planner", wake.why) is None
    st = engine.get_blackboard_state(tid)
    assert reconcile_stops(st) is None
    # t195 realignment: multi-step review group "G" now has role=planner (creator role).
    # Count only top-level director turns (is_director_item: no parent, no flow_id).
    from blast.core.items import is_director_item
    planner_turns = [i for i in items_of(st["entries"]).values()
                     if is_director_item(i, ("planner",))]
    assert len(planner_turns) == 2  # the first turn and one wake (G has flow_id, excluded)


def test_a_proceed_choice_keeps_the_subtree(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_branching())
    engine.report_item(tid, "A", "Go.", roles=ROLES, author="agent", form={"route": "proceed"})
    st = engine.get_blackboard_state(tid)
    assert _drops(st) == []
    assert item_state(st, "B") == "ready" and item_state(st, "C") == "staged"


# -- plan item: a verdict under an old ruling is recorded as stale: no round, no exit --------------------------

def _start_review(engine, tid):
    return engine.start_run(tid, "reviewer", lambda t, ts: {"pid": os.getpid(), "session_id": "r"},
                            timeout=60, item="g/review")


@pytest.mark.parametrize("answer", ["pass", "fail", "blocked"])
@pytest.mark.parametrize("ruled", ["A", "g/review"])
def test_a_verdict_started_under_an_old_ruling_is_stale(engine, ruled, answer):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    run = _start_review(engine, tid)
    engine.reply_task(tid, "Also check the error path.", item=ruled, roles=ROLES, open=False)

    if answer == "blocked":
        engine.block_item(tid, "g/review", "Old reviewer crashed.")
    else:
        _verdict(engine, tid, "g/review", answer)
    engine.finish_run(tid, run["id"], "ok")

    st = engine.get_blackboard_state(tid)
    [stale] = [r for r in st["entries"] if r.get("action") == "STALE_REPORT"]
    assert stale["started"] == run["id"]
    assert [r for r in _loops(st) if r.get("stage") in ("passed", "stopped", "fixing")] == []
    assert all(r.get("rounds", 0) == 0 for r in _loops(st))
    assert _view(st)["C"][0] == "staged"
    if ruled == "A":                                   # the reply reopened A: the review waits for it
        assert _view(st)["A"][0] == "ready" and _view(st)["g/review"][0] == "staged"
        _work(engine, tid, "A")
    assert _view(engine.get_blackboard_state(tid))["g/review"][0] == "ready"  # still to be reviewed

    again = _start_review(engine, tid)                 # a run under the new ruling counts
    _verdict(engine, tid, "g/review", "pass")
    engine.finish_run(tid, again["id"], "ok")
    assert _view(engine.get_blackboard_state(tid))["C"][0] == "ready"


# -- plan item: an approval and the work beside it land in either order ----------------------------------------

def _releases(st, key):
    """How often ``key`` went from staged to active."""
    return sum(p["item"] == key and "staged" in p["changes"] and not p["changes"]["staged"] for p in st["patches"])


@pytest.mark.parametrize("review", [False, True], ids=["plain", "reviewed"])
@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")], ids=["work-first", "approval-first"])
def test_an_approval_and_a_sibling_in_either_order_release_the_exit_once(engine, order, review):
    """par(A, B) then C; only the writer B is gated by an approval."""
    tid = _flow_task(engine, approve="writes")
    both = {"type": "par", "branches": [step("A"), step("B", "implementer")]}
    _submit(engine, tid, flow=seq(_gate(both) if review else both, step("C")))
    st = engine.get_blackboard_state(tid)
    assert item_state(st, "B") == "staged" and item_state(st, "approve-B") == "waiting"

    for k in order:
        assert item_state(engine.get_blackboard_state(tid), "C") in ("staged", "waiting")
        if k == "B":
            _approve(engine, tid, "B")
            assert item_state(engine.get_blackboard_state(tid), "B") == "ready"
        _work(engine, tid, k)
    if review:
        assert item_state(engine.get_blackboard_state(tid), "C") == "staged"
        _verdict(engine, tid, "g/review", "pass")

    st = engine.get_blackboard_state(tid)
    assert {k: item_state(st, k) for k in ("A", "B", "approve-B", "C")} == {
        "A": "done", "B": "done", "approve-B": "done", "C": "ready"}
    assert _releases(st, "C") == 1 and _releases(st, "B") == 1


def test_an_approval_cannot_be_answered_before_the_flow_reaches_it(engine):
    tid = _flow_task(engine, approve="writes")
    _submit(engine, tid, flow=seq(step("A"), step("B", "implementer")))
    with pytest.raises(ItemRejected, match="staged"):
        _approve(engine, tid, "B")
    _work(engine, tid, "A")
    assert item_state(engine.get_blackboard_state(tid), "B") == "staged"  # reached, not yet approved
    _approve(engine, tid, "B")
    st = engine.get_blackboard_state(tid)
    assert item_state(st, "B") == "ready" and _releases(st, "B") == 1


def test_flow_tester_is_a_counted_step_and_hands_tests_to_each_writer(engine):
    tid = _flow_task(engine)
    roles = {**ROLES, "tester": RoleTraits(writes=True, freeze_diff=True)}
    engine.report_item(tid, PLANNER, "Plan.", roles=roles, author="claude-planner", flow=_gate(seq(
        step("red", "tester"), step("A", "implementer"), step("B", "implementer"))))
    st = engine.get_blackboard_state(tid)
    assert _flows(st)[0]["review_gates"]["g"]["targets"] == ["red", "A", "B"]
    assert [i.key for i in ready(st, director_roles=("planner",))] == ["red"]
    assert not any(e["action"] == "DELEGATE" for e in st["entries"])
    engine.report_item(tid, "red", "Tests written.", roles=roles, author="agent",
                       form={"tests": "1 failed", "red_reason": "missing", "criteria": "clear"})
    from blast.core.items.view import item_work
    for key in ["A", "B"]:
        st = engine.get_blackboard_state(tid)
        assert [i.key for i in ready(st, director_roles=("planner",))] == [key]
        assert [b["item"] for b in item_work(items_of(st["entries"])[key], st)["before"]] == ["red"]
        engine.report_item(tid, key, "Done", roles=roles, form={"tests": "ok"})


def test_unclear_test_step_in_a_group_can_be_retried_without_releasing_work(engine):
    tid = _flow_task(engine)
    roles = {**ROLES, "tester": RoleTraits(writes=True, freeze_diff=True)}
    engine.report_item(tid, PLANNER, "Plan", roles=roles,
                       flow=_gate(seq(step("red", "tester"), step("impl", "implementer"))))
    form = {"tests": "No tests", "red_reason": "Which boundary?", "criteria": "unclear"}
    engine.report_item(tid, "red", "Need criteria", roles=roles, form=form)
    st = engine.get_blackboard_state(tid)
    assert item_state(st, "red") == "blocked"
    assert item_state(st, "impl") == item_state(st, "g/review") == "staged"
    assert [stop["key"] for stop in wake_reasons(st)] == ["red"]
    _add_planner(engine, tid, PLANNER2)
    engine.report_item(tid, PLANNER2, "Include the boundary", roles=roles, retry=["red"])
    assert item_state(engine.get_blackboard_state(tid), "red") == "ready"
    engine.report_item(tid, "red", "Tests ready", roles=roles,
                       form={"tests": "1 failed", "red_reason": "Missing limit", "criteria": "clear"})
    assert item_state(engine.get_blackboard_state(tid), "impl") == "ready"


# -- Phase 2d: runtime defects of the Phase 2 review (refs/t177/phase2-review-1-findings.md) ----------------
#
# Every case drives the engine's public write paths (report, claim, start/finish, block, verdict) and reads
# the folded state. Each must fail for the missing behaviour, never for a setup error.

from blast.core import run_context
from blast.core.runs import claim_digest
from blast.core.transfer import project
from blast.core.items.view import item_work

EXTERNAL = "phase2d-external-credential"


def _external_work(engine, tid, key, *, files=("b.py",)):
    """Claim item ``key`` as an external agent, write its diff, and report it with the claim's credential.
    The terminal write closes the claim and carries the diff evidence in the same write."""
    start = engine.claim_run(tid, "explorer", lambda *_: {
        "external": True, "claim_digest": claim_digest(EXTERNAL), "session_id": "ext-session"},
        timeout=1800, item=key, validate=lambda t: True)
    run_context.record_run(engine, tid, start["id"])
    name = key.replace("/", "_") + ".diff"
    path = engine.refs_dir(tid)
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text("diff\n", encoding="utf-8")
    evidence = {"diff_ref": f"refs/{tid}/{name}", "files": [{"path": f} for f in files], "added": 1, "deleted": 0}
    owner = {"run_id": start["id"], "item": key, "claim_token": EXTERNAL,
             "git": lambda eng, task, claim: evidence}
    return engine.report_item(tid, key, f"{key} done.", roles=ROLES, author="agent",
                              form={"findings": f"{key} done."}, agent_run=owner)


def _gate_loops(st, key="g"):
    """The FLOW_LOOP records of one gate (the bindings wake has no rounds and no stage)."""
    return [r for r in _loops(st) if r.get("gate_key") == key]


def _add_planner(engine, tid, key):
    engine.add_items(tid, [Item(key=key, title="retry", role="planner")], roles=ROLES, from_handler=True)


def _reviewer_shelf(st, key="g/review"):
    """The reviewer's transfer shelf: the latest report of each member, with its diff when it has one."""
    item = items_of(st["entries"])[key]
    latest = {}
    for r in item_work(item, st)["transfer"]["shelf"]:  # newest first: keep the first entry of each item
        latest.setdefault(r["item"], r)
    return latest


# -- finding 1: an external terminal report advances the gate in its own batch -----------------------------

def test_an_external_terminal_report_of_the_last_item_activates_its_review(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _external_work(engine, tid, "B")
    st = engine.get_blackboard_state(tid)
    view = _view(st)
    assert view["B"][0] == "done"
    assert view["g/review"][0] == "ready"     # the claim is closed in the write: the review is due now
    assert view["C"][0] == "staged"


# -- finding 2: a planner's retry names a valid, non-empty fixing set --------------------------------------

def test_a_planner_retry_of_a_first_blocked_review_reopens_the_default_fix_set(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    engine.block_item(tid, "g/review", "Reviewer crashed.")
    assert _view(engine.get_blackboard_state(tid))["g"] == ("blocked", "planner")
    _add_planner(engine, tid, PLANNER2)

    engine.report_item(tid, PLANNER2, "Retry the review.", roles=ROLES, author="claude-planner", retry=["g"])

    st = engine.get_blackboard_state(tid)
    view = _view(st)
    assert view["B"][0] == "ready"            # the default set of seq(A, B) is its sink: B is reopened
    assert view["A"][0] == "done"
    assert view["g/review"][0] == "staged"    # the review waits for B's rework


@pytest.mark.parametrize("keys", [["Z"], ["C"]], ids=["unknown", "not-a-target"])
def test_an_illegal_planner_retry_is_refused_and_writes_nothing(engine, keys):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    engine.block_item(tid, "g/review", "Reviewer crashed.")
    _add_planner(engine, tid, PLANNER2)
    before = _bytes(engine, tid)

    with pytest.raises(ItemRejected):
        engine.report_item(tid, PLANNER2, "Retry.", roles=ROLES, author="claude-planner", retry=keys)
    assert _bytes(engine, tid) == before


# -- finding 3: a single-step stop keeps the finished work and its session ----------------------------------

def test_a_single_step_stop_keeps_the_finished_work_and_its_session(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A")), key="g", max_rounds=1))
    _work(engine, tid, "A")
    delivered = folded(engine.get_blackboard_state(tid))["A"]
    assert delivered.get("result") and delivered.get("session") == "s"

    _verdict(engine, tid, "A/review", "fail")          # the round limit: the planner

    st = engine.get_blackboard_state(tid)
    a = folded(st)["A"]
    assert _view(st)["A"][1] == "planner"               # the gate projects the review state on the card
    assert a.get("result") == delivered.get("result")   # the delivered work is not overwritten
    assert a.get("session") == "s"


def test_a_single_step_rework_resets_the_work_only_when_it_is_chosen(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A")), key="g", max_rounds=1))
    _work(engine, tid, "A")
    _verdict(engine, tid, "A/review", "fail")
    _add_planner(engine, tid, PLANNER2)

    engine.report_item(tid, PLANNER2, "Rework A.", roles=ROLES, author="claude-planner", retry=["A"])

    a = folded(engine.get_blackboard_state(tid))["A"]
    assert a.get("result") is None and item_state(engine.get_blackboard_state(tid), "A") == "ready"


# -- finding 4: every valid verdict counts a round, and the review baseline bounds the re-review ------------

@pytest.mark.parametrize("verdict", ["pass", "redesign"])
def test_every_valid_verdict_counts_one_round(engine, verdict):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", verdict)
    assert _gate_loops(engine.get_blackboard_state(tid))[-1]["rounds"] == 1


def test_a_re_review_sees_the_reworked_diff_and_not_the_old_diff_of_an_untouched_item(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _work(engine, tid, "A", files=("a.py",))
    _work(engine, tid, "B", files=("b.py",))
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])   # only A is reworked; B keeps its diff
    _work(engine, tid, "A", files=("a2.py",))                       # A's rework changes its diff

    st = engine.get_blackboard_state(tid)
    assert _view(st)["g/review"][0] == "ready"
    shelf = _reviewer_shelf(st)
    assert shelf["A"].get("git", {}).get("files") == ["a2.py"]     # the new increment is provided
    assert "git" not in shelf["B"]                                  # the old diff of B is not repeated


def test_the_open_finding_of_a_reworked_item_is_still_provided_to_the_re_review(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    _work(engine, tid, "A")

    cards = project(engine.get_blackboard_state(tid))
    assert len(cards["A"]["open"]) == 1                    # the finding stays open for the re-review


# -- finding 5: a write that changes a flow member is one batch at every cut (even while it runs) -----------

def test_a_report_of_a_running_flow_member_is_one_batch_at_every_cut(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=CHAIN)
    engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"},
                     timeout=60, item="A")
    before = _bytes(engine, tid)
    baseline = _states(engine.get_blackboard_state(tid))
    assert baseline["A"] == "running"

    engine.report_item(tid, "A", "A done.", roles=ROLES, author="agent", form={"findings": "A done."})
    full = _bytes(engine, tid)
    complete = _states(engine.get_blackboard_state(tid))
    assert complete["A"] == "done" and complete["B"] == "ready"

    for label, data in _cuts(before, full):
        assert _states(_replayed_with(engine, tid, data)) in (baseline, complete), label


# -- plan rows: the review's exits and reworks are seen whole, and a re-sent verdict counts once ---------------

@pytest.mark.parametrize("verdict", ["fail", "pass"])
def test_a_torn_verdict_batch_is_invisible_and_a_resent_verdict_counts_once(engine, verdict):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    before = _bytes(engine, tid)
    baseline = _view(engine.get_blackboard_state(tid))
    loops = len(_loops(engine.get_blackboard_state(tid)))
    items = len(items_of(engine.get_blackboard_state(tid)["entries"]))

    _verdict(engine, tid, "g/review", verdict)
    full = _bytes(engine, tid)
    complete = _view(engine.get_blackboard_state(tid))
    loops_done = len(_loops(engine.get_blackboard_state(tid)))
    assert loops_done > loops

    for label, data in _cuts(before, full):
        st = _replayed_with(engine, tid, data)
        assert _view(st) == baseline, label
        assert len(_loops(st)) == loops, label

    # the response was lost after a torn tail: the reviewer sends the same verdict again
    tail = before + full[len(before):len(before) + max(1, (len(full) - len(before)) // 2)]
    engine.board_file(tid).write_bytes(tail)
    _verdict(engine, tid, "g/review", verdict)

    st = engine.get_blackboard_state(tid)
    assert _view(st) == complete
    assert len(_loops(st)) == loops_done                  # the transitions of one verdict, written once
    assert len(items_of(st["entries"])) == items           # no item is added or doubled by the resend
    assert _gate_loops(st)[-1]["rounds"] == 1


def test_a_downstream_step_of_a_reviewed_work_waits_through_the_rework_and_is_activated_once(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=seq(_gate(seq(step("A")), key="g", max_rounds=2), step("B", "implementer")))
    _work(engine, tid, "A")
    _verdict(engine, tid, "A/review", "fail")

    st = engine.get_blackboard_state(tid)
    assert item_state(st, "B") == "staged" and _releases(st, "B") == 0
    assert [i.key for i in ready(st, director_roles=("planner",))] == ["A"]   # the task is not drained

    _work(engine, tid, "A")
    st = engine.get_blackboard_state(tid)
    assert item_state(st, "B") == "staged"
    _verdict(engine, tid, "A/review", "pass")

    st = engine.get_blackboard_state(tid)
    assert item_state(st, "B") == "ready" and _releases(st, "B") == 1


def test_a_fix_list_of_a_serial_work_keeps_sessions_and_open_findings(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A"), step("B"), step("C")), max_rounds=3))
    for k in ("A", "B", "C"):
        _work(engine, tid, k)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A", "C"])

    st = engine.get_blackboard_state(tid)
    assert folded(st)["B"].get("session") == "s"
    assert folded(st)["B"].get("result")                     # the untouched sibling keeps its result
    cards = project(st)
    assert len(cards["A"]["open"]) == 1 and len(cards["C"]["open"]) == 1   # findings of the fix list stay open

    assert _view(engine.get_blackboard_state(tid))["C"][0] == "staged"     # C waits for A's rework
    _work(engine, tid, "A")
    assert _view(engine.get_blackboard_state(tid))["C"][0] == "ready"      # released by A's report
    _work(engine, tid, "C")
    st = engine.get_blackboard_state(tid)
    assert _view(st)["C"][0] == "done" and folded(st)["C"].get("session") == "s"
    assert len(project(st)["A"]["open"]) == 1              # the finding is kept until disposed


# -- plan row: R1 at the limit and R2 in finish reach a person; a sibling branch keeps running meanwhile -------

def test_two_automatic_fails_reach_the_planner_then_the_person_while_a_sibling_branch_runs(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow={"type": "par", "branches": [_ab(max_rounds=2), step("D")]})
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")          # R1: automatic rework of the sink B
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")          # R2 at the limit: the planner
    assert _view(engine.get_blackboard_state(tid))["g"] == ("blocked", "planner")

    _add_planner(engine, tid, PLANNER2)
    engine.report_item(tid, PLANNER2, "Retry B.", roles=ROLES, author="claude-planner", retry=["g"])
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")          # the finish review fails: the person's turn
    st = engine.get_blackboard_state(tid)
    assert _view(st)["g"] == ("blocked", "human")

    # the person's stop: the other branch still runs, and the planner is not woken for it
    assert item_state(st, "D") == "ready"
    wake = reconcile_idle(st)
    assert wake is None or "person" in wake.reason       # the idle wake speaks for the person, not the planner
    assert reconcile_stops(st) is None
    assert [s["key"] for s in wake_reasons(st)] == []
    started = engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "d"},
                               timeout=60, item="D")
    assert started is not None
    engine.finish_run(tid, started["id"], "ok")
    engine.report_item(tid, "D", "D done.", roles=ROLES, author="agent", form={"findings": "D done."})
    assert item_state(engine.get_blackboard_state(tid), "D") == "done"


def test_an_on_fail_planner_fail_routes_to_the_planner_and_reopens_nothing(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2, on_fail="planner"))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")
    st = engine.get_blackboard_state(tid)
    assert _view(st)["g"] == ("blocked", "planner")
    assert _view(st)["A"][0] == "done" and _view(st)["B"][0] == "done"


def test_a_work_without_diff_but_with_an_open_finding_is_still_reviewed(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail", fix_targets=["B"])
    _work(engine, tid, "B", diff=False)

    view = _view(engine.get_blackboard_state(tid))
    assert view["g/review"][0] == "ready"        # not skipped: the open finding is still to be checked
    assert view["C"][0] == "staged"



def test_a_replay_with_a_forged_claim_credential_is_refused_and_not_answered_with_the_commit(engine):
    """The replay of a committed flow is checked against its source REPORT after the write's credential check."""
    tid = _flow_task(engine)
    _submit(engine, tid, flow=CHAIN)
    committed = _bytes(engine, tid)

    with pytest.raises(ItemRejected):
        engine.report_item(tid, PLANNER, "Plan.", roles=ROLES, author="claude-planner", flow=CHAIN,
                           agent_run={"run_id": "t1.99", "item": PLANNER, "claim_token": "forged"})
    assert _bytes(engine, tid) == committed


def test_skipped_gate_opens_the_next_steps_tdd_when_the_writer_finishes(engine):
    tid = _flow_task(engine)
    roles = {**ROLES, "tester": RoleTraits(writes=True, freeze_diff=True)}
    impl = seq(step("red", "tester"), step("B", "implementer"))
    engine.report_item(tid, PLANNER, "Plan.", roles=roles, flow=seq(_gate(step("A", "implementer")), impl))
    started = engine.start_run(tid, "implementer", lambda *_: {"session_id": "s"}, timeout=60, item="A")
    engine.report_item(tid, "A", "No changes.", roles=roles, form={"tests": "ok"})
    engine.finish_run(tid, started["id"], "ok")
    state = engine.get_blackboard_state(tid)
    assert item_state(state, "A/review") == "dropped"
    assert [i.key for i in ready(state, director_roles=("planner",))] == ["red"]
