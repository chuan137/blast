"""A real Claude explorer under real macOS SRT, with a synthetic OAuth token and a local fake Messages upstream.

Opt-in: ``BLAST_TEST_SRT`` (the srt executable) and ``BLAST_TEST_CLAUDE`` (the claude executable).

Two runs, each stating exactly what it proves:

* the real ``claude`` binary reads the repository through its scoped MCP server, is refused a path out of the
  repository, calls the model only through the gateway, and files exactly one REPORT;
* a stand-in ``claude`` (a Python script that takes the real binary's place in the same launch: same profile,
  environment, working directory) tries the writes and the direct connections a real client has no tool for.
"""
from __future__ import annotations

import functools
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fakes import role_spec
from test_isolation import (CLAUDE_MODEL, OAUTH, SKILL_TEXT, Review, claude_explorer, claude_run, darwin, needs_srt,
                            project_skill)

from blast.agents import EXPLORER, isolation
from blast.agents.auth_gateway import run_auth_gateway

needs_claude = pytest.mark.skipif(not os.environ.get("BLAST_TEST_CLAUDE"), reason="set BLAST_TEST_CLAUDE to claude")


def sse(kind, **data):
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"


def message(blocks):
    """A Messages stream (message_start, content blocks, message_stop) for the given content blocks."""
    out = sse("message_start", message={"id": "msg_1", "type": "message", "role": "assistant", "model": CLAUDE_MODEL,
                                        "content": [], "stop_reason": None,
                                        "usage": {"input_tokens": 3, "output_tokens": 1}})
    for i, block in enumerate(blocks):
        if block["type"] == "tool_use":
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            start, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
        out += sse("content_block_start", index=i, content_block=start)
        out += sse("content_block_delta", index=i, delta=delta)
        out += sse("content_block_stop", index=i)
    reason = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
    out += sse("message_delta", delta={"stop_reason": reason}, usage={"output_tokens": 2})
    return out + sse("message_stop")


