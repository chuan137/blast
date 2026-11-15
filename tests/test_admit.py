"""Admission gates on work items: verdicts and their order."""
from blast.agents.runner import RoleSpec
from blast.core.items import Item
from blast.harness.admit import (
    ALLOW, DEFER, DENY, SKIP, deps_gate, item_budget_gate, item_gates, item_retry_gate, item_roles_gate,
    item_throttle_gate, role_traits, run_item_gates, writer_gate,
)
from blast.harness.scheduling import Throttle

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


def test_retry_gate_lets_a_pending_reply_through_whatever_the_count():
    entries = [_rec("w", "explorer", max_attempts=1), _start("w", 1, "explorer"), _finish(1),
               {"action": "BLOCKED", "kind": "msg", "item": "w", "reason": "Retries exhausted"}]
    assert _verdict(entries, "w").kind == SKIP  # blocked
    entries.append({"action": "HUMAN_REPLY", "kind": "msg", "item": "w", "text": "go on", "id": "t1.9"})
    assert _verdict(entries, "w").kind == ALLOW
    started = {**_start("w", 2, "explorer"), "work": {"kind": "item", "reply": "t1.9"}}
    entries += [started, _finish(2)]  # the reply turn failed: the count is still spent
    assert _verdict(entries, "w").kind == DENY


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
