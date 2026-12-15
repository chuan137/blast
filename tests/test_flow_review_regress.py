"""Phase 2e: formal regression of the review runtime (docs/design/declarative-flows.md, ruling of t177.126,
t177.142, t177.154).

Contract under test, through the engine's public methods only:

- A re-review gets, per target, only the patches of the turns since its last verdict (the ``since`` increment).
  A sibling's edits to the same file and an earlier round's edits are not repeated.
- A turn that withdraws every change is shown as a withdrawal; missing per-turn evidence is named and the
  cumulative diff is attached for reference.
- ``review(seq(A, B, C))`` with fix targets [A, C] re-runs only A and C; B keeps its result and session.
- A verdict that committed and whose response was lost is answered with the committed result, and a resend
  writes nothing. A torn batch replays as if it was never written.
- A flow report's replay is identified by its source run and its archived request (``check`` included).
- A root card's retry carries ``deferred`` and ``pins`` to the rework item; an explicitly dropped target is
  refused and writes nothing.
- A single-step stop keeps the finished work and its session until the planner selects the rework.

Each test runs against a real board under ``tmp_path``. Patch texts are real one-file git patches so the
per-file splitter of the engine sees them as such.
"""
import os

import pytest

from fakes import FakeEmbedder, bound_engine

from blast.core.items import Item, ItemRejected, RoleTraits, folded, item_state, item_work, items_of
from blast.core.transfer import project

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
PLANNER3 = "planner@t1#3"


# -- flow specs ---------------------------------------------------------------------------------------------

def step(key, role="explorer"):
    return {"type": "step", "key": key, "role": role, "input_prompt": f"{key} brief"}


def seq(*steps):
    return {"type": "seq", "steps": list(steps)}


def _gate(work, key="g", **kw):
    return {"type": "review", "key": key, "work": work, **kw}


def _ab(**kw):
    """review(seq(A, B), key='g') then C: the gate and its exit."""
    return seq(_gate(seq(step("A"), step("B")), **kw), step("C"))


# -- helpers ------------------------------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path):
    return tmp_path


@pytest.fixture
def engine(home):
    return bound_engine(str(home), embedder=FakeEmbedder())


def _flow_task(engine):
    engine.declare_task(None, title="Flow", approve="none")
    tid = "t1"
    engine.set_task_settings(tid, {"run": "running"})
    engine.add_items(tid, [Item(key=PLANNER, title="plan", role="planner")], roles=ROLES, from_handler=True)
    return tid


def _submit(engine, tid, flow, key=PLANNER, **kw):
    return engine.report_item(tid, key, "Plan.", roles=ROLES, author="claude-planner", flow=flow, **kw)


def _add_planner(engine, tid, key):
    engine.add_items(tid, [Item(key=key, title="retry", role="planner")], roles=ROLES, from_handler=True)


def _bytes(engine, tid):
    return engine.board_file(tid).read_bytes()


def _patch(path, *lines, sign="+"):
    """A one-file git patch whose body lines carry ``sign`` (``+`` added, ``-`` removed)."""
    body = "".join(f"{sign}{line}\n" for line in lines)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n{body}"


def _write_ref(engine, rel, text):
    path = engine.resolve_ref_path(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(engine, tid, key, *, turn=None, turn_no=1, cumulative=None, files=(), turn_files=0, form=None):
    """A finished run of ``key`` with its own turn patch (``turn``) and the item's cumulative patch
    (``cumulative``, over ``files``). ``None`` leaves that evidence out. Then its report."""
    started = engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"},
                               timeout=60, item=key)
    name = key.replace("/", "_")
    git = {"files": [{"path": f} for f in files], "added": 1, "deleted": 0, "turn_files": turn_files}
    if cumulative is not None:
        rel = f"refs/{tid}/{name}.diff"
        _write_ref(engine, rel, cumulative)
        git["diff_ref"] = rel
    if turn is not None:
        rel = f"refs/{tid}/{name}.turn-{turn_no}.diff"
        _write_ref(engine, rel, turn)
        git["turn_diff_ref"] = rel
    engine.finish_run(tid, started["id"], "ok", data={"git": git})
    writer = items_of(engine.get_blackboard_state(tid)["entries"])[key].role == "implementer"
    return engine.report_item(tid, key, f"{key} done.", roles=ROLES, author="agent",
                              form=form or {"tests" if writer else "findings": f"{key} done."})


def _verdict(engine, tid, key, verdict, **form):
    return engine.report_item(tid, key, f"{verdict}.", roles=ROLES, author="agent",
                              form={"verdict": verdict, "findings": "Finding.", **form})


def _view(st):
    return {k: (item_state(st, k), v.get("review_state")) for k, v in folded(st).items()}


