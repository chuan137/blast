import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blast.bus import Cursor, LocalBus, RemoteBus
from blast.pipeline import (ClaudeCLIEngine, EngineError, FunctionEngine, Gate, JsonlSink, Memory, MemorySink, OpenAIEngine,
                            Pipeline, PipelineThread, Writer, engine_from_spec, parse_memories, parse_verdict)
from blast.pipeline.stages import render_turn
from fakes import FakeEmbedder, bound_engine


def turn(tid="x_1", user="Remember: redis runs on port 6380 in this repo", project="test", **kw):
    return {"turn_id": tid, "session_id": "s1", "project": project, "agent": "claude", "cwd": "/w",
            "extractor": "textstream",
            "user": user, "transcript": f"USER: {user}\nASSISTANT: Noted.", "tools": {}, "tool_errors": 0,
            "incomplete": False, **kw}


def answer(text):
    return FunctionEngine(lambda system, prompt: text, name="fake")


def memories_json(*items):
    return json.dumps({"memories": list(items)})


def memory_lines(home):
    return [json.loads(line) for line in (home / "events.jsonl").read_text().splitlines()
            if json.loads(line).get("type") == "MEMORY"]


# -- parsing -----------------------------------------------------------------------------------

@pytest.mark.parametrize("text,keep", [
    ('{"keep": true, "reason": "user rule"}', True),
    ('```json\n{"keep": false, "reason": "routine"}\n```', False),
    ('Sure: {"keep": true, "reason": "fix verified"} hope that helps', True),
    ('{"answer": "yes", "reason": "x"}', True),
    ("Yes - a user rule", True),
    ("no.", False),
])
def test_parse_verdict(text, keep):
    assert parse_verdict(text)[0] is keep


def test_parse_verdict_rejects_garbage():
    with pytest.raises(ValueError):
        parse_verdict("maybe, it depends")


def test_parse_memories_validates():
    text = memories_json(
        {"summary": "  Redis runs on   port 6380. ", "category": "observation", "tags": ["Redis", ""],
         "supersedes": ["e_shown", "e_not_shown"]},
        {"summary": "redis runs on port 6380.", "category": "fact"},  # duplicate
        {"summary": "Always run pytest with -x", "category": "weird"},
        {"summary": "fourth"}, "fifth as a string")
    mems = parse_memories(text, ["e_shown"], limit=3)
    assert [m.summary for m in mems] == ["Redis runs on   port 6380.", "Always run pytest with -x", "fourth"]
    assert mems[0].supersedes == ["e_shown"] and mems[0].tags == ["redis"]
    assert mems[1].category == "observation"
    assert parse_memories("[]", [], 3) == []
    with pytest.raises(ValueError):
        parse_memories('{"nothing": 1}', [], 3)


# -- the summary's whitespace: inner runs are kept, a newline is one space, the ends are trimmed -----

def only_summary(summary):
    [mem] = parse_memories(memories_json({"summary": summary}), [], 3)
    return mem.summary


def test_parse_memories_keeps_a_run_of_seven_spaces_in_the_summary():
    assert only_summary("Redis" + " " * 7 + "runs on port 6380.") == "Redis" + " " * 7 + "runs on port 6380."


def test_parse_memories_turns_a_newline_into_one_space_and_trims_the_ends():
    assert only_summary("  Redis\nruns on port 6380.\t ") == "Redis runs on port 6380."


def test_parse_memories_counts_memories_that_differ_only_in_whitespace_as_one():
    same = ["Redis runs on port 6380.", "Redis" + " " * 7 + "runs on port 6380.", "Redis\nruns on port 6380.",
            "redis runs on   port 6380. "]
    other = "Always run pytest with -x"
    mems = parse_memories(memories_json(*({"summary": s} for s in same), {"summary": other}), [], 10)
    assert [m.summary for m in mems] == ["Redis runs on port 6380.", other]


def test_a_memory_written_with_seven_spaces_is_stored_with_seven_spaces(home):
    summary = "Redis" + " " * 7 + "runs on port 6380."
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_sp"))
    gate = FunctionEngine(keep_if_remember, "gate")
    writer = answer(memories_json({"summary": summary, "category": "observation"}))
    pipe = Pipeline(bus, Gate(gate), Writer(writer), MemorySink(home, embedder=FakeEmbedder()), home=home)
    assert pipe.run(since=0, timeout=0.3) == 1

    [mem] = memory_lines(home)
    assert summary in json.dumps(mem, ensure_ascii=False), "the stored summary lost its spaces"


