"""Admission gates: verdicts, and that decide() = next_steps() + gates."""
from blast.harness.admit import (
    ALLOW, DEFER, DENY, budget_gate, retry_gate, roles_gate, run_gates, throttle_gate,
)
from blast.agents import EXPLORER
from blast.harness.decision import PlannerReason, DecisionConfig, RunIntent, StepRef, admit_decision, decide, next_steps
from blast.harness.scheduling import Throttle


def _step_intent(role=EXPLORER):
    step = {"id": "a", "role": role}
    ref = StepRef("a", "t1.1", "s1", 0, role, None, step)
    return RunIntent("t1", role, None, ref, None, "t1.1")


def _planner_intent():
    return RunIntent("t1", "planner", None, None, PlannerReason("plan", None), None)


def test_roles_gate_denies_a_role_without_an_agent():
    gate = roles_gate({EXPLORER})
    assert gate(_step_intent(), {}).kind == ALLOW
    v = gate(_step_intent("implementer"), {})
    assert v.kind == DENY and v.reason == "no agent for implementer"


def test_throttle_gate_defers_while_backing_off():
    throttle = Throttle(initial=60)
    gate = throttle_gate(throttle)
    assert gate(_step_intent(), {}).kind == ALLOW
    throttle.observe(billing_error=True, outcome="error")
    assert gate(_step_intent(), {}).kind == DEFER


def test_budget_gate_defers_at_the_cap_and_ignores_no_cap():
    spent = [0.0]
    cap = [None]
    gate = budget_gate(lambda: cap[0], lambda: spent[0])
    spent[0] = 99
    assert gate(_step_intent(), {}).kind == ALLOW        # no cap
    cap[0] = 5
    assert gate(_step_intent(), {}).kind == DEFER
    cap[0] = 100
    assert gate(_step_intent(), {}).kind == ALLOW


def test_retry_gate_counts_attempts_since_progress_for_the_planner():
    started = [{"action": "AGENT_STARTED", "kind": "event", "role": "planner", "id": f"t1#{i}"}
               for i in range(2)]
    gate = retry_gate({"planner": 2})
    assert gate(_planner_intent(), {"entries": started[:1]}).kind == ALLOW
    assert gate(_planner_intent(), {"entries": started}).kind == DENY


def test_first_non_allow_verdict_wins():
    gates = [roles_gate({EXPLORER}), throttle_gate(Throttle())]
    assert run_gates(gates, _step_intent(), {}).kind == ALLOW
    assert run_gates(gates, _step_intent("implementer"), {}).reason == "no agent for implementer"


def test_denied_step_becomes_a_block_and_a_denied_planner_is_dropped():
    selected = type(next_steps({}))(runs=(_step_intent("implementer"),))
    out = admit_decision(selected, {}, [roles_gate({EXPLORER})])
    assert [b.reason for b in out.blocks] == ["no agent for implementer"] and out.runs == ()
    selected = type(selected)(runs=(_planner_intent(),))
    assert admit_decision(selected, {}, [roles_gate({EXPLORER})]).blocks == ()
    assert admit_decision(selected, {}, [roles_gate({EXPLORER})]).runs == ()
