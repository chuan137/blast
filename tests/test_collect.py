"""The runner's capture switch: proxy, native and off, with synthetic agent processes only."""
import json
import os
import subprocess
import sys

import pytest

from blast.agents import collect, procio, proxycost, runner
from blast.agents.runtimes import CLAUDE, ClaudeDecoder
from blast.bus import LocalBus
from blast.extract import interactive
from blast.pipeline.runner import Pipeline
from fakes import popen_ready
from test_runs import engine, project_root  # noqa: F401 - fixtures

STREAM = [
    {"type": "system", "subtype": "init", "session_id": "s-1"},
    {"type": "assistant", "uuid": "u1", "session_id": "s-1",
     "message": {"id": "m1", "model": "claude-sonnet-5-5", "stop_reason": "end_turn",
                 "content": [{"type": "text", "text": "done, password=SYNTHETIC-123456"}],
                 "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0,
                           "cache_creation_input_tokens": 0}}},
]
RESULT = {"type": "result", "subtype": "success", "session_id": "s-1", "is_error": False, "result": "ok",
          "usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.5}


def agent(tmp_path, *events, then=""):
    """A fake ``claude`` command: it prints ``events`` and records how it was started."""
    seen = tmp_path / "seen.json"
    code = ("import json, os, sys, time\n"
            f"json.dump({{'argv': sys.argv[1:], 'collected': os.environ.get('BLAST_COLLECTED')}}, "
            f"open({str(seen)!r}, 'w'))\n"
            f"for e in {list(events)!r}: print(json.dumps(e), flush=True)\n{then}")
    return [sys.executable, "-c", code, "-p", "fix it", "--output-format", "json"], seen


def say(text):
    return {"type": "text", "text": text}


def hook_call(engine, transcript):
    """Code for a fake agent: run the ``blast hook capture`` its settings would."""
    hook = json.dumps({"session_id": "s-1", "transcript_path": str(transcript), "hook_event_name": "SessionEnd"})
    command = [sys.executable, "-m", "blast.cli", "--home", str(engine.root), "hook", "capture"]
    return f"import subprocess; subprocess.run({command!r}, input={hook!r}, text=True, check=True)"


def execute(engine, project_root, cmd, env, timeout=20, task="t1", popen=subprocess.Popen):
    engine.declare_task(task, title="Runs")
    spec = runner.RoleSpec(name="explorer", author="claude-explorer", command=lambda ctx: list(cmd),
                           env=lambda ctx: {**os.environ, **env}, timeout=timeout)
    return runner.run(engine.root, engine.project.id,
                      runner.RunAssignment(task=task, cwd=str(project_root), work={"kind": "task"}), spec, popen=popen)


def events(engine, type_):
    return [e.data for e in LocalBus(engine.root).read("extract", types=[type_])[0]]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("BLAST_CAPTURE", "BLAST_NO_CAPTURE", "BLAST_BUS_URL", "BLAST_COLLECTED"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("env,expected", [
    ({}, "proxy"), ({"BLAST_CAPTURE": "native"}, "native"), ({"BLAST_CAPTURE": "off"}, "off"),
    ({"BLAST_CAPTURE": "nativ"}, "proxy"), ({"BLAST_CAPTURE": "native", "BLAST_NO_CAPTURE": "1"}, "off")])
def test_mode(env, expected):
    assert collect.mode(env) == expected


def test_native_run_publishes_its_turn_and_usage_once(tmp_path, engine, project_root):
    cmd, seen = agent(tmp_path, *STREAM, RESULT)
    res = execute(engine, project_root, cmd, {"BLAST_CAPTURE": "native"})
    assert (res["ok"], res["session_id"], res["result"], res["cost_usd"]) == (True, "s-1", "ok", 0.5)
    started = json.loads(seen.read_text())
    assert started["argv"][-4:] == ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    assert started["collected"] == "runner"
    (turn,), (used,) = events(engine, "turn.extracted"), events(engine, "usage.observed")
    assert (turn["run_id"], used["run_id"]) == (res["started"], res["started"])
    assert (turn["extractor"], turn["collector"], turn["user"]) == ("native", "runner", "fix it")
    assert "SYNTHETIC-123456" not in json.dumps(turn)
    pipe = Pipeline(None, None, None, None)
    assert not pipe.wants(turn)  # the run's turn has a task: agent input, off until pipeline.yaml turns it on
    assert not pipe.wants({k: v for k, v in turn.items() if k != "collector"})  # a hook's copy stays unread


@pytest.mark.parametrize("env", [{}, {"BLAST_CAPTURE": "off"}])
def test_other_modes_leave_the_command_and_publish_nothing(tmp_path, engine, project_root, env):
    cmd, seen = agent(tmp_path, RESULT)
    res = execute(engine, project_root, cmd, env)
    assert res["ok"]
    started = json.loads(seen.read_text())
    assert started["argv"][-2:] == ["--output-format", "json"] and started["collected"] is None
    assert not events(engine, "turn.extracted") and not events(engine, "usage.observed")


def test_killed_native_run_keeps_its_session_and_recovers_usage(tmp_path, engine, project_root):
    cmd, _ = agent(tmp_path, *STREAM, then="print('ready', file=sys.stderr, flush=True); time.sleep(30)")
    res = execute(engine, project_root, cmd, {"BLAST_CAPTURE": "native"}, timeout=0.25, popen=popen_ready)
    assert (res["outcome"], res["session_id"]) == ("timeout", "s-1")
    assert res["usage"]["out"] == 5 and res["cost_usd"] > 0
    (turn,) = events(engine, "turn.extracted")
    assert turn["user"] == "fix it"
    assert proxycost.recover(engine.root, "s-1", 0.0)["calls"] == 1


def test_isolated_collection_publishes_usage_without_turns(tmp_path):
    identity = collect.Identity(run_id="r1", project="p")
    collector = collect.Collector(tmp_path, identity, collect.Plan(prompt="x", turns=False, bus_url=None))
    for event in STREAM:
        collector.feed(json.dumps(event))
    collector.close()
    bus = LocalBus(tmp_path)
    assert len(bus.read("extract", types=["usage.observed"])[0]) == 1
    assert not bus.read("extract", types=["turn.extracted"])[0]


def test_failed_stream_is_an_error_with_the_output(tmp_path):
    assert CLAUDE.streaming(["claude", "-p", "x"]) is None
    res = ClaudeDecoder().decode('{"type": "system", "session_id": "s-9"}', "boom", 2)
    assert (res["is_error"], res["subtype"], res["session_id"], res["result"]) == (True, "exit_2", "s-9", "boom")


def test_hook_stays_quiet_in_a_collected_run(tmp_path):
    bus = LocalBus(tmp_path)
    assert interactive.collect({"session_id": "s-1", "transcript_path": "x"}, bus=bus, state_dir=tmp_path,
                               env={"BLAST_COLLECTED": "runner"}) == 0


def test_resumed_codex_run_counts_only_its_own_tokens(tmp_path, engine, project_root):
    """A thread whose earlier run was not collected natively: the baseline is the board's total."""
    engine.declare_task("t1", title="Runs")
    engine.start_run("t1", "explorer", lambda t, tasks: {"pid": 1, "session_id": "th-1"}, timeout=60)
    first = engine.get_blackboard_state("t1")["entries"][-1]["id"]
    engine.finish_run("t1", first, "ok", session_id="th-1",
                      data={"session_usage": {"in": 80, "cache_read": 20, "out": 7}})
    baseline = runner._codex_baseline(engine, "t1", "th-1")
    assert baseline == {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 7}
    identity = collect.Identity(run_id="r2", project="p", agent="codex")
    collector = collect.Collector(tmp_path, identity, collect.Plan(prompt="more", turns=True, bus_url=None),
                                  resumed=True, baseline=baseline)
    for event in ({"type": "thread.started", "thread_id": "th-1"},
                  {"type": "turn.completed", "usage": {"input_tokens": 130, "cached_input_tokens": 30,
                                                       "output_tokens": 9}}):
        collector.feed(json.dumps(event))
    collector.close()
    collector.close()
    (used,) = LocalBus(tmp_path).read("extract", types=["usage.observed"])[0]
    assert (used.data["input_tokens"], used.data["cache_read_input_tokens"], used.data["output_tokens"],
            used.data["estimated"]) == (20, 10, 2, False)


@pytest.mark.parametrize("env,published", [({}, 1), ({"BLAST_CAPTURE": "off"}, 0), ({"BLAST_CAPTURE": "native"}, 0)])
def test_configured_hook_publishes_only_under_the_proxy(tmp_path, engine, project_root, env, published):
    """The agent's settings run ``blast hook capture``; the proxy run is the control."""
    config = tmp_path / "claude"
    transcript = config / "projects" / "x" / "s-1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"type": "user", "uuid": "p1", "message": {"content": "typed"}}) + "\n"
                          + json.dumps(STREAM[1]) + "\n")
    cmd, _ = agent(tmp_path, RESULT, then=hook_call(engine, transcript))
    assert execute(engine, project_root, cmd, {**env, "CLAUDE_CONFIG_DIR": str(config)})["ok"]
    hooked = [t for t in events(engine, "turn.extracted") if t.get("collector") != "runner"]
    assert len(hooked) == published


@pytest.mark.parametrize("first,unpublished,hooked,read", [
    ("native", False, ["prompt 2"], []),
    # nothing reached the bus: the hook's copy is the only one; with the default inputs (off) nothing is read
    ("native", True, ["prompt 1", "prompt 2"], []),
    ("off", False, ["prompt 2"], [])])
def test_resume_after_rollback_sends_through_the_hook_what_was_not_published(
        tmp_path, engine, project_root, monkeypatch, first, unpublished, hooked, read):
    """One Claude session: a run that silences the hook, then a proxy run resuming its transcript."""
    config = tmp_path / "claude"
    transcript = config / "projects" / "x" / "s-1.jsonl"
    transcript.parent.mkdir(parents=True)
    if unpublished:
        publish = LocalBus.publish

        def failing(self, channel, type_, *args, **kw):
            if type_ == "turn.extracted":
                raise OSError("bus down")
            return publish(self, channel, type_, *args, **kw)

        monkeypatch.setattr(LocalBus, "publish", failing)  # this process only: not the hook's

    def turn(n):
        lines = [{"type": "user", "uuid": f"p{n}", "message": {"content": f"prompt {n}"}},
                 {"type": "assistant", "uuid": f"a{n}", "message": {"id": f"m{n}", "content": [say(f"answer {n}")]}}]
        return (f"with open({str(transcript)!r}, 'a') as f:\n"
                f"    f.write({''.join(json.dumps(x) + chr(10) for x in lines)!r})\n"
                + hook_call(engine, transcript))

    runs = []
    for n, env in ((1, {"BLAST_CAPTURE": first}), (2, {})):
        # a streaming run also prints the reply its transcript records (``off`` prints one JSON result)
        reply = {"type": "assistant", "uuid": f"a{n}", "session_id": "s-1",
                 "message": {"id": f"m{n}", "content": [say(f"answer {n}")]}}
        cmd, _ = agent(tmp_path, *([reply] if n == 1 and first == "native" else []), RESULT, then=turn(n))
        res = execute(engine, project_root, cmd, {**env, "CLAUDE_CONFIG_DIR": str(config)}, task=f"t{n}")
        assert res["ok"]
        runs.append((res["started"], f"t{n}"))
    turns = events(engine, "turn.extracted")
    assert [t["user"] for t in turns if t["user"] != "fix it"] == hooked
    if unpublished:  # sent by the second run's hook, still the first run's turn
        (late,) = [t for t in turns if t["user"] == "prompt 1"]
        assert (late["run_id"], late["task"]) == runs[0]
        assert late["project"] == engine.project.id and late["cwd"] == str(project_root)
    pipe = Pipeline(None, None, None, None)
    assert [t["user"] for t in turns if pipe.wants(t)] == read


def test_first_off_run_that_times_out_is_not_sent_after_a_rollback(tmp_path, engine, project_root):
    """It prints no result: the session is known from the id the runner started it with."""
    config = tmp_path / "claude"
    project = config / "projects" / "x"
    project.mkdir(parents=True)
    line = json.dumps({"type": "user", "uuid": "p1", "message": {"content": "private"}}) + "\n"
    code = ("import sys, time\n"
            f"open({str(project)!r} + '/' + sys.argv[1] + '.jsonl', 'w').write({line!r})\n"
            "print('ready', file=sys.stderr, flush=True); time.sleep(30)")
    engine.declare_task("t1", title="Runs")
    seen = []

    def command(ctx):
        seen.append(ctx.session_id)
        return [sys.executable, "-c", code, ctx.session_id]

    env = {"BLAST_CAPTURE": "off", "CLAUDE_CONFIG_DIR": str(config)}
    spec = runner.RoleSpec(name="explorer", author="claude-explorer", command=command,
                           env=lambda ctx: {**os.environ, **env}, timeout=0.25)
    res = runner.run(engine.root, engine.project.id, runner.RunAssignment(
        task="t1", cwd=str(project_root), work={"kind": "task"}), spec, popen=popen_ready)
    assert res["outcome"] == "timeout"
    hook = {"session_id": seen[0], "transcript_path": str(project / f"{seen[0]}.jsonl"),
            "hook_event_name": "SessionEnd"}
    assert interactive.collect(hook, bus=LocalBus(engine.root), state_dir=engine.root / interactive.STATE_DIR,
                               env={"CLAUDE_CONFIG_DIR": str(config)}) == 0


def test_marking_a_session_leaves_earlier_unsent_turns_to_the_hook(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}
    transcript = tmp_path / "claude" / "projects" / "x" / "s-1.jsonl"
    transcript.parent.mkdir(parents=True)

    def write(uid):
        with open(transcript, "a") as f:
            f.write(json.dumps({"type": "user", "uuid": uid, "message": {"content": uid}}) + "\n")

    write("before")
    since = interactive.transcript_sizes("s-1", env)
    write("during")
    interactive.mark_collected("s-1", state_dir=tmp_path / "state", env=env, since=since)
    bus = LocalBus(tmp_path)
    hook = {"session_id": "s-1", "transcript_path": str(transcript), "hook_event_name": "SessionEnd"}
    assert interactive.collect(hook, bus=bus, state_dir=tmp_path / "state", env=env) == 1
    assert [e.data["user"] for e in bus.read("extract")[0]] == ["before"]


def test_oversized_line_marks_the_turn_incomplete(tmp_path, engine, project_root):
    oversized = f"print('x' * {procio.LINE_LIMIT + 1}, flush=True)\nprint(json.dumps({RESULT!r}))\n"
    cmd, _ = agent(tmp_path, *STREAM, then=oversized)
    assert execute(engine, project_root, cmd, {"BLAST_CAPTURE": "native"})["ok"]
    (turn,) = events(engine, "turn.extracted")
    assert turn["incomplete"]
