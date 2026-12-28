"""End to end: an agent session becomes long-term memory.

    fake agent ──► capture proxy ──► fake model API          (bytes pass through untouched)
                       │
                   Extractor ──► bus "extract" ──► Pipeline: Gate ──► Writer ──► StagingSink ──► staging
                                                     └──────── bus "pipeline" ◄──┘

Everything real except the models: the agent (tests/fake_agent.py) speaks the Anthropic
Messages API like Claude Code, and one fake upstream answers both the agent (streamed
Messages) and the pipeline's gate and writer (OpenAI-compatible chat, as for a local
Ollama). The pipeline's default sink is staging: candidates wait in the project's staging
store, and the official memory file is not written until the audit promotes them. The
existing memories are read through the real BlastEngine with the bag-of-words FakeEmbedder.

The session: a title request (no tools), then a turn that fixes a port conflict through a
two-call tool loop (worth remembering), then a routine rename (not); after each turn a
suggestion-mode side call, which must never become a turn. Each test drives it
through a different entry point:

    in-process, live      the pipeline follows the bus while the agent runs
    replayed log          proxy --log file -> extract replay -> pipeline; replays are idempotent
    blast-server          extractor publishes over HTTP; the server runs the pipeline
    CLI                   `blast wrap` (subprocess) -> `blast learn run` -> `blast mem query`
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from blast.bus import Cursor, LocalBus, RemoteBus
from blast.cli import main
from blast.extract import Extractor, start_proxy
from blast.pipeline import build_pipeline
from fake_agent import Agent
from fakes import FakeEmbedder, bound_engine

ROOT = Path(__file__).resolve().parents[1]
FAKE_AGENT = Path(__file__).resolve().parent / "fake_agent.py"
PROJECT = "test"
SESSION = "sess-e2e"

FIX_REQUEST = "The gateway tests fail with 'address already in use'. Find out why and fix it."
FIX_ANSWER = ("Fixed: nginx holds port 8443 on this machine, so the gateway now binds 9443 "
              "(config/gateway.toml). Tests pass.")
RENAME_REQUEST = "Rename cfg to config everywhere."
RENAME_ANSWER = "Renamed `cfg` to `config` in 3 files."
GATE_REASON = "verified fix: nginx holds 8443"
MEMORY = ("On dev machines nginx holds port 8443, so the gateway binds 9443 (config/gateway.toml); "
          "when gateway tests fail with 'address already in use', check `lsof -i :8443`.")
# What the writer says when it handles the same turn again: models don't repeat themselves word for word.
MEMORY_REWORDED = "Gateway tests failing with 'address already in use' in dev: nginx owns 8443, the gateway uses 9443."
OLD_MEMORY = "The gateway listens on port 8443 in dev."
QUERY = "gateway tests fail: address already in use on port 8443"


# -- the fake upstream -------------------------------------------------------------------------

def stream(text="", tool=None, stop="end_turn"):
    """An Anthropic Messages SSE stream; ``tool`` = (id, name, input)."""
    evs = [{"type": "message_start", "message": {"model": "claude-sonnet-test", "usage": {"input_tokens": 50}}}]
    i = 0
    if text:
        evs += [{"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text[:7]}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text[7:]}},
                {"type": "content_block_stop", "index": i}]
        i += 1
    if tool:
        tid, name, args = tool
        js = json.dumps(args)
        evs += [{"type": "content_block_start", "index": i,
                 "content_block": {"type": "tool_use", "id": tid, "name": name, "input": {}}},
                {"type": "content_block_delta", "index": i,
                 "delta": {"type": "input_json_delta", "partial_json": js[:9]}},
                {"type": "content_block_delta", "index": i,
                 "delta": {"type": "input_json_delta", "partial_json": js[9:]}},
                {"type": "content_block_stop", "index": i}]
    evs += [{"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 20}},
            {"type": "message_stop"}]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in evs).encode()


def agent_model(body):
    """The agent's model, scripted on the conversation's last message."""
    if "tools" not in body:
        return stream("Gateway port conflict fix")
    content = [m for m in body["messages"] if m["role"] != "system"][-1]["content"]
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    results = [b for b in content if b["type"] == "tool_result"]
    if results:
        if results[-1]["tool_use_id"] == "toolu_pytest":
            return stream("Something already holds 8443; checking what.",
                          ("toolu_lsof", "Bash", {"command": "lsof -i :8443"}), "tool_use")
        return stream(FIX_ANSWER)
    text = " ".join(b.get("text", "") for b in content if b["type"] == "text")
    if text.startswith("[SUGGESTION MODE"):
        return stream("run the tests")
    if "gateway" in text.lower():
        return stream("Running the gateway tests first.",
                      ("toolu_pytest", "Bash", {"command": "pytest -q tests/test_gateway.py"}), "tool_use")
    return stream(RENAME_ANSWER)


def gate_model(prompt):
    if "8443" in prompt:
        return json.dumps({"keep": True, "reason": GATE_REASON})
    return json.dumps({"keep": False, "reason": "routine rename"})


def writer_model(prompt, n=0):
    """``n``: how many writer calls came before this one."""
    # Supersede whatever existing memory it was shown about the port (only shown ids are honoured).
    shown = prompt.split("<existing_memories>", 1)[1].split("</existing_memories>", 1)[0]
    stale = re.findall(r"^- (\S+) .*8443", shown, re.M)
    return json.dumps({"memories": [{"summary": MEMORY if n == 0 else MEMORY_REWORDED, "category": "postmortem",
                                     "tags": ["gateway", "ports"], "supersedes": stale}]})


class FakeModels(ThreadingHTTPServer):
    """The only upstream: /v1/messages for the agent, /v1/chat/completions for gate and writer
    (told apart by model name: fake-gate, fake-writer)."""
    daemon_threads = True

    def __init__(self):
        self.lock = threading.Lock()
        self.agent_calls = []  # (path, body) of every /v1/messages* request
        self.sent = []         # raw streamed replies to /v1/messages, in order
        self.llm_calls = []    # chat-completions request bodies
        super().__init__(("127.0.0.1", 0), _ModelsHandler)
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def spec(self, role):
        return f"openai:fake-{role}@{self.url}/v1"

    def llm(self, role):
        return [c for c in self.llm_calls if c["model"] == f"fake-{role}"]


class _ModelsHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        srv = self.server
        if self.path.startswith("/v1/chat/completions"):
            with srv.lock:
                n = len(srv.llm("writer"))
                srv.llm_calls.append(body)
            prompt = body["messages"][1]["content"]
            answer = gate_model(prompt) if body["model"] == "fake-gate" else writer_model(prompt, n)
            return self._json({"model": body["model"],
                               "choices": [{"message": {"role": "assistant", "content": answer}}]})
        with srv.lock:
            srv.agent_calls.append((self.path, body))
        if self.path.startswith("/v1/messages/count_tokens"):
            return self._json({"input_tokens": 1234})
        raw = agent_model(body)
        with srv.lock:
            srv.sent.append(raw)
        self.send_response(200)  # streamed, no length: the body ends with the connection
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for i in range(0, len(raw), 64):
            self.wfile.write(raw[i:i + 64])
            self.wfile.flush()


# -- helpers -----------------------------------------------------------------------------------

@pytest.fixture
def models():
    srv = FakeModels()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    bound_engine(h, FakeEmbedder())  # registers project "test"
    return h


def seed_old_memory(home):
    eng = bound_engine(home, FakeEmbedder())
    return eng.push_event(OLD_MEMORY, repo=eng.project.repo, project_id=PROJECT)


def make_pipeline(home, models, bus=None, consumer="pipeline"):
    return build_pipeline(home, bus=bus or LocalBus(home), gate=models.spec("gate"), writer=models.spec("writer"),
                          embedder=FakeEmbedder(), consumer=consumer)


def run_session(base_url, session_id=SESSION):
    agent = Agent(base_url, session_id)
    agent.title(FIX_REQUEST)
    answers = [agent.turn(FIX_REQUEST), agent.turn(RENAME_REQUEST)]
    return agent, answers


def events(bus, channel, type_=None):
    evs, _ = bus.read(channel, 0)
    return [e for e in evs if type_ is None or e.type == type_]


def textstream_turns(bus):
    return [e for e in events(bus, "extract", "turn.extracted") if e.data["extractor"] == "textstream"]


def wait_for(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting for the pipeline")


def memory_lines(home):
    return [r for r in (json.loads(line) for line in (home / "events.jsonl").read_text().splitlines())
            if r.get("type") == "MEMORY"]


def assert_session_turns(turns):
    """The two turns the session yields, as the extractor should have condensed them."""
    assert len(turns) == 2
    fix, rename = turns[0].data, turns[1].data
    assert fix["user"] == FIX_REQUEST and fix["project"] == PROJECT
    assert "steps" not in fix and fix["extractor"] == "textstream"
    assert fix["tools"] == {"Bash": 2} and fix["tool_errors"] == 1
    assert "[CALL FAILED]" in fix["transcript"]
    assert not fix["incomplete"]
    assert "nginx" in fix["transcript"] and "9443" in fix["transcript"]
    assert "system-reminder" not in fix["transcript"] and "Do not mention" not in fix["transcript"]
    assert "# Environment" not in fix["transcript"] and fix["context_chars"] > 0
    assert rename["user"] == RENAME_REQUEST and FIX_REQUEST not in rename["transcript"]
    return fix, rename


def staged(home):
    """The candidates in the project's staging store (folded), as the store reads them."""
    from blast.memory.staging import StagingStore
    return StagingStore(home, PROJECT).records()


