"""A scripted stand-in for Claude Code, for the end-to-end tests.

It talks to ``$ANTHROPIC_BASE_URL`` the way Claude Code does: the Messages API, streamed,
the whole conversation on every request, tools declared, a tool loop until the model ends
the turn, ``<system-reminder>`` blocks in user messages, plus the side traffic of a real
session (a role=system context message after the first prompt, a tool-less title request, a count_tokens call before each turn, and after each turn
a suggestion-mode side call: the conversation plus one injected prompt, tools declared, which
is not kept in the conversation). Tools are not
run; their output comes from ``TOOL_OUTPUT``.

    python tests/fake_agent.py "first request" "second request" ...

Importable too (``Agent``), so in-process tests can drive it and compare bytes.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

SESSION_HEADER = "X-Claude-Code-Session-Id"
SYSTEM = [{"type": "text", "text": "You are Claude Code, a coding agent."}]
TOOLS = [{"name": "Bash", "description": "Run a shell command",
          "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]
SUGGESTION = "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"
# After the first prompt Claude Code adds a role=system message: hook output, environment, skills.
CONTEXT = ("SessionStart:startup hook success: project test\n\n# Environment\nYou have been invoked in the "
           "following environment: \n - Primary working directory: /work\n - Platform: linux")
REMINDER = "<system-reminder>The date is 2026-10-20. Do not mention this reminder.</system-reminder>"

# command -> (output, is_error)
TOOL_OUTPUT: Dict[str, Tuple[str, bool]] = {
    "pytest -q tests/test_gateway.py": (
        "F\nE   OSError: [Errno 98] Address already in use: ('0.0.0.0', 8443)\n1 failed in 0.21s", True),
    "lsof -i :8443": ("COMMAND  PID USER   FD   TYPE NODE NAME\nnginx   4242 root    6u  IPv4  TCP *:8443 (LISTEN)",
                      False),
}


def parse_stream(raw: bytes) -> Dict[str, Any]:
    """The assistant message from an Anthropic SSE stream: {content, stop_reason}."""
    blocks: Dict[int, Dict[str, Any]] = {}
    partial: Dict[int, str] = {}
    stop = None
    for frame in raw.decode("utf-8").split("\n\n"):
        data = "".join(line[5:].strip() for line in frame.splitlines() if line.startswith("data:"))
        if not data:
            continue
        ev = json.loads(data)
        t = ev.get("type")
        if t == "content_block_start":
            blocks[ev["index"]] = dict(ev["content_block"])
        elif t == "content_block_delta":
            d = ev["delta"]
            if d.get("type") == "text_delta":
                blocks[ev["index"]]["text"] = blocks[ev["index"]].get("text", "") + d["text"]
            elif d.get("type") == "input_json_delta":
                partial[ev["index"]] = partial.get(ev["index"], "") + d["partial_json"]
        elif t == "message_delta":
            stop = ev["delta"].get("stop_reason")
    for i, js in partial.items():
        blocks[i]["input"] = json.loads(js or "{}")
    return {"content": [blocks[i] for i in sorted(blocks)], "stop_reason": stop}


class Agent:
    def __init__(self, base_url: str, session_id: Optional[str] = None, max_steps: int = 8):
        self.base_url = base_url.rstrip("/")
        self.session_id = session_id
        self.max_steps = max_steps
        self.messages: List[Dict[str, Any]] = []
        self.received: List[bytes] = []  # raw /v1/messages replies, in order
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, path: str, body: Dict[str, Any]) -> bytes:
        headers = {"Content-Type": "application/json", "x-api-key": "sk-ant-test",
                   "anthropic-version": "2023-06-01"}
        if self.session_id:
            headers[SESSION_HEADER] = self.session_id
        req = urllib.request.Request(self.base_url + path, data=json.dumps(body).encode(), headers=headers,
                                     method="POST")
        with self._opener.open(req, timeout=30) as r:
            return r.read()

    def _request(self, messages: List[Dict[str, Any]], tools: bool = True, main: bool = True) -> Dict[str, Any]:
        if main and messages and isinstance(messages[-1].get("content"), list):
            # Claude Code marks the last message of a main-loop request for caching; side calls don't
            last = dict(messages[-1], content=[dict(b) for b in messages[-1]["content"]])
            last["content"][-1]["cache_control"] = {"type": "ephemeral"}
            messages = messages[:-1] + [last]
        body: Dict[str, Any] = {"model": "claude-sonnet-test", "max_tokens": 4096, "stream": True,
                                "system": SYSTEM, "messages": messages}
        if tools:
            body["tools"] = TOOLS
        raw = self._post("/v1/messages?beta=true", body)
        self.received.append(raw)
        return parse_stream(raw)

    def title(self, text: str) -> str:
        """Claude Code's session-title call: no tools, so not an agent turn."""
        reply = self._request([{"role": "user", "content": f"Write a 5-word title for: {text}"}], tools=False)
        return "".join(b.get("text", "") for b in reply["content"] if b["type"] == "text")

    def suggest(self) -> str:
        """Claude Code's suggestion-mode side call: a fork of the conversation, not part of it."""
        reply = self._request(self.messages + [{"role": "user", "content": SUGGESTION}], main=False)
        return "".join(b.get("text", "") for b in reply["content"] if b["type"] == "text")

    def turn(self, text: str) -> str:
        """One user request, run through the tool loop; the final answer."""
        first = not self.messages
        self.messages.append({"role": "user", "content": [{"type": "text", "text": REMINDER},
                                                          {"type": "text", "text": text}]})
        if first:
            self.messages.append({"role": "system", "content": [{"type": "text", "text": CONTEXT}]})
        self._post("/v1/messages/count_tokens", {"model": "claude-sonnet-test", "messages": self.messages})
        for _ in range(self.max_steps):
            reply = self._request(self.messages)
            self.messages.append({"role": "assistant", "content": reply["content"]})
            uses = [b for b in reply["content"] if b["type"] == "tool_use"]
            if reply["stop_reason"] != "tool_use" or not uses:
                self.suggest()
                return "".join(b.get("text", "") for b in reply["content"] if b["type"] == "text")
            results = []
            for u in uses:
                out, err = TOOL_OUTPUT.get(u["input"].get("command", ""), ("(no output)", False))
                results.append({"type": "tool_result", "tool_use_id": u["id"],
                                "content": [{"type": "text", "text": out}], "is_error": err})
            self.messages.append({"role": "user", "content": results})
        raise RuntimeError("agent: tool loop did not end")


def main(argv: List[str]) -> int:
    agent = Agent(os.environ["ANTHROPIC_BASE_URL"], os.environ.get("FAKE_AGENT_SESSION"))
    if argv:
        print(agent.title(argv[0]))
    for text in argv:
        print(agent.turn(text))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
