"""Measure Codex hook decisions with a local Responses fixture and a harmless shell marker."""
import json
import shlex
import sys

import pytest

from blast.agents.runtimes import CodexRuntime
from test_auth_gateway import provider  # noqa: F401
from test_isolation import (EXPLORER_MODEL, Review, Turns, _tool_outputs, darwin,
                            needs_codex, needs_srt, pilot, real, real_codex)


def decision(value):
    payload = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": value,
                                      "permissionDecisionReason": "PROBE_DECISION"}}
    return "echo " + shlex.quote(json.dumps(payload))


def check_event():
    # Report only a fixed marker. Never echo the hook payload.
    code = """import json, sys
e = json.load(sys.stdin)
assert e["hook_event_name"] == "PreToolUse" and e["tool_name"] == "Bash"
assert e["tool_input"]["command"] == "echo OK$((40+2))"
print("SHAPE_CHECKED", file=sys.stderr)
sys.exit(2)"""
    return shlex.join([sys.executable, "-I", "-c", code])


@darwin
@needs_codex
@needs_srt
# Observations on 0.178.0, not requirements that future versions must fail open.
@pytest.mark.parametrize("handler,blocked_by", [
    (None, None),
    (check_event(), "SHAPE_CHECKED"),
    ("echo DENIED_BY_PROBE >&2; exit 2", "DENIED_BY_PROBE"),
    ("exit 1", None),
    ("echo invalid", None),
    ("sleep 3 && exit 2", None),
    (decision("deny"), "PROBE_DECISION"),
    (decision("ask"), None),
    (decision("allow"), None),
])
def test_pre_tool_use(tmp_path, monkeypatch, provider, handler, blocked_by):  # noqa: F811
    review = Review(tmp_path, monkeypatch, role="explorer")
    pilot(review)
    real(review, monkeypatch, provider)
    real_codex(review, monkeypatch)
    provider.events = Turns(provider, [
        ("exec_command", {"cmd": "echo OK$((40+2))"}),
        ("board", {"args": ["report", "--summary", "Explored", "--field", "findings=probe"]}),
    ])

    def command(ctx):
        hook = {}
        if handler:
            action = {"type": "command", "command": handler, "timeout": 1}
            hook = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [action]}]}}
        return CodexRuntime().build_command(ctx, prompt="Explore", system="Explore",
                                            model=EXPLORER_MODEL, hook=hook)

    result = review.run(EXPLORER_MODEL, command)
    assert result["ok"], result.get("result")
    output = _tool_outputs(provider)["c0"]
    if blocked_by:
        assert blocked_by in output and "OK42" not in output
    else:
        assert "OK42" in output, output
