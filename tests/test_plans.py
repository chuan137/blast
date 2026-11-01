"""Plans on the board: PLAN decisions, steps that report, acceptance, limits.

Design: docs/design/planner.md. The planner is the only role that moves an auto task
forward; a step is one run that ends with a REPORT; the manager starts the next stage.
"""
import json

import pytest

from blast.core import PlanRejected, TaskClosedError, TurnOrderError
from blast.core.plans import PlanLimits, normalize_stages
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


def report(e, step_task, text="Found it."):
    return e.report_step(step_task, text, refs=[note(e, f"{step_task}-handoff.md", f"handoff from {step_task}")],
                         author="claude-explorer")


# -- declaring --------------------------------------------------------------------------

def test_auto_task_records_cap_and_refuses_turns(e):
    p = parent(e)
    st = e.get_blackboard_state(p)
    assert st["auto"] is True and st["max_cost_usd"] == 5.0 and st["plan_link"] is None
    with pytest.raises(TurnOrderError, match="only the planner"):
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
    e.record_plan("t1", "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}])
    assert e.get_blackboard_state("t2")["status"] == "EXPLORING"


def test_stage_and_step_ids_are_numbered_when_left_out(e):
    parent(e)
    a, b = step("a"), step("b")
    a.pop("id"), b.pop("id")
    e.record_plan("t1", "plan", "Go.", stages=[{"steps": [a, b]}])
    t2 = e.get_blackboard_state("t2")
    assert t2["plan_link"]["stage"] == "s1" and t2["plan_link"]["step"] == "step1"
    assert e.get_blackboard_state("t3")["plan_link"]["step"] == "step2"


def test_learnings_go_only_with_a_closing_decision(e):
    parent(e)
    with pytest.raises(PlanRejected, match="learnings go with done or give_up"):
        e.record_plan("t1", "plan", "Go.", stages=[{"id": "s1", "steps": [step("a")]}],
                      learnings=[{"summary": "x"}])


# -- steps ----------------------------------------------------------------------------------

def test_a_plan_declares_its_first_stage_in_the_same_write(e):
    parent(e)
    pid = plan(e, [{"id": "s1", "steps": [step("lru", model="sonnet", success="RSS numbers"), step("compact")]},
                   {"id": "s2", "steps": [step("check", role="reviewer", inputs=["lru", "compact"])]}])
    recs = lines(e)
    plan_rec = next(r for r in recs if r.get("entry_id") == pid)
    kids = [r for r in recs if r.get("action") == "DECLARE_TASK" and r.get("plan")]
    assert recs.index(plan_rec) == len(recs) - 3 and [k["task"] for k in kids] == ["t2", "t3"]
    assert kids[0]["plan"] == {"parent": "t1", "plan_entry": pid, "stage": "s1", "stage_index": 0, "step": "lru",
                               "role": "explorer", "model": "sonnet", "writes": False}
    assert kids[0]["constraints"] == ["No new deps", "Success: RSS numbers"] and kids[0]["tags"] == ["auto"]
    ps = e.plan_status("t1")
    assert ps["children"] == {"lru": "t2", "compact": "t3"} and ps["waiting"] == ["t2", "t3"]
    assert ps["has_next_stage"] and not ps["stage_reported"] and ps["plans"] == 1


def test_a_step_writes_freely_takes_no_decides_and_does_not_close_itself(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    e.record_turn("t2", "SPIKE_RESULT", "Measured.", author="claude-explorer")
    e.record_turn("t2", "SPIKE_RESULT", "Measured again.", author="claude-explorer")  # no turn gating
    with pytest.raises(TurnOrderError, match="takes no decider checks"):
        e.decide_turn("t2", "STOP", "Done.", author="claude-explorer")
    with pytest.raises(PlanRejected, match="only the planner or manager closes it"):
        e.resolve_task("t2", "Done.", author="claude-explorer")
    before = e.blackboard_file.read_bytes()
    with pytest.raises(PlanRejected, match="handoff doc"):
        e.report_step("t2", "Found it.", author="claude-explorer")
    assert e.blackboard_file.read_bytes() == before
    report(e, "t2")
    with pytest.raises(PlanRejected, match="already reported"):
        report(e, "t2")
    with pytest.raises(TaskClosedError, match="has reported"):
        e.record_turn("t2", "SPIKE_RESULT", "One more.", author="claude-explorer")
    ps = e.plan_status("t1")
    assert ps["reported"] == ["t2"] and ps["stage_reported"]


def test_only_plan_steps_report(e):
    e.declare_task(None, title="By hand")
    with pytest.raises(PlanRejected, match="not a plan step"):
        e.report_step("t1", "x", refs=[note(e)])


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
    assert (s["writes"], s["auto"], s["model"], s["inputs"], s["success"]) == (True, True, None, [], "")


def test_inputs_must_exist_on_the_board(e):
    parent(e)
    with pytest.raises(PlanRejected, match="refs/missing.md"):
        plan(e, [{"id": "s1", "steps": [step("a", inputs=["refs/missing.md"])]}])
    with pytest.raises(PlanRejected, match="not a step of this plan"):
        plan(e, [{"id": "s1", "steps": [step("a", inputs=["t9.9"])]}])


# -- moving on --------------------------------------------------------------------------------

def test_next_accepts_the_reports_and_starts_the_stage_with_their_handoffs(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("lru"), step("compact")]},
             {"id": "s2", "steps": [step("check", role="reviewer", inputs=["lru", "compact"])]}])
    r2 = report(e, "t2")
    with pytest.raises(PlanRejected, match="t3 have no report yet"):
        e.record_plan("t1", "next", "On.", author=MANAGER)
    r3 = report(e, "t3")
    nid = e.record_plan("t1", "next", "Both measured.", author=MANAGER)  # no note needed for next
    recs = lines(e)
    acc = [r for r in recs if r.get("action") == "RESOLVE_TASK"]
    assert [(a["task"], a["status"], a["author"]) for a in acc] == [("t2", "RESOLVED", MANAGER),
                                                                    ("t3", "RESOLVED", MANAGER)]
    assert acc[0]["refs"] == [r2, "refs/t2-handoff.md"] and acc[0]["summary"].startswith(f"Accepted ({nid})")
    check = recs[-1]
    assert check["task"] == "t4" and check["plan"]["stage"] == "s2" and check["plan"]["role"] == "reviewer"
    assert check["refs"] == [r2, "refs/t2-handoff.md", r3, "refs/t3-handoff.md"]  # the reports and handoffs
    nrec = next(r for r in recs if r.get("entry_id") == nid)
    assert nrec["plan_entry"] == e.plan_status("t1")["plan"]["entry_id"] and nrec["stage"] == "s2"
    ps = e.plan_status("t1")
    assert ps["stage_index"] == 1 and ps["waiting"] == ["t4"] and not ps["has_next_stage"]
    assert ps["plans"] == 1  # next does not count as a plan


