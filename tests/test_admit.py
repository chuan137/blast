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


# -- item gates ---------------------------------------------------------------------------

from blast.agents.runner import RoleSpec
from blast.core.items import Item
from blast.harness.admit import (
    SKIP, deps_gate, item_budget_gate, item_gates, item_retry_gate, item_roles_gate,
    item_throttle_gate, role_traits, run_item_gates, writer_gate,
)

_NO_RUN = lambda ctx: []  # noqa: E731


def _specs():
    return {"implementer": RoleSpec("implementer", "i", _NO_RUN, writes=True),
            "explorer": RoleSpec("explorer", "e", _NO_RUN),
            "planner": RoleSpec("planner", "p", _NO_RUN, directs="planned")}


def _rec(key, role="implementer", **kw):
    return {"action": "ITEM", "kind": "msg", "key": key, "title": key, "role": role, **kw}


def _start(key, i, role="implementer"):
    return {"action": "AGENT_STARTED", "kind": "event", "role": role, "item": key, "id": f"r{i}"}


def _finish(i, **data):
    return {"action": "AGENT_FINISHED", "kind": "event", "started": f"r{i}", "outcome": "error", "data": data}


def _gates(**kw):
    return item_gates(_specs(), **kw)


def _verdict(entries, key, running=(), gates=None):
    task = {"entries": entries}
    item = Item.from_record(next(e for e in entries if e.get("action") == "ITEM" and e["key"] == key))
    return run_item_gates(gates or _gates(), item, task, frozenset(running))


def test_role_traits_from_specs_includes_human():
    traits = role_traits(_specs())
    assert traits["implementer"].writes and not traits["implementer"].directs
    assert traits["planner"].directs == "planned" and not traits["planner"].writes
    assert traits["human"].directs is None and not traits["human"].writes


def test_verdict_table():
    entries = [_rec("a"), _rec("b", after=["a"]), _rec("x", "ghost"), _rec("w", "explorer")]
    assert _verdict(entries, "b").kind == SKIP                       # not ready
    assert _verdict(entries, "x").kind == DENY                       # no agent
    assert _verdict(entries, "w").kind == ALLOW
    assert _verdict(entries, "a").kind == ALLOW
    retried = entries + [_start("w", 1), _finish(1), _start("w", 2), _finish(2), _start("w", 3), _finish(3)]
    assert _verdict(retried, "w").kind == DENY                       # retries exhausted
    other = entries + [_rec("c")]
    assert _verdict(other, "c", running={"a"}).kind == DEFER         # writer busy
    throttle = Throttle(initial=60)
    throttle.observe(billing_error=True, outcome="error")
    assert _verdict(entries, "a", gates=[*_gates(), item_throttle_gate(throttle)]).kind == DEFER
    assert _verdict(entries, "a", gates=[*_gates(), item_budget_gate(lambda: 1, lambda: 2)]).kind == DEFER


def test_second_writer_deferred_when_first_only_in_running():
    entries = [_rec("a"), _rec("b"), _rec("r", "explorer")]
    assert _verdict(entries, "b", running={"a"}).kind == DEFER       # no AGENT_STARTED written
    assert _verdict(entries, "b", running={"a"}).reason
    assert _verdict(entries, "r", running={"a"}).kind == ALLOW       # non-writer unaffected
    assert _verdict(entries, "b", running=set()).kind == ALLOW


def test_retry_gate_uses_smaller_of_item_and_role_limit():
    entries = [_rec("w", "explorer", max_attempts=5), _start("w", 1, "explorer"), _finish(1)]
    task = {"entries": entries}
    item = Item.from_record(entries[0])
    assert item_retry_gate({})(item, task, frozenset()).kind == ALLOW
    assert item_retry_gate({"explorer": 1})(item, task, frozenset()).kind == DENY
    short = Item.from_record(_rec("w", "explorer", max_attempts=1))
    assert item_retry_gate({"explorer": 4})(short, task, frozenset()).kind == DENY


def test_retry_deny_reason_carries_last_output():
    entries = [_rec("w", "explorer", max_attempts=1), _start("w", 1, "explorer"), _finish(1, result="boom")]
    v = _verdict(entries, "w")
    assert v.kind == DENY and "boom" in v.reason


def test_retry_count_restarts_after_retry_record():
    entries = [_rec("w", "explorer", max_attempts=1), _start("w", 1, "explorer"), _finish(1)]
    assert _verdict(entries, "w").kind == DENY
    entries.append({"action": "RETRY", "kind": "msg", "item": "w"})
    assert _verdict(entries, "w").kind == ALLOW


def test_billing_errors_do_not_count():
    entries = [_rec("w", "explorer", max_attempts=1), _start("w", 1, "explorer"), _finish(1, billing_error=True)]
    assert _verdict(entries, "w").kind == ALLOW


def test_item_gates_order_and_first_verdict_wins():
    entries = [_rec("a", "ghost", after=["zz"]), _rec("zz")]
    assert _verdict(entries, "a").kind == SKIP                       # deps before roles
    assert [g is deps_gate for g in _gates()][0]
