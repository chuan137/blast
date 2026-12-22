"""Paired synthetic sessions: each is rendered once as the proxy sees it (model requests and replies)
and once as native collection sees it, then turns and tokens by model are compared. The pairs are
written by hand, so this shows the readers agree on equivalent input, not that Claude Code emits it."""
import json
from collections import Counter

import pytest

from blast.agents import usage as ledger
from blast.bus import LocalBus
from blast.extract import Extractor
from blast.extract.native import ClaudeStream, ClaudeTranscript, Identity
from fakes import body, sse, user

MAIN_MODEL, SUB_MODEL = "claude-synthetic-main", "claude-synthetic-sub"
QUEUED = "The user sent a new message while you were working:\n{}\n\nThis is how Claude Code delivers it."


def say(text):
    return {"type": "text", "text": text}


def use(call_id, name, **args):
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def reply(mid, *content, stop="tool_use", sub=None):
    return ("reply", sub, mid, list(content), stop)


def result(call_id, text, error=False, sub=None, queued=None):
    return ("result", sub, call_id, text, error, queued)


BASH = [reply("m1", say("looking"), use("c1", "Bash", command="make")), result("c1", "boom", error=True),
        reply("m2", use("c2", "Bash", command="make fixed")), result("c2", "ok"),
        reply("m3", say("all done"), stop="end_turn")]

SESSIONS = {
    "tool failure": BASH,
    "subagent": [
        reply("m1", use("a1", "Agent", prompt="check the thing")),
        ("task", "a1", "check the thing"),
        reply("m2", use("c1", "Bash", command="ls"), sub="a1"), result("c1", "files", sub="a1"),
        reply("m3", say("sub done"), stop="end_turn", sub="a1"),
        result("a1", "subagent report"),
        reply("m4", say("all done"), stop="end_turn")],
    "queued prompt": [
        reply("m1", use("c1", "Bash", command="make")), result("c1", "ok", queued="also run the linter"),
        reply("m2", say("both done"), stop="end_turn")],
    "resume": [("history", "old request", "old answer")] + BASH,
    "interrupted": BASH[:3],
    "retried request": BASH + [("again",)],
}


def legacy(home, ops, prompt="fix it"):
    """The capture proxy: one request per reply, each resending its conversation."""
    ex = Extractor(LocalBus(home), session_id="s-1", agent="claude")
    history, waiting, sent = {None: [user(prompt)]}, {}, None
    for op in ops:
        if op[0] == "history":
            history[None] = [user(op[1]), {"role": "assistant", "content": [say(op[2])]}, user(prompt)]
        elif op[0] == "task":
            history[op[1]] = [user(op[2])]
        elif op[0] == "result":
            _, sub, call_id, text, error, queued = op
            block = {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": error}
            waiting.setdefault(sub, []).extend([block] + ([say(QUEUED.format(queued))] if queued else []))
        elif op[0] == "reply":
            _, sub, mid, content, stop = op
            if sub in waiting:
                history[sub].append({"role": "user", "content": waiting.pop(sub)})
            request = json.dumps(body([dict(m) for m in history[sub]])).encode()
            sent = dict(method="POST", path="/v1/messages", status=200, request=request,
                        response=reply_sse(mid, content, stop, sub).encode(), agent_id=sub or "")
            ex.capture(**sent)
            history[sub].append({"role": "assistant", "content": content})
        elif op[0] == "again":
            ex.capture(**sent)
    ex.close()


def counts(output):
    return {"input_tokens": 10, "output_tokens": output, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2}


def reply_sse(mid, content, stop, sub):
    events = [{"type": "message_start", "message": {"id": mid, "model": SUB_MODEL if sub else MAIN_MODEL,
                                                    "usage": counts(1)}}]
    for i, block in enumerate(content):
        if block["type"] == "text":
            start, delta = say(""), {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events += [{"type": "content_block_start", "index": i, "content_block": start},
                   {"type": "content_block_delta", "index": i, "delta": delta},
                   {"type": "content_block_stop", "index": i}]
    return sse(*events, {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 20}},
               {"type": "message_stop"})


def records(ops, prompt="fix it", transcript=False):
    """The same session as Claude Code writes it: on its stream, or in its transcript."""
    out = [{"type": "user", "uuid": "p", "message": {"content": prompt}}] if transcript else []
    for n, op in enumerate(ops):
        if op[0] == "reply":
            _, sub, mid, content, stop = op
            message = {"id": mid, "model": SUB_MODEL if sub else MAIN_MODEL, "content": content,
                       "stop_reason": stop if transcript else None, "usage": counts(20 if transcript else 1)}
            out.append({"type": "assistant", "uuid": f"u{n}", "parent_tool_use_id": sub, "message": message})
            if not transcript:  # --include-partial-messages reports the final output count
                for raw in ({"type": "message_start", "message": {**message, "content": []}},
                            {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 20}}):
                    out.append({"type": "stream_event", "parent_tool_use_id": sub, "event": raw})
        elif op[0] == "task":
            out.append({"type": "user", "uuid": f"u{n}", "parent_tool_use_id": op[1], "message": {"content": op[2]}})
        elif op[0] == "result":
            _, sub, call_id, text, error, queued = op
            out.append({"type": "user", "uuid": f"u{n}", "parent_tool_use_id": sub, "message": {"content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": error}]}})
            if queued:  # only an interactive session has these: a scheduled run's stdin is closed
                out.append({"type": "attachment", "uuid": f"q{n}",
                            "attachment": {"type": "queued_command", "prompt": queued}})
        elif op[0] == "again":
            out += out[-1:]
    if not transcript and ops[-1][0] == "reply" and ops[-1][4] == "end_turn" or ops[-1][0] == "again":
        out.append({"type": "result", "subtype": "success"})
    return out


