"""Native collection (blast.extract.native / interactive) on synthetic events only."""
import json
from datetime import datetime, timezone

import pytest

from blast import cli
from blast.bus import LocalBus
from blast.extract import interactive
from blast.extract.native import ClaudeStream, ClaudeTranscript, CodexStream, Identity
from blast.pipeline.runner import Pipeline

SECRET = "password=SYNTHETIC-123456"
IDENT = Identity(run_id="run-1", project="p", cwd="/synthetic", task="t1", item="i1")
CONTRACT = {"turn_id", "session_id", "run_id", "agent", "project", "cwd", "task", "item", "ended", "user",
            "transcript", "tools", "tool_errors", "incomplete", "parent_task"}


def reply(uid, mid, *content, stop=None, parent=None, output=5):
    return {"type": "assistant", "uuid": uid, "session_id": "s-1", "parent_tool_use_id": parent,
            "message": {"id": mid, "model": "claude-synthetic", "stop_reason": stop, "content": list(content),
                        "usage": {"input_tokens": 10, "output_tokens": output, "cache_read_input_tokens": 3,
                                  "cache_creation_input_tokens": 2}}}


def say(text):
    return {"type": "text", "text": text}


def use(call_id, name, **args):
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def result(uid, call_id, content, error=False, parent=None):
    return {"type": "user", "uuid": uid, "session_id": "s-1", "parent_tool_use_id": parent,
            "message": {"content": [{"type": "tool_result", "tool_use_id": call_id, "content": content,
                                     "is_error": error}]}}


STREAM = [
    {"type": "system", "subtype": "init", "session_id": "s-1"},
    reply("u1", "m1", say("looking")),
    reply("u2", "m1", use("c1", "Bash", command=f"make {SECRET}")),
    result("u3", "c1", f"boom {SECRET}", error=True),
    reply("u4", "m2", use("c2", "Bash", command="make fixed")),
    result("u5", "c2", "ok"),
    reply("u6", "m3", use("a1", "Agent", prompt="check the thing")),
    {"type": "user", "uuid": "u7", "session_id": "s-1", "parent_tool_use_id": "a1",
     "message": {"content": "check the thing"}},
    reply("u8", "m4", say("sub done"), parent="a1"),
    result("u9", "a1", "subagent report"),
    reply("u10", "m5", say("all done"), stop="end_turn", output=9),
    {"type": "result", "subtype": "success", "session_id": "s-1"},
]


def stream(events, **kw):
    adapter = ClaudeStream(IDENT, prompt=f"fix it, {SECRET}", clock=lambda: 100.0, **kw)
    for event in events:
        adapter.feed(json.dumps(event))
    return adapter


def test_claude_stream_contract_redaction_subagent_and_recovery():
    adapter = stream(STREAM)
    main, sub = adapter.turns()
    assert CONTRACT <= set(main)
    assert (main["session_id"], main["run_id"], main["task"], main["item"], main["ended"]) == (
        "s-1", "run-1", "t1", "i1", None)  # stream records carry no time: no clock reading stands in for it
    assert main["tools"] == {"Bash": 2, "Agent": 1} and main["tool_errors"] == 1
    assert not main["incomplete"] and not main["parent_task"]
    assert "[CALL FAILED] Bash: make" in main["transcript"]
    assert "recovered by: Bash: make fixed" in main["transcript"]
    assert "subagent report" in main["transcript"]
    assert (sub["user"], sub["parent_task"], sub["source"], sub["incomplete"]) == (
        "check the thing", True, "subagent", False)
    assert "SYNTHETIC-123456" not in json.dumps([adapter.turns(), adapter.usage()])


def test_claude_stream_replay_is_idempotent_and_usage_is_per_message():
    once, twice = stream(STREAM), stream(STREAM + STREAM[1:])
    assert once.turns() == twice.turns()
    usage = {u["event_id"]: u for u in twice.usage()}
    assert list(usage) == ["m1", "m2", "m3", "m4", "m5"]
    assert usage["m5"]["output_tokens"] == 9 and not usage["m5"]["estimated"] and usage["m1"]["estimated"]
    assert usage["m1"]["cache_creation_input_tokens"] == 2 and usage["m1"]["missing"] == []