# -- stages ------------------------------------------------------------------------------------

def test_gate_error_policy_and_empty_turns():
    def boom(system, prompt):
        raise EngineError("down")

    with pytest.raises(EngineError):  # default: a failed gate call is retried, not dropped
        Gate(FunctionEngine(boom))(turn())
    v = Gate(FunctionEngine(boom), on_error="drop")(turn())
    assert not v.keep and v.error == "down"
    assert Gate(FunctionEngine(boom), on_error="keep")(turn()).keep

    eng = answer('{"keep": true}')
    v = Gate(eng)(turn(user="", transcript=""))
    assert not v.keep and v.engine == "rules" and eng.calls == []


def test_gate_prompt_carries_the_turn():
    eng = answer('{"keep": false, "reason": "routine"}')
    v = Gate(eng)(turn(tools={"Bash": 2}, tool_errors=1))
    assert v.reason == "routine" and v.engine == "fake"
    prompt = eng.calls[0]["prompt"]
    assert "redis runs on port 6380" in prompt and "Bashx2" in prompt and "failed: 1" in prompt
    assert '"keep"' in eng.calls[0]["system"]


# -- end to end on a local bus ---------------------------------------------------------------

@pytest.fixture
def home(tmp_path):
    bound_engine(tmp_path, FakeEmbedder())  # registers project "test"
    return tmp_path


def keep_if_remember(system, prompt):
    return '{"keep": true, "reason": "user rule"}' if "Remember" in prompt else '{"keep": false, "reason": "routine"}'


def test_pipeline_gates_writes_and_reports(home):
    bus = LocalBus(home)
    gate = FunctionEngine(keep_if_remember, "gate")
    writer = answer(memories_json({"summary": "Redis listens on port 6380 in this repo, not 6379.",
                                   "category": "observation", "tags": ["redis"]}))
    pipe = Pipeline(bus, Gate(gate), Writer(writer), MemorySink(home, embedder=FakeEmbedder()), home=home)

    keep = bus.publish("extract", "turn.extracted", turn("x_keep"))
    bus.publish("extract", "exchange.captured", {"ignored": True})
    bus.publish("extract", "turn.extracted", turn("x_drop", user="rename the variable"))
    assert pipe.run(since=0, timeout=0.3) == 2
    assert len(gate.calls) == 2 and len(writer.calls) == 1

    out = [(e.type, e.data) for e in bus.read("pipeline")[0]]
    assert [t for t, _ in out] == ["gate.decided", "memory.written", "gate.decided"]
    assert out[0][1]["keep"] is True and out[0][1]["ref"] == keep.id and out[0][1]["turn_id"] == "x_keep"
    assert out[2][1]["keep"] is False and out[2][1]["reason"] == "routine"
    written = out[1][1]["memories"]
    assert len(written) == 1 and written[0]["created"] and written[0]["id"].startswith("e_")

    [mem] = memory_lines(home)
    assert mem["id"] == written[0]["id"] and mem["author"] == "curator" and mem["project_id"] == "test"
    assert mem["session_id"] == "s1" and mem["payload"]["origin"] == "curator"
    assert mem["payload"]["turn_id"] == "x_keep" and mem["payload"]["gate"] == "user rule"

    # Handling the same turns again (crash before the cursor moved) writes nothing new.
    again = Pipeline(bus, Gate(gate), Writer(writer), MemorySink(home, embedder=FakeEmbedder()), home=home,
                     consumer="other")
    assert again.run(since=0, timeout=0.3) == 2
    assert len(memory_lines(home)) == 1
    assert [e.data["memories"][0]["created"] for e in bus.read("pipeline")[0] if e.type == "memory.written"] \
        == [True, False]


