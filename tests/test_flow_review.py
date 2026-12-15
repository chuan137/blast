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
from coding_roles import on_idle, on_route_stop, unrouted_stops
from blast.dashboard import replay_blackboard
from blast.core.projects import load_project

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


# -- plan row: R1 fail at the limit → planner → finish → human; a person's note authorizes one round ------

def test_a_person_authorizes_one_final_round_and_a_failure_returns_to_human(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=1))
    _work(engine, tid, "A")
    _work(engine, tid, "B")
    _verdict(engine, tid, "g/review", "fail")          # R1 at the limit: the planner
    assert _view(engine.get_blackboard_state(tid))["g"][1] == "planner"

    engine.add_items(tid, [Item(key="planner@t1#2", title="retry", role="planner")], roles=ROLES,
                     from_handler=True)
    engine.report_item(tid, "planner@t1#2", "Retry A.", roles=ROLES, author="claude-planner", retry=["A"])
    _work(engine, tid, "A")
    _verdict(engine, tid, "g/review", "fail")          # R2 in finish: the person's turn
    assert _view(engine.get_blackboard_state(tid))["g"][1] == "human"

    with pytest.raises(ItemRejected, match="note"):    # no note, no allowance
        engine.retry_item(tid, "g", author="human", human=True)
    engine.retry_item(tid, "g", author="human", prompt="Fix the parser only.", human=True)
    _work(engine, tid, "A")
    _verdict(engine, tid, "g/review", "fail")          # the allowance is spent: back to the person
    assert _view(engine.get_blackboard_state(tid))["g"][1] == "human"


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

    stops = unrouted_stops(st)
    assert [s["key"] for s in stops] == ["A"]
    wake = on_idle(st)
    assert engine.wake_director(tid, "planner", wake.why) is not None
    assert engine.wake_director(tid, "planner", wake.why) is None
    st = engine.get_blackboard_state(tid)
    assert on_route_stop(st) is None
    assert sum(i.role == "planner" for i in items_of(st["entries"]).values()) == 2  # the first turn and one wake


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


# -- plan item: a step's front tdd runs the tester first, and no implicit review follows -----------------------

def test_a_flow_step_with_tdd_runs_the_tester_first_and_takes_no_review_after(engine):
    tid = _flow_task(engine)
    impl = {**step("A", "implementer"), "input_form": {"values": {"tdd": "role:tester"}}}
    roles = {**ROLES, "tester": RoleTraits(writes=True, freeze_diff=True)}
    engine.report_item(tid, PLANNER, "Plan.", roles=roles, author="claude-planner", flow=seq(impl, step("C")))
    st = engine.get_blackboard_state(tid)
    assert items_of(st["entries"])["A/tdd"].role == "tester"
    assert [i.key for i in ready(st, director_roles=("planner",))] == ["A/tdd"]
    assert item_state(st, "A") == "waiting"

    engine.report_item(tid, "A/tdd", "Tests written.", roles=roles, author="agent",
                       form={"tests": "1 failed", "red_reason": "missing", "criteria": "clear"})
    st = engine.get_blackboard_state(tid)
    assert [i.key for i in ready(st, director_roles=("planner",))] == ["A"]

    _work(engine, tid, "A")                            # a diff would start the role's default review
    st = engine.get_blackboard_state(tid)
    assert set(items_of(st["entries"])) == {PLANNER, "A", "A/tdd", "C"}
    assert item_state(st, "A") == "done" and item_state(st, "C") == "ready"
