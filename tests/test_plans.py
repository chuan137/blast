"""Planner plans on the board: PLAN, child tasks, stage advance, handoffs, limits.

Design: docs/design/planner.md.
"""
import json

import pytest

from blast.core import PlanRejected, TurnOrderError
from blast.core.plans import PlanLimits, normalize_stages
from fakes import FakeEmbedder, bound_engine


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    return eng


def note(e, name="note.md", text="why"):
    (e.refs_dir / name).write_text(text)
    return f"refs/{name}"


def step(sid, **kw):
    return {"id": sid, "role": "explorer", "title": f"Step {sid}", "target": f"Answer {sid}", **kw}


def parent(e, **kw):
    e.declare_task(None, title="Pick a cache", target="Choose and land a cache", constraints=["No new deps"],
                   auto=True, **kw)
    return "t1"


def lines(e):
    return [json.loads(l) for l in e.blackboard_file.read_text().splitlines()]


def finish(e, child, status="RESOLVED", handoff=True):
    refs = [note(e, f"{child}-handoff.md", f"handoff from {child}")] if handoff else []
    return e.resolve_task(child, f"{child} done.", status=status, refs=refs, author="agent")


# -- declaring ------------------------------------------------------------------------

def test_auto_task_records_cap_and_refuses_turns(e):
    p = parent(e)
    st = e.get_blackboard_state(p)
    assert st["auto"] is True and st["max_cost_usd"] == 5.0 and st["plan_link"] is None
    with pytest.raises(TurnOrderError, match="only the planner"):
        e.record_turn(p, "PROPOSE", "An idea.")
    with pytest.raises(ValueError, match="only applies to auto"):
        e.declare_task(None, title="x", max_cost_usd=2)