def native(home, ops, transcript=False, prompt="fix it"):
    identity = Identity(run_id="s-1")
    adapter = ClaudeTranscript(identity) if transcript else ClaudeStream(identity, prompt=prompt)
    for event in records(ops, prompt=prompt, transcript=transcript):
        key = "sessionId" if transcript else "session_id"
        if transcript:
            sub = event.pop("parent_tool_use_id", None)
            event.update(isSidechain=bool(sub), agentId=sub)
        adapter.feed(json.dumps({**event, key: "s-1"}))
    ledger.publish(LocalBus(home), adapter.usage())
    return adapter.turns()


def tokens(home):
    """{model: tokens by kind}, as cost is computed: each reply once."""
    total = {}
    for r in ledger.once(ledger.session_records(home, "s-1"))[0]:
        total.setdefault(r["model"], Counter()).update({k: v or 0 for k, v in r["tokens"].items()})
    return total


def compare(tmp_path, name):
    ops, transcript = SESSIONS[name], name == "queued prompt"
    legacy(tmp_path / "proxy", ops)
    old = [e.data for e in LocalBus(tmp_path / "proxy").read("extract", types=["turn.extracted"])[0]
           if e.data["extractor"] == "textstream"]  # the copy the pipeline reads
    new = native(tmp_path / "native", ops, transcript)
    a, b = Counter(t["user"] for t in old), Counter(t["user"] for t in new)
    return old, new, {"proxy": sum(a.values()), "native": sum(b.values()), "missing": sum((a - b).values()),
                      "extra": sum((b - a).values()), "duplicate": sum(n - 1 for n in b.values())}


# name: turns (proxy, native)
EXPECTED = {"tool failure": (1, 1), "subagent": (2, 2), "queued prompt": (2, 2), "resume": (1, 1),
            "interrupted": (1, 1), "retried request": (1, 1)}


@pytest.mark.parametrize("name", SESSIONS)
def test_paired_session(tmp_path, name):
    old, new, turns = compare(tmp_path, name)
    n_old, n_new = EXPECTED[name]
    assert turns == {"proxy": n_old, "native": n_new, "missing": 0, "extra": 0, "duplicate": 0}
    key = lambda t: t["user"]
    for x, y in zip(sorted(old, key=key), sorted(new, key=key)):
        assert (x["tools"], x["tool_errors"], x["incomplete"], x["parent_task"]) == (
            y["tools"], y["tool_errors"], y["incomplete"], y["parent_task"])
    used = tokens(tmp_path / "native")
    assert used == tokens(tmp_path / "proxy") and used[MAIN_MODEL]["out"]


ASSIGNMENT = ('<system-reminder>env</system-reminder>\n<assignment task="t9" item="impl">\nSynthetic brief.\n</assignment>\n'
              '<input_prompt>Fix the redis port to 6380.</input_prompt>')


def test_assignment_prompt_is_the_user_text_in_proxy_textstream_and_native(tmp_path):
    """A scheduled agent's task is the input prompt of its assignment, in every source that reads the run."""
    legacy(tmp_path / "proxy", BASH, prompt=ASSIGNMENT)
    bus = LocalBus(tmp_path / "proxy").read("extract", types=["turn.extracted"])[0]
    by_extractor = {x: [e.data["user"] for e in bus if e.data["extractor"] == x] for x in ("turns", "textstream")}
    stream = [t["user"] for t in native(tmp_path / "native", BASH, prompt=ASSIGNMENT)]
    transcript = [t["user"] for t in native(tmp_path / "transcript", BASH, transcript=True, prompt=ASSIGNMENT)]
    expected = ["Fix the redis port to 6380."]
    assert by_extractor == {"turns": expected, "textstream": expected}
    assert stream == expected and transcript == expected
