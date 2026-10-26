import http.client
import json
import shutil
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blast.bus import LocalBus
from blast.extract import Extractor, TurnAssembler, parse_response, request_messages, start_proxy
from blast.extract.apis import detect_provider


def sse(*events):
    return "".join(f"event: {e.get('type', 'message')}\ndata: {json.dumps(e)}\n\n" for e in events)


def anthropic_reply(text=None, tool=None, stop="end_turn", model="claude-test", msg_id=None):
    evs = [{"type": "message_start", "message": {"id": msg_id, "model": model, "usage": {"input_tokens": 10}}}]
    i = 0
    if text:
        evs += [{"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text[:3]}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text[3:]}},
                {"type": "content_block_stop", "index": i}]
        i += 1
    if tool:
        name, args = tool
        js = json.dumps(args)
        evs += [{"type": "content_block_start", "index": i,
                 "content_block": {"type": "tool_use", "id": "toolu_1", "name": name, "input": {}}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": js[:5]}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": js[5:]}},
                {"type": "content_block_stop", "index": i}]
    evs += [{"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 7}},
            {"type": "message_stop"}]
    return sse(*evs)


def body(messages, tools=True):
    """A Claude Code request: the last message of a main-loop request carries a cache breakpoint;
    a side call's prompt (``side()``) is a plain string without one."""
    if messages and isinstance(messages[-1].get("content"), list):
        last = dict(messages[-1], content=[dict(b) for b in messages[-1]["content"]])
        last["content"][-1]["cache_control"] = {"type": "ephemeral"}
        messages = messages[:-1] + [last]
    b = {"model": "claude-test", "system": [{"type": "text", "text": "You are Claude Code"}],
         "messages": messages, "max_tokens": 1000, "stream": True}
    if tools:
        b["tools"] = [{"name": "Bash", "input_schema": {}}]
    return b


def side(text):
    """A side call's injected prompt, as Claude Code sends it: plain string content."""
    return {"role": "user", "content": text}


def user(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def assistant(text, tool=None):
    content = [{"type": "text", "text": text}]
    if tool:
        content.append({"type": "tool_use", "id": "toolu_1", "name": tool[0], "input": tool[1]})
    return {"role": "assistant", "content": content}


def tool_result(text, error=False):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                         "content": [{"type": "text", "text": text}], "is_error": error}]}


# -- parsing -----------------------------------------------------------------------------------

def test_parse_anthropic_stream():
    r = parse_response(anthropic_reply("Running tests", ("Bash", {"command": "pytest -q"}), stop="tool_use"))
    assert r.provider == "anthropic" and r.model == "claude-test"
    assert r.text == "Running tests"
    assert [(t.name, json.loads(t.text)) for t in r.tool_uses] == [("Bash", {"command": "pytest -q"})]
    assert r.stop_reason == "tool_use" and not r.ends_turn
    assert r.usage == {"input_tokens": 10, "output_tokens": 7}
    assert parse_response(anthropic_reply("done")).ends_turn


def test_parse_anthropic_json_and_error():
    msg = {"type": "message", "model": "m", "stop_reason": "end_turn", "usage": {"input_tokens": 1},
           "content": [{"type": "text", "text": "Hi"}, {"type": "tool_use", "name": "Read", "input": {"p": 1}}]}
    r = parse_response(json.dumps(msg))
    assert r.text == "Hi" and r.tool_uses[0].name == "Read" and not r.ends_turn
    err = parse_response(json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}))
    assert err.error == "Overloaded"