def test_claude_stream_interrupted_and_malformed():
    adapter = stream(STREAM[:3])
    adapter.feed("{half")
    adapter.feed("[1]")
    adapter.feed(json.dumps({"type": "assistant", "message": "not a message"}))
    (turn,) = adapter.turns()
    assert turn["incomplete"] and turn["tools"] == {"Bash": 1} and adapter.skipped == 3
    assert stream(STREAM).turns(lossy=True)[0]["incomplete"]


def test_subagent_without_an_echoed_task_takes_it_from_the_call():
    events = [e for e in STREAM if e.get("uuid") != "u7"]
    sub = stream(events).turns()[1]
    assert sub["user"] == "check the thing" and sub["parent_task"]


def codex(lines, **kw):
    adapter = CodexStream(Identity(run_id="run-2", agent="codex"), prompt="review", **kw)
    for event in lines:
        adapter.feed(json.dumps(event))
    return adapter


def done(total_in, cached, out):
    return {"type": "turn.completed",
            "usage": {"input_tokens": total_in, "cached_input_tokens": cached, "output_tokens": out}}


def command(item_id, cmd, code, output, kind="item.completed"):
    return {"type": kind, "item": {"id": item_id, "type": "command_execution", "command": cmd, "exit_code": code,
                                   "aggregated_output": output}}


CODEX = [
    {"type": "thread.started", "thread_id": "th-1"},
    {"type": "turn.started"},
    command("item_0", "pytest", None, "", kind="item.started"),
    command("item_0", "pytest", 1, f"failed {SECRET}"),
    command("item_1", "pytest -q", 0, "ok"),
    {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "verdict"}},
    done(100, 40, 7),
]


def test_codex_turn_failure_context_and_delta_usage():
    adapter = codex(CODEX + [{"type": "turn.started"}, done(150, 60, 10), done(150, 60, 10)])
    first, second = adapter.turns()
    assert (first["user"], first["session_id"], first["tools"], first["tool_errors"]) == (
        "review", "th-1", {"shell": 2}, 1)
    assert "recovered by: shell: pytest -q" in first["transcript"] and "verdict" in first["transcript"]
    assert "SYNTHETIC-123456" not in first["transcript"]
    assert not first["incomplete"] and second["user"] == "" and first["turn_id"] != second["turn_id"]
    assert [(u["input_tokens"], u["cache_read_input_tokens"], u["output_tokens"], u["estimated"])
            for u in adapter.usage()] == [(60, 40, 7, False), (30, 20, 3, False)]
    assert adapter.usage()[0]["missing"] == ["cache_creation_input_tokens"]


def test_codex_resume_uses_the_baseline_or_says_it_is_estimated():
    base = {"input_tokens": 80, "cached_input_tokens": 30, "output_tokens": 5}
    (known,) = codex(CODEX, resumed=True, baseline=base).usage()
    assert (known["input_tokens"], known["output_tokens"], known["estimated"]) == (10, 2, False)
    assert codex(CODEX, resumed=True).usage()[0]["estimated"]


def test_codex_interrupted_and_failed():
    (turn,) = codex(CODEX[:3]).turns()
    assert turn["incomplete"] and turn["tools"] == {"shell": 1}
    (turn,) = codex(CODEX[:2] + [{"type": "turn.failed", "error": {"message": "no capacity"}}]).turns()
    assert turn["incomplete"] and "[API ERROR] no capacity" in turn["transcript"]