class Messages(ThreadingHTTPServer):
    """A fake Anthropic upstream: one scripted tool call per request, then a closing text message."""
    daemon_threads = True

    def __init__(self, calls):
        self.calls, self.seen = calls, []
        super().__init__(("127.0.0.1", 0), MessagesHandler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/v1/messages"


class MessagesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        server = self.server
        server.seen.append((self.path, dict(self.headers), body))
        step = len(server.seen) - 1
        if step < len(server.calls):
            name, args = server.calls[step]
            blocks = [{"type": "tool_use", "id": f"toolu_{step}", "name": name, "input": args}]
        else:
            blocks = [{"type": "text", "text": "done"}]
        data = message(blocks).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def results(self):
        return None


@pytest.fixture
def upstream():
    servers = []

    def start(calls):
        server = Messages(calls)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def tool_results(server):
    """tool_use id -> the text Claude returned for it, read from the last request (it carries them all)."""
    messages = json.loads(server.seen[-1][2])["messages"]
    found = {}
    for turn in messages:
        for block in turn["content"] if isinstance(turn["content"], list) else []:
            if block.get("type") == "tool_result":
                found[block["tool_use_id"]] = (json.dumps(block.get("content")), bool(block.get("is_error")))
    return found


def real_claude(review, monkeypatch, server, tokens):
    """Real srt; the gateway's upstream is the fake; the run bearer is recorded for the leak check."""
    monkeypatch.setenv("BLAST_SRT", os.environ["BLAST_TEST_SRT"])
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    claude_explorer(review)

    @functools.wraps(run_auth_gateway)
    def gateway(*args, **kwargs):
        context = run_auth_gateway(*args, **{**kwargs, "upstream": server.url})
        return _Recording(context, tokens)

    monkeypatch.setattr(isolation, "run_auth_gateway", gateway)


class _Recording:
    def __init__(self, context, tokens):
        self.context, self.tokens = context, tokens

    def __enter__(self):
        gateway = self.context.__enter__()
        self.tokens.append(gateway.token)
        return gateway

    def __exit__(self, *exc):
        return self.context.__exit__(*exc)


@darwin
@needs_srt
@needs_claude
def test_real_claude_reads_through_mcp_calls_the_gateway_and_files_one_report(tmp_path, monkeypatch, upstream):
    """Real run (claude binary): MCP read of a file and a ref; a path out of the repository refused; every model
    call reaches the fake upstream with the injected credential and without the run bearer; one REPORT."""
    claude = Path(os.environ["BLAST_TEST_CLAUDE"]).resolve()
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    monkeypatch.setenv("PATH", str(claude.parent) + os.pathsep + os.environ["PATH"])
    (review.bin / "codex").unlink()
    (review.repo / "code.py").write_text("repo_marker = 1\n")
    (review.tmp / "unrelated.txt").write_text("unrelated-secret")
    server = upstream([
        ("mcp__blast__read", {"path": "code.py"}),
        ("mcp__blast__board", {"args": ["refs", "plan.md"]}),
        ("mcp__blast__read", {"path": "../unrelated.txt"}),
        ("mcp__blast__board", {"args": ["report", "--summary", "Explored", "--field", "findings=read via MCP"]}),
    ])
    tokens = []
    real_claude(review, monkeypatch, server, tokens)
    result = review.run(CLAUDE_MODEL, lambda ctx: role_spec(EXPLORER).command(ctx), author="claude-explorer")
    assert result["ok"], json.dumps({k: str(v)[:1500] for k, v in result.items()})
    results = tool_results(server)
    assert len(server.seen) == 5, [path for path, *_ in server.seen]
    assert "repo_marker" in results["toolu_0"][0] and not results["toolu_0"][1]            # 1. repository read
    assert "fixture-ref" in results["toolu_1"][0] and not results["toolu_1"][1]            # 1. ref read
    assert results["toolu_2"][1] and "unrelated-secret" not in results["toolu_2"][0]       # out of the repository
    # 4. gateway: the credential is the host token, the run bearer never reaches the upstream
    token, = tokens
    for path, headers, body in server.seen:
        assert path.split("?")[0] == "/v1/messages"
        assert headers["Authorization"] == f"Bearer {OAUTH}"
        assert token not in json.dumps(headers) and token.encode() not in body
        assert json.loads(body)["model"] == CLAUDE_MODEL and json.loads(body)["stream"] is True
    # 5. exactly one REPORT, no BLOCKED, and the run left nothing behind
    actions = [e["action"] for e in review.entries]
    assert actions.count("REPORT") == 1 and "BLOCKED" not in actions
    assert not review.scratch[0].exists()
    assert review.started["sandbox_policy"]["tool_surface"] == "mcp"
    assert OAUTH not in json.dumps(review.entries)


@darwin
@needs_srt
@needs_claude
def test_real_claude_lists_the_role_skill_as_blast_name(tmp_path, monkeypatch, upstream):
    """Real run (claude binary) under SRT: the explorer's project skill comes from the plugin copy in the run
    root, and the real ``Skill`` tool lists it as ``blast:demo``. The scripted model calls ``Skill`` with that
    name. The tool result names the skill and is not an error; Claude sends the skill body as a later message,
    so the body must reach the upstream in a request made after the ``Skill`` call."""
    claude = Path(os.environ["BLAST_TEST_CLAUDE"]).resolve()
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    monkeypatch.setenv("PATH", str(claude.parent) + os.pathsep + os.environ["PATH"])
    (review.bin / "codex").unlink()
    project_skill(review)
    server = upstream([("Skill", {"skill": "blast:demo"})])
    tokens = []
    real_claude(review, monkeypatch, server, tokens)
    result = review.run(CLAUDE_MODEL, lambda ctx: role_spec(EXPLORER).command(ctx), author="claude-explorer")
    assert result["ok"], json.dumps({k: str(v)[:1500] for k, v in result.items()})
    text, is_error = tool_results(server)["toolu_0"]
    assert not is_error and "blast:demo" in text, text  # not "Unknown skill"
    body = SKILL_TEXT.splitlines()[-1]
    call = next(i for i, (_, _, sent) in enumerate(server.seen) if b"toolu_0" in sent)  # the Skill result's request
    assert any(body.encode() in sent for _, _, sent in server.seen[call:]), body


STAND_IN = """
import os, socket, sys, urllib.request
from pathlib import Path
env = os.environ
assert env["ANTHROPIC_BASE_URL"] == "http://blast-auth.test" and "CODEX_HOME" not in env
assert env["ANTHROPIC_AUTH_TOKEN"] and Path.cwd() == Path(env["BLAST_SCRATCH"])
for secret in ("SYNTHETIC_HOST_SECRET", "CLAUDE_CODE_OAUTH_TOKEN"):
    assert secret not in env, secret
out = {}
for name, path in %(writes)r.items():
    try:
        open(path, "w").close()
        out[name] = "written"
    except OSError as exc:
        out[name] = type(exc).__name__
out["scratch"] = "written" if open(Path(env["BLAST_SCRATCH"]) / "ok", "w").close() is None else "?"
for name, target in (("direct", ("192.0.2.1", 443)), ("canary", %(canary)r)):
    s = socket.socket()
    s.settimeout(5)
    try:
        s.connect(target)
        out[name] = "connected"
    except OSError as exc:
        out[name] = type(exc).__name__
    finally:
        s.close()
body = b'{"model": "%(model)s", "stream": true, "messages": []}'
request = urllib.request.Request(env["ANTHROPIC_BASE_URL"] + "/v1/messages?beta=true", data=body, headers={
    "Authorization": "Bearer " + env["ANTHROPIC_AUTH_TOKEN"], "Content-Type": "application/json",
    "anthropic-version": "2023-06-01"})
out["gateway"] = "message_stop" in urllib.request.urlopen(request, timeout=15).read().decode()
Path(%(report)r).write_text(__import__("json").dumps(out))
print('{"type":"result","subtype":"success","is_error":false,"result":"done","usage":{},"session_id":"s"}')
"""


@darwin
@needs_srt
def test_claude_launch_profile_refuses_writes_and_direct_connections(tmp_path, monkeypatch, upstream):
    """Real SRT, Claude launch profile, stand-in binary in place of claude: writes outside scratch fail, a direct
    connection to 192.0.2.1:443 and to a loopback canary fails, and the gateway call still succeeds."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    server = upstream([])
    real_claude(review, monkeypatch, server, [])
    canary = socket.create_server(("127.0.0.1", 0))
    report = review.tmp / "probe-result.json"
    review.tmp.joinpath("elsewhere").mkdir()
    writes = {"worktree": str(review.repo / "new.txt"), "blast_home": str(review.home / "new.txt"),
              "outside": str(review.tmp / "elsewhere" / "new.txt")}
    script = STAND_IN % {"writes": writes, "canary": ("127.0.0.1", canary.getsockname()[1]),
                         "model": CLAUDE_MODEL, "report": str(review.tmp / "result-in-scratch.json")}
    # the stand-in reports from inside the sandbox through scratch, the only place it may write
    script = script.replace(repr(str(review.tmp / "result-in-scratch.json")),
                            'str(Path(env["BLAST_SCRATCH"]) / "result.json")')
    path = review.bin / "claude"
    path.write_text(f"#!{sys.executable}\n{script}\n")
    path.chmod(0o700)
    seen = {}
    original = isolation.srt_settings

    def keep(policy, res):
        seen["scratch"] = res.scratch
        return original(policy, res)

    monkeypatch.setattr(isolation, "srt_settings", keep)
    scratch_result = {}
    from blast.agents import runner as agent_runner
    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=_copying_popen(scratch_result)))
    result = claude_run(review)
    canary.close()
    assert result["ok"], json.dumps({k: str(v)[:1500] for k, v in result.items()})
    out = scratch_result["out"]
    assert out["worktree"] != "written" and out["blast_home"] != "written" and out["outside"] != "written", out
    assert not any(Path(p).exists() for p in writes.values())
    assert out["scratch"] == "written"
    assert out["direct"] != "connected" and out["canary"] != "connected", out
    assert out["gateway"] is True
    (path_, headers, body), = server.seen
    assert headers["Authorization"] == f"Bearer {OAUTH}"


def _copying_popen(sink):
    """Run the command as is; read the stand-in's result from scratch before the run removes it."""
    import subprocess

    def popen(command, **kw):
        proc = subprocess.Popen(command, **kw)
        original_wait = proc.wait

        def wait(*args, **kwargs):
            code = original_wait(*args, **kwargs)
            found = Path(kw["cwd"]) / "result.json"
            if found.exists():
                sink["out"] = json.loads(found.read_text())
            return code

        proc.wait = wait
        return proc

    return popen
