"""Admission gates on work items: verdicts and their order."""
from blast.agents.runner import RoleSpec
from blast.core.items import Item
from blast.harness.admit import (
    ALLOW, DEFER, DENY, SKIP, comment_gates, deps_gate, item_budget_gate, item_gates, item_retry_gate, item_roles_gate,
    item_throttle_gate, role_traits, run_item_gates, session_gate, writer_gate,
)
from blast.harness.scheduling import Throttle
from fakes import patches_for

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
    task = {"entries": entries, "patches": patches_for(entries)}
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


def test_retry_gate_limit_is_task_then_server_default_then_the_items_own():
    entries = [_rec("w", "explorer", max_attempts=5), _start("w", 1, "explorer"), _finish(1)]
    task = {"entries": entries, "patches": patches_for(entries)}
    item = Item.from_record(entries[0])
    assert item_retry_gate()(item, task, frozenset()).kind == ALLOW                    # the item's own 5
    assert item_retry_gate(lambda: 1)(item, task, frozenset()).kind == DENY            # the server default 1
    assert item_retry_gate(lambda: None)(item, task, frozenset()).kind == ALLOW        # none set: the item's own
    short = Item.from_record(_rec("w", "explorer", max_attempts=1))
    assert item_retry_gate(lambda: 4)(short, task, frozenset()).kind == ALLOW          # a default is no min() cap
    assert item_retry_gate(lambda: 4)(item, {**task, "max_attempts": 1}, frozenset()).kind == DENY  # the task wins


def test_attempts_beyond_two_are_honoured():
    entries = [_rec("w", "explorer", max_attempts=5)]
    for n in (1, 2, 3):
        entries += [_start("w", n, "explorer"), _finish(n)]
    item = Item.from_record(entries[0])
    task = {"entries": entries, "patches": patches_for(entries), "max_attempts": 4}
    assert item_retry_gate()(item, task, frozenset()).kind == ALLOW        # 3 attempts used of 4
    task["entries"] = entries + [_start("w", 4, "explorer"), _finish(4)]
    task["patches"] = patches_for(task["entries"])
    assert item_retry_gate()(item, task, frozenset()).kind == DENY


def test_retry_gate_lets_a_pending_reply_through_whatever_the_count():
    entries = [_rec("w", "explorer", max_attempts=1), _start("w", 1, "explorer"), _finish(1),
               {"action": "BLOCKED", "kind": "msg", "item": "w", "reason": "Retries exhausted", "id": "t1.8"}]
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


def test_item_gates_order_and_first_verdict_wins():
    entries = [_rec("a", "ghost", after=["zz"]), _rec("zz")]
    assert _verdict(entries, "a").kind == SKIP                       # deps before roles
    assert [g is deps_gate for g in _gates()][0]


# -- comment turns on questions (docs/design/question-thread-plan.md) ------------------------

def _question_board():
    """Planner items ``p`` (done, asked ``q``) and ``p2``; question ``q`` with a reply; explorer ``x``."""
    return [_rec("p", "planner"), {"id": "t1.2", "action": "REPORT", "kind": "msg", "item": "p"}, _rec("p2", "planner"),
            _rec("q", "human", by="p"), _rec("x", "explorer"),
            {"action": "HUMAN_REPLY", "kind": "msg", "item": "q", "text": "9443", "open": True, "id": "t1.9"}]


def test_session_gate_keeps_a_comment_turn_and_its_roles_runs_apart():
    entries = _question_board()
    comment = [*comment_gates()]
    assert _verdict(entries, "q", gates=comment).kind == ALLOW
    assert _verdict(entries, "q", running={"x"}, gates=comment).kind == ALLOW      # another role
    v = _verdict(entries, "q", running={"p2"}, gates=comment)                      # a planner run is live
    assert v.kind == DEFER and "p2" in v.reason
    assert _verdict(entries, "p2", running={"q"}).kind == DEFER                    # a comment turn is live
    assert _verdict(entries, "x", running={"q"}).kind == ALLOW
    assert session_gate in _gates()
    second = entries + [_rec("q2", "human", by="p2"),
                        {"action": "HUMAN_REPLY", "kind": "msg", "item": "q2", "text": "y", "open": True, "id": "t1.12"}]
    assert _verdict(second, "q2", running={"q"}, gates=comment).kind == DEFER      # one comment turn per role


def test_comment_gates_skip_what_is_not_due_and_defer_on_the_task_budget():
    entries = _question_board()
    comment = [*comment_gates()]
    assert _verdict(entries, "q", running={"q"}, gates=comment).kind == SKIP        # its turn is reserved
    ran = entries + [{**_start("q", 1, "planner"), "work": {"kind": "comment", "reply": "t1.9"}}, _finish(1)]
    assert _verdict(ran, "q", gates=comment).kind == SKIP                           # answered (or failed)
    task = {"entries": entries + [{"action": "AGENT_FINISHED", "kind": "event", "started": "x", "cost_usd": 3}], "patches": patches_for(entries),
            "max_cost_usd": 2}
    item = Item.from_record(entries[3])
    assert run_item_gates(comment, item, task, frozenset()).kind == DEFER