def test_codex_usage_keeps_every_delta():
    totals = [(100, 40, 7), (100, 50, 7), (20, 0, 1), (100, 40, 7)]  # cache only, restart, a value seen before
    usage = codex(CODEX[:2] + [done(*t) for t in totals]).usage()
    assert [(u["input_tokens"], u["cache_read_input_tokens"], u["output_tokens"]) for u in usage] == [
        (60, 40, 7), (0, 10, 0), (20, 0, 1), (40, 40, 6)]


# -- interactive ----------------------------------------------------------------------

def typed(uid, text, **kw):
    return {"type": "user", "uuid": uid, "sessionId": "s-1", "timestamp": "2026-01-02T03:04:05Z",
            "message": {"content": text}, **kw}


def answer(uid, text, stop="end_turn", **kw):
    return {"type": "assistant", "uuid": uid, "sessionId": "s-1", "timestamp": "2026-01-02T03:04:06Z",
            "message": {"id": "m-" + uid, "stop_reason": stop, "content": [say(text)]}, **kw}


@pytest.fixture
def session(tmp_path):
    root = tmp_path / "claude" / "projects" / "-synthetic"
    root.mkdir(parents=True)
    path = root / "s-1.jsonl"
    bus = LocalBus(tmp_path / "home")
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}

    def write(*records, tail="", mode="a"):
        with open(path, mode) as f:
            f.write("".join(json.dumps(r) + "\n" for r in records) + tail)

    def run(event="Stop", **hook):
        hook = {"session_id": "s-1", "transcript_path": str(path), "hook_event_name": event, **hook}
        return interactive.collect(hook, bus=bus, state_dir=tmp_path / "state", env=env)

    def published():
        return [e.data for e in bus.read("extract")[0]]

    return path, write, run, published


def test_interactive_publishes_finished_turns_once_across_resume(session, tmp_path):
    path, write, run, published = session
    write(typed("p1", f"first {SECRET}"), answer("a1", "one"))
    assert run() == 0  # a Stop hook may still continue the turn
    write(answer("a2", "one, continued"), typed("p2", "second"), tail='{"type": "assis')
    assert run() == 1
    assert run() == 0
    (first,) = published()
    assert first["user"] == "first [REDACTED]" and "one, continued" in first["transcript"]
    assert not first["incomplete"] and first["ended"] and first["extractor"] == "native"
    assert "SYNTHETIC" not in (tmp_path / "state" / "s-1.json").read_text()

    write(tail='tant", "uuid": "a3", "sessionId": "s-1", "message": {"content": []}}\n')
    write({"type": "system", "subtype": "new-kind"}, ["not a record"], answer("a4", "two", stop=None))
    assert run("SessionEnd") == 1
    write(typed("p3", "after resume"), answer("a5", "three"))
    assert run("SessionEnd") == 1
    assert [t["user"] for t in published()] == ["first [REDACTED]", "second", "after resume"]
    assert [t["incomplete"] for t in published()] == [False, True, False]


def test_interactive_rotation_does_not_republish(session):
    path, write, run, published = session
    write(typed("p1", "one"), answer("a1", "x"))
    assert run("SessionEnd") == 1
    path.rename(path.with_suffix(".old"))
    write(typed("p1", "one"), answer("a1", "x"), typed("p2", "two"), answer("a2", "y"), mode="w")
    assert run("SessionEnd") == 1
    assert [t["user"] for t in published()] == ["one", "two"]


def test_interactive_subagent_files_and_tool_failure(session):
    path, write, run, published = session
    write(typed("p1", "go"), answer("a1", "ok"))
    sub = path.with_suffix("") / "subagents" / "agent-x.jsonl"
    sub.parent.mkdir(parents=True)
    child = {"isSidechain": True, "agentId": "x"}
    sub.write_text("".join(json.dumps(r) + "\n" for r in [
        typed("q1", "sub task", **child),
        {**answer("b1", "", stop="tool_use", **child),
         "message": {"id": "m", "content": [use("c9", "Read", file_path="/synthetic/x")]}},
        typed("q2", [{"type": "tool_result", "tool_use_id": "c9", "content": "missing", "is_error": True}], **child),
        answer("b2", "reported", **child)]))
    assert run("SessionEnd") == 2
    got = published()[1]
    assert (got["parent_task"], got["source"], got["tool_errors"]) == (True, "subagent", 1)
    assert "[CALL FAILED] Read: /synthetic/x" in got["transcript"]


