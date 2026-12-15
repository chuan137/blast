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
from blast.core.items import Item, ItemRejected, RoleTraits, item_state, items_of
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


def _flow_task(engine):
    """A running task with its director (planner@t1#1) ready to report."""
    engine.declare_task(None, title="Flow", approve="none")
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