def _loops(st):
    return [r for r in st["entries"] if r.get("action") == "FLOW_LOOP"]


def _reviewer_shelf(st, key="g/review"):
    """The reviewer's shelf: the latest report of each member, with its diff when it has one."""
    item = items_of(st["entries"])[key]
    latest = {}
    for r in item_work(item, st)["transfer"]["shelf"]:  # newest first
        latest.setdefault(r["item"], r)
    return latest


def _provided(engine, tid, st, key, review="g/review"):
    """The text the reviewer is given for target ``key``; '' when nothing is provided."""
    git = _reviewer_shelf(st, review).get(key, {}).get("git") or {}
    ref = git.get("diff_ref")
    return engine.resolve_ref_path(ref).read_text(encoding="utf-8") if ref else ""


def _start_review(engine, tid):
    return engine.start_run(tid, "reviewer", lambda t, ts: {"pid": os.getpid(), "session_id": "r"},
                            timeout=60, item="g/review")


# -- 1. one file, two rounds: the re-review sees the reworked turn only ------------------------------------

def test_a_rework_of_the_same_file_is_reviewed_by_its_own_turn_patch_only(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "first"), cumulative=_patch("a.py", "first"), files=["a.py"],
         turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b"), cumulative=_patch("b.py", "b"), files=["b.py"], turn_files=1)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    _run(engine, tid, "A", turn=_patch("a.py", "rework"), turn_no=2,
         cumulative=_patch("a.py", "first", "rework"), files=["a.py"], turn_files=1)

    st = engine.get_blackboard_state(tid)
    assert _view(st)["g/review"][0] == "ready"
    provided = _provided(engine, tid, st, "A")
    assert "+rework" in provided and "+first" not in provided
    assert len(project(st)["A"]["open"]) == 1              # the open finding is still provided


# -- 2. a sibling's edit to the same file between two rounds is not in the re-review --------------------

def test_a_sibling_edit_to_the_same_file_between_rounds_is_not_in_the_re_review(engine):
    tid = _flow_task(engine)
    flow = {"type": "par", "branches": [_gate(seq(step("A"), step("B")), max_rounds=3),
                                         step("X", "implementer")]}
    _submit(engine, tid, flow=flow)
    _run(engine, tid, "A", turn=_patch("a.py", "first"), cumulative=_patch("a.py", "first"), files=["a.py"],
         turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b"), cumulative=_patch("b.py", "b"), files=["b.py"], turn_files=1)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    _run(engine, tid, "X", turn=_patch("a.py", "sibling"), cumulative=_patch("a.py", "sibling"), files=["a.py"],
         turn_files=1)                                     # a sibling outside the gate edits a.py
    _run(engine, tid, "A", turn=_patch("a.py", "rework"), turn_no=2,
         cumulative=_patch("a.py", "first", "rework"), files=["a.py"], turn_files=1)

    st = engine.get_blackboard_state(tid)
    provided = _provided(engine, tid, st, "A")
    assert "+rework" in provided
    assert "+sibling" not in provided and "+first" not in provided


# -- 3. a withdrawal of every change is shown, not taken for "unchanged" ------------------------------------

def test_a_rework_that_withdraws_every_change_is_shown_as_a_withdrawal(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "first"), cumulative=_patch("a.py", "first"), files=["a.py"],
         turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b"), cumulative=_patch("b.py", "b"), files=["b.py"], turn_files=1)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    # the rework reverts a.py: its turn still changed a file, and no cumulative change is left
    _run(engine, tid, "A", turn=_patch("a.py", "first", sign="-"), turn_no=2, cumulative=None, files=[],
         turn_files=1)

    st = engine.get_blackboard_state(tid)
    assert _view(st)["g/review"][0] == "ready"             # the review is due: the withdrawal is evidence
    provided = _provided(engine, tid, st, "A")
    assert "Withdrawn since the last review" in provided and "a.py" in provided
    assert "-first" in provided


# -- 4. missing per-turn evidence is named, with the cumulative diff for reference --------------------------

def test_a_missing_turn_patch_is_named_and_the_cumulative_diff_is_attached(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "first"), cumulative=_patch("a.py", "first"), files=["a.py"],
         turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b"), cumulative=_patch("b.py", "b"), files=["b.py"], turn_files=1)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    _run(engine, tid, "A", turn=None, cumulative=_patch("a.py", "first", "rework"), files=["a.py"], turn_files=1)

    provided = _provided(engine, tid, engine.get_blackboard_state(tid), "A")
    assert "MISSING EVIDENCE" in provided and "A" in provided
    assert "Cumulative diff for reference only" in provided and "+rework" in provided