def test_retry_gate_takes_the_tasks_attempts_over_the_items_own():
    entries = [_rec("w", "explorer", max_attempts=5), _start("w", 1, "explorer"), _finish(1)]
    item = Item.from_record(entries[0])
    assert item_retry_gate()(item, {"entries": entries, "patches": patches_for(entries), "max_attempts": 1}, frozenset()).kind == DENY
    assert item_retry_gate()(item, {"entries": entries, "patches": patches_for(entries), "max_attempts": 3}, frozenset()).kind == ALLOW


def test_a_resume_after_a_yield_is_no_attempt_even_at_the_limit():
    entries = [_rec("w", "explorer", max_attempts=1), _start("w", 1, "explorer"),
               {"action": "YIELD", "kind": "msg", "item": "w", "children": ["c"], "id": "t1.2"},
               _rec("c", "explorer", parent="w", next="done"),
               {"action": "REPORT", "kind": "msg", "item": "c", "summary": "ok", "next": ["done"], "id": "t1.4"},
               {"action": "AGENT_FINISHED", "kind": "event", "started": "r1", "outcome": "ok"}]
    assert _verdict(entries, "w").kind == ALLOW                      # attempts 1 of 1, but this run is the resume
    again = entries + [_start("w", 2, "explorer"), {"action": "AGENT_FINISHED", "kind": "event",
                                                    "started": "r2", "outcome": "error", "data": {}}]
    assert _verdict(again, "w").kind == DENY                         # a run that did not yield again is an attempt


T5_ERROR = ("API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>. This is a "
            "server-side issue, usually temporary — try again in a moment. If it persists, check your inference "
            "gateway (127.0.0.1:58321).")


def test_failed_item_reason_titles_the_t5_error_and_keeps_the_rest_as_points():
    from blast.core.common import summary_of
    from blast.harness.admit import failed_item_reason
    entries = [_rec("planner@init", role="planner")]
    for i in range(3):
        entries += [_start("planner@init", i, role="planner"), _finish(i, result=T5_ERROR)]
    s = summary_of(failed_item_reason(entries, "planner@init"))
    assert s["title"] == "API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>"
    assert s["points"][:2] == ["Retries exhausted after 3 attempts", "last run output:"]
    assert " ".join(s["points"][2:]) == T5_ERROR  # the full run output, split into points
    # the gate passes the folded attempt count (since the last RETRY), not every run on the board
    assert summary_of(failed_item_reason(entries, "planner@init", 2))["points"][0] == "Retries exhausted after 2 attempts"


def test_error_line_prefers_a_line_that_starts_with_an_error_marker():
    from blast.harness.admit import _error_line
    out = "API Error: 529 overloaded\nretrying; no error on our side\nsee the log"
    assert _error_line(out) == "API Error: 529 overloaded"
    assert _error_line("ValueError: bad input\nthe error is above") == "ValueError: bad input"
    assert _error_line("hmm, an error happened\ndone") == "hmm, an error happened"
    assert _error_line("nothing\nlast line") == "last line"


MCP_POLICY_TEXT = ("组织策略禁用了第三方 MCP，Copilot 角色无法访问看板。请改用 Claude 或 Codex，"
                   "例如 `blast set --project --model reviewer=opus`。")


def _retry(key, i):
    return {"action": "RETRY", "kind": "msg", "item": key, "id": f"t1.{i}"}


def test_a_run_blocked_by_the_mcp_policy_is_denied_at_once_with_the_switch_hint():
    # one finished run of a 3-attempt item: the retry gate denies it because of the subtype, not the count
    entries = [_rec("w", "explorer", max_attempts=3), _start("w", 1, "explorer"),
               _finish(1, subtype="mcp_policy_blocked", result=MCP_POLICY_TEXT)]
    v = _verdict(entries, "w")
    assert v.kind == DENY
    assert "blast set --project --model" in v.reason


def test_an_ordinary_failed_run_is_still_retried_under_its_limit():
    entries = [_rec("w", "explorer", max_attempts=3), _start("w", 1, "explorer"),
               _finish(1, subtype="exit_1", result="boom")]
    assert _verdict(entries, "w").kind == ALLOW


def test_a_retry_after_the_mcp_policy_block_lets_the_item_run_again():
    entries = [_rec("w", "explorer", max_attempts=3), _start("w", 1, "explorer"),
               _finish(1, subtype="mcp_policy_blocked", result=MCP_POLICY_TEXT), _retry("w", 5)]
    assert _verdict(entries, "w").kind == ALLOW