def test_interactive_reads_only_the_approved_session(session, tmp_path):
    path, write, run, published = session
    write(typed("p1", "one"), answer("a1", "x"))
    outside = tmp_path / "s-1.jsonl"
    outside.write_text(path.read_text())
    other = path.with_name("s-2.jsonl")
    other.write_text(path.read_text())
    link = tmp_path / "claude" / "projects" / "-link" / "s-1.jsonl"
    link.parent.mkdir()
    link.symlink_to(outside)
    for bad in (outside, other, link):
        assert run("SessionEnd", transcript_path=str(bad)) == 0
    assert run("SessionEnd", session_id="../s-1") == 0
    assert published() == []


def test_interactive_never_reads_another_sessions_subagents(session):
    path, write, run, published = session
    write(typed("p1", "mine"), answer("a1", "x"))
    records = "".join(json.dumps(r) + "\n" for r in [
        typed("q1", "theirs", isSidechain=True), answer("b1", "y", isSidechain=True)])
    theirs = path.with_name("s-2") / "subagents"
    theirs.mkdir(parents=True)
    (theirs / "agent-y.jsonl").write_text(records)
    mine = path.with_suffix("") / "subagents"
    mine.mkdir(parents=True)
    (mine / "agent-file.jsonl").symlink_to(theirs / "agent-y.jsonl")
    assert run("SessionEnd") == 1
    (mine / "agent-file.jsonl").unlink()
    mine.rmdir()
    mine.symlink_to(theirs, target_is_directory=True)
    assert run("SessionEnd") == 0
    assert [t["user"] for t in published()] == ["mine"]


@pytest.mark.parametrize("arrived", [True, False])
def test_interactive_retry_after_dying_around_publish(session, monkeypatch, arrived):
    path, write, run, published = session
    write(typed("p1", "one"), answer("a1", "x"), typed("p2", "two"), answer("a2", "y"))
    publish = LocalBus.publish

    class Died(BaseException):
        pass

    def dies(self, channel, type, data=None, source=None):
        if data["user"] != "two":
            return publish(self, channel, type, data, source=source)
        if arrived:
            publish(self, channel, type, data, source=source)
        raise Died

    monkeypatch.setattr(LocalBus, "publish", dies)
    with pytest.raises(Died):
        run("SessionEnd")
    monkeypatch.setattr(LocalBus, "publish", publish)
    assert run("SessionEnd") == (0 if arrived else 1)
    assert [t["user"] for t in published()] == ["one", "two"]


def test_interactive_rotation_of_a_long_session_does_not_republish(session, tmp_path):
    path, write, run, published = session
    records = [r for i in range(5100) for r in (typed(f"p{i}", f"turn {i}"), answer(f"a{i}", "x"))]
    write(*records)

    # Seed the history beyond the former 5,000-ID limit. Let the collector checkpoint
    # the last turn itself so a truncated history would republish turns on rotation.
    reader = ClaudeTranscript(Identity(run_id="s-1"))
    for record in records:
        reader.feed(json.dumps(record))
    ids = [turn["turn_id"] for turn in reader.turns()]
    assert len(set(ids)) == 5100
    with interactive._state(tmp_path / "state", "s-1") as state:
        interactive._save(state, {"published": ids[:-1]})
    assert run("SessionEnd") == 1
    assert [turn["turn_id"] for turn in published()] == ids[-1:]
    path.rename(path.with_suffix(".old"))
    write(*records, mode="w")
    assert run("SessionEnd") == 0


