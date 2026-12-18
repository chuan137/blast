"""Offline feasibility fixtures for PreToolUse hooks (t189, docs/design/agent-runtime.md "Hooks can explain or
stop individual tool requests") and for Inbox grants (blast/core/permissions.py).

Synthetic events only: nothing here runs git push, python -c or bash -c; commands are strings handed to the
existing guard (blast/agents/buddy_guard.py), which is the only hook adapter in the repository. No parser is
written here: ``_tool_and_command`` only picks the field each runtime puts the command in.

COVERAGE MATRIX (what the fixtures below pin down)
  runtime  event shape                                   command carried as          guard understands it
  claude   {tool_name, tool_input:{command}}             raw string                  yes (native)
  codex    {hook_event_name, tool_name, tool_input}      raw string (Bash tool)      yes, same shape as Claude
  copilot  {toolName, toolArgs: "<json string>"}         raw string inside a string  NO natively: fails closed
  any      tool_input.command is a list (argv)           structured argv             NO: denied (never guessed)
Synthetic shapes for Codex and Copilot are reconstructions from each CLI's documented hook contract, not
captured from a real run: they are NOT verified against the installed binaries.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from blast.agents import buddy_guard
from blast.agents.buddy_guard import tool_allowed
from blast.core.permissions import DECISION, REQUEST, USED, decide, read_external_ref

GUARD = Path(buddy_guard.__file__)

# commands are inert strings; the guard only reads them
PUSH = "git push origin main"
PYC = "python -c 'print(1)'"
BASHC = "bash -c 'echo hi'"
LOG = "git log --oneline"


def claude_event(command):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
            "session_id": "s", "cwd": "/x"}


def codex_event(command):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
            "session_id": "s", "turn_id": "u", "cwd": "/x", "model": "m"}


def copilot_event(command):
    # Copilot CLI preToolUse: camelCase keys, tool arguments as a JSON *string*
    return {"toolName": "bash", "toolArgs": json.dumps({"command": command}), "timestamp": 1, "cwd": "/x"}


def _tool_and_command(event):
    """Pick the command field of each runtime's event. Not a shell parser: no command text is interpreted."""
    if "tool_name" in event:
        return event["tool_name"], event["tool_input"]
    return event["toolName"].capitalize(), json.loads(event["toolArgs"])