def test_only_auto_parents_take_plans(e):
    e.declare_task(None, title="Interactive")
    with pytest.raises(PlanRejected, match="not an auto task"):
        e.record_plan("t1", "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}], refs=[note(e)])


def test_a_plan_needs_a_planner_note_and_writes_nothing_without_it(e):
    p = parent(e)
    before = e.blackboard_file.read_bytes()
    with pytest.raises(PlanRejected, match="planner note"):
        e.record_plan(p, "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}])
    assert e.blackboard_file.read_bytes() == before


# -- fan-out ----------------------------------------------------------------------------

def test_fan_out_declares_one_child_per_step_in_the_same_write(e):
    p = parent(e)
    pid = e.record_plan(p, "plan", "Measure both in parallel.", refs=[note(e)], stages=[
        {"id": "s1", "then": "replan", "steps": [
            step("lru", model="sonnet", budget_turns=2, success="RSS numbers with a log"),
            step("compact", review=False)]}])
    recs = lines(e)
    plan_rec = next(r for r in recs if r.get("entry_id") == pid)
    kids = [r for r in recs if r.get("action") == "DECLARE_TASK" and r.get("plan")]
    assert recs.index(plan_rec) == len(recs) - 3  # PLAN, then its two children
    assert [k["task"] for k in kids] == ["t2", "t3"]
    lru = kids[0]
    assert lru["plan"] == {"parent": p, "plan_entry": pid, "stage": "s1", "stage_index": 0, "step": "lru",
                           "role": "explorer", "model": "sonnet", "review": True, "writes": False}
    assert lru["budget_max_turns"] == 2
    assert lru["constraints"] == ["No new deps", "Success: RSS numbers with a log"]
    assert kids[1]["plan"]["review"] is False and kids[1]["budget_max_turns"] == 3

    ps = e.plan_status(p)
    assert ps["children"] == {"lru": "t2", "compact": "t3"} and ps["stage_children"] == ["t2", "t3"]
    assert ps["open_children"] == ["t2", "t3"] and not ps["stage_closed"]
    assert plan_rec["seq"] == 1 and plan_rec["decision"] == "plan"


def test_children_run_the_normal_turn_loop(e):
    p = parent(e)
    e.record_plan(p, "plan", "One step.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("a")]}])
    e.record_turn("t2", "SPIKE_RESULT", "Measured it.")
    e.decide_turn("t2", "STOP", "Answered.")
    finish(e, "t2")
    assert e.get_blackboard_state("t2")["status"] == "RESOLVED"


# -- validation ---------------------------------------------------------------------------

@pytest.mark.parametrize("stages,match", [
    ([{"id": "s1", "steps": [step("a", role="wizard")]}], "is not available"),
    ([{"id": "s1", "steps": [step("a", model="gpt")]}], "cannot run on model"),
    ([{"id": "s1", "steps": [step("a", writes=True)]}], "does not write"),
    ([{"id": "s1", "steps": [step("a", role="implementer"), step("b", role="implementer")]}], "writing step"),
    ([{"id": "s1", "steps": [step(c) for c in "abcde"]}], "at most 4 steps"),
    ([{"id": "s1", "steps": [step("a", budget_turns=7)]}], "budget_turns"),
    ([{"id": "s1", "steps": [step("a"), step("b", inputs=["a"])]}], "not in an earlier stage"),
    ([{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("a")]}], "used twice"),
    ([{"id": "s1", "then": "maybe", "steps": [step("a")]}], "'then'"),
    ([], "at least one stage"),
])
def test_schema_rejects(stages, match):
    with pytest.raises(PlanRejected, match=match):
        normalize_stages(stages)


def test_implementer_writes_by_default_and_defaults_fill_in():
    (st,) = normalize_stages([{"id": "s1", "steps": [step("a", role="implementer")]}])
    assert st["then"] == "replan"
    s = st["steps"][0]
    assert (s["writes"], s["review"], s["budget_turns"], s["model"], s["inputs"], s["success"]) == (
        True, True, 3, None, [], "")


def test_inputs_must_exist_on_the_board(e):
    p = parent(e)
    with pytest.raises(PlanRejected, match="refs/missing.md"):
        e.record_plan(p, "plan", "Go.", refs=[note(e)],
                      stages=[{"id": "s1", "steps": [step("a", inputs=["refs/missing.md"])]}])
    with pytest.raises(PlanRejected, match="not a step of this plan"):
        e.record_plan(p, "plan", "Go.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("a", inputs=["t9.9"])]}])


def test_open_children_block_a_new_plan_but_not_a_question(e):
    p = parent(e)
    e.record_plan(p, "plan", "Go.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("a")]}])
    with pytest.raises(PlanRejected, match="still open"):
        e.record_plan(p, "plan", "Again.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("b")]}])
    with pytest.raises(PlanRejected, match="still open"):
        e.record_plan(p, "done", "Done.", refs=[note(e)])
    e.record_plan(p, "ask", "Stuck on a choice.", question="LRU or compaction?", refs=[note(e)])


def test_plans_are_one_level_deep_and_capped(e):
    p = parent(e)
    e.record_plan(p, "plan", "Go.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("a")]}])
    with pytest.raises(PlanRejected, match="one level deep"):
        e.record_plan("t2", "plan", "Nested.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("b")]}])
    finish(e, "t2")
    with pytest.raises(PlanRejected, match="already has 1 plans"):
        e.record_plan(p, "plan", "More.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("b")]}],
                      limits=PlanLimits(max_plans=1))


# -- handoff and stage advance ----------------------------------------------------------------

def test_a_planned_child_needs_a_handoff_doc_to_resolve(e):
    p = parent(e)
    e.record_plan(p, "plan", "Go.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("a")]}])
    before = e.blackboard_file.read_bytes()
    with pytest.raises(PlanRejected, match="handoff doc"):
        finish(e, "t2", handoff=False)
    assert e.blackboard_file.read_bytes() == before
    finish(e, "t2", status="ABANDONED", handoff=False)  # giving up needs only the reason


def test_attachments_count_as_the_handoff(e):
    p = parent(e)
    e.record_plan(p, "plan", "Go.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("a")]}])

    def attach(eid):
        (e.refs_dir / f"{eid}.md").write_text("findings")
        return [f"refs/{eid}.md"]

    eid = e.resolve_task("t2", "Done.", before_write=attach, author="agent")
    assert f"refs/{eid}.md" in e.get_blackboard_state("t2")["entries"][-1]["refs"]


def test_continue_hands_over_with_the_previous_steps_handoff(e):
    p = parent(e)
    e.record_plan(p, "plan", "Measure, then build.", refs=[note(e)], stages=[
        {"id": "s1", "then": "continue", "steps": [step("lru"), step("compact")]},
        {"id": "s2", "steps": [step("build", role="implementer", inputs=["lru", "compact"])]}])
    r2 = finish(e, "t2")
    assert e.plan_status(p)["stage_index"] == 0 and "t4" not in e.get_blackboard_state()["tasks"]
    r3 = finish(e, "t3")  # closes the stage: the same write declares s2
    recs = lines(e)
    assert recs[-1]["action"] == "DECLARE_TASK" and recs[-2]["entry_id"] == r3
    build = recs[-1]
    assert build["task"] == "t4" and build["plan"]["stage"] == "s2" and build["plan"]["writes"] is True
    assert build["refs"] == [r2, "refs/t2-handoff.md", r3, "refs/t3-handoff.md"]
    ps = e.plan_status(p)
    assert ps["stage_index"] == 1 and ps["children"]["build"] == "t4" and ps["open_children"] == ["t4"]


def test_replan_and_failures_hand_back_to_the_planner(e):
    p = parent(e)
    e.record_plan(p, "plan", "Two stages.", refs=[note(e)], stages=[
        {"id": "s1", "then": "continue", "steps": [step("a"), step("b")]},
        {"id": "s2", "steps": [step("c", inputs=["a"])]}])
    finish(e, "t2")
    finish(e, "t3", status="ABANDONED", handoff=False)
    ps = e.plan_status(p)
    assert ps["stage_closed"] and not ps["stage_resolved"] and ps["next_stage"] is None
    assert "t4" not in e.get_blackboard_state()["tasks"]

    # The planner replans: the new plan replaces the unstarted s2.
    e.record_plan(p, "plan", "Retry b differently.", refs=[note(e)], stages=[
        {"id": "s1", "then": "replan", "steps": [step("b2", inputs=["t2"])]}])
    ps = e.plan_status(p)
    assert ps["plans"] == 2 and ps["children"] == {"b2": "t4"}
    assert e.get_blackboard_state("t4")["entries"][0]["refs"][0].startswith("t2.")
    finish(e, "t4")
    ps = e.plan_status(p)
    assert ps["stage_resolved"] and ps["next_stage"] is None  # then: replan
    e.record_plan(p, "done", "Settled on LRU.", refs=[note(e)])
    e.resolve_task(p, "LRU chosen and landed.", author="claude-planner")
    assert e.get_blackboard_state(p)["status"] == "RESOLVED"


def test_cost_cap_stops_advance_and_new_work(e):
    p = parent(e, max_cost_usd=1.0)
    e.record_plan(p, "plan", "Two stages.", refs=[note(e)], stages=[
        {"id": "s1", "then": "continue", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    with open(e.blackboard_file, "a") as f:  # a finished run that spent the budget
        f.write(json.dumps({"entry_id": "t2.1", "task": "t2", "action": "AGENT_FINISHED", "role": "explorer",
                            "started_id": "t2.9", "outcome": "ok", "cost_usd": 1.25, "timestamp": 1.0}) + "\n")
    finish(e, "t2")
    ps = e.plan_status(p)
    assert ps["over_budget"] and ps["cost_usd"] == 1.25 and ps["next_stage"] is None
    with pytest.raises(PlanRejected, match="only done or give_up"):
        e.record_plan(p, "ask", "More money?", question="Raise the cap?", refs=[note(e)])
    e.record_plan(p, "give_up", "Out of budget.", refs=[note(e)])


def test_ask_and_reply(e):
    p = parent(e)
    with pytest.raises(PlanRejected, match="no open question"):
        e.reply_task(p, "Unprompted.")
    ask = e.record_plan(p, "ask", "Need a call.", question="Is a new dependency acceptable?", refs=[note(e)])
    assert e.plan_status(p)["awaiting_reply"]
    rid = e.reply_task(p, "No new dependencies.")
    rec = e.get_blackboard_state(p)["entries"][-1]
    assert rec["entry_id"] == rid and rec["action"] == "HUMAN_REPLY" and rec["reply_to"] == ask
    ps = e.plan_status(p)
    assert ps["replied"] and not ps["awaiting_reply"]
    with pytest.raises(PlanRejected, match="no open question"):
        e.reply_task(p, "Twice.")