def test_memory_sink_records_actual_turn_repo_and_task(tmp_path):
    repo = tmp_path / "subrepo"
    repo.mkdir()
    import subprocess
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "src.py").write_text("value = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()
    eng = bound_engine(tmp_path, FakeEmbedder())
    sink = MemorySink(tmp_path, embedder=FakeEmbedder())
    sink.write({**turn("x_repo"), "cwd": str(repo), "task": "t7", "item": "fix"},
               [parse_memories(memories_json({"summary": "Keep the retry bound.", "category": "constraint"}), [], 1)[0]])

    [record] = memory_lines(tmp_path)
    assert record["repo"] == "subrepo"
    assert record["payload"]["source"] == {"repo": str(repo), "commit": head, "task": "t7", "item": "fix"}
    assert record["project_id"] == eng.project_id


def test_jsonl_sink_related_reads_existing_home_memories(home, tmp_path):
    eng = bound_engine(home, FakeEmbedder())
    eng.push_memory("Redis listens on port 6380.", repo="test", category="observation")
    sink = JsonlSink(tmp_path / "dry.jsonl", home=home, embedder=FakeEmbedder())

    related = sink.related({**turn(), "user": "Redis port"}, k=5)

    assert related and related[0]["summary"] == "Redis listens on port 6380."


def test_a_chinese_turn_finds_the_memories_of_its_non_hanzi_part_and_none_when_all_chinese(home, monkeypatch):
    monkeypatch.delenv("BLAST_EMBED_MODEL", raising=False)

    class Model(FakeEmbedder):
        def __init__(self):
            super().__init__("all-MiniLM-L6-v2")
            self.seen = []

        def encode(self, texts):
            self.seen.append(list(texts))
            return super().encode(texts)

    model = Model()
    eng = bound_engine(home, model)
    eng.push_memory("tensor alignment must be 64 bytes", repo="test", category="observation")
    sink = MemorySink(home, embedder=model)
    as_turn = lambda user: {**turn(), "user": user, "transcript": ""}  # the transcript is an English reply otherwise

    mixed = sink.related(as_turn("汇报 tensor alignment 结论"), k=5)
    plain = sink.related(as_turn("tensor alignment"), k=5)
    assert plain and [r["id"] for r in mixed] == [r["id"] for r in plain]

    model.seen.clear()
    assert sink.related(as_turn("汇报结果时先写结论再写依据"), k=5) == []
    assert model.seen == [], "an all-Chinese turn was sent to the model"


def test_cursor_resumes_where_it_stopped(home):
    bus = LocalBus(home)
    gate = answer('{"keep": false}')

    def make():
        return Pipeline(bus, Gate(gate), Writer(answer("[]")), JsonlSink(home / "dry.jsonl"), home=home)

    bus.publish("extract", "turn.extracted", turn("x_1"))
    assert make().run(since=0, timeout=0.2) == 1
    assert make().run(timeout=0.2) == 0  # cursor is past x_1
    bus.publish("extract", "turn.extracted", turn("x_2"))
    assert make().run(timeout=0.3) == 1
    assert len(gate.calls) == 2


def test_run_in_batches_with_limit_and_until(home):
    bus = LocalBus(home)
    gate = answer('{"keep": false}')

    def make():
        return Pipeline(bus, Gate(gate), Writer(answer("[]")), JsonlSink(home / "dry.jsonl"), home=home)

    ids = [bus.publish("extract", "turn.extracted", turn(f"x_{i}")).id for i in range(5)]
    assert make().backlog() == {"cursor": None, "head": ids[-1], "total": 5, "done": 0, "pending": 5,
                                "next": ids[0]}
    assert make().run(since=0, timeout=5, limit=2) == 2  # returns at once, not after the idle timeout
    assert make().backlog()["done"] == 2
    assert make().run(timeout=5, until=ids[3]) == 2  # x_2, x_3
    b = make().backlog()
    assert (b["cursor"], b["pending"], b["next"]) == (ids[3], 1, ids[4])
    assert make().run(timeout=0.2, limit=10) == 1
    assert len(gate.calls) == 5


def test_writer_failures_are_reported_and_skipped(home):
    bus = LocalBus(home)
    pipe = Pipeline(bus, Gate(answer('{"keep": true}')), Writer(answer("I cannot help")),
                    JsonlSink(home / "dry.jsonl"), home=home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    assert pipe.run(since=0, timeout=0.2) == 1
    failed = [e.data for e in bus.read("pipeline")[0] if e.type == "stage.failed"]
    assert failed and failed[0]["stage"] == "writer" and failed[0]["turn_id"] == "x_1"
    assert pipe.stats == {"turns": 1, "kept": 1, "written": 0, "failed": 1}

    empty = Pipeline(bus, Gate(answer('{"keep": true}')), Writer(answer('{"memories": []}')),
                     JsonlSink(home / "dry.jsonl"), home=home, consumer="p2")
    assert empty.run(since=0, timeout=0.2) == 1
    assert [e.type for e in bus.read("pipeline")[0]][-1] == "write.empty"


def test_writer_sees_related_memories_and_supersedes_them(home):
    eng = bound_engine(home, FakeEmbedder())
    old = eng.push_event("redis runs on port 6379 in this repo", repo=eng.project.repo, project_id="test")

    def write(system, prompt):
        assert old in prompt  # the closest existing memory is shown with its id
        return memories_json({"summary": "redis runs on port 6380 in this repo (moved from 6379)",
                              "category": "observation", "supersedes": [old, "e_invented"]})

    sink = MemorySink(home, embedder=FakeEmbedder())
    pipe = Pipeline(LocalBus(home), Gate(answer('{"keep": true}')), Writer(FunctionEngine(write)), sink, home=home)
    res = pipe.process(LocalBus(home).publish("extract", "turn.extracted", turn("x_9", ended=time.time() + 60)))
    assert res["outcome"] == "written" and res["memories"][0]["supersedes"] == [old]
    active = {m["id"] for m in bound_engine(home, FakeEmbedder()).query_events("redis port", top_k=10, gate=False)}
    assert old not in active and res["memories"][0]["id"] in active


# -- engines -----------------------------------------------------------------------------------

def test_engine_from_spec():
    e = engine_from_spec("claude:haiku")
    assert isinstance(e, ClaudeCLIEngine) and e.model == "haiku"
    o = engine_from_spec("openai:qwen2.5:3b@http://box:11434/v1")
    assert isinstance(o, OpenAIEngine) and o.model == "qwen2.5:3b" and o.base_url == "http://box:11434/v1"
    with pytest.raises(ValueError):
        engine_from_spec("anthropic:")
    with pytest.raises(ValueError):
        engine_from_spec("gpt4all:x")


def test_claude_cli_engine_runs_isolated(monkeypatch):
    seen = {}

    class Proc:
        returncode = 0

        def communicate(self, stdin, timeout=None):
            seen["stdin"] = stdin
            return json.dumps({"result": '{"keep": true}', "is_error": False, "total_cost_usd": 0.002}), ""

    def popen(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return Proc()

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9787")
    monkeypatch.setenv("CLAUDECODE", "1")
    eng = ClaudeCLIEngine("haiku", popen=popen)
    assert eng.complete("SYSTEM", "the turn") == '{"keep": true}'
    cmd = seen["cmd"]
    assert cmd[:2] == ["claude", "-p"] and cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--system-prompt") + 1] == "SYSTEM" and cmd[cmd.index("--model") + 1] == "haiku"
    assert "--strict-mcp-config" in cmd and seen["stdin"] == "the turn"
    env = seen["env"]
    assert "ANTHROPIC_BASE_URL" not in env and "CLAUDECODE" not in env and env["BLAST_RUNNER"] == "server"
    assert eng.last_cost == 0.002

    class Failed(Proc):
        def communicate(self, stdin, timeout=None):
            return json.dumps({"is_error": True, "subtype": "error_max_turns", "result": "x"}), ""

    with pytest.raises(EngineError):
        ClaudeCLIEngine("haiku", popen=lambda cmd, **kw: Failed()).complete("s", "p")


class FakeOpenAI(ThreadingHTTPServer):
    """An OpenAI-compatible chat endpoint answering as gate or writer, by system prompt."""
    daemon_threads = True

    def __init__(self):
        self.requests = []
        super().__init__(("127.0.0.1", 0), _OpenAIHandler)
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/v1"


class _OpenAIHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(req)
        system = req["messages"][0]["content"]
        content = ('{"keep": true, "reason": "user rule"}' if "gate of an agent memory system" in system
                   else memories_json({"summary": "Redis runs on port 6380.", "category": "observation"}))
        data = json.dumps({"model": req["model"], "choices": [{"message": {"role": "assistant", "content": content}}]})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data.encode())


@pytest.fixture
def openai_api():
    srv = FakeOpenAI()
    yield srv
    srv.shutdown()
    srv.server_close()


def test_openai_engine(openai_api):
    eng = engine_from_spec(f"openai:tiny@{openai_api.url}")
    assert '"keep": true' in eng.complete("You are the gate of an agent memory system.", "x", max_tokens=50)
    assert openai_api.requests[0]["max_tokens"] == 50 and openai_api.requests[0]["temperature"] == 0


def test_server_runs_the_pipeline_on_events_posted_over_http(start_server, openai_api, tmp_path):
    from blast.server import start_pipeline
    srv = start_server(None)
    dry = tmp_path / "dry.jsonl"
    spec = f"openai:tiny@{openai_api.url}"
    Cursor(srv.home, "pipeline", "extract").save(0)  # follow from the start: no race with the publish
    pipe_thread = start_pipeline(srv, gate=spec, writer=spec, dry_run=str(dry))
    try:
        rb = RemoteBus(srv.url, keepalive=0.5)
        rb.publish("extract", "turn.extracted", turn("x_http"))
        deadline = time.time() + 5
        events = []
        while time.time() < deadline and len(events) < 2:  # the sink writes before memory.written is emitted
            time.sleep(0.05)
            events, _ = rb.read("pipeline", since=0)
    finally:
        pipe_thread.stop()
    assert [e.type for e in events][:2] == ["gate.decided", "memory.written"]
    [rec] = [json.loads(line) for line in dry.read_text().splitlines()]
    assert rec["summary"] == "Redis runs on port 6380." and rec["turn_id"] == "x_http"
    assert len(openai_api.requests) == 2


def test_pipeline_thread_stops(home):
    t = PipelineThread(Pipeline(LocalBus(home), Gate(answer("no")), Writer(answer("[]")),
                                JsonlSink(home / "d.jsonl"), home=home)).start()
    t.stop()
    assert not t.thread.is_alive()


def test_a_calls_cost_is_saved_and_reported_also_when_the_call_fails(home):
    class Priced(FunctionEngine):
        last_cost = 0.0

        def __init__(self, reply, cost):
            super().__init__(reply, name="priced")
            self.cost = cost

        def complete(self, system, prompt, **kw):
            self.last_cost = self.cost
            return super().complete(system, prompt, **kw)

    bus = LocalBus(home)
    pipe = Pipeline(bus, Gate(Priced(answer('{"keep": true}').fn, 0.01)),
                    Writer(Priced(answer("not json").fn, 0.02)), MemorySink(home, embedder=FakeEmbedder()), home=home)
    ev = bus.publish("extract", "turn.extracted", turn("x_7"))
    pipe.run(since=0, timeout=0.3)

    costs = pipe.ledger.load(f"ev{ev.id}", "result")["costs"]
    assert [(c["stage"], c["cost_usd"]) for c in costs] == [("gate", 0.01), ("writer", 0.02)]
    sent = {e.type: e.data.get("cost_usd") for e in bus.read("pipeline", 0)[0]}
    assert sent == {"gate.decided": 0.01, "stage.failed": 0.02}


@pytest.mark.parametrize("path", ["run", "process", "sealed"])
def test_a_turn_marked_as_holding_a_credential_asks_no_model(home, path):
    """The adapter marks a turn whose credential was clipped out of its text."""
    bus = LocalBus(home)
    gate, writer = answer('{"keep": true}'), answer(memories_json())
    pipe = Pipeline(bus, Gate(gate), Writer(writer), MemorySink(home, embedder=FakeEmbedder()), home=home)
    marked = turn("x_8", credential=True)
    ev = bus.publish("extract", "turn.extracted", marked)

    if path == "process":
        assert pipe.process(ev)["reason"] == "credential"
    else:
        if path == "sealed":  # by code that did not know the mark
            pipe.ledger.save(f"ev{ev.id}", "input", {"source": marked})
            pipe.ledger.append("SEAL", unit=f"ev{ev.id}", ref=ev.id, turn_id="x_8")
        pipe.run(since=0, timeout=0.3)
        assert pipe.summary()["skipped"] == {"credential": 1}
        assert pipe.ledger.load(f"ev{ev.id}", "input") is None

    assert gate.calls == [] and writer.calls == []


@pytest.mark.parametrize("make_sink", [lambda home: MemorySink(home, embedder=FakeEmbedder()),
                                       lambda home: JsonlSink(home / "dry.jsonl", home=home, embedder=FakeEmbedder())],
                         ids=["memory", "jsonl"])
def test_a_project_registered_after_its_first_turn_gets_its_own_scope(home, make_sink):
    sink = make_sink(home)
    sink.related(turn("x_old", project="p9"))  # not registered yet: an old source looks up unscoped
    with pytest.raises(ValueError):
        sink.related(turn("x_new", project="p9", collector="transcript"))

    bound_engine(home, FakeEmbedder(), project="p9")
    new = turn("x_new", project="p9", collector="transcript")
    sink.related(new)
    if isinstance(sink, MemorySink):
        sink.write(new, [Memory("redis runs on port 6380 in this repo")])
        (rec,) = sink._records(new).values()
        assert rec["project_id"] == "p9"
    else:
        assert sink._engine(new).project_id == "p9"


def test_a_transcript_turn_is_never_written_unscoped(home):
    sink = MemorySink(home, embedder=FakeEmbedder())
    with pytest.raises(ValueError):
        sink.write(turn("x_new", project="p9", collector="transcript"), [Memory("redis runs on port 6380")])
    assert not sink._records(turn(project="test"))


# -- the turn's end day: the stages read it in turn_metadata (unit) --------------------------------

DAY = 24 * 60 * 60


def day_of(at):
    """The local calendar day of ``at`` as YYYY-MM-DD: the same reading the stages must use."""
    return time.strftime("%Y-%m-%d", time.localtime(at))


def metadata_block(text):
    m = re.search(r"<turn_metadata>(.*?)</turn_metadata>", text, re.S)
    assert m, f"no turn_metadata block in the rendered turn: {text[:300]!r}"
    return m.group(1)


def test_render_turn_states_the_day_a_turn_ended_days_ago_and_not_today():
    ended = time.time() - 3 * DAY
    text = render_turn(turn("x_old", ended=ended), 5000)

    meta = metadata_block(text)
    assert day_of(ended) in meta, "the end day of the old turn is in its metadata"
    assert day_of(time.time()) not in text, "today's date is never filled in for an old turn"


def test_render_turn_gives_the_local_day_not_the_utc_day(monkeypatch, request):
    request.addfinalizer(time.tzset)
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    # 2026-12-21 02:00 in UTC+8 is 2026-12-20 18:00 UTC: the local day is the 21st.
    ended = time.mktime((2026, 12, 21, 2, 0, 0, 0, 0, -1))
    assert time.strftime("%Y-%m-%d", time.gmtime(ended)) == "2026-12-20"

    meta = metadata_block(render_turn(turn("x_tz", ended=ended), 5000))

    assert "2026-12-21" in meta and "2026-12-20" not in meta


def test_render_turn_says_the_day_is_unknown_when_the_turn_has_no_end_time():
    text = render_turn(turn("x_none", ended=None), 5000)

    meta = metadata_block(text)
    assert re.search(r"(?i)unknown|未知", meta), "a turn with no end time says its day is unknown"
    assert day_of(time.time()) not in text, "today's date is never filled in for an unknown day"


def test_gate_and_writer_prompts_both_carry_the_turn_end_day():
    ended = time.time() - 4 * DAY
    gate, writer = FunctionEngine(lambda s, p: '{"keep": true, "reason": "user rule"}', name="gate"), \
        FunctionEngine(lambda s, p: memories_json({"summary": "Redis runs on port 6380 in this repo."}), name="writer")

    Gate(gate)(turn("x_day", ended=ended))
    Writer(writer)(turn("x_day", ended=ended), [])

    assert day_of(ended) in gate.calls[0]["prompt"], "the gate sees the end day"
    assert day_of(ended) in writer.calls[0]["prompt"], "the writer sees the end day"
    assert day_of(time.time()) not in gate.calls[0]["prompt"] + writer.calls[0]["prompt"]