def test_parse_openai_chat_stream_with_tool_calls():
    raw = sse(
        {"model": "gpt-x", "choices": [{"delta": {"role": "assistant", "content": "Let me check"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "shell", "arguments": '{"cmd"'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": ': "ls"}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ) + "data: [DONE]\n\n"
    r = parse_response(raw, "chat")
    assert r.text == "Let me check" and r.model == "gpt-x"
    assert [(t.name, t.text) for t in r.tool_uses] == [("shell", '{"cmd": "ls"}')]
    assert r.stop_reason == "tool_use"


def test_parse_openai_responses_stream():
    raw = sse(
        {"type": "response.output_text.delta", "delta": "Hello"},
        {"type": "response.output_text.delta", "delta": " world"},
        {"type": "response.output_text.done", "text": "Hello world"},
        {"type": "response.completed", "response": {"model": "gpt-5", "status": "completed",
                                                    "usage": {"input_tokens": 3, "output_tokens": 2}}},
    )
    r = parse_response(raw, "responses")
    assert r.text == "Hello world" and r.ends_turn and r.model == "gpt-5"


def test_broken_frames_are_counted_not_raised():
    r = parse_response("data: {broken}\n\n" + anthropic_reply("ok"))
    assert r.bad_frames == 1 and r.text == "ok"


def test_detect_provider():
    assert detect_provider("/v1/messages?beta=true") == "anthropic"
    assert detect_provider("/v1/chat/completions") == "chat"
    assert detect_provider("/v1/responses") == "responses"
    assert detect_provider("", None, anthropic_reply("x")) == "anthropic"


def test_request_messages_normalizes_tool_results():
    msgs, has_tools = request_messages("anthropic", body([user("hi"), assistant("ok", ("Bash", {})),
                                                          tool_result("boom", error=True)]))
    assert has_tools and [m.role for m in msgs] == ["user", "assistant", "user"]
    tr = msgs[2].parts[0]
    assert tr.kind == "tool_result" and tr.text == "boom" and tr.is_error


# -- turns -------------------------------------------------------------------------------------

def add(asm, messages, reply, tools=True, status=200, session="s", after=None):
    """``after``: a threaded request (``thread: continue``) following the reply with that id; it
    sends only its new messages and no tools, as Claude Code does."""
    msgs, has_tools = request_messages("anthropic", body(messages, tools and after is None))
    thread = {"type": "continue", "previous_message_id": after} if after else None
    return asm.add(session, "anthropic", msgs, has_tools, parse_response(reply), status=status, thread=thread)


def test_steps_of_a_tool_loop_become_one_turn():
    asm = TurnAssembler()
    u1 = user("<system-reminder>injected noise</system-reminder>Fix the flaky test")
    a1 = assistant("Running tests", ("Bash", {"command": "pytest"}))
    assert add(asm, [u1], anthropic_reply("Running tests", ("Bash", {"command": "pytest"}), "tool_use")) is None
    turn = add(asm, [u1, a1, tool_result("1 failed: port 8443 in use", error=True)],
               anthropic_reply("Fixed: bind 9443 instead; 8443 is held by nginx"))
    assert turn is not None and turn.steps == 2 and not turn.incomplete
    assert turn.user == "Fix the flaky test"
    assert "injected noise" not in turn.transcript
    assert turn.transcript.count("Fix the flaky test") == 1
    order = [line.split(":")[0] for line in turn.transcript.splitlines()]
    assert order == ["USER", "ASSISTANT", "TOOL_CALL Bash", "TOOL_RESULT (error)", "ASSISTANT"]
    assert turn.tools == {"Bash": 1} and turn.tool_errors == 1
    assert turn.usage == {"input_tokens": 20, "output_tokens": 14}

    a2 = assistant("Fixed: bind 9443 instead; 8443 is held by nginx")
    assert add(asm, [u1, a1, tool_result("x"), a2, user("thanks")], anthropic_reply("You're welcome")) is None
    [turn2] = asm.flush_all()  # a one-call turn is held until a later request (or the end) settles it
    assert turn2.user == "thanks" and "Fix the flaky" not in turn2.transcript
    assert turn2.turn_id != turn.turn_id and turn2.conversation == turn.conversation


def test_requests_without_tools_are_skipped():
    asm = TurnAssembler()
    assert add(asm, [user("Write a 5-word title")], anthropic_reply("A title"), tools=False) is None
    asm = TurnAssembler(require_tools=False)
    asm.add("s", "anthropic", *request_messages("anthropic", body([user("t")], tools=False)),
            parse_response(anthropic_reply("x")))
    assert len(asm.flush_all()) == 1


def test_threaded_requests_are_rebuilt_into_one_turn():
    asm = TurnAssembler()
    assert add(asm, [user("Fix the flaky test")],
               anthropic_reply("Running tests", ("Bash", {"command": "pytest"}), "tool_use", msg_id="msg_1")) is None
    assert add(asm, [tool_result("1 failed")], anthropic_reply("Retrying", ("Bash", {"command": "pytest -x"}),
               "tool_use", msg_id="msg_2"), after="msg_1") is None
    turn = add(asm, [tool_result("all passed")], anthropic_reply("Fixed", msg_id="msg_3"), after="msg_2")
    assert turn is not None and turn.steps == 3 and not turn.incomplete
    assert turn.user == "Fix the flaky test" and turn.tools == {"Bash": 2}
    assert "TOOL_RESULT: all passed" in turn.transcript and turn.transcript.endswith("ASSISTANT: Fixed")

    assert add(asm, [user("thanks")], anthropic_reply("You're welcome", msg_id="msg_4"), after="msg_3") is None
    [turn2] = asm.flush_all()
    assert turn2.user == "thanks" and turn2.conversation == turn.conversation


def test_threaded_request_after_an_unknown_reply_is_flagged_not_assembled():
    asm = TurnAssembler()
    msgs, has_tools = request_messages("anthropic", body([tool_result("ok")], tools=False))
    exchange = {"session_id": "s"}
    assert asm.add("s", "anthropic", msgs, has_tools, parse_response(anthropic_reply("done", msg_id="msg_9")),
                   exchange=exchange, thread={"type": "continue", "previous_message_id": "msg_lost"}) is None
    assert asm.take_ready() == [("exchange", {"session_id": "s", "kind": "orphan"})]
    assert asm.flush_all() == []


def test_stop_hook_feedback_reopens_the_held_turn():
    asm = TurnAssembler(hold_turns=True)
    assert add(asm, [user("Fix it")], anthropic_reply("Editing", ("Bash", {"command": "sed"}), "tool_use",
                                                       msg_id="msg_1")) is None
    assert add(asm, [tool_result("edited")], anthropic_reply("Done", msg_id="msg_2"), after="msg_1") is None
    # A blocking Stop hook: the agent goes on after end_turn, so the turn is not over.
    assert add(asm, [user("Stop hook feedback:\nrun the tests first")],
               anthropic_reply("Testing", ("Bash", {"command": "pytest"}), "tool_use", msg_id="msg_3"),
               after="msg_2") is None
    assert add(asm, [tool_result("passed")], anthropic_reply("Tests pass", msg_id="msg_4"), after="msg_3") is None
    turn = add(asm, [user("thanks")], anthropic_reply("Welcome", msg_id="msg_5"), after="msg_4")
    assert turn is not None and turn.steps == 4 and turn.user == "Fix it" and not turn.incomplete
    assert "HOOK: run the tests first" in turn.transcript and "USER: Stop hook" not in turn.transcript
    [last] = asm.flush_all()
    assert last.user == "thanks"


def test_forked_subagent_gets_its_own_conversation():
    asm = TurnAssembler()
    ask, fork_call = user("Do two things"), assistant("Forking", ("Agent", {"prompt": "thing two"}))
    add(asm, [ask], anthropic_reply("Forking", ("Agent", {"prompt": "thing two"}), "tool_use", msg_id="msg_1"))
    parent = add(asm, [tool_result("Fork started")], anthropic_reply("Thing one done", msg_id="msg_2"), after="msg_1")
    # The fork resends the parent's conversation up to the Agent call, with its brief next to the
    # call's result: a branch off the main line, where the parent has gone on.
    started = {"role": "user", "content": tool_result("Fork started")["content"] + [
        {"type": "text", "text": "You are a worker fork: do thing two"}]}
    msgs, has_tools = request_messages("anthropic", body([ask, fork_call, started]))
    assert asm.add("s", "anthropic", msgs, has_tools, parse_response(anthropic_reply(
        "On it", ("Bash", {"command": "make two"}), "tool_use", msg_id="msg_f1")), thread={"type": "create"}) is None
    fork = add(asm, [tool_result("two made")], anthropic_reply("Thing two done", msg_id="msg_f2"), after="msg_f1")
    assert parent is not None and fork is not None and fork.conversation != parent.conversation
    assert fork.steps == 2 and "Thing two done" in fork.transcript and "make two" not in parent.transcript
    # The parent's next prompt is still the parent's.
    nxt = add(asm, [user("and now?")], anthropic_reply("All done", msg_id="msg_3"), after="msg_2")
    [nxt] = [nxt] if nxt else asm.flush_all()
    assert nxt.user == "and now?" and nxt.conversation == parent.conversation


def test_resumed_session_history_is_not_a_new_turn():
    asm = TurnAssembler()
    add(asm, [user("old request"), assistant("old answer"), user("new request")], anthropic_reply("ok"))
    [turn] = asm.flush_all()
    assert turn.user == "new request" and "old request" not in turn.transcript


def test_retried_request_is_not_counted_twice():
    asm = TurnAssembler()
    assert add(asm, [user("do it")], json.dumps({"type": "error", "error": {"message": "Overloaded"}}),
               status=529) is None
    turn = add(asm, [user("do it")], anthropic_reply("done"))
    assert turn.transcript.count("do it") == 1 and turn.steps == 2 and "Overloaded" in turn.transcript


def turns_ready(asm):
    return [x for kind, x in asm.take_ready() if kind == "turn"]


SUGGEST = "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"


def test_side_call_between_turns_never_becomes_a_turn():
    # Claude Code forks the main line after a turn: history + one injected prompt, same tools.
    asm = TurnAssembler()
    u1, a1 = user("fix the gateway"), assistant("", ("Bash", {}))
    tr, a2 = tool_result("bound 9443"), assistant("Fixed.")
    ex = {"model": "m"}
    add(asm, [u1], anthropic_reply("", ("Bash", {}), "tool_use"))
    fix = asm.add("s", "anthropic", *request_messages("anthropic", body([u1, a1, tr])),
                  parse_response(anthropic_reply("Fixed.")), exchange=ex)
    assert fix is not None and fix.steps == 2
    asm.add("s", "anthropic", *request_messages("anthropic", body([u1, a1, tr, a2, side(SUGGEST)])),
            parse_response(anthropic_reply("run the tests")), exchange=ex)
    # the real next request goes on from the main line, not from the suggestion
    second = [u1, a1, tr, a2, user("now rename it")]
    asm.add("s", "anthropic", *request_messages("anthropic", body(second)),
            parse_response(anthropic_reply("", ("Bash", {}), "tool_use")), exchange=ex)
    done = asm.add("s", "anthropic", *request_messages("anthropic", body(
        second + [assistant("", ("Bash", {})), tool_result("ok")])), parse_response(anthropic_reply("Renamed.")),
        exchange=ex)
    assert done.user == "now rename it" and done.steps == 2 and "SUGGESTION" not in done.transcript
    ready = asm.take_ready()
    assert [x.user for k, x in ready if k == "turn"] == ["fix the gateway", "now rename it"]
    assert [x["kind"] for k, x in ready if k == "exchange"] == ["main", "side_call", "main", "main"]


def test_cache_mark_rule_is_only_for_claude_code():
    # Other agents on the Anthropic API place cache marks their own way: fall back to the main line.
    asm = TurnAssembler(cache_mark=False)
    u1, a1 = user("hi"), assistant("hello")
    plain = {"role": "user", "content": [{"type": "text", "text": "next"}]}
    assert add(asm, [u1], anthropic_reply("hello")) is None
    turn = asm.add("s", "anthropic", *request_messages("anthropic", {"messages": [u1, a1, plain], "tools": [{}]}),
                   parse_response(anthropic_reply("ok")))
    assert turn is not None and turn.user == "hi"


def test_side_call_confirms_the_held_turn_it_goes_on_from_and_is_dropped():
    asm = TurnAssembler()
    u1, a1 = user("hi"), assistant("hello")
    assert add(asm, [u1], anthropic_reply("hello")) is None  # held until a later request
    turn = add(asm, [u1, a1, side(SUGGEST)], anthropic_reply("thanks"))
    assert turn is not None and turn.user == "hi"  # the side call forked from it: it was real
    assert asm.flush_all() == []  # the side call itself: never a turn


def test_side_call_cut_off_by_the_next_prompt_never_joins_its_turn():
    # Trimmed from a raw capture (x_aacef7745b2c): the user sent a prompt while the suggestion
    # call was streaming; Claude Code aborted it, so its reply has text but no stop reason.
    asm = TurnAssembler()
    u1, a1 = user("fix the gateway"), assistant("Fixed.")
    add(asm, [u1], anthropic_reply("Fixed."))
    cut = anthropic_reply("commit this").split("event: message_delta")[0]
    first = add(asm, [u1, a1, side(SUGGEST)], cut)
    assert first is not None and first.user == "fix the gateway" and "commit this" not in first.transcript
    second = [u1, a1, user("now rename it")]
    add(asm, second, anthropic_reply("", ("Bash", {}), "tool_use"))
    done = add(asm, second + [assistant("", ("Bash", {})), tool_result("ok")], anthropic_reply("Renamed."))
    assert done is not None and done.user == "now rename it" and done.steps == 2
    assert "SUGGESTION" not in done.transcript and "commit this" not in done.transcript


def test_stale_request_logged_late_is_ignored():
    # Trimmed from a raw capture: an aborted call's request reached the log long after the main
    # line moved on; it is a prefix of the main line and must not re-render history.
    asm = TurnAssembler()
    u1, a1 = user("build it"), assistant("", ("Bash", {}))
    tr, a2 = tool_result("ok"), assistant("(no content)")
    add(asm, [u1], anthropic_reply("", ("Bash", {}), "tool_use"))
    full = [u1, a1, tr, a2, user("next question"), assistant("", ("Bash", {})), tool_result("r")]
    add(asm, full[:5], anthropic_reply("", ("Bash", {}), "tool_use"))
    turns_ready(asm)
    assert asm.add("s", "anthropic", *request_messages("anthropic", body([u1, a1, tr])),
                   parse_response(anthropic_reply("")), exchange={}) is None
    assert [x["kind"] for k, x in asm.take_ready() if k == "exchange"] == ["stale"]
    turn = add(asm, full, anthropic_reply("answer"))
    assert turn.user == "next question" and turn.steps == 2 and "build it" not in turn.transcript


def test_interrupted_turn_is_closed_by_the_next_prompt():
    # Trimmed from a raw capture: the user ran /model while a call was in flight; that call's reply was
    # never captured, Claude Code recorded "(no content)", and the next request carries the new prompt.
    asm = TurnAssembler()
    u1 = user("build the audit")
    a1 = assistant("", ("Bash", {"command": "pytest"}))
    assert add(asm, [u1], anthropic_reply("", ("Bash", {"command": "pytest"}), "tool_use")) is None
    prompt = {"role": "user", "content": [
        {"type": "text", "text": "<command-name>/model</command-name>"},
        {"type": "text", "text": "<local-command-stdout>Set model to Opus</local-command-stdout>"},
        {"type": "text", "text": "did you create the topic"}]}
    msgs = [u1, a1, tool_result("7 failed, 320 passed"), assistant("(no content)"), prompt]
    assert add(asm, msgs, anthropic_reply("Not yet.")) is None  # the interrupted turn goes to take_ready
    [old] = turns_ready(asm)
    [turn] = asm.flush_all()
    assert old.incomplete and old.user == "build the audit" and "7 failed, 320 passed" in old.transcript
    assert "did you create" not in old.transcript
    assert turn is not None and turn.user == "did you create the topic" and turn.steps == 1
    assert "7 failed" not in turn.transcript and not turn.incomplete


def test_mid_turn_text_next_to_tool_results_does_not_split_the_turn():
    asm = TurnAssembler()
    u1 = user("long job")
    a1 = assistant("", ("Bash", {}))
    add(asm, [u1], anthropic_reply("", ("Bash", {}), "tool_use"))
    mid = {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "ok"}]},
        {"type": "text", "text": "Tool loaded."}]}
    turn = add(asm, [u1, a1, mid], anthropic_reply("done"))
    assert turns_ready(asm) == [turn] and turn.steps == 2 and turn.user == "long job"


def text_blocks(role, *texts):
    return {"role": role, "content": [{"type": "text", "text": t} for t in texts]}


def test_user_keeps_only_the_typed_prompt():
    # Block layout trimmed from raw captures: reminders, a local command's caveat/echo/output, the
    # typed prompt, then a role=system message with the environment and SessionStart hook output.
    first = text_blocks(
        "user", "<system-reminder>\nCodebase and user instructions are shown below.\n</system-reminder>",
        "<local-command-caveat>The command below was run directly in Claude Code, not sent to you as a "
        "request.</local-command-caveat>",
        "<command-name>/model</command-name>\n            <command-message>model</command-message>\n"
        "            <command-args></command-args>",
        "<local-command-stdout>Set model to `Haiku 5.5`</local-command-stdout>",
        "hi what model are you")
    env = {"role": "system", "content": [
        {"type": "text", "text": "SessionStart:startup hook success: blast project blast\n\n# Environment\n"
                                 "You have been invoked in the following environment: \n" + "x" * 5000},
        {"type": "tool_addition"}]}
    asm = TurnAssembler()
    add(asm, [first, env], anthropic_reply("Haiku 5.5."))
    [turn] = asm.flush_all()
    assert turn.user == "hi what model are you"
    assert "Environment" not in turn.transcript and "SessionStart" not in turn.transcript
    assert "/model" not in turn.transcript and "Set model" not in turn.transcript
    assert turn.context_chars > 5000


def test_slash_command_keeps_its_name_and_args_not_its_body():
    cmd = text_blocks("user", "<system-reminder>ctx</system-reminder>",
                      "<command-message>loop</command-message>\n<command-name>/loop</command-name>\n"
                      "<command-args>Follow docs/prompts/fix-extractor.md</command-args>",
                      "# /loop — schedule a recurring or self-paced prompt\n\nParse the input below ...")
    asm = TurnAssembler()
    add(asm, [cmd], anthropic_reply("ok"))
    [turn] = asm.flush_all()
    assert turn.user == "/loop Follow docs/prompts/fix-extractor.md"
    assert "schedule a recurring" not in turn.transcript


def test_harness_notes_mid_turn_are_context_and_mid_turn_messages_are_unwrapped():
    asm = TurnAssembler()
    u1, a1 = user("long job"), assistant("", ("Bash", {}))
    add(asm, [u1], anthropic_reply("", ("Bash", {}), "tool_use"))
    nudge = text_blocks("system", "The user hasn't heard from you in a while — say what you're doing.")
    mid = {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "ok"}]},
        {"type": "text", "text": "Tool loaded."},
        {"type": "text", "text": "The user sent a new message while you were working:\nalso update the docs"}]}
    turn = add(asm, [u1, a1, mid, nudge], anthropic_reply("done"))
    assert turn.user == "long job"
    assert "USER: also update the docs" in turn.transcript
    assert "hasn't heard" not in turn.transcript and "Tool loaded" not in turn.transcript
    assert "while you were working" not in turn.transcript


