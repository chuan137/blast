import json
import time
from pathlib import Path

import pytest

from blast.extract.textstream import ROUTINE, _redact, drift_report, extract

SID = "11111111-2222-3333-4444-555555555555"
TOOLS = [{"name": "Bash"}]


def sse(msg_id, text=None, tool=None, stop="end_turn"):
    evs = [{"type": "message_start", "message": {"id": msg_id, "model": "m"}}]
    if text:
        evs += [{"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}]
    if tool:
        evs += [{"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": tool[0], "name": tool[1]}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": json.dumps(tool[2])}}]
    evs.append({"type": "message_delta", "delta": {"stop_reason": stop}})
    return "".join(f"data: {json.dumps(e)}\n\n" for e in evs)


LEGACY = object()  # an older log: the exchange event has no agent_id key at all


class Log:
    """A capture log of exchange events, built call by call."""

    def __init__(self, tmp_path):
        self.path, self.n, self.prev = tmp_path / "capture.jsonl", 0, None
        self.path.write_text("")

    def call(self, messages, *, reply=None, tool=None, stop="end_turn", threaded=False, system="x-billing", tools=TOOLS, prev=None, status=200, diag=None, agent=LEGACY, ended=None):
        self.n += 1
        mid = f"msg_{self.n}"
        req = {"messages": messages, "system": [{"text": system}], "tools": [] if threaded else tools,
               "metadata": {"user_id": json.dumps({"session_id": SID})}}
        if diag:
            req["diagnostics"] = {"previous_message_id": diag}
        if threaded:
            req["thread"] = {"type": "continue", "previous_message_id": prev or self.prev}
        ev = {"event": "exchange", "session_id": "run", "data": {"request": req, "path": "/v1/messages", "status": status,
                                                                   "raw_sse": sse(mid, reply, tool, stop)}}
        if agent is not LEGACY:  # the proxy logs x-claude-code-agent-id: None for the main line, the id for a subagent
            ev["data"]["agent_id"] = agent
        if ended is not None:  # the proxy's time for this reply (epoch seconds); older logs have none
            ev["data"]["ended"] = ended
        with open(self.path, "a") as f:
            f.write(json.dumps(ev) + "\n")
        self.prev = mid
        return mid


def user(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def asst(text="ok"):
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def result(tid, text="done", error=False):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": error}]}


def users(log):
    return [t["user"] for t in extract(log.path)]


def test_typed_prompts_make_turns_with_fields(tmp_path):
    log = Log(tmp_path)
    log.call([user("<system-reminder>env</system-reminder>"), user("fix the bug")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([result("t1")], threaded=True, reply="fixed")
    (t,) = extract(log.path, project="p", cwd="/w")
    assert (t["user"], t["tools"], t["incomplete"], t["tool_errors"], t["source"], t["agent"], t["run_id"]) == (
        "fix the bug", {"Bash": 1}, False, 0, "main", "claude", "run")
    assert t["transcript"] == "fixed" and t["context_chars"] > 0 and t["project"] == "p" and "steps" not in t


def test_interrupt_then_next_prompt_keeps_the_prompt(tmp_path):  # 0349c1c5: rejected call, interrupt, typed prompt
    log = Log(tmp_path)
    log.call([user("first")], tool=("t1", "Bash", {"command": "rm x"}), stop="tool_use")
    log.call([result("t1", "rejected", True), user("[Request interrupted by user for tool use]"), user("do this instead")], threaded=True)
    assert users(log) == ["first", "do this instead"]
    assert extract(log.path)[0]["tool_errors"] == 1


def test_queued_mid_turn_prompt(tmp_path):
    log = Log(tmp_path)
    log.call([user("first")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([result("t1"), user("The user sent a new message while you were working:\nalso that\n\nThis is how Claude Code relays it")], threaded=True)
    assert users(log) == ["first", "also that"]


def test_repeated_yes_is_two_turns_but_a_retry_is_one(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")])
    log.call([user("go"), asst(), user("yes")])
    log.call([user("go"), asst(), user("yes")])  # the retried request
    log.call([user("go"), asst(), user("yes"), asst(), user("more")])
    log.call([user("go"), asst(), user("yes"), asst(), user("more"), asst(), user("yes")])
    assert users(log) == ["go", "yes", "more", "yes"]


def test_threaded_continue_is_not_a_side_call(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([result("t1")], threaded=True, reply="after")
    (t,) = extract(log.path)
    assert t["transcript"] == "after"


def test_side_calls_are_skipped(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")])
    log.call([user("go"), asst(), user("[SUGGESTION MODE: suggest")])
    log.call([user("<session>go</session> Write the title")], tools=[])
    log.call([user("sdk")], system="cc_entrypoint=sdk")
    assert users(log) == ["go"]


def test_compaction_summary_request_is_a_side_call(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")])
    log.call([user("go"), asst(), user("CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\nYour task is to summarize")])
    assert users(log) == ["go"]


def test_side_prompt_followed_by_a_system_notification_is_still_a_side_call(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")])
    note = {"role": "system", "content": "[SYSTEM NOTIFICATION - NOT USER INPUT] a background task finished"}
    log.call([user("go"), asst(), user("CRITICAL: Respond with TEXT ONLY. Do NOT call any tools."), note])
    assert users(log) == ["go"]


def test_prompt_quoting_the_compaction_phrase_is_kept(tmp_path):
    log = Log(tmp_path)
    log.call([user("Add 'CRITICAL: Respond with TEXT ONLY' to the prefix list")])
    assert users(log) == ["Add 'CRITICAL: Respond with TEXT ONLY' to the prefix list"]


def test_subagent_conversation_is_labelled_and_task_marked(tmp_path):
    log = Log(tmp_path)
    log.call([user("main prompt")], tool=("t1", "Agent", {"prompt": "Spike in repo. Quotes <command-name>/x</command-name><command-args>a</command-args>"}), stop="tool_use")
    log.call([user("Spike in repo. Quotes <command-name>/x</command-name><command-args>a</command-args>")], tool=("s1", "Bash", {"command": "ls"}), stop="tool_use", system="subagent prompt")
    log.call([result("s1")], threaded=True, reply="sub done", prev="msg_2")
    log.call([user("stop and tell me")], threaded=True, prev="msg_3")
    got = [(t["user"][:11], t["source"], t["parent_task"]) for t in extract(log.path)]
    assert got == [("main prompt", "main", False), ("Spike in re", "subagent", True), ("stop and te", "main", False)]  # a follow-up is typed text


def test_hand_back_compaction_and_stop_hook_are_not_prompts(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    for text in ("Another Claude session sent a message: <agent-message from=x> [Subagent hand-back] hi",
                 "This session is being continued from a previous conversation", "Stop hook feedback: keep going"):
        assert text.startswith(ROUTINE)
        log.call([result("t1"), user(text)], threaded=True)
    assert users(log) == ["go"]


def test_slash_command_is_anchored_to_the_whole_block(tmp_path):
    log = Log(tmp_path)
    log.call([user("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args>5m check</command-args>")])
    log.call([user("x"), asst(), user("Task: the tag <command-name>/x</command-name><command-args>a</command-args> was quoted")])
    log.call([user("x"), asst(), user("y"), asst(), {"role": "user", "content": [{"type": "text", "text": "<local-command-stdout>set</local-command-stdout>"}, {"type": "text", "text": "/model"}]}])
    assert users(log) == ["/loop 5m check", "Task: the tag <command-name>/x</command-name><command-args>a</command-args> was quoted"]


def test_failed_call_keeps_error_context(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Read", {"file_path": "a"}), stop="tool_use")
    log.call([result("t1")], threaded=True, tool=("t2", "Read", {"file_path": "b"}), stop="tool_use")
    log.call([result("t2", "boom", True)], threaded=True, tool=("t3", "Bash", {"command": "fix"}), stop="tool_use")
    log.call([result("t3")], threaded=True)
    (t,) = extract(log.path)
    assert "[CALL FAILED] Read: b" in t["transcript"] and "before: Read: a" in t["transcript"]
    assert "recovered by: Bash: fix" in t["transcript"] and "[ERROR] boom" in t["transcript"]


def test_unfinished_turn_is_incomplete_and_old_format_reads(tmp_path):
    p = tmp_path / "old.jsonl"
    rec = [{"event": "agent_request", "session_id": "r", "data": {"messages": [user("go")], "tools": TOOLS, "metadata": {}}},
           {"event": "agent_response", "session_id": "r", "data": {"path": "/v1/messages", "status": 200, "raw_sse": sse("m1", "x", stop="tool_use")}}]
    p.write_text("\n".join(map(json.dumps, rec)))
    (t,) = extract(p)
    assert t["incomplete"] and drift_report([p]) == ""


def test_expanded_skill_body_after_a_slash_command_is_context(tmp_path):
    log = Log(tmp_path)
    log.call([{"role": "user", "content": [{"type": "text", "text": "<command-name>/loop</command-name><command-args>5m x</command-args>"},
                                           {"type": "text", "text": "# /loop - schedule a recurring prompt\nParse the input below"}]}])
    (t,) = extract(log.path)
    assert t["user"] == "/loop 5m x" and t["context_chars"] > 0


def test_typed_text_after_a_local_command_is_kept(tmp_path):
    log = Log(tmp_path)
    log.call([{"role": "user", "content": [{"type": "text", "text": "<command-name>/tui</command-name>\n <command-message>tui</command-message>"},
                                           {"type": "text", "text": "<local-command-stdout>Current renderer</local-command-stdout>"},
                                           {"type": "text", "text": "option 2 route"}]}])
    assert users(log) == ["option 2 route"]


def test_conversation_after_clear_is_still_main(tmp_path):  # review bug 1: the second main conversation was labelled subagent
    log = Log(tmp_path)
    log.call([user("before clear")])
    log.call([user("after clear")])
    assert [(t["user"], t["source"], t["parent_task"]) for t in extract(log.path)] == [
        ("before clear", "main", False), ("after clear", "main", False)]


def test_same_prompt_in_two_sessions_gives_two_turns(tmp_path):  # review bug 2: key lacked the session
    log = Log(tmp_path)
    log.call([user("yes")])
    other = json.loads(log.path.read_text())
    other["data"]["request"]["metadata"] = {"user_id": json.dumps({"session_id": "99999999-2222-3333-4444-555555555555"})}
    with open(log.path, "a") as f:
        f.write(json.dumps(other) + "\n")
    assert users(log) == ["yes", "yes"]


def test_parallel_identical_tool_errors_count_twice(tmp_path):  # review bug 2: key lacked the tool_use_id
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([result("t1")], threaded=True, tool=("t2", "Bash", {"command": "a"}), stop="tool_use")
    log.call([{"role": "user", "content": [result("t2", "boom", True)["content"][0], result("t3", "boom", True)["content"][0]]}], threaded=True)
    assert extract(log.path)[0]["tool_errors"] == 2


def test_unknown_previous_id_follows_the_tool_results_owner(tmp_path):  # review bug 3
    log = Log(tmp_path)
    log.call([user("main prompt")], tool=("m1", "Agent", {"prompt": "sub task"}), stop="tool_use")
    log.call([user("sub task")], tool=("s1", "Bash", {"command": "ls"}), stop="tool_use", system="subagent prompt")
    log.call([result("m1", "agent done")], threaded=True, reply="main continues", prev="msg_unknown")
    main = [t for t in extract(log.path) if t["source"] == "main"]
    assert [t["transcript"] for t in main] == ["agent done\n\nmain continues"]  # the Agent result is the subagent report, kept


def test_tag_only_block_check_is_linear(tmp_path):  # review bug 4: TAGS backtracked exponentially
    log = Log(tmp_path)
    started = time.time()
    log.call([user("<a>x</a>" * 24 + " then plain text")])
    assert users(log) and time.time() - started < 0.5


def test_turns_carry_the_extractor_name(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")])
    assert [t["extractor"] for t in extract(log.path)] == ["textstream"]


def test_failed_threaded_request_retried_in_full_is_one_main_turn(tmp_path):  # replay: a 404 "no thread state", then the full history
    log = Log(tmp_path)
    log.call([user("go")], tool=("m1", "Agent", {"prompt": "sub task"}), stop="tool_use")
    log.call([user("sub task")], system="subagent prompt")  # the last conversation seen is a subagent's
    log.call([user("typed after")], threaded=True, prev="msg_side_call", status=404)
    log.call([user("go"), asst(), user("typed after")], diag="msg_side_call")
    assert [(t["user"], t["source"]) for t in extract(log.path)] == [("go", "main"), ("sub task", "subagent"), ("typed after", "main")]


def _old(path, recs):
    path.write_text("\n".join(map(json.dumps, recs)))


def _req(text, sid="r"):
    return {"event": "agent_request", "session_id": sid, "data": {"messages": [user(text)], "tools": TOOLS, "metadata": {}, "model": "opus"}}


def _resp(mid, text, sid="r", model="opus"):
    raw = sse(mid, text).replace('"model": "m"', f'"model": "{model}"')
    return {"event": "agent_response", "session_id": sid, "data": {"path": "/v1/messages", "status": 200, "raw_sse": raw}}


def test_old_format_request_without_a_response_does_not_shift_later_pairs(tmp_path):  # review 5
    p = tmp_path / "old.jsonl"
    _old(p, [_req("lost"), _req("first"), _resp("m1", "reply to first"), _req("second"), _resp("m2", "reply to second")])
    got = {t["user"]: t["transcript"] for t in extract(p)}
    assert got.get("second") == "reply to second"
    assert got.get("first") != "reply to second" and got.get("lost", "") == ""


def test_old_format_parallel_requests_pair_by_model(tmp_path):  # review 5: the reply of the later, other-model request comes first
    p = tmp_path / "old.jsonl"
    side = _req("go")
    side["data"]["model"] = "haiku"
    _old(p, [_req("main prompt"), side, _resp("m1", "from haiku", model="haiku"), _resp("m2", "from opus")])
    assert {t["user"]: t["transcript"] for t in extract(p)}["main prompt"] == "from opus"


def test_typed_text_after_pasted_text_after_a_command_is_kept(tmp_path):  # review 6
    log = Log(tmp_path)
    log.call([{"role": "user", "content": [{"type": "text", "text": "<command-name>/loop</command-name><command-args>5m x</command-args>"},
                                           {"type": "text", "text": "Base directory for this skill: /s\n# body"},
                                           {"type": "text", "text": "pasted log line"},
                                           {"type": "text", "text": "now fix it"}]}])
    assert users(log) == ["/loop 5m x", "pasted log line", "now fix it"]


def test_stop_hook_text_with_other_prefixes_is_not_a_prompt(tmp_path):  # review 7
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    for text in ("Stop hook blocking error from command: x", "Stop hook feedback: y"):
        log.call([result("t1"), user(text)], threaded=True)
    assert users(log) == ["go"]


def test_turn_that_ended_stays_complete_when_a_later_request_fails(tmp_path):  # review 7: non-200 after end_turn
    log = Log(tmp_path)
    log.call([user("go")], reply="done", stop="end_turn")
    log.call([user("go"), asst("done"), user("Stop hook feedback: more")], status=529)
    assert [t["incomplete"] for t in extract(log.path)] == [False]


def test_error_context_lists_only_calls_of_the_same_conversation(tmp_path):  # review 8
    log = Log(tmp_path)
    log.call([user("go")], tool=("m1", "Agent", {"prompt": "sub task"}), stop="tool_use")
    log.call([user("sub task")], tool=("s1", "Grep", {"pattern": "sub-a"}), stop="tool_use", system="subagent prompt")
    log.call([result("m1")], threaded=True, tool=("m2", "Bash", {"command": "main-b"}), stop="tool_use", prev="msg_1")
    log.call([result("m2", "boom", True)], threaded=True, prev="msg_3")
    (main,) = [t for t in extract(log.path) if t["source"] == "main"]
    assert "before: Agent: sub task" in main["transcript"] and "sub-a" not in main["transcript"]


# -- review fixes 2 and 3 ------------------------------------------------------------------------

def test_second_subagent_of_the_same_type_is_also_a_parent_task(tmp_path):
    log = Log(tmp_path)
    log.call([user("hello")], tool=("t1", "Task", {"prompt": "task A"}), stop="tool_use", reply="spawning")
    log.call([result("t1")], threaded=True, tool=("t2", "Task", {"prompt": "task B"}), stop="tool_use")
    log.call([user("task A")], system="sub", tools=[{"name": "Read"}])
    log.call([user("task B")], system="sub", tools=[{"name": "Read"}])
    got = {t["user"]: (t["source"], t["parent_task"]) for t in extract(log.path)}
    assert got == {"hello": ("main", False), "task A": ("subagent", True), "task B": ("subagent", True)}


def _bad(tmp_path):
    """The 7 malformed shapes from the review, each as its own exchange, with good ones around them."""
    log = Log(tmp_path)
    log.call([user("before")])
    good = json.loads(log.path.read_text())
    def put(req=None, raw=None):
        d = json.loads(json.dumps(good))
        if req is not None:
            d["data"]["request"].update(req)
        if raw is not None:
            d["data"]["raw_sse"] = raw
        with open(log.path, "a") as f:
            f.write(json.dumps(d) + "\n")
    put({"messages": [{"role": "user"}]})                                   # message without content
    put({"messages": [{"role": "user", "content": ["str"]}]})              # non-dict block
    put({"messages": [{"role": "user", "content": [{"type": "text"}]}]})   # text block without text
    put(raw='data: {"type":"message_start"}')                              # message_start without message
    put(raw='data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use"}}')  # tool_use without id
    put({"thread": {"type": "continue"}, "tools": []})                      # continue without previous_message_id
    put(raw='data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta"}}')  # delta without text
    log.call([user("after")])
    return log


def test_malformed_exchanges_are_skipped_and_counted_not_fatal(tmp_path, caplog):
    import logging
    from blast.extract import textstream
    log = _bad(tmp_path)
    stats = {}
    with caplog.at_level(logging.WARNING, logger="blast.extract"):
        got = textstream.extract(log.path, stats=stats)
    assert {"before", "after"} <= {t["user"] for t in got}
    assert stats["skipped"] >= 6
    assert "skipped" in caplog.text


def test_unclosed_reminder_tags_are_linear(tmp_path):
    from blast.extract.textstream import _clean
    t = time.time()
    _clean("<system-reminder>" * 30000)
    assert time.time() - t < 1.0


def test_error_text_and_failing_call_arguments_are_redacted_and_clipped(tmp_path):
    log = Log(tmp_path)
    log.call([user("deploy")], tool=("t1", "Bash", {"command": "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuv' x"}), stop="tool_use")
    log.call([user("deploy"), asst("ok"), result("t1", "denied token=hunter2 " + "x" * 3000, error=True)], reply="done")
    tr = extract(log.path)[0]["transcript"]
    assert "hunter2" not in tr and "abcdefghijklmnopqrstuv" not in tr and "[REDACTED]" in tr and len(tr) < 1800




KEEP = ["unexpected token = at line 3", "Error: token: expected string", "password: incorrect for user",
        "Invalid token: line 5 col 2", "secret: Traceback (most recent call last):", "max_token: 5",
        "authorization: required", "see https://example.com/a:b/c@d"]
HIDE = [("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtn"),
        ('{"password": "x"}', '"x"'), ('{"api_key": "abc"}', "abc"), ('access_token":"abc"', "abc"),
        ("password: hunter2hunter", "hunter2"), ("token=abcd1234efgh", "abcd1234"),
        ("Authorization: Bearer abcdefghijklmnop1234", "abcdefghij"),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.SflKxwRJSMeKKF2QT4fw", "eyJhbGci"),
        ("git clone https://user:pw1234@github.com/x/y", "pw1234"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\ndef\n-----END RSA PRIVATE KEY-----\nafter", "MIIEabc"),
        ("-----BEGIN PRIVATE KEY-----\nMIIEabc unterminated", "MIIEabc")]


@pytest.mark.parametrize("t", KEEP)
def test_redaction_keeps_ordinary_error_text(t):
    assert _redact(t) == t


@pytest.mark.parametrize("t,secret", HIDE)
def test_redaction_hides_secret_shapes(t, secret):
    out = _redact(t)
    assert secret not in out and "[REDACTED]" in out


def test_redaction_is_linear():
    for s in ("token=" * 20000, "token" * 40000, "-----BEGIN PRIVATE KEY-----" * 5000, "a:" * 50000 + "://" * 20000):
        t0 = time.time()
        _redact(s)
        assert time.time() - t0 < 1.0


def test_skipped_exchange_leaves_no_half_applied_state(tmp_path):
    log = Log(tmp_path)
    log.call([user("before")])
    good = json.loads(log.path.read_text())
    bad = json.loads(json.dumps(good))
    bad["data"]["request"]["messages"] = [{"role": "user", "content": [{"type": "text", "text": "retry me"}]}]
    bad["data"]["raw_sse"] = 'data: {"type":"message_start"}'  # fails after the prompt was added
    with open(log.path, "a") as f:
        f.write(json.dumps(bad) + "\n")
    good2 = json.loads(json.dumps(bad))
    good2["data"]["raw_sse"] = good["data"]["raw_sse"]
    with open(log.path, "a") as f:
        f.write(json.dumps(good2) + "\n")
    assert [t["user"] for t in extract(log.path)] == ["before", "retry me"]


# -- subagent reports: the SubagentHandback call and the parent's Agent tool result ---------------

def _agent_run(tmp_path, report, agent_result="agent final"):
    log = Log(tmp_path)
    log.call([user("hello")], tool=("t1", "Agent", {"prompt": "dig into it"}), stop="tool_use")
    log.call([user("dig into it")], system="sub", tools=[{"name": "Read"}],
             tool=("h1", "SubagentHandback", {"message": report}), stop="tool_use")
    log.call([user("dig into it"), asst("..."), result("h1", "handed back")], system="sub", tools=[{"name": "Read"}])
    log.call([user("hello"), asst("x"), result("t1", agent_result)], reply="thanks")
    return {t["source"]: t for t in extract(log.path)}


def test_subagent_handback_text_is_kept_in_the_subagent_turn(tmp_path):
    got = _agent_run(tmp_path, "FINDING: the cache is stale")
    assert "FINDING: the cache is stale" in got["subagent"]["transcript"]
    assert got["subagent"]["tools"] == {"SubagentHandback": 1}


def test_parent_agent_tool_result_is_kept_in_the_parent_turn(tmp_path):
    got = _agent_run(tmp_path, "report", agent_result="the subagent says: all good")
    assert "the subagent says: all good" in got["main"]["transcript"]


def test_other_ok_tool_results_stay_out_of_the_transcript(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([result("t1", "FILE-LISTING")], threaded=True, reply="done")
    assert "FILE-LISTING" not in extract(log.path)[0]["transcript"]


def test_reports_are_redacted_and_clipped(tmp_path):
    from blast.extract.textstream import REPORT_CLIP
    secret = "token=abcd1234efgh5678"
    got = _agent_run(tmp_path, secret + " " + "x" * (REPORT_CLIP * 2), agent_result=secret + " " + "y" * (REPORT_CLIP * 2))
    for t in got.values():
        assert "abcd1234efgh5678" not in t["transcript"] and "[REDACTED]" in t["transcript"]
        assert len(t["transcript"]) < REPORT_CLIP + 400


# -- labels: main by a stable signal, one slot per subagent (T15, review b_a1ed59a3) --------------

def test_main_stays_main_when_its_tool_list_changes(tmp_path):  # session 2c838b51: a deferred tool was loaded, 14 -> 15 tools
    log = Log(tmp_path)
    log.call([user("first")], tools=[{"name": "Bash"}])
    log.call([user("commit this")], tools=[{"name": "Bash"}, {"name": "Loaded"}])
    assert [(t["user"], t["source"], t["parent_task"]) for t in extract(log.path)] == [("first", "main", False), ("commit this", "main", False)]


def test_main_stays_main_when_deferred_tool_lines_join_the_system_prompt(tmp_path):  # session 46df3c78: a later system block grew
    log = Log(tmp_path)
    log.n = 0
    for text, tail in (("first", "tail"), ("Yes", "tail + EndConversation (deferred tool)")):
        log.call([user(text)], system="x-billing")  # placeholder, replaced below
    lines = [json.loads(x) for x in log.path.read_text().splitlines()]
    for ev, tail in zip(lines, ("tail", "tail + EndConversation (deferred tool)")):
        ev["data"]["request"]["system"] = [{"text": "x-billing"}, {"text": "You are Claude Code."}, {"text": "main rules"}, {"text": tail}]
    log.path.write_text("".join(json.dumps(e) + "\n" for e in lines))
    assert [(t["user"], t["source"]) for t in extract(log.path)] == [("first", "main"), ("Yes", "main")]


def test_interleaved_subagents_each_get_their_own_turn(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Agent", {"prompt": "task A"}), stop="tool_use")
    log.call([result("t1")], threaded=True, tool=("t2", "Agent", {"prompt": "task B"}), stop="tool_use")
    a1 = log.call([user("task A")], system="sub A", tools=[{"name": "Read"}], tool=("a1", "Bash", {"command": "ls"}), stop="tool_use")
    b1 = log.call([user("task B")], system="sub B", tools=[{"name": "Read"}], tool=("b1", "Bash", {"command": "pwd"}), stop="tool_use")
    log.call([result("a1")], threaded=True, prev=a1, reply="A finished")
    log.call([result("b1")], threaded=True, prev=b1, reply="B finished")
    got = {t["user"]: t for t in extract(log.path)}
    assert got["task A"]["transcript"] == "A finished" and got["task B"]["transcript"] == "B finished"
    assert got["task A"]["tools"] == {"Bash": 1} and got["task B"]["tools"] == {"Bash": 1}
    assert [got[k]["parent_task"] for k in ("task A", "task B")] == [True, True]


def test_typed_prompt_after_a_subagent_ran_is_not_swallowed_by_it(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Agent", {"prompt": "task A"}), stop="tool_use")
    log.call([user("task A")], system="sub A", tools=[{"name": "Read"}], reply="A done")
    log.call([user("go"), asst("x"), result("t1", "A done"), asst("y"), user("Yes")], reply="ok")
    assert [(t["user"], t["source"]) for t in extract(log.path)] == [("go", "main"), ("task A", "subagent"), ("Yes", "main")]


# -- reports once per tool_use_id; bare-string tool results; short bearer tokens ----------------

def test_a_retried_request_does_not_repeat_the_agent_result_or_the_handback(tmp_path):
    log = Log(tmp_path)
    log.call([user("hello")], tool=("t1", "Agent", {"prompt": "dig into it"}), stop="tool_use")
    hb = dict(tool=("h1", "SubagentHandback", {"message": "REPORT-TEXT"}), stop="tool_use", system="sub", tools=[{"name": "Read"}])
    log.call([user("dig into it")], **hb)
    log.call([user("dig into it")], **hb)  # the client retried the same request
    full = [user("hello"), asst("x"), result("t1", "AGENT-RESULT")]
    log.call(full, reply="thanks1")
    log.call(full, reply="thanks2")
    out = "".join(t["transcript"] for t in extract(log.path))
    assert out.count("REPORT-TEXT") == 1 and out.count("AGENT-RESULT") == 1


def test_list_of_bare_strings_as_tool_result_content_keeps_the_exchange(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": ["plain", {"type": "text", "text": "x"}], "is_error": True}]}],
             threaded=True, reply="after")
    st = {}
    got = extract(log.path, stats=st)
    assert st["skipped"] == 0 and "after" in got[0]["transcript"] and "plain" in got[0]["transcript"]


# -- structural identity: no conversation is "main" (T17, review b_e43cae7b) ----------------------

def _score(log, subs, typed):
    """The replay scorer's label checks on a synthetic log: (parent_task_bad, typed_as_subagent)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("replay_extractors", Path(__file__).parent.parent / "scripts" / "replay_extractors.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    bad, _, typed_sub = mod.labels(extract(log.path), subs, subs + typed, typed)
    return bad, typed_sub


def _flags(log):
    return [(t["user"], t["parent_task"]) for t in extract(log.path)]


def test_main_keeps_its_prompts_when_its_system_blocks_change_mid_session(tmp_path):
    log = Log(tmp_path)
    log.call([user("first")], system="A")
    log.call([user("first"), asst("ok"), user("second")], system="B", diag="msg_1")  # an output-style switch or a version upgrade on resume
    log.call([user("first"), asst("ok"), user("second"), asst("ok"), user("third")], system="B", diag="msg_2")
    assert _flags(log) == [("first", False), ("second", False), ("third", False)]
    assert _score(log, [], ["first", "second", "third"]) == ([], [])


def test_a_first_seen_subagent_does_not_turn_the_next_typed_prompt_into_a_subagent(tmp_path):
    log = Log(tmp_path)  # the capture began mid-session: the parent's Agent call was never seen
    log.call([user("orphan task")], system="sub", tools=[{"name": "Read"}])
    log.call([user("typed later")], system="main sys")
    assert _flags(log) == [("orphan task", False), ("typed later", False)]
    assert _score(log, ["orphan task"], ["typed later"])[1] == []


def test_a_fork_sharing_the_parents_system_prompt_is_marked_by_its_task_text(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Agent", {"prompt": "explore the cache"}), stop="tool_use", system="shared")
    log.call([user("go"), asst("spawning"), user("explore the cache")], system="shared", diag="msg_1")  # the fork: same system, same history
    log.call([user("go"), asst("spawning"), user("explore the cache"), asst("done"), user("next prompt")], system="shared", diag="msg_2")
    assert _flags(log) == [("go", False), ("explore the cache", True), ("next prompt", False)]
    assert _score(log, ["explore the cache"], ["go", "next prompt"]) == ([], [])


def test_two_subagents_with_the_same_task_are_two_turns_and_a_real_retry_still_dedupes(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Agent", {"prompt": "same task"}), stop="tool_use")
    log.call([result("t1")], threaded=True, tool=("t2", "Agent", {"prompt": "same task"}), stop="tool_use")
    a = log.call([user("same task")], system="sub", tools=[{"name": "Read"}], tool=("a1", "Bash", {"command": "ls"}), stop="tool_use")
    b = log.call([user("same task")], system="sub", tools=[{"name": "Read"}], tool=("b1", "Bash", {"command": "pwd"}), stop="tool_use")
    log.call([user("same task")], system="sub", tools=[{"name": "Read"}])  # a retry: both task ids are claimed
    log.call([result("a1")], threaded=True, prev=a, reply="A finished")
    log.call([result("b1")], threaded=True, prev=b, reply="B finished")
    got = extract(log.path)
    assert [(t["user"], t["parent_task"]) for t in got] == [("go", False), ("same task", True), ("same task", True)]
    assert [t["transcript"] for t in got[1:]] == ["A finished", "B finished"] and [t["tools"] for t in got[1:]] == [{"Bash": 1}] * 2
    assert _score(log, ["same task", "same task"], ["go"]) == ([], [])


def test_a_follow_up_to_a_resumed_subagent_is_marked_as_written_by_the_parent(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Agent", {"prompt": "dig"}), stop="tool_use")
    s1 = log.call([user("dig")], system="sub", tools=[{"name": "Read"}], reply="found it")
    log.call([result("t1", "found it")], threaded=True, tool=("t2", "SendMessage", {"to": "sub", "message": "now check the tests"}), stop="tool_use", prev="msg_1")
    log.call([user("now check the tests")], threaded=True, prev=s1, reply="tests ok")
    assert _flags(log) == [("go", False), ("dig", True), ("now check the tests", True)]


def test_clear_compaction_and_an_unknown_previous_id_stay_typed_prompts(tmp_path):
    log = Log(tmp_path)
    log.call([user("before")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([user("brand new after clear")])
    log.call([user("This session is being continued from a previous conversation. Summary: x"), asst("ok"), user("after compaction")], diag="msg_2")
    log.call([user("lost thread")], threaded=True, prev="msg_gone", reply="r")  # no known reply id, no tool results: the last conversation
    assert _flags(log) == [("before", False), ("brand new after clear", False), ("after compaction", False), ("lost thread", False)]
    assert extract(log.path)[-1]["transcript"] == "r"


def test_tool_result_content_with_none_and_numbers_keeps_the_exchange(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [None, 7, {"type": "text", "text": "x"}], "is_error": True}]}],
             threaded=True, reply="after")
    st = {}
    got = extract(log.path, stats=st)
    assert st["skipped"] == 0 and "after" in got[0]["transcript"] and "[ERROR] x" in got[0]["transcript"]


@pytest.mark.parametrize("t,secret", [("Authorization: Bearer abcdefgh", "abcdefgh"), ("curl -H 'Authorization: Bearer: abc123def456'", "abc123def456"),
                                      ("header is \"Bearer abcdefghij\"", "abcdefghij"),
                                      ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"), ("curl -H 'bearer abc.def.ghi'", "abc.def.ghi")])
def test_short_bearer_tokens_are_hidden(t, secret):
    assert secret not in _redact(t) and "[REDACTED]" in _redact(t)


@pytest.mark.parametrize("t", ["the Bearer authentication scheme is used", "bearer token missing", "a bearer of news", "the bearer of bad news"])
def test_bearer_prose_is_kept(t):
    assert _redact(t) == t


def test_bearer_redaction_is_linear():
    for s in ("Bearer " * 700000, "bearer " + "a" * 5000000, "Bearer: " * 600000):
        t0 = time.time()
        _redact(s)
        assert time.time() - t0 < 2.0


def test_agent_id_header_labels_a_subagent_whatever_its_task_text(tmp_path):
    log = Log(tmp_path)
    log.call([user("main prompt")], tool=("t1", "Agent", {"prompt": "do the spike"}), stop="tool_use", agent=None)
    log.call([user("not the text the parent sent")], tool=("s1", "Bash", {"command": "ls"}), stop="tool_use", agent="a1")
    log.call([result("s1")], threaded=True, reply="sub done", agent="a1")
    log.call([user("stop and tell me")], threaded=True, prev="msg_3", agent="a1")
    log.call([result("t1", "report")], threaded=True, prev="msg_1", reply="main done", agent=None)
    got = [(t["user"], t["source"], t["parent_task"]) for t in extract(log.path)]
    assert got == [("main prompt", "main", False), ("not the text the parent sent", "subagent", True),
                   ("stop and tell me", "subagent", False)]


def test_two_subagents_with_the_same_task_stay_two_turns_by_agent_id(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Agent", {"prompt": "same"}), stop="tool_use", agent=None)
    log.call([user("same")], agent="a1")
    log.call([user("same")], agent="a2")
    subs = [t for t in extract(log.path) if t["source"] == "subagent"]
    assert len(subs) == 2 and all(t["parent_task"] for t in subs)


def test_main_line_request_with_header_info_is_never_a_subagent(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Agent", {"prompt": "do it"}), stop="tool_use", agent=None)
    log.call([user("do it")], agent=None)  # same text as the Agent prompt, but the header says main
    assert [(t["source"], t["parent_task"]) for t in extract(log.path)] == [("main", False), ("main", False)]


def test_proxy_logs_the_agent_id_header_in_the_exchange_event(tmp_path):
    from blast.bus import LocalBus
    from blast.extract import Extractor
    log = tmp_path / "ex.jsonl"
    ex = Extractor(LocalBus(tmp_path / "bus"), session_id="s", log_path=log)
    body = json.dumps({"model": "m", "messages": [user("hi")]}).encode()
    ex.capture(method="POST", path="/v1/messages", status=200, request=body, response=b"", agent_id="a9")
    ex.capture(method="POST", path="/v1/messages", status=200, request=body, response=b"")
    ids = [json.loads(line)["data"]["agent_id"] for line in log.read_text().splitlines()]
    assert ids == ["a9", None]


# -- the assignment prompt (a scheduled agent's task text is XML, not noise) and the turn's end time

ASSIGNMENT = ('<assignment task="t9" item="impl" role="implementer">\nSynthetic brief.\n</assignment>\n'
              '<input_prompt>Fix the redis port to 6380.</input_prompt>')


def test_assignment_prompt_keeps_only_the_input_prompt(tmp_path):
    log = Log(tmp_path)
    log.call([user(ASSIGNMENT)])
    assert users(log) == ["Fix the redis port to 6380."]


def test_system_reminders_are_still_dropped_from_an_assignment(tmp_path):
    log = Log(tmp_path)
    log.call([user("<system-reminder>env</system-reminder>\n" + ASSIGNMENT)])
    assert users(log) == ["Fix the redis port to 6380."]


def test_assignment_without_an_input_prompt_keeps_the_whole_text(tmp_path):
    text = '<assignment task="t9" item="impl">Fix the redis port to 6380.</assignment>'
    log = Log(tmp_path)
    log.call([user(text)])
    assert users(log) == [text]


def test_turn_ended_is_the_proxy_time_of_its_last_reply(tmp_path):
    log = Log(tmp_path)
    log.call([user("go")], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use", ended=100.0)
    log.call([result("t1")], threaded=True, reply="after", ended=105.5)
    (t,) = extract(log.path)
    assert t["ended"] == 105.5


def test_each_turn_ends_at_its_own_last_reply(tmp_path):
    log = Log(tmp_path)
    log.call([user("first")], reply="one", ended=10.0)
    log.call([user("first"), asst("one"), user("second")], reply="two", ended=20.0)
    assert [t["ended"] for t in extract(log.path)] == [10.0, 20.0]


def test_old_format_log_without_times_gives_a_turn_without_ended(tmp_path):
    p = tmp_path / "old.jsonl"
    rec = [{"event": "agent_request", "session_id": "r", "data": {"messages": [user("go")], "tools": TOOLS, "metadata": {}}},
           {"event": "agent_response", "session_id": "r", "data": {"path": "/v1/messages", "status": 200, "raw_sse": sse("m1", "x")}}]
    p.write_text("\n".join(map(json.dumps, rec)))
    (t,) = extract(p)
    assert t.get("ended") is None