def test_interactive_honours_no_capture(tmp_path):
    hook = {"session_id": "s-1", "transcript_path": "/nowhere", "hook_event_name": "SessionEnd"}
    assert interactive.collect(hook, bus=LocalBus(tmp_path), state_dir=tmp_path / "state",
                               env={"BLAST_NO_CAPTURE": "1"}) == 0
    assert not (tmp_path / "state").exists()


def test_transcript_replay_keeps_turn_ids():
    records = [typed("p1", "one"), answer("a1", "x")]
    ids = []
    for run_id in ("s-1", "forked"):
        adapter = ClaudeTranscript(Identity(run_id=run_id))
        for r in records:
            adapter.feed(json.dumps(r))
        ids.append(adapter.turns()[0]["turn_id"])
    assert ids[0] == ids[1]


def test_hook_capture_command(tmp_path, monkeypatch, capsys):
    import io

    config = tmp_path / "claude"
    path = config / "projects" / "x" / "s-1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(typed("p1", "one")) + "\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    for name in ("BLAST_NO_CAPTURE", "BLAST_BUS_URL", "BLAST_PROJECT", "BLAST_GATEWAY_SOCKET",
                 "BLAST_GATEWAY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "s-1", "transcript_path": str(path), "hook_event_name": "SessionEnd"})))
    home = tmp_path / "home"
    assert cli.main(["--home", str(home), "hook", "capture"]) == 0
    assert capsys.readouterr().out == ""
    assert [e.data["user"] for e in LocalBus(home).read("extract")[0]] == ["one"]


def test_default_pipeline_does_not_gate_native_turns():
    turn = stream(STREAM).turns()[0]
    default = Pipeline(None, None, None, None)
    assert not default.wants(turn) and not default.wants(codex(CODEX).turns()[0])
    assert Pipeline(None, None, None, None, extractors=("native",)).wants(turn)


def test_claude_partial_events_give_the_final_output_count():
    def partial(kind, **data):
        return {"type": "stream_event", "session_id": "s-1", "parent_tool_use_id": None,
                "event": {"type": kind, **data}}

    counts = {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    adapter = stream([partial("message_start", message={"id": "m1", "model": "claude-synthetic", "usage": counts}),
                      reply("u1", "m1", say("hi"), output=1),
                      partial("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 20}),
                      reply("u2", "m1", say("again"), output=1)])
    (used,) = adapter.usage()
    assert (used["input_tokens"], used["output_tokens"], used["estimated"]) == (10, 20, False)


# -- times: a record without one has no end time; the hook leaves scripted sessions alone

def test_transcript_record_without_a_timestamp_has_no_ended_even_with_a_clock():
    adapter = ClaudeTranscript(Identity(run_id="s-1"), clock=lambda: 999.0)
    adapter.feed(json.dumps({"type": "user", "uuid": "p1", "sessionId": "s-1", "message": {"content": "one"}}))
    adapter.feed(json.dumps({"type": "assistant", "uuid": "a1", "sessionId": "s-1",
                             "message": {"id": "m1", "stop_reason": "end_turn", "content": [say("x")]}}))
    (turn,) = adapter.turns()
    assert turn["ended"] is None


def test_transcript_record_with_a_timestamp_ends_at_that_time():
    adapter = ClaudeTranscript(Identity(run_id="s-1"), clock=lambda: 999.0)
    adapter.feed(json.dumps(typed("p1", "one")))
    adapter.feed(json.dumps(answer("a1", "x")))  # 2026-01-02T03:04:06Z
    (turn,) = adapter.turns()
    assert turn["ended"] == datetime(2026, 1, 2, 3, 4, 6, tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize("entrypoint, published", [("sdk-cli", 0), ("sdk-ts", 0), ("cli", 1)])
def test_hook_refuses_a_scripted_session_and_publishes_an_interactive_one(session, entrypoint, published):
    path, write, run, published_turns = session
    write(typed("p1", "from a script", entrypoint=entrypoint), answer("a1", "ok", entrypoint=entrypoint))
    run(event="SessionEnd")
    assert len(published_turns()) == published