def run_hook(event_text, cwd, env=None, timeout=10):
    """Run the guard as a hook would; a timeout counts as deny (fail closed), as does anything but exit 0."""
    try:
        res = subprocess.run([sys.executable, str(GUARD)], input=event_text, capture_output=True, text=True,
                             cwd=cwd, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return "deny", "timeout"
    return ("allow" if res.returncode == 0 else "deny"), res.stderr


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    return str(tmp_path / "r")


# ------------------------------------------------------------------ allow / deny per runtime and command

@pytest.mark.parametrize("make", [claude_event, codex_event])
@pytest.mark.parametrize("command,verdict", [(PUSH, "deny"), (PYC, "deny"), (BASHC, "deny"), (LOG, "allow")])
def test_native_shapes_allow_and_deny(repo, make, command, verdict):
    assert run_hook(json.dumps(make(command)), repo)[0] == verdict


@pytest.mark.parametrize("command", [PUSH, PYC, BASHC, LOG])
def test_copilot_shape_is_denied_by_existing_adapter(repo, command):
    """Boundary: the guard reads ``tool_name``; Copilot's camelCase event has none, so even a plain
    ``git log`` is denied. Fail closed, but a Copilot adapter would need its own field mapping."""
    verdict, why = run_hook(json.dumps(copilot_event(command)), repo)
    assert verdict == "deny" and "guard failed" in why


@pytest.mark.parametrize("command,expected", [(PUSH, False), (PYC, False), (BASHC, False), (LOG, True)])
def test_copilot_after_field_mapping_matches_claude(repo, monkeypatch, command, expected):
    """With only the field mapping done, the Copilot string reaches the same decision as the other runtimes."""
    monkeypatch.chdir(repo)
    tool, tool_input = _tool_and_command(copilot_event(command))
    assert tool_allowed(tool, tool_input, {}) is expected


# ------------------------------------------------------------------ structured argv vs raw string

@pytest.mark.parametrize("argv", [["git", "log", "--oneline"], ["git", "push"], ["bash", "-c", "x"]])
def test_structured_argv_is_not_recognized_and_is_denied(repo, argv):
    """Boundary: ``command`` as a list is not a str, so even a harmless argv is denied. No guess, no parser."""
    assert run_hook(json.dumps(claude_event(argv)), repo)[0] == "deny"


@pytest.mark.parametrize("command", [
    "git log; git push origin main", "git log && git push", "git log | sh", "git log $(git push)",
    "git log `git push`", "git log\ngit push", "git log --output=/tmp/x",
])
def test_raw_string_chains_are_denied(repo, command):
    """Raw strings that hide a second command are refused by the guard's existing whole-string check."""
    assert run_hook(json.dumps(claude_event(command)), repo)[0] == "deny"


def test_uncovered_tools_are_denied_by_default(repo):
    """Only Bash and doc-writing tools are known; any other tool name (e.g. a web fetch) is denied."""
    event = {"tool_name": "WebFetch", "tool_input": {"url": "https://example.invalid"}}
    assert run_hook(json.dumps(event), repo)[0] == "deny"


# ------------------------------------------------------------------ timeout, invalid responses, unattended

def test_hook_timeout_is_a_deny(tmp_path):
    slow = tmp_path / "slow.py"
    slow.write_text("import time\ntime.sleep(30)\n")
    start = time.time()
    res = subprocess.run
    try:
        res([sys.executable, str(slow)], input="{}", capture_output=True, text=True, timeout=0.3)
        verdict = "allow"
    except subprocess.TimeoutExpired:
        verdict = "deny"
    assert verdict == "deny" and time.time() - start < 5
    # and the guard-side wrapper maps it the same way
    assert run_hook("{}", str(tmp_path), timeout=0.0001)[0] == "deny"


@pytest.mark.parametrize("text", [
    "", "not json", "[]", "null", "{}", '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": null}',
    '{"tool_name": "Bash", "tool_input": {}}', '{"tool_name": "Bash", "tool_input": {"command": 7}}',
    '{"tool_name": null, "tool_input": {"command": "git log"}}', '{"tool_name": "Bash", "tool_input": {"command": "git log"',
])
def test_invalid_events_are_denied(repo, text):
    verdict, why = run_hook(text, repo)
    assert verdict == "deny" and why


def test_allow_writes_nothing_and_deny_explains(repo):
    ok = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(claude_event(LOG)), capture_output=True,
                        text=True, cwd=repo)
    bad = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(claude_event(PUSH)), capture_output=True,
                         text=True, cwd=repo)
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, "", "")
    assert bad.returncode == 2 and "may not do this" in bad.stderr
    assert "origin" not in bad.stderr  # the refused command text is not echoed back


def test_unattended_guard_never_prompts(repo):
    """No stdin tty and no human: the guard answers from the event alone and exits (no blocking prompt)."""
    res = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(claude_event(PUSH)), capture_output=True,
                         text=True, cwd=repo, timeout=10)
    assert res.returncode == 2 and res.stdout == ""


# ------------------------------------------------------------------ Inbox grants bind to run and request

def _setup(engine, tmp_path):
    engine.declare_task("t1", title="One")
    engine.declare_task("t2", title="Two")
    refs = engine.refs_dir("t2")
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "a.txt").write_text("alpha")
    (refs / "b.txt").write_text("beta")
    policy = {"board_ops": ["ref"], "external_refs": True}

    def start(item):
        return engine.start_run("t1", "explorer", lambda t, tasks: {"sandbox_policy": policy}, timeout=60,
                                item=item)["id"]
    return start


