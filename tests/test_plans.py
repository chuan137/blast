"""Plans on the board: PLAN decisions, steps that report, limits.

Design: docs/design/planner.md §0. Steps are entries on the parent task (STEP_START,
REPORT, BLOCKED), not child tasks. The planner is the only role that moves an auto task
forward; a step is one agent run that ends with a REPORT on the parent.
"""
import json

import pytest

from blast.core import PlanRejected, TaskClosedError, TurnOrderError
from blast.core.plans import PlanLimits, normalize_stages, plan_state, plan_status, step_report_entry
from fakes import FakeEmbedder, bound_engine

MANAGER = "claude-manager"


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


def plan(e, stages, **kw):
    return e.record_plan("t1", "plan", "Go.", stages=stages, refs=[note(e)], **kw)


def report(e, task, step_id, text="Found it."):
    ps = e.plan_status(task)
    if step_id in ps["unstarted"]:
        stage_index = ps["stage_index"]
        stage = ps["plan"]["stages"][stage_index]
        spec = next(s for s in stage["steps"] if s["id"] == step_id)
        start(e, task, step_id, ps["plan"]["entry_id"], stage["id"], stage_index, spec["role"])
    return e.report_step(task, step_id, text,
                         refs=[note(e, f"{task}-{step_id}-handoff.md", f"handoff from {step_id}")],
                         author="claude-explorer")


def start(e, task, step_id, plan_eid, stage_id="s1", stage_index=0, role="explorer"):
    return e.start_step(task, step_id, plan_entry_id=plan_eid, stage_id=stage_id,
                        stage_index=stage_index, role=role, model=None)


# -- declaring --------------------------------------------------------------------------

def test_auto_task_records_cap_and_refuses_turns(e):
    p = parent(e)
    st = e.get_blackboard_state(p)
    assert st["auto"] is True and st["max_cost_usd"] == 5.0
    with pytest.raises(TurnOrderError, match="planner"):
        e.record_turn(p, "PROPOSE", "An idea.")
    with pytest.raises(ValueError, match="only applies to auto"):
        e.declare_task(None, title="x", max_cost_usd=2)


def test_only_auto_parents_take_plans_and_only_from_known_writers(e):
    e.declare_task(None, title="Interactive")
    with pytest.raises(PlanRejected, match="not an auto task"):
        plan(e, [{"id": "s1", "steps": [step("a")]}])
    e.declare_task(None, title="Auto", auto=True)
    with pytest.raises(PlanRejected, match="cannot write a PLAN"):
        e.record_plan("t2", "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}], refs=[note(e)],
                      author="claude-explorer")
    with pytest.raises(PlanRejected, match="cannot decide 'plan'"):
        e.record_plan("t2", "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}], refs=[note(e)],
                      author=MANAGER)
    with pytest.raises(PlanRejected, match="cannot decide 'escalate'"):
        e.record_plan("t2", "escalate", "Hmm.")


def test_a_planner_note_is_optional(e):
    parent(e)
    eid = e.record_plan("t1", "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}])
    # No child task created; the plan is recorded as a PLAN entry on t1
    recs = lines(e)
    plan_recs = [r for r in recs if r.get("action") == "PLAN"]
    assert len(plan_recs) == 1 and plan_recs[0]["decision"] == "plan"


def test_stage_and_step_ids_are_numbered_when_left_out(e):
    parent(e)
    a, b = step("a"), step("b")
    a.pop("id"), b.pop("id")
    e.record_plan("t1", "plan", "Go.", stages=[{"steps": [a, b]}])
    ps = e.plan_status("t1")
    # Stages and steps get numbered ids
    stages = ps["plan"]["stages"]
    assert stages[0]["id"] == "s1"
    assert stages[0]["steps"][0]["id"] == "step1"
    assert stages[0]["steps"][1]["id"] == "step2"


def test_learnings_go_only_with_a_closing_decision(e):
    parent(e)
    with pytest.raises(PlanRejected, match="learnings go with done or give_up"):
        e.record_plan("t1", "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}],
                      learnings=[{"summary": "x"}])


# -- steps ----------------------------------------------------------------------------------

def test_a_plan_writes_no_child_tasks(e):
    """record_plan writes only PLAN on the parent; no DECLARE_TASK for steps."""
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("lru", model="sonnet", success="RSS numbers"), step("compact")]},
                   {"id": "s2", "steps": [step("check", role="reviewer", inputs=["lru", "compact"])]}])
    recs = lines(e)
    child_decls = [r for r in recs if r.get("action") == "DECLARE_TASK" and r.get("task") != "t1"]
    assert child_decls == [], "no child tasks should be created"
    ps = e.plan_status("t1")
    # Stage 0 is active (stage_index=0), both steps unstarted
    assert ps["stage_index"] == 0
    assert set(ps["unstarted"]) == {"lru", "compact"}
    assert ps["waiting"] == []
    assert ps["has_next_stage"] and not ps["stage_done"] and ps["plans"] == 1