def assert_pipeline_outcome(bus, turns, models):
    """gate yes -> one candidate for the fix; gate no for the rename; nothing failed."""
    out = events(bus, "pipeline")
    assert [e.type for e in out] == ["gate.decided", "memory.written", "gate.decided"]
    g1, written, g2 = (e.data for e in out)
    assert g1["keep"] is True and g1["reason"] == GATE_REASON and g1["engine"] == models.spec("gate")
    assert g1["ref"] == turns[0].id and g1["turn_id"] == turns[0].data["turn_id"]
    assert g2["keep"] is False and g2["ref"] == turns[1].id
    assert written["ref"] == turns[0].id and written["sink"] == "staging"
    [mem] = written["memories"]
    assert mem["created"] and mem["summary"] == MEMORY and mem["category"] == "postmortem"
    assert len(models.llm("gate")) == 2 and len(models.llm("writer")) == 1
    assert all("gate of an agent memory system" in c["messages"][0]["content"] for c in models.llm("gate"))
    return mem


def assert_staged(home, mem, turn_event, session_id):
    """The candidate is in staging with its source; the official memory file and query know nothing of it."""
    [rec] = [c for c in staged(home) if c["id"] == mem["id"]]
    assert rec["status"] == "pending" and rec["project"] == PROJECT
    assert rec["summary"] == MEMORY and rec["category"] == "postmortem" and rec["tags"] == ["gateway", "ports"]
    assert rec["source"]["turn_id"] == turn_event.data["turn_id"] and rec["source"]["bus_ref"] == turn_event.id
    assert rec["source"]["session_id"] == session_id
    assert rec["gate_reason"] == GATE_REASON
    assert mem["id"] not in {r["id"] for r in memory_lines(home)}, "the default pipeline writes no official memory"
    hits = bound_engine(home, FakeEmbedder()).query_events(QUERY, top_k=3)
    assert mem["id"] not in {h["id"] for h in hits}, "a candidate is not in long-term memory until promoted"
    return rec