def _requests(engine):
    return [e for e in engine.get_blackboard_state("t1")["entries"] if e["action"] == REQUEST]


def _ask(engine, run, ref="refs/t2/a.txt"):
    with pytest.raises(ValueError) as err:
        read_external_ref(engine, "t1", run, ref, "need it", 1000)
    return str(err.value)


def test_pending_request_stays_denied_without_a_human(engine, tmp_path):
    run = _setup(engine, tmp_path)("w1")
    assert "requested in Inbox" in _ask(engine, run)
    assert "pending in Inbox" in _ask(engine, run)  # unattended retry: still no content
    assert len(_requests(engine)) == 1


def test_grant_is_bound_to_its_run(engine, tmp_path):
    start = _setup(engine, tmp_path)
    run_a, run_b = start("w1"), start("w2")
    _ask(engine, run_a)
    decide(engine, "t1", _requests(engine)[0]["id"], "run")
    assert read_external_ref(engine, "t1", run_a, "refs/t2/a.txt", "again", 1000)["content"] == "alpha"
    # the other run gets no content from run A's grant and files its own request
    assert "requested in Inbox" in _ask(engine, run_b)
    assert [r["started"] for r in _requests(engine)] == [run_a, run_b]


def test_once_grant_serves_one_call_only(engine, tmp_path):
    run = _setup(engine, tmp_path)("w1")
    _ask(engine, run)
    decide(engine, "t1", _requests(engine)[0]["id"], "once")
    assert read_external_ref(engine, "t1", run, "refs/t2/a.txt", "r", 1000)["content"] == "alpha"
    assert "requested in Inbox" in _ask(engine, run)  # a second call is a new request
    used = [e for e in engine.get_blackboard_state("t1")["entries"] if e["action"] == USED]
    assert len(used) == 1 and len(_requests(engine)) == 2


def test_grant_is_bound_to_the_resource_and_content(engine, tmp_path):
    run = _setup(engine, tmp_path)("w1")
    _ask(engine, run)
    decide(engine, "t1", _requests(engine)[0]["id"], "run")
    assert "requested in Inbox" in _ask(engine, run, "refs/t2/b.txt")  # another file: not covered
    (engine.refs_dir("t2") / "a.txt").write_text("changed")
    assert "requested in Inbox" in _ask(engine, run)  # same path, new bytes: not covered


def test_deny_is_final_and_a_decision_cannot_be_replayed(engine, tmp_path):
    run = _setup(engine, tmp_path)("w1")
    _ask(engine, run)
    rid = _requests(engine)[0]["id"]
    decide(engine, "t1", rid, "deny")
    assert "denied" in _ask(engine, run)
    with pytest.raises(ValueError, match="already decided"):
        decide(engine, "t1", rid, "run")
    with pytest.raises(ValueError, match="unknown"):
        decide(engine, "t1", "t1.999", "run")
    with pytest.raises(ValueError, match="once, run or deny"):
        decide(engine, "t1", rid, "allow")


def test_grant_dies_with_the_run_and_cannot_be_decided_late(engine, tmp_path):
    run = _setup(engine, tmp_path)("w1")
    _ask(engine, run)
    rid = _requests(engine)[0]["id"]
    engine.finish_run("t1", run, "ok")
    with pytest.raises(ValueError, match="expired"):
        decide(engine, "t1", rid, "run")
    with pytest.raises(ValueError, match="expired"):
        read_external_ref(engine, "t1", run, "refs/t2/a.txt", "r", 1000)


def test_malformed_or_own_task_refs_never_create_a_request(engine, tmp_path):
    run = _setup(engine, tmp_path)("w1")
    for ref in ["refs/t1/a.txt", "refs/t2/../t3/x", "../x", "refs/t2/", "refs/t2/a.txt\n", 7]:
        with pytest.raises(ValueError, match="expected a full refs"):
            read_external_ref(engine, "t1", run, ref, "r", 1000)
    assert _requests(engine) == []