def test_start_step_and_report_on_parent(e):
    """STEP_START and REPORT are entries on the parent task, not a child task."""
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    # Start the step
    start(e, "t1", "a", pid)
    ps = e.plan_status("t1")
    assert ps["current_step"] is not None and ps["current_step"]["id"] == "a"
    # Report the step
    report(e, "t1", "a")
    ps = e.plan_status("t1")
    assert "a" in ps["reported"] and ps["stage_done"]
    # Step entries live on t1
    recs = lines(e)
    step_starts = [r for r in recs if r.get("action") == "STEP_START"]
    reports = [r for r in recs if r.get("action") == "REPORT"]
    assert len(step_starts) == 1 and step_starts[0]["step"] == "a"
    assert len(reports) == 1 and reports[0]["step"] == "a" and reports[0]["task"] == "t1"
    assert reports[0]["plan_entry"] == pid


def test_a_step_reports_once(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t1", "a")
    with pytest.raises(PlanRejected, match="already reported"):
        report(e, "t1", "a")


def test_report_requires_a_running_step_in_the_current_plan(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    before = e.blackboard_file.read_bytes()
    with pytest.raises(PlanRejected, match="is not running"):
        e.report_step("t1", "a", "Found it.", refs=[note(e)])
    assert e.blackboard_file.read_bytes() == before

    with pytest.raises(PlanRejected, match="not in the current plan"):
        e.report_step("t1", "missing", "Found it.", refs=[note(e)])


def test_blocked_step_must_belong_to_current_plan_and_have_no_report(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    with pytest.raises(PlanRejected, match="not in the current plan"):
        e.block_step("t1", "missing", "No such step.")

    report(e, "t1", "a")
    with pytest.raises(PlanRejected, match="already reported"):
        e.block_step("t1", "a", "Already reported.")


def test_new_plan_ignores_report_from_previous_plan_with_same_step_id(e):
    parent(e)
    old_plan = plan(e, [{"id": "s1", "steps": [step("a")]}])
    start(e, "t1", "a", old_plan)
    report(e, "t1", "a")

    new_plan = plan(e, [{"id": "s1", "steps": [step("a")]}])
    ps = e.plan_status("t1")
    assert ps["plan"]["entry_id"] == new_plan
    assert ps["unstarted"] == ["a"]
    assert ps["reported"] == []

    start(e, "t1", "a", new_plan)
    report(e, "t1", "a")
    current_report = next(r for r in reversed(lines(e)) if r.get("action") == "REPORT")
    assert current_report["plan_entry"] == new_plan


def test_legacy_report_without_plan_entry_still_counts(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    legacy_report = {"entry_id": "t1.3", "task": "t1", "action": "REPORT",
                     "author": "claude-explorer", "step": "a", "summary": "Found it.",
                     "refs": ["refs/legacy-handoff.md"], "timestamp": 1.0}
    with open(e.blackboard_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(legacy_report) + "\n")
    assert e.plan_status("t1")["reported"] == ["a"]


def test_report_needs_a_handoff_doc(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    start(e, "t1", "a", pid)
    before = e.blackboard_file.read_bytes()
    with pytest.raises(PlanRejected, match="handoff doc"):
        e.report_step("t1", "a", "Found it.", author="claude-explorer")
    assert e.blackboard_file.read_bytes() == before


def test_only_auto_parents_report(e):
    e.declare_task(None, title="By hand")
    with pytest.raises(PlanRejected, match="not an auto task"):
        e.report_step("t1", "a", "x", refs=[note(e)])


# -- schema ---------------------------------------------------------------------------------

@pytest.mark.parametrize("stages,match", [
    ([{"id": "s1", "steps": [step("a", role="wizard")]}], "is not available"),
    ([{"id": "s1", "steps": [step("a", model="gpt")]}], "cannot run on model"),
    ([{"id": "s1", "steps": [step("a", writes=True)]}], "does not write"),
    ([{"id": "s1", "steps": [step("a", role="reviewer", writes=True)]}], "does not write"),
    ([{"id": "s1", "steps": [step("a", role="implementer"), step("b", role="implementer")]}], "writing step"),
    ([{"id": "s1", "steps": [step(c) for c in "abcde"]}], "at most 4 steps"),
    ([{"id": "s1", "steps": [step("a"), step("b", inputs=["a"])]}], "not in an earlier stage"),
    ([{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("a")]}], "used twice"),
    ([{"id": "s1", "then": "continue", "steps": [step("a")]}], "unknown field"),
    ([{"id": "s1", "steps": [step("a", budget_turns=2)]}], "unknown field"),
    ([], "at least one stage"),
])
def test_schema_rejects(stages, match):
    with pytest.raises(PlanRejected, match=match):
        normalize_stages(stages)


def test_step_defaults():
    (st,) = normalize_stages([{"id": "s1", "steps": [step("a", role="implementer")]}])
    s = st["steps"][0]
    assert (s["writes"], s["model"], s["inputs"], s["success"]) == (True, None, [], "")


@pytest.mark.parametrize("actions,status,end_action", [
    ([], "unstarted", None),
    (["STEP_START", "STEP_START"], "running", None),
    (["STEP_START", "BLOCKED"], "blocked", "BLOCKED"),
    (["STEP_START", "REPORT"], "reported", "REPORT"),
    (["REPORT", "BLOCKED"], "reported", "REPORT"),
    (["BLOCKED", "REPORT", "REPORT"], "reported", "REPORT"),
])
def test_plan_state_uses_latest_events_and_preserves_report_precedence(actions, status, end_action):
    p = {"entry_id": "t1.2", "action": "PLAN", "decision": "plan",
         "stages": normalize_stages([{"steps": [step("a")]}])}
    events = [{"action": action, "step": "a", "plan_entry": p["entry_id"], "stage_index": 0}
              for action in actions]
    ps = plan_state([p, *events])
    assert ps is not None
    state = ps.steps["a"]
    assert state.status == status
    starts = [event for event in events if event["action"] == "STEP_START"]
    assert state.start is (starts[-1] if starts else None)
    ends = [event for event in events if event["action"] == end_action]
    assert state.end is (ends[-1] if ends else None)


def test_plan_state_scopes_starts_and_next_to_current_plan_but_accepts_legacy_reports():
    p = {"entry_id": "t1.2", "action": "PLAN", "decision": "plan",
         "stages": normalize_stages([{"steps": [step("a")]}, {"steps": [step("b")]}])}
    events = [
        {"action": "STEP_START", "step": "a", "stage_index": 1},
        {"action": "STEP_START", "step": "a", "stage_index": 1, "plan_entry": "old"},
        {"action": "PLAN", "decision": "next", "stage": "s2", "plan_entry": "old"},
        {"action": "REPORT", "step": "a", "plan_entry": "old"},
        {"action": "BLOCKED", "step": "b"},
    ]
    ps = plan_state([p, *events])
    assert ps is not None and ps.stage_index == 0
    assert ps.steps["a"].status == "unstarted"
    assert ps.steps["b"].status == "blocked"
    legacy_report = {"action": "REPORT", "step": "a"}
    ps = plan_state([p, *events, legacy_report])
    assert ps is not None and ps.steps["a"].end is legacy_report


@pytest.mark.parametrize("started_index,next_stage,expected", [
    (None, None, 0), (None, "s2", 1), (2, "s2", 2), (0, "s3", 2),
])
def test_plan_state_stage_comes_from_starts_and_latest_next(started_index, next_stage, expected):
    p = {"entry_id": "t1.2", "action": "PLAN", "decision": "plan",
         "stages": normalize_stages([{"steps": [step(sid)]} for sid in ("a", "b", "c")])}
    entries = [p]
    if started_index is not None:
        entries.append({"action": "STEP_START", "plan_entry": p["entry_id"],
                        "step": "a", "stage_index": started_index})
    if next_stage is not None:
        entries.extend([
            {"action": "PLAN", "decision": "next", "stage": "s3", "plan_entry": p["entry_id"]},
            {"action": "PLAN", "decision": "next", "stage": next_stage, "plan_entry": p["entry_id"]},
        ])
    ps = plan_state(entries)
    assert ps is not None and ps.stage_index == expected


def test_plan_status_without_plan_keeps_view_shape_and_filters_cost_values():
    assert plan_state([]) is None
    entries = [{"action": "AGENT_FINISHED", "cost_usd": cost}
               for cost in (True, None, "1.5", 0.25, 0.5)]
    assert plan_status({"entries": entries, "max_cost_usd": True}) == {
        "latest": None, "decision": None, "plan": None, "stage_index": None,
        "reported": [], "waiting": [], "blocked": [], "unstarted": [],
        "stage_done": False, "has_next_stage": False,
        "cost_usd": 0.75, "max_cost_usd": 5.0, "over_budget": False,
        "awaiting_reply": False, "replied": False, "plans": 0, "current_step": None,
    }


def test_plan_status_preserves_stage_order_and_singular_current_step():
    p = {"entry_id": "t1.2", "action": "PLAN", "decision": "plan",
         "stages": normalize_stages([{"steps": [step(sid) for sid in ("a", "b", "c", "d")]}])}
    entries = [p, *[
        {"action": "STEP_START", "step": sid, "plan_entry": p["entry_id"], "stage_index": 0}
        for sid in ("d", "c", "b", "a")
    ], {"action": "REPORT", "step": "b", "plan_entry": p["entry_id"]},
        {"action": "BLOCKED", "step": "c", "plan_entry": p["entry_id"]}]
    status = plan_status({"entries": entries})
    assert status["plan"] is p and status["latest"] is p and status["plans"] == 1
    assert status["waiting"] == ["a", "d"]
    assert status["reported"] == ["b"] and status["blocked"] == ["c"]
    assert status["current_step"]["id"] == "d"
    assert not status["stage_done"] and not status["has_next_stage"]


def test_inputs_must_exist_on_the_board(e):
    parent(e)
    with pytest.raises(PlanRejected, match="refs/missing.md"):
        plan(e, [{"id": "s1", "steps": [step("a", inputs=["refs/missing.md"])]}])
    with pytest.raises(PlanRejected, match="t9.9"):
        plan(e, [{"id": "s1", "steps": [step("a", inputs=["t9.9"])]}])


# -- moving on --------------------------------------------------------------------------------

def test_next_moves_to_stage_2(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("lru"), step("compact")]},
                   {"id": "s2", "steps": [step("check", role="reviewer", inputs=["lru", "compact"])]}])
    report(e, "t1", "lru")
    with pytest.raises(PlanRejected, match="have no report yet"):
        e.record_plan("t1", "next", "On.", author=MANAGER)
    report(e, "t1", "compact")
    nid = e.record_plan("t1", "next", "Both measured.", author=MANAGER)
    ps = e.plan_status("t1")
    assert ps["stage_index"] == 1 and ps["unstarted"] == ["check"] and not ps["has_next_stage"]
    assert ps["plans"] == 1  # next does not count as a plan


def test_next_needs_a_next_stage(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t1", "a")
    with pytest.raises(PlanRejected, match="has no stage after s1"):
        e.record_plan("t1", "next", "On.", author=MANAGER)


def test_escalate_hands_over_without_requiring_reports(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    report(e, "t1", "a")
    e.record_plan("t1", "escalate", "The RSS numbers are missing.", author=MANAGER)
    assert e.plan_status("t1")["decision"] == "escalate"


def test_done_accepts_last_reports_and_closes_task(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t1", "a")
    e.record_plan("t1", "done", "LRU chosen.")
    t1 = e.get_blackboard_state("t1")
    assert t1["status"] == "RESOLVED" and t1["conclusion"] == "LRU chosen."
    with pytest.raises(TaskClosedError):
        e.resolve_task("t1", "Again.", author="claude-planner")


def test_give_up_closes_the_task_abandoned(e):
    parent(e)
    e.record_plan("t1", "give_up", "Cannot be done here.")
    assert e.get_blackboard_state("t1")["status"] == "ABANDONED"


def test_open_steps_without_reports_block_moving_on_but_not_a_question(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    with pytest.raises(PlanRejected, match="have no report yet"):
        e.record_plan("t1", "done", "Done.", refs=[note(e)])
    e.record_plan("t1", "ask", "Need a call.", question="LRU or compaction?", refs=[note(e)])


def test_plans_are_capped(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t1", "a")
    with pytest.raises(PlanRejected, match="already has 1 plans"):
        plan(e, [{"id": "s1", "steps": [step("b")]}], limits=PlanLimits(max_plans=1))


def test_cost_cap_allows_only_finishing(e):
    parent(e, max_cost_usd=1.0)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    with open(e.blackboard_file, "a") as f:  # a finished run that spent the budget
        f.write(json.dumps({"entry_id": "t1.99", "task": "t1", "action": "AGENT_FINISHED", "role": "explorer",
                            "started_id": "t1.9", "outcome": "ok", "cost_usd": 1.25, "timestamp": 1.0}) + "\n")
    report(e, "t1", "a")
    ps = e.plan_status("t1")
    assert ps["over_budget"] and ps["cost_usd"] == 1.25
    with pytest.raises(PlanRejected, match="only done or give_up"):
        e.record_plan("t1", "next", "On.", author=MANAGER)
    e.record_plan("t1", "give_up", "Out of budget.", refs=[note(e)])


def test_ask_and_reply(e):
    parent(e)
    with pytest.raises(PlanRejected, match="no open question"):
        e.reply_task("t1", "Unprompted.")
    ask = e.record_plan("t1", "ask", "Need a call.", question="Is a new dependency acceptable?", refs=[note(e)])
    assert e.plan_status("t1")["awaiting_reply"]
    rid = e.reply_task("t1", "No new dependencies.")
    rec = e.get_blackboard_state("t1")["entries"][-1]
    assert rec["entry_id"] == rid and rec["action"] == "HUMAN_REPLY" and rec["reply_to"] == ask
    ps = e.plan_status("t1")
    assert ps["replied"] and not ps["awaiting_reply"]
    with pytest.raises(PlanRejected, match="no open question"):
        e.reply_task("t1", "Twice.")


def test_block_step_records_blocked(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("a")]}])
    eid = e.block_step("t1", "a", "Run failed twice without a REPORT.")
    ps = e.plan_status("t1")
    assert "a" in ps["blocked"] and ps["stage_done"]
    recs = lines(e)
    blk = [r for r in recs if r.get("action") == "BLOCKED"]
    assert len(blk) == 1 and blk[0]["step"] == "a" and blk[0]["task"] == "t1"
    assert blk[0]["plan_entry"] == pid