# -- 5. review(seq(A, B, C)) with fix targets A and C: B is not re-run ---------------------------------------

def test_a_fix_list_of_a_serial_work_gives_the_re_review_only_the_new_changes_of_those_targets(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A"), step("B"), step("C")), max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b1"), cumulative=_patch("b.py", "b1"), files=["b.py"], turn_files=1)
    _run(engine, tid, "C", turn=_patch("c.py", "c1"), cumulative=_patch("c.py", "c1"), files=["c.py"], turn_files=1)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A", "C"])
    _run(engine, tid, "A", turn=_patch("a.py", "a2"), turn_no=2, cumulative=_patch("a.py", "a1", "a2"),
         files=["a.py"], turn_files=1)
    _run(engine, tid, "C", turn=_patch("c.py", "c2"), turn_no=2, cumulative=_patch("c.py", "c1", "c2"),
         files=["c.py"], turn_files=1)

    st = engine.get_blackboard_state(tid)
    assert _view(st)["g/review"][0] == "ready"
    assert "+a2" in _provided(engine, tid, st, "A") and "+a1" not in _provided(engine, tid, st, "A")
    assert "+c2" in _provided(engine, tid, st, "C") and "+c1" not in _provided(engine, tid, st, "C")
    assert item_state(st, "B") == "done" and folded(st)["B"].get("session") == "s"   # B is not re-run
    assert "B" not in _reviewer_shelf(st) or "git" not in _reviewer_shelf(st)["B"]   # nothing new from B
    assert len(project(st)["A"]["open"]) == 1 and len(project(st)["C"]["open"]) == 1


# -- 6. a committed verdict whose response was lost is answered with the committed result ------------------

def test_a_committed_verdict_resent_by_its_own_run_returns_the_same_result_and_writes_nothing(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b1"), cumulative=_patch("b.py", "b1"), files=["b.py"], turn_files=1)
    run = _start_review(engine, tid)                       # the reviewer's run is still active
    first = _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    before = _bytes(engine, tid)
    loops = len(_loops(engine.get_blackboard_state(tid)))

    second = _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])   # the response was lost

    assert second == first
    assert _bytes(engine, tid) == before
    st = engine.get_blackboard_state(tid)
    assert len(_loops(st)) == loops and _gate_rounds(st) == 1
    engine.finish_run(tid, run["id"], "ok")


def test_a_verdict_resent_after_its_rework_ran_is_still_answered_with_the_committed_result(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b1"), cumulative=_patch("b.py", "b1"), files=["b.py"], turn_files=1)
    run = _start_review(engine, tid)
    first = _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    _run(engine, tid, "A", turn=_patch("a.py", "a2"), turn_no=2, cumulative=_patch("a.py", "a1", "a2"),
         files=["a.py"], turn_files=1)                      # the state has moved on since the verdict
    before = _bytes(engine, tid)
    loops = len(_loops(engine.get_blackboard_state(tid)))

    assert _verdict(engine, tid, "g/review", "fail", fix_targets=["A"]) == first
    assert _bytes(engine, tid) == before
    assert len(_loops(engine.get_blackboard_state(tid))) == loops and _gate_rounds(engine.get_blackboard_state(tid)) == 1
    engine.finish_run(tid, run["id"], "ok")


def _gate_rounds(st):
    return [r for r in _loops(st) if r.get("gate_key") == "g"][-1]["rounds"]


# -- 7. replay identity: archived fields, source run and reactivation ---------------------------------------

@pytest.mark.parametrize("changed", [{"summary": "Plan B."},
                                     {"refs": [{"type": "url", "value": "https://example.com/plan"}]}],
                         ids=["summary", "refs"])
def test_a_flow_resent_with_a_different_archived_field_is_refused_and_writes_nothing(engine, changed):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2))
    before = _bytes(engine, tid)

    with pytest.raises(ItemRejected):
        engine.report_item(tid, PLANNER, changed.get("summary", "Plan."), roles=ROLES, author="claude-planner",
                           flow=_ab(max_rounds=2), refs=changed.get("refs"))
    assert _bytes(engine, tid) == before


