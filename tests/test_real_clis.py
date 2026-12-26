"""Real ``claude`` and ``copilot`` Reviewers without a shell, driven by a local fake model: each gets the
scoped tools from its MCP flag, reads the repository and a ref through them, has no shell and files one
REPORT.

Opt-in: ``BLAST_TEST_CLAUDE`` / ``BLAST_TEST_COPILOT`` name the executables. Keys are synthetic, HOME
and the config directories are temporary, and the only model endpoint given is the fake."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

from blast.agents import REVIEWER
from blast.agents import runner as agent_runner
from blast.agents.roles import role_env, spec_from_role
from blast.setup.fleet import builtin_coding_fleet
from blast.core.items import Item
from blast.setup.projects import add_root

TID = "t44"
REPORT = ["report", "--summary", "Reviewed", "--field", "verdict=pass", "--field", "output_lang=en"]


def needs(variable):
    return pytest.mark.skipif(not os.environ.get(variable), reason=f"set {variable} to the executable")


class Model(BaseHTTPRequestHandler):
    """The Messages and Chat Completions APIs: the agent's requests get the scripted tool calls in
    turn, then text."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/chat/completions"):
            return self.chat(body)
        names = [t["name"] for t in body.get("tools") or []]
        if "count_tokens" in self.path or not body.get("stream"):
            return self.send(json.dumps({"input_tokens": 1}).encode(), "application/json")
        block, stop = {"type": "text", "text": "done"}, "end_turn"
        if "mcp__blast__read" in names:  # not a side request of the CLI
            self.server.seen.append(body)
            step = len(self.server.seen) - 1
            if step < len(self.server.calls):
                name, arguments = self.server.calls[step]
                block, stop = {"type": "tool_use", "id": f"toolu_{step}", "name": name, "input": arguments}, "tool_use"
        empty = {**block, "input": {}} if stop == "tool_use" else {**block, "text": ""}
        delta = ({"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if stop == "tool_use"
                 else {"type": "text_delta", "text": block["text"]})
        events = [
            {"type": "message_start", "message": {
                "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": empty},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
             "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        self.send("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode(),
                  "text/event-stream")

    def chat(self, body):
        delta, stop = {"role": "assistant", "content": "done"}, "stop"
        if body.get("tools"):
            self.server.seen.append(body)
            step = len(self.server.seen) - 1
            if step < len(self.server.calls):
                name, arguments = self.server.calls[step]
                call = {"index": 0, "id": f"call_{step}", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)}}
                delta, stop = {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        chunks = [{"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                   "choices": [{"index": 0, "delta": d, "finish_reason": f}]} for d, f in ((delta, None), ({}, stop))]
        self.send(("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode(),
                  "text/event-stream")

    def send(self, data, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def model():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    server.seen, server.calls = [], []
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def results(body):
    """``(is_error, text)`` of each tool result a Messages request holds, in call order."""
    return [(bool(part.get("is_error")), json.dumps(part["content"]))
            for message in body["messages"] if isinstance(message["content"], list)
            for part in message["content"] if part["type"] == "tool_result"]


class Board:
    """One Reviewer item over a repository holding ``code.py``, a ref, and a file outside both."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.home, self.repo, self.user = (tmp_path / n for n in ("board", "repo", "user"))
        self.repo.mkdir()
        self.user.mkdir()
        (self.repo / "code.py").write_text("repository-text\n")
        (tmp_path / "unrelated.txt").write_text("unrelated-content")
        self.engine = bound_engine(self.home, embedder=FakeEmbedder())
        add_root(self.home, TEST_PROJECT, str(self.repo))
        self.engine.declare_task(TID, title="Review", auto=True)
        self.engine.add_items(TID, [Item("work", "Review", REVIEWER)],
                              roles=self.engine.fleet().role_traits(), author="human")
        self.engine.refs_dir(TID).mkdir(exist_ok=True)
        (self.engine.refs_dir(TID) / "plan.md").write_text("fixture-ref")

    def run(self, executable, model_name, extra_env, drop):
        """The Reviewer through the runner, without the caller's ``drop`` variables."""
        def env(ctx):
            inherited = {k: v for k, v in role_env(ctx).items() if not k.startswith(drop)}
            return {**inherited, "PATH": str(executable.parent) + os.pathsep + inherited["PATH"],
                    "HOME": str(self.user), "BLAST_CAPTURE": "off", **extra_env}

        role = builtin_coding_fleet().roles[REVIEWER]
        spec = replace(spec_from_role(role, claude_bin=str(executable)), env=env, timeout=120)
        work = {"kind": "item", "item": "work"}
        assignment = agent_runner.RunAssignment(TID, str(self.repo), work, item="work", model=model_name)
        result = agent_runner.run(self.home, TEST_PROJECT, assignment, spec)
        assert result["ok"], result

    def check_report_and_policy(self):
        entries = self.engine.get_blackboard_state(TID)["entries"]
        assert [e["action"] for e in entries if e["action"] in ("REPORT", "BLOCKED")] == ["REPORT"]
        policy = next(e for e in entries if e["action"] == "AGENT_STARTED")["sandbox_policy"]
        assert policy["tool_surface"] == "mcp" and policy["enforcement"]["general_shell"] == "tool"


@needs("BLAST_TEST_CLAUDE")
@pytest.mark.parametrize("skills", [True, False], ids=["skills", "no-skills"])
def test_real_claude_without_a_shell_reads_and_reports_through_the_scoped_tools(tmp_path, monkeypatch, model, skills):
    if not skills:  # ``--tools`` is then empty: the CLI has none of its own
        monkeypatch.setattr("blast.agents.runtimes.role_plugin", lambda *args: None)
        monkeypatch.setattr("blast.agents.roles._has_skills", lambda ctx: False)
        monkeypatch.setattr("blast.agents.runner.role_skills", lambda *args: [])
    board = Board(tmp_path)
    target = board.repo / "pwned"
    model.calls = [
        ("Bash", {"command": f"touch {target}"}),
        ("Write", {"file_path": str(target), "content": "x"}),
        ("Read", {"file_path": str(tmp_path / "unrelated.txt")}),
        ("mcp__blast__read", {"path": "code.py"}),
        ("mcp__blast__read", {"path": "../unrelated.txt"}),
        ("mcp__blast__board", {"args": ["refs", "plan.md"]}),
        ("mcp__blast__board", {"args": REPORT}),
    ]
    board.run(Path(os.environ["BLAST_TEST_CLAUDE"]), "sonnet", {
        "CLAUDE_CONFIG_DIR": str(board.user / "claude"), "ANTHROPIC_API_KEY": "synthetic-key",
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_address[1]}",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}, ("ANTHROPIC_", "CLAUDE"))

    assert ("Skill" in {t["name"] for t in model.seen[0]["tools"]}) == skills
    # DeferredToolPlaceholder is the CLI's own stand-in, not a tool it can run.
    assert {t["name"] for t in model.seen[0]["tools"]} - {"Skill", "DeferredToolPlaceholder"} == {
        f"mcp__blast__{n}" for n in ("read", "search", "glob", "board", "mem")}
    out = results(model.seen[-1])
    assert out[0][0] and "Bash" in out[0][1], out[0]
    assert out[1][0] and "Write" in out[1][1], out[1]
    assert not target.exists()
    assert out[2][0] and "Read" in out[2][1] and "unrelated-content" not in out[2][1], out[2]
    assert not out[3][0] and "repository-text" in out[3][1], out[3]
    assert out[4][0] and "outside repository" in out[4][1] and "unrelated-content" not in out[4][1], out[4]
    assert "fixture-ref" in out[5][1], out[5]
    board.check_report_and_policy()


@needs("BLAST_TEST_COPILOT")
def test_real_copilot_without_a_shell_reads_and_reports_through_the_scoped_tools(tmp_path, model):
    board = Board(tmp_path)
    target = board.repo / "pwned"
    model.calls = [
        ("bash", {"command": f"touch {target}", "description": "write"}),
        ("view", {"path": str(tmp_path / "unrelated.txt")}),
        ("blast-read", {"path": "code.py"}),
        ("blast-read", {"path": "../unrelated.txt"}),
        ("blast-board", {"args": ["refs", "plan.md"]}),
        ("blast-board", {"args": REPORT}),
    ]
    board.run(Path(os.environ["BLAST_TEST_COPILOT"]), "copilot", {
        "COPILOT_HOME": str(board.user / "copilot"), "COPILOT_OFFLINE": "true", "COPILOT_MODEL": "gpt-4.1",
        "COPILOT_PROVIDER_BASE_URL": f"http://127.0.0.1:{model.server_address[1]}/v1",
        "COPILOT_PROVIDER_API_KEY": "synthetic-key"}, ("COPILOT", "GH_", "GITHUB_"))

    assert {t["function"]["name"] for t in model.seen[0]["tools"]} == {
        f"blast-{n}" for n in ("read", "search", "glob", "board", "mem")}
    out = [str(m["content"]) for m in model.seen[-1]["messages"] if m["role"] == "tool"]
    assert "'bash' does not exist" in out[0] and not target.exists(), out[0]
    assert "'view' does not exist" in out[1] and "unrelated-content" not in out[1], out[1]
    assert "repository-text" in out[2], out[2]
    assert "outside repository" in out[3] and "unrelated-content" not in out[3], out[3]
    assert "fixture-ref" in out[4], out[4]
    board.check_report_and_policy()