# -- 1. live, in-process -----------------------------------------------------------------------

def test_live_session_is_captured_gated_and_remembered(home, models):
    old = seed_old_memory(home)
    bus = LocalBus(home)
    stop = threading.Event()
    follower = threading.Thread(target=make_pipeline(home, models).run, kwargs={"stop": stop, "since": 0},
                                daemon=True)
    follower.start()
    ex = Extractor(bus, session_id="fallback", project=PROJECT, cwd=str(home), agent="claude")
    proxy = start_proxy(ex, models.url)
    try:
        agent, answers = run_session(proxy.url)
        ex.close()
        wait_for(lambda: len(events(bus, "pipeline", "gate.decided")) == 2
                 and events(bus, "pipeline", "memory.written"))
    finally:
        proxy.shutdown()
        proxy.server_close()
        stop.set()
        follower.join(5)
    assert not follower.is_alive()

    # The agent saw exactly what the model sent: title + 3 tool-loop steps + suggestion + rename + suggestion.
    assert answers == [FIX_ANSWER, RENAME_ANSWER]
    assert len(agent.received) == 7 and agent.received == models.sent
    assert sum(1 for p, _ in models.agent_calls if "count_tokens" in p) == 2

    # Extractor: one exchange per model call (count_tokens is not one), two turns. Both suggestions
    # lack the cache mark of a main-loop request: side calls; the one after the rename confirms it.
    extract = events(bus, "extract")
    kinds = [e.data["kind"] for e in extract if e.type == "exchange.captured"]
    assert sorted(kinds) == ["main"] * 4 + ["no_tools", "side_call", "side_call"]
    turns = textstream_turns(bus)
    fix, _ = assert_session_turns(turns)
    assert fix["session_id"] == SESSION  # from Claude Code's session header, not the extractor's default
    assert fix["agent"] == "claude" and fix["cwd"] == str(home)

    # Pipeline: the writer saw the closest existing memory and the gate's reason, and proposed retiring the old one.
    mem = assert_pipeline_outcome(bus, turns, models)
    prompt = models.llm("writer")[0]["messages"][1]["content"]
    assert old in prompt and GATE_REASON in prompt and "Address already in use" in prompt
    assert mem["supersedes"] == [old]

    rec = assert_staged(home, mem, turns[0], SESSION)
    assert rec["proposed_supersedes"] == [old]
    hits = {h["id"] for h in bound_engine(home, FakeEmbedder()).query_events(QUERY, top_k=3)}
    assert old in hits, "the proposal is not applied: the old memory stays active until the audit"
    assert Cursor(home, "pipeline", "extract").load() == turns[1].id  # caught up