def test_a_verdict_resent_with_no_run_identity_is_answered_by_replay_or_refused_and_writes_nothing(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b1"), cumulative=_patch("b.py", "b1"), files=["b.py"], turn_files=1)
    first = _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    before = _bytes(engine, tid)

    try:                                                   # no agent_run at all: the request is the only identity
        again = _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    except ItemRejected:
        again = None
    assert again in (None, first)
    assert _bytes(engine, tid) == before


def test_an_agent_run_without_a_run_id_takes_the_normal_check_and_writes_nothing(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b1"), cumulative=_patch("b.py", "b1"), files=["b.py"], turn_files=1)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    before = _bytes(engine, tid)

    with pytest.raises(ItemRejected):                       # it must not be answered with the committed id
        engine.report_item(tid, "g/review", "fail.", roles=ROLES, author="agent",
                           form={"verdict": "fail", "findings": "F.", "fix_targets": ["A"]},
                           agent_run={"item": "g/review"})
    assert _bytes(engine, tid) == before


def test_a_reactivated_reviewer_resending_its_fail_is_identified_as_the_original_round(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=3))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b1"), cumulative=_patch("b.py", "b1"), files=["b.py"], turn_files=1)
    first_run = _start_review(engine, tid)
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])
    engine.finish_run(tid, first_run["id"], "ok")
    loops = len(_loops(engine.get_blackboard_state(tid)))

    second_run = _start_review(engine, tid)                # the reviewer is activated again
    _verdict(engine, tid, "g/review", "fail", fix_targets=["A"])

    st = engine.get_blackboard_state(tid)
    assert len(_loops(st)) == loops and _gate_rounds(st) == 1
    engine.finish_run(tid, second_run["id"], "ok")


# -- 8. a root card's retry carries defer and pins to the rework; a dropped target is refused --------------

def test_a_planner_retry_of_a_root_card_delivers_its_defer_and_pins_to_the_rework_item(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_ab(max_rounds=2, on_fail="planner"))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    _run(engine, tid, "B", turn=_patch("b.py", "b1"), cumulative=_patch("b.py", "b1"), files=["b.py"], turn_files=1)
    finding = _verdict(engine, tid, "g/review", "fail")
    _write_ref(engine, "refs/t1/pin.md", "pinned context\n")
    _add_planner(engine, tid, PLANNER2)

    engine.report_item(tid, PLANNER2, "Retry the review.", roles=ROLES, author="claude-planner", retry=["g"],
                       deferred=[finding], pins=["refs/t1/pin.md"])

    st = engine.get_blackboard_state(tid)
    handed = item_work(items_of(st["entries"])["B"], st)["transfer"]   # the rework item's own input
    assert handed["pins"] == ["refs/t1/pin.md"]
    assert handed["dispositions"].get(finding) == "deferred"   # the deferred finding is not reopened
    assert item_state(st, "A") == "ready" and item_state(st, "B") == "staged"  # serial: B waits for A's rework


_ROUTE = {"fields": [{"name": "route", "type": "choice", "label": "Route", "options": ["proceed", "stop"],
                      "required": True, "fill": "output"}]}


def _branching():
    """seq(A with a route, branch on the route: proceed -> review(seq(B, C)), stop -> nothing)."""
    work = _gate(seq(step("B"), step("C")), key="G")
    return seq({**step("A"), "output_form": _ROUTE},
               {"type": "branch", "from": "A", "on": {"proceed": work, "stop": None}})


def test_a_planner_retry_naming_an_explicitly_dropped_target_is_refused_and_writes_nothing(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_branching())
    engine.report_item(tid, "A", "Stop here.", roles=ROLES, author="agent", form={"route": "stop"})
    st = engine.get_blackboard_state(tid)
    assert item_state(st, "B") == "dropped"                 # the stop dropped the unchosen subtree
    _add_planner(engine, tid, PLANNER2)
    before = _bytes(engine, tid)

    with pytest.raises(ItemRejected, match="dropped"):
        engine.report_item(tid, PLANNER2, "Retry B.", roles=ROLES, author="claude-planner", retry=["B"])
    assert _bytes(engine, tid) == before


# -- 9. a single-step stop: the item is blocked, and its result and session wait for the planner ------------

def test_a_single_step_stop_is_blocked_and_keeps_its_result_until_the_rework_is_chosen(engine):
    tid = _flow_task(engine)
    _submit(engine, tid, flow=_gate(seq(step("A")), key="g", max_rounds=1))
    _run(engine, tid, "A", turn=_patch("a.py", "a1"), cumulative=_patch("a.py", "a1"), files=["a.py"], turn_files=1)
    delivered = folded(engine.get_blackboard_state(tid))["A"]
    assert delivered.get("result") and delivered.get("session") == "s"

    _verdict(engine, tid, "A/review", "fail")               # the round limit: the planner decides

    st = engine.get_blackboard_state(tid)
    assert item_state(st, "A") == "blocked"
    a = folded(st)["A"]
    assert a.get("result") == delivered.get("result") and a.get("session") == "s"

    _add_planner(engine, tid, PLANNER2)
    engine.report_item(tid, PLANNER2, "Rework A.", roles=ROLES, author="claude-planner", retry=["A"])
    st = engine.get_blackboard_state(tid)
    assert item_state(st, "A") == "ready"
    assert folded(st)["A"].get("result") is None
