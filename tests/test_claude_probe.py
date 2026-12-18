"""Offline probe of a real Claude CLI as a Reviewer: what runs, and where it is blocked.

Set BLAST_TEST_CLAUDE to the claude executable (and BLAST_TEST_SRT to srt for the sandbox probe).
Only temporary directories, a synthetic key and loopback stubs are used; no real login, no
external model. Production routing and limits are untouched, and no fixture files a report for
Claude: a REPORT counts only when Claude's own tool call produced it.

* ``test_minimal_messages_request`` (no SRT): the request Claude sends, in a clean HOME.
* ``test_srt_claude_is_blocked_at_the_model_gateway`` (SRT): the same request through the
  sandbox's only model route. It is an expected failure, never a pass, until the gateway
  serves Claude. Submitting a report through MCP is not attempted before that works.
"""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blast.agents import isolation
from test_auth_gateway import provider  # noqa: F401
from test_isolation import Review, darwin, needs_srt, real

needs_claude = pytest.mark.skipif(not os.environ.get("BLAST_TEST_CLAUDE"),
                                  reason="set BLAST_TEST_CLAUDE to claude")
KEY = "sk-ant-synthetic-probe"


def sse(kind, **data):
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode()


def reply_text(text):
    usage = {"input_tokens": 1, "output_tokens": 1}
    return [
        sse("message_start", message={"id": "msg_1", "type": "message", "role": "assistant", "content": [],
                                      "model": "synthetic-model", "stop_reason": None, "usage": usage}),
        sse("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        sse("content_block_delta", index=0, delta={"type": "text_delta", "text": text}),
        sse("content_block_stop", index=0),
        sse("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage={"output_tokens": 1}),
        sse("message_stop"),
    ]


class Messages(ThreadingHTTPServer):
    """A loopback Anthropic Messages stub that records every request."""
    daemon_threads = True

    def __init__(self):
        self.seen = []
        super().__init__(("127.0.0.1", 0), MessagesHandler)


class MessagesHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.seen.append((self.path, dict(self.headers), body))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for piece in reply_text("done"):
            self.wfile.write(piece)
        self.close_connection = True


@pytest.fixture
def messages():
    server = Messages()
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def claude_argv(binary, prompt="Say done."):
    return [str(binary), "-p", prompt, "--output-format", "json", "--tools", "",
            "--model", "synthetic-model", "--permission-mode", "dontAsk"]


@needs_claude
def test_minimal_messages_request(tmp_path, monkeypatch, messages):
    """MEASURED: real Claude, clean HOME, synthetic key: POST /v1/messages with a Bearer token."""
    binary = Path(os.environ["BLAST_TEST_CLAUDE"]).resolve(strict=True)
    monkeypatch.setenv("SYNTHETIC_HOST_SECRET", "synthetic-env-value")
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir(), cwd.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(tmp_path),
           "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{messages.server_address[1]}",
           "ANTHROPIC_AUTH_TOKEN": KEY, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    run = subprocess.run(claude_argv(binary), env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stdout[:500] + run.stderr[:500]
    assert json.loads(run.stdout)["result"] == "done"
    paths = {path.split("?")[0] for path, _, _ in messages.seen}
    assert paths == {"/v1/messages"}
    assert all(h.get("Authorization") == f"Bearer {KEY}" for _, h, _ in messages.seen)
    assert b"SYNTHETIC_HOST_SECRET" not in b"".join(b for _, _, b in messages.seen)
    assert list(home.iterdir()), "claude keeps its state in the clean HOME, not the host's"


@darwin
@needs_srt
@needs_claude
def test_srt_claude_is_blocked_at_the_model_gateway(tmp_path, monkeypatch, provider):  # noqa: F811
    """Real Claude inside the real sandbox. The only model route is the auth gateway, which serves
    ``POST /v1/responses``; Claude, given a Bearer token, sends ``/v1/messages``, answered 404.
    The test pins that blocker; it xfails while it holds and fails if the picture changes."""
    binary = Path(os.environ["BLAST_TEST_CLAUDE"]).resolve(strict=True)
    review = Review(tmp_path, monkeypatch)
    real(review, monkeypatch, provider)
    settings = isolation.srt_settings

    def with_claude(policy, res):  # extend only this synthetic worker's executables
        executables = {**res.executables, "runtime": (*res.executables["runtime"], binary)}
        return settings(policy, replace(res, executables=executables,
                                        runtime_reads=(*res.runtime_reads, binary)))

    monkeypatch.setattr(isolation, "srt_settings", with_claude)
    review.codex(f"""
import json, os, subprocess, urllib.error, urllib.request
assert "SYNTHETIC_HOST_SECRET" not in os.environ
base = os.environ["BLAST_MODEL_BASE_URL"]
token = os.environ["BLAST_MODEL_TOKEN"]
raw = urllib.request.Request(base + "/messages?beta=true", data=b"{{}}", headers={{"Authorization": "Bearer " + token}})
try:
    urllib.request.urlopen(raw, timeout=10)
    gateway = 200
except urllib.error.HTTPError as exc:
    gateway = exc.code
env = {{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "HTTP_PROXY", "http_proxy",
        "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "NO_PROXY", "no_proxy")}}
env.update(ANTHROPIC_BASE_URL=base.removesuffix("/v1"), ANTHROPIC_AUTH_TOKEN=token,
           CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
try:
    run = subprocess.run({claude_argv(binary)!r}, env=env, capture_output=True, text=True, timeout=40,
                         stdin=subprocess.DEVNULL)
    answer = run.stdout[:300] if run.returncode == 0 else "exit %d" % run.returncode
    launched = True
except (PermissionError, subprocess.TimeoutExpired) as exc:
    answer, launched = repr(exc), False
assert launched, "claude could not start in the sandbox: " + answer
assert gateway == 404, "gateway answered %s to /v1/messages" % gateway
assert '"result":"done"' not in answer, "claude reached a model: " + answer
print('{{"type":"turn.completed","usage":{{}}}}')
""")
    result = review.run()
    assert result["ok"], result.get("result")
    assert not provider.seen, "a Messages request reached the provider; the blocker changed"
    assert sum(e["action"] == "REPORT" for e in review.entries) == 0
    pytest.xfail("BLOCKED: model gateway serves only POST /v1/responses; Claude sends "
                 "POST /v1/messages (404 'path not allowed'). MCP and report steps are not attempted.")