# -- 2. replayed capture log -------------------------------------------------------------------

def test_replayed_capture_log_reaches_memory_once(tmp_path, home, models):
    log = tmp_path / "capture.jsonl"
    live = LocalBus(tmp_path / "live")
    capture = Extractor(live, project=PROJECT, log_path=log)
    proxy = start_proxy(capture, models.url)
    try:
        run_session(proxy.url)
    finally:
        proxy.shutdown()
        proxy.server_close()
    capture.close()  # the session ended: its last turn, held for a next request, is published
    live_ids = [e.data["turn_id"] for e in textstream_turns(live)]

    bus = LocalBus(home)
    assert Extractor(bus, project=PROJECT).replay(log) == 2
    turns = textstream_turns(bus)
    assert [t.data["turn_id"] for t in turns] == live_ids  # turn ids are stable across capture and replay
    assert_session_turns(turns)
    assert make_pipeline(home, models).run(since=0, timeout=0.5) == 2
    mem = assert_pipeline_outcome(bus, turns, models)
    assert_staged(home, mem, turns[0], SESSION)

    # Replaying the same log again puts duplicate turns on the bus. The pipeline resumes from
    # its cursor and handles only those. Their candidate is already staged, so the writer
    # is not asked again and no second candidate is written.
    assert Extractor(bus, project=PROJECT).replay(log) == 2
    assert make_pipeline(home, models).run(timeout=0.5) == 2
    assert len(models.llm("writer")) == 1
    assert [c["id"] for c in staged(home)] == [mem["id"]]
    written = events(bus, "pipeline", "memory.written")
    assert [w.data["memories"][0]["id"] for w in written] == [mem["id"]]
    assert [c["summary"] for c in staged(home)] == [MEMORY]
    assert memory_lines(home) == []
    assert not events(bus, "pipeline", "stage.failed")


# -- 3. through blast-server -------------------------------------------------------------------