def test_idle_turns_are_flushed_as_incomplete():
    asm = TurnAssembler()
    msgs, has_tools = request_messages("anthropic", body([user("long job")]))
    asm.add("s", "anthropic", msgs, has_tools, parse_response(anthropic_reply("", ("Bash", {}), "tool_use")), at=100.0)
    assert asm.flush_idle(60, now=150.0) == []
    [turn] = asm.flush_idle(60, now=161.0)
    assert turn.incomplete and turn.user == "long job"
    assert asm.flush_all() == []


# -- proxy -------------------------------------------------------------------------------------

class FakeAPI(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.seen = []
        super().__init__(("127.0.0.1", 0), _FakeAPIHandler)
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


REPLY = anthropic_reply("Port 8443 is taken by nginx; use 9443.")


class _FakeAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"null")
        self.server.seen.append({"path": self.path, "body": req,
                                 "headers": {k.lower(): v for k, v in self.headers.items()}})
        if self.path.startswith("/v1/messages/count_tokens"):
            data = json.dumps({"input_tokens": 12}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif req.get("model") == "bad":
            data = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "nope"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:  # stream with no length: body ends with the connection
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            raw = REPLY.encode()
            for i in range(0, len(raw), 50):
                self.wfile.write(raw[i:i + 50])
                self.wfile.flush()


def post(url, payload, headers=None):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "x-api-key": "sk-test",
                                          **(headers or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.fixture
def api():
    srv = FakeAPI()
    yield srv
    srv.shutdown()
    srv.server_close()


def test_proxy_passes_bytes_through_and_publishes_turns(tmp_path, api):
    bus = LocalBus(tmp_path)
    log = tmp_path / "capture.jsonl"
    ex = Extractor(bus, session_id="s1", project="blast", cwd="/w", agent="claude", log_path=log)
    proxy = start_proxy(ex, api.url)
    try:
        status, data = post(proxy.url + "/v1/messages?beta=true", body([user("why does the gateway fail?")]))
        assert status == 200 and data == REPLY.encode()  # byte-for-byte, stream reassembled

        status, data = post(proxy.url + "/v1/messages/count_tokens", body([user("x")]))
        assert status == 200 and json.loads(data) == {"input_tokens": 12}

        status, data = post(proxy.url + "/v1/messages", {**body([user("y")]), "model": "bad"})
        assert status == 400 and json.loads(data)["error"]["message"] == "nope"
    finally:
        proxy.shutdown()
        proxy.server_close()

    fwd = api.seen[0]
    assert fwd["path"] == "/v1/messages?beta=true"
    assert fwd["headers"]["x-api-key"] == "sk-test" and fwd["headers"]["accept-encoding"] == "identity"

    # The one-call turn is held (it could be a side call) until a later request or close(); the
    # failed request left a step open, which close() flushes as incomplete.
    assert ex.close() == 2
    events, _ = bus.read("extract")
    types = [e.type for e in events]
    assert types.count("exchange.captured") == 2  # count_tokens is not a model call
    turns = [e.data for e in events if e.type == "turn.extracted"]
    assert len(turns) == 2 and turns[1]["incomplete"]
    t = turns[0]
    assert t["session_id"] == "s1" and t["project"] == "blast" and t["agent"] == "claude" and t["cwd"] == "/w"
    assert t["user"] == "why does the gateway fail?" and "use 9443" in t["transcript"]
    errors = [e.data for e in bus.read("extract")[0] if e.type == "exchange.captured" and e.data["status"] == 400]
    assert errors and errors[0]["error"] == "nope"

    # The --log file holds one line per model call (count_tokens is not one), and replays to the same turns.
    recs = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["event"] for r in recs] == ["exchange", "exchange"] and recs[0]["data"]["status"] == 200
    replayed = Extractor(LocalBus(tmp_path / "replay"), session_id="s1").replay(log)
    assert replayed == 2  # the good turn, plus the failed request's open step flushed at the end


@pytest.mark.skipif(shutil.which("openssl") is None, reason="forward mode makes its CA with openssl")
def test_forward_proxy_intercepts_upstream_host_and_tunnels_the_rest(tmp_path, api):
    bus = LocalBus(tmp_path)
    ex = Extractor(bus, session_id="s1", agent="claude")
    proxy = start_proxy(ex, api.url)
    ca = proxy.enable_forward(tmp_path / "certs")
    host, port = proxy.server_address[:2]
    api_port = api.server_address[1]
    payload = json.dumps(body([user("why does the gateway fail?")]))
    try:
        # CONNECT to the upstream host: TLS from the per-run CA, then captured like a base-URL call.
        conn = http.client.HTTPSConnection(host, port, timeout=10,
                                           context=ssl.create_default_context(cafile=str(ca)))
        conn.set_tunnel("127.0.0.1", api_port)
        conn.request("POST", "/v1/messages?beta=true", payload,
                     {"Content-Type": "application/json", "x-api-key": "sk-test"})
        r = conn.getresponse()
        assert r.status == 200 and r.read() == REPLY.encode()
        conn.close()

        # CONNECT to any other host is a blind tunnel: bytes pass, nothing is captured.
        conn = http.client.HTTPConnection(host, port, timeout=10)
        conn.set_tunnel("localhost", api_port)
        conn.request("POST", "/v1/messages/count_tokens", payload, {"Content-Type": "application/json"})
        r = conn.getresponse()
        assert r.status == 200 and json.loads(r.read()) == {"input_tokens": 12}
        conn.close()
    finally:
        proxy.shutdown()
        proxy.server_close()

    assert [s["path"] for s in api.seen] == ["/v1/messages?beta=true", "/v1/messages/count_tokens"]
    assert ex.close() == 1
    events, _ = bus.read("extract")
    assert [e.data["path"] for e in events if e.type == "exchange.captured"] == ["/v1/messages?beta=true"]


def test_proxy_reports_unreachable_upstream(tmp_path):
    ex = Extractor(LocalBus(tmp_path))
    proxy = start_proxy(ex, "http://127.0.0.1:9")  # discard port: nothing listens
    try:
        status, data = post(proxy.url + "/v1/messages", body([user("x")]))
    finally:
        proxy.shutdown()
        proxy.server_close()
    assert status == 502 and json.loads(data)["error"]["type"] == "proxy_error"


def test_proxy_survives_upstream_cutting_a_chunked_stream(tmp_path, caplog):
    srv = socket.create_server(("127.0.0.1", 0))

    def serve():  # one reply: headers and one chunk, then the connection drops mid-stream
        conn, _ = srv.accept()
        req = b""
        while b"\r\n\r\n" not in req:
            req += conn.recv(65536)
        head, _, rest = req.partition(b"\r\n\r\n")
        length = int(next(l.split(b":")[1] for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")))
        while len(rest) < length:  # read the whole body, so closing sends FIN rather than RST
            rest += conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                     b"5\r\nhello\r\n")
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    ex = Extractor(LocalBus(tmp_path), session_id="s1")
    proxy = start_proxy(ex, "http://127.0.0.1:%d" % srv.getsockname()[1])
    try:
        with pytest.raises((http.client.IncompleteRead, urllib.error.URLError, ConnectionError)):
            post(proxy.url + "/v1/messages", body([user("x")]))
    finally:
        proxy.shutdown()
        proxy.server_close()
        srv.close()
    deadline = time.time() + 5  # the proxy logs on its handler thread, after the client already saw the cut
    while time.time() < deadline and not any("upstream stream broke" in r.getMessage() for r in caplog.records):
        time.sleep(0.02)
    assert any("upstream stream broke" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_replay_of_logger_proxy_logs(tmp_path):
    log = tmp_path / "session_1.jsonl"
    u1 = user("Remember: always run tests with -x")
    recs = [
        {"event": "agent_request", "session_id": "session_1", "data": body([u1])},
        {"event": "agent_response", "session_id": "session_1", "data": {"text": "", "raw_sse": json.dumps({"input_tokens": 9})}},
        {"event": "agent_request", "session_id": "session_1", "data": body([u1])},
        {"event": "agent_response", "session_id": "session_1", "data": {"text": "Noted.", "raw_sse": anthropic_reply("Noted.")}},
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in recs) + "not json\n")
    bus = LocalBus(tmp_path)
    assert Extractor(bus).replay(log) == 1
    [t] = [e.data for e in bus.read("extract")[0] if e.type == "turn.extracted"]
    assert t["session_id"] == "session_1" and t["transcript"].count("always run tests") == 1


def test_cli_bus_and_replay(tmp_path, capsys, monkeypatch):
    from blast.cli import main
    monkeypatch.delenv("BLAST_BUS_URL", raising=False)
    home = str(tmp_path / "home")
    assert main(["--home", home, "bus", "publish", "notes", "note.added", '{"text": "hi"}', "--source", "me"]) == 0
    capsys.readouterr()
    assert main(["--home", home, "bus", "tail", "notes", "--json"]) == 0
    [line] = capsys.readouterr().out.splitlines()
    ev = json.loads(line)
    assert ev["type"] == "note.added" and ev["data"] == {"text": "hi"} and ev["source"] == "me"

    log = tmp_path / "s.jsonl"
    log.write_text(json.dumps({"event": "agent_request", "session_id": "s", "data": body([user("q")])}) + "\n" +
                   json.dumps({"event": "agent_response", "session_id": "s",
                               "data": {"raw_sse": anthropic_reply("a")}}) + "\n")
    assert main(["--home", home, "learn", "replay", str(log)]) == 0
    assert "1 turn(s)" in capsys.readouterr().out
    assert main(["--home", home, "bus", "ls"]) == 0
    out = capsys.readouterr().out
    assert "extract" in out and "notes" in out


def test_session_events_join_the_turns_of_the_run(tmp_path, api):
    # The wrapper's session.started/ended carry its own id; Claude Code sends its session id in a
    # header, and turns carry that one. run_id joins them; session.ended lists the agent's ids.
    bus = LocalBus(tmp_path)
    ex = Extractor(bus, session_id="session_1_abcd", project="blast")
    ex.session_started(proxy="p")
    proxy = start_proxy(ex, api.url)
    try:
        post(proxy.url + "/v1/messages?beta=true", body([user("why does the gateway fail?")]),
             headers={"X-Claude-Code-Session-Id": "cc-uuid-1"})
    finally:
        proxy.shutdown()
        proxy.server_close()
    ex.close()
    ex.session_ended(returncode=0)
    events, _ = bus.read("extract")
    started, ended = events[0].data, events[-1].data
    [turn] = [e.data for e in events if e.type == "turn.extracted"]
    [exch] = [e.data for e in events if e.type == "exchange.captured"]
    assert turn["session_id"] == "cc-uuid-1" and exch["session_id"] == "cc-uuid-1"
    assert started["run_id"] == ended["run_id"] == turn["run_id"] == exch["run_id"] == "session_1_abcd"
    assert ended["agent_session_ids"] == ["cc-uuid-1"]


def test_session_event_log_copies_published_events(tmp_path):
    bus = LocalBus(tmp_path)
    event_log = tmp_path / "sessions" / "s1" / "events.jsonl"
    ex = Extractor(bus, session_id="s1", event_log_path=event_log)

    ex.session_started(agent="claude")
    ex.session_ended(returncode=0)

    bus_events, _ = bus.read("extract")
    sidecar_events = [json.loads(line) for line in event_log.read_text().splitlines()]
    assert sidecar_events == [event.to_dict() for event in bus_events]


def test_inherited_upstream_uses_the_agents_base_url_when_set():
    from blast.extract.proxy import ANTHROPIC_URL, _inherited_upstream
    pick = lambda value, suffix="": _inherited_upstream(
        {"X_URL": value} if value else {}, "X_URL", ANTHROPIC_URL, suffix)
    assert pick("http://localhost:6655/") == "http://localhost:6655"
    assert pick("http://[::1]:6655") == "http://[::1]:6655"
    assert pick("https://gw.example/") == "https://gw.example"
    assert pick("http://localhost:6655/v1", "/v1") == "http://localhost:6655"  # the agent re-adds /v1
    assert pick("") == ANTHROPIC_URL


def test_wrap_chains_through_the_base_url_but_not_in_forward_mode(tmp_path, monkeypatch):
    from blast.extract import proxy as px
    seen = []
    monkeypatch.setattr(px, "start_proxy", lambda ex, up, port=0: seen.append(up) or (_ for _ in ()).throw(RuntimeError))
    env = {"ANTHROPIC_BASE_URL": "http://localhost:6655"}
    for kwargs in ({}, {"forward_dir": tmp_path}, {"upstream": "https://u.example"}):
        with pytest.raises(RuntimeError):
            px.wrap(["claude"], None, env=env, **kwargs)
    assert seen == ["http://localhost:6655", px.ANTHROPIC_URL, "https://u.example"]