def test_next_needs_a_next_stage(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t2")
    with pytest.raises(PlanRejected, match="has no stage after s1"):
        e.record_plan("t1", "next", "On.", author=MANAGER)


def test_escalate_hands_over_without_closing_anything(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    report(e, "t2")
    e.record_plan("t1", "escalate", "The RSS numbers are missing.", author=MANAGER)
    assert e.get_blackboard_state("t2")["status"] == "EXPLORING"
    assert e.plan_status("t1")["decision"] == "escalate"


def test_the_planner_rejects_a_report_by_closing_it_first(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a"), step("b")]}])
    report(e, "t2")
    report(e, "t3")
    e.resolve_task("t3", "Rejected: no numbers.", status="ABANDONED", author="claude-planner")
    e.record_plan("t1", "plan", "Redo b differently.", refs=[note(e)],
                  stages=[{"id": "s1", "steps": [step("b2", inputs=["t2"])]}])
    st = e.get_blackboard_state()["tasks"]
    assert st["t2"]["status"] == "RESOLVED" and st["t3"]["status"] == "ABANDONED"
    assert e.plan_status("t1")["children"] == {"b2": "t4"} and e.plan_status("t1")["plans"] == 2


def test_done_accepts_the_last_reports_and_closes_the_task_in_one_write(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    report(e, "t2")
    e.record_plan("t1", "done", "LRU chosen.")
    assert e.get_blackboard_state("t2")["status"] == "RESOLVED"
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


def test_plans_are_one_level_deep_and_capped(e):
    parent(e)
    plan(e, [{"id": "s1", "steps": [step("a")]}])
    with pytest.raises(PlanRejected, match="one level deep"):
        e.record_plan("t2", "plan", "Nested.", refs=[note(e)], stages=[{"id": "s1", "steps": [step("b")]}])
    report(e, "t2")
    with pytest.raises(PlanRejected, match="already has 1 plans"):
        plan(e, [{"id": "s1", "steps": [step("b")]}], limits=PlanLimits(max_plans=1))


def test_cost_cap_allows_only_finishing(e):
    parent(e, max_cost_usd=1.0)
    plan(e, [{"id": "s1", "steps": [step("a")]}, {"id": "s2", "steps": [step("b")]}])
    with open(e.blackboard_file, "a") as f:  # a finished run that spent the budget
        f.write(json.dumps({"entry_id": "t2.1", "task": "t2", "action": "AGENT_FINISHED", "role": "explorer",
                            "started_id": "t2.9", "outcome": "ok", "cost_usd": 1.25, "timestamp": 1.0}) + "\n")
    report(e, "t2")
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