def test_server_pipeline_handles_turns_published_over_http(home, models, start_server):
    srv = start_server(FakeEmbedder(), home=home)
    Cursor(home, "pipeline", "extract").save(0)  # follow from the start: no race with the first publish
    from blast.server import start_pipeline
    pipe_thread = start_pipeline(srv, gate=models.spec("gate"), writer=models.spec("writer"))
    remote = RemoteBus(srv.url, keepalive=0.5)
    ex = Extractor(remote, project=PROJECT, agent="claude")
    proxy = start_proxy(ex, models.url)
    try:
        run_session(proxy.url)
        ex.close()
        wait_for(lambda: len(events(remote, "pipeline", "gate.decided")) == 2)
    finally:
        proxy.shutdown()
        proxy.server_close()
        pipe_thread.stop()

    local = LocalBus(home)  # what was posted over HTTP is in the server's home
    turns = textstream_turns(local)
    assert [t.id for t in turns] == [t.id for t in textstream_turns(remote)]
    assert_session_turns(turns)
    mem = assert_pipeline_outcome(remote, turns, models)
    assert_staged(home, mem, turns[0], SESSION)
    assert memory_lines(home) == []


# -- 4. the CLI, with the agent as a real subprocess -------------------------------------------

@pytest.mark.parametrize("retain_log", [False, True])
def test_cli_wrap_then_pipeline_run_then_mem_query(tmp_path, home, models, start_server, monkeypatch, capsys,
                                                  retain_log):
    srv = start_server(FakeEmbedder(), home=home)  # embeddings for the CLI's memory writes and queries
    monkeypatch.setenv("BLAST_EMBED_URL", srv.url)
    for var in ("BLAST_BUS_URL", "BLAST_PROJECT", "BLAST_HOME"):
        monkeypatch.delenv(var, raising=False)
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_BASE_URL", "FAKE_AGENT_SESSION")}
    env["PYTHONPATH"] = str(ROOT)
    env["NO_PROXY"] = env["no_proxy"] = ",".join(filter(None, [env.get("NO_PROXY"), "127.0.0.1", "localhost"]))

    log = tmp_path / "wrap.jsonl"
    claude = tmp_path / "claude"
    claude.symlink_to(sys.executable)
    log_args = ["--log-file", str(log)] if retain_log else []
    proc = subprocess.run(
        [sys.executable, "-m", "blast.cli", "--home", str(home), "--project", PROJECT, "wrap",
         "--upstream", models.url, *log_args, "--",
         str(claude), str(FAKE_AGENT), FIX_REQUEST, RENAME_REQUEST],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert FIX_ANSWER in proc.stdout and RENAME_ANSWER in proc.stdout
    assert "2 turn(s) published to bus channel extract" in proc.stderr
    assert log.exists() == retain_log
    assert not list((home / "bus" / "sessions").rglob("capture.jsonl"))

    bus = LocalBus(home)
    extract = events(bus, "extract")
    assert extract[0].type == "session.started" and extract[-1].type == "session.ended"
    assert extract[-1].data["returncode"] == 0
    session_id = extract[0].data["session_id"]
    turns = textstream_turns(bus)
    fix, _ = assert_session_turns(turns)
    assert fix["session_id"] == session_id and fix["agent"] == "claude"
    assert fix["run_id"] == session_id and extract[-1].data["agent_session_ids"] == [session_id]

    capsys.readouterr()
    assert main(["--home", str(home), "--project", PROJECT, "learn", "run", "--from-start", "--once",
                 "--idle", "1", "--gate", models.spec("gate"), "--writer", models.spec("writer")]) == 0
    assert "turns 2, kept 1, memories written 1, failed 0" in capsys.readouterr().err
    mem = assert_pipeline_outcome(bus, turns, models)
    assert_staged(home, mem, turns[0], session_id)

    # Running it again: the cursor is past both turns, so nothing is handled.
    assert main(["--home", str(home), "--project", PROJECT, "learn", "run", "--once", "--idle", "0.5",
                 "--gate", models.spec("gate"), "--writer", models.spec("writer")]) == 0
    assert "turns 0, kept 0" in capsys.readouterr().err
    assert len(models.llm("gate")) == 2

    assert main(["--home", str(home), "--project", PROJECT, "mem", "query", QUERY, "--json"]) == 0
    hits = json.loads(capsys.readouterr().out)
    assert mem["id"] not in {h["id"] for h in hits}, "staged, not yet long-term memory"

    assert main(["--home", str(home), "--project", PROJECT, "mem", "staging", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in listed] == [mem["id"]] and listed[0]["summary"] == MEMORY
