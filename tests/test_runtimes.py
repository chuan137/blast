"""The runtime adapter (blast/agents/runtimes.py): moving the ``claude -p`` command and its result
parsing behind ``ClaudeRuntime`` changes no argv and no parsed outcome.

The ``_legacy_*`` functions are the pre-adapter code, copied verbatim from roles.py,
reviewer/role.py and runner._wait; every role (and its comment turn) must build the same argv
through the adapter as through them, and ``parse_result`` must read output as ``_wait`` did."""
import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from blast.agents import CHAIR, DISCUSSANT, EXPLORER, IMPLEMENTER, PLANNER, REVIEWER, REVIEWER_AUTHOR
from blast.agents import roles, runner
from blast.agents.runner import RunContext, _wait
from blast.agents.runtimes import CLAUDE, CLAUDE_MODELS, ISOLATION, ClaudeRuntime, runtime_for
from blast.agents.skills import role_plugin, skill_settings
from blast.reviewer import role as reviewer_role

LEGACY_ISOLATION = ["--strict-mcp-config", "--setting-sources", "project"]


def _skill_args(ctx: RunContext, hook: Dict[str, object], tools: str):
    """The role-skill arguments added since: (--plugin-dir.., settings, tools)."""
    plugin = role_plugin(ctx.home, ctx.project, ctx.task, ctx.role)
    settings = json.dumps({**hook, **skill_settings(ctx.cwd)})
    if plugin is None:
        return [], settings, tools
    return ["--plugin-dir", str(plugin)], settings, f"{tools},Skill"


# -- the pre-adapter code ---------------------------------------------------------------

def _legacy_hook_settings(role: str) -> Dict[str, object]:
    import shlex
    cmd = f"{shlex.quote(sys.executable)} -m blast.agents hook-stop {role}"
    return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 30}]}]}}


def _legacy_claude_command(ctx: RunContext, *, role: str, prompt: str, system: str, tools: str,
                           allowed: List[str], model: Optional[str], claude_bin: str = "claude",
                           hook: Optional[Dict[str, object]] = None,
                           max_budget_usd: Optional[float] = None) -> List[str]:
    plugin_args, settings, tools = _skill_args(ctx, hook or _legacy_hook_settings(role), tools)
    cmd = [
        claude_bin, "-p", prompt,
        "--output-format", "json",
        *LEGACY_ISOLATION,
        *plugin_args,
        "--settings", settings,
        "--tools", tools,
        "--allowed-tools", *allowed,
        "--permission-mode", "dontAsk",
        "--append-system-prompt", system,
    ]
    cmd += ["--resume", ctx.session_id] if ctx.resume else ["--session-id", ctx.session_id]
    if model:
        cmd += ["--model", model]
    if max_budget_usd:
        cmd += ["--max-budget-usd", f"{max_budget_usd:g}"]
    return cmd


def _legacy_reviewer_hook() -> Dict[str, object]:
    import shlex
    cmd = f"{shlex.quote(sys.executable)} -m blast.reviewer hook-stop"
    return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 30}]}]}}


def _legacy_reviewer_build_command(ctx: RunContext, model: Optional[str] = None,
                                   claude_bin: str = "claude") -> List[str]:
    plugin_args, settings, tools = _skill_args(ctx, _legacy_reviewer_hook(), reviewer_role.TOOLS)
    cmd = [
        claude_bin, "-p", reviewer_role.reviewer_prompt(ctx),
        "--output-format", "json",
        *LEGACY_ISOLATION,
        *plugin_args,
        "--settings", settings,
        "--tools", tools,
        "--allowed-tools", *reviewer_role.ALLOWED,
        "--permission-mode", "dontAsk",
        "--append-system-prompt", reviewer_role.system_prompt(ctx),
    ]
    cmd += ["--resume", ctx.session_id] if ctx.resume else ["--session-id", ctx.session_id]
    model = ctx.model or model
    if model:
        cmd += ["--model", model]
    return cmd


def _legacy_parse(stdout, stderr, returncode):
    try:
        res = json.loads(stdout or "")
        if isinstance(res, dict):
            if returncode != 0:
                res = {**res, "is_error": True, "subtype": res.get("subtype") or f"exit_{returncode}"}
            if stderr and not res.get("result"):
                res = {**res, "result": stderr[-2000:]}
            return res
    except (TypeError, ValueError):
        pass
    return {"is_error": True, "subtype": f"exit_{returncode}", "result": (stderr or stdout or "")[-2000:]}


# -- contexts ---------------------------------------------------------------------------

def _item_work(role: str) -> dict:
    return {"kind": "item", "entry": None, "item": "step", "payload": {}, "items": [], "task": {},
            "after": [], "final": False, "title": "Do the step", "role": role, "retry_note": None,
            "reply": None, "spend": {}}


def _comment_work() -> dict:
    return {"kind": "comment", "item": "ask1", "question": "Use sqlite or postgres?", "by": "step",
            "reply": {"reply": "t1.9", "text": "Why not sqlite?", "author": "human", "fresh": False,
                      "refs": [], "earlier": []}}


def _ctx(role: str, work: dict, *, resume: bool, model: Optional[str] = None) -> RunContext:
    author = REVIEWER_AUTHOR if role == REVIEWER else f"claude-{role}"
    return RunContext(home=Path("/h"), project="p", task="t1", role=role, author=author, cwd="/c",
                      work=work, session_id="sid", resume=resume, model=model, item="step")


SPECS = {PLANNER: roles.planner_spec, EXPLORER: roles.explorer_spec, IMPLEMENTER: roles.implementer_spec,
         CHAIR: roles.chair_spec, DISCUSSANT: roles.discussant_spec, REVIEWER: reviewer_role.reviewer_spec}


def _cases():
    for role in SPECS:
        for kind in ("item", "comment"):
            for resume in (False, True):
                for model in (None, "haiku", "claude-opus-4-1"):
                    yield role, kind, resume, model


@pytest.mark.parametrize("role,kind,resume,model", list(_cases()))
def test_argv_is_unchanged_for_every_role_and_comment_turn(monkeypatch, role, kind, resume, model):
    spec = SPECS[role](claude_bin="/bin/claude-x")
    ctx = _ctx(role, _item_work(role) if kind == "item" else _comment_work(), resume=resume, model=model)
    new = spec.command(ctx)
    # The same spec with the pre-adapter builders swapped in (looked up at call time).
    monkeypatch.setattr(roles, "claude_command", _legacy_claude_command)
    monkeypatch.setattr(reviewer_role, "build_command", _legacy_reviewer_build_command)
    old = spec.command(ctx)
    assert new == old
    assert new[0] == "/bin/claude-x"


def test_spec_default_models_are_unchanged(monkeypatch):
    for role, make in SPECS.items():
        ctx = _ctx(role, _item_work(role), resume=False)
        new = make().command(ctx)
        monkeypatch.setattr(roles, "claude_command", _legacy_claude_command)
        monkeypatch.setattr(reviewer_role, "build_command", _legacy_reviewer_build_command)
        assert make().command(ctx) == new
        monkeypatch.undo()


def test_hook_settings_and_isolation_are_unchanged():
    assert ISOLATION == LEGACY_ISOLATION == reviewer_role.ISOLATION
    for role in (PLANNER, EXPLORER, IMPLEMENTER, CHAIR, DISCUSSANT):
        assert roles.hook_settings(role) == _legacy_hook_settings(role)
    assert reviewer_role.hook_settings() == _legacy_reviewer_hook()
    assert ClaudeRuntime.hook_args({"a": 1}) == ["--settings", json.dumps({"a": 1})]


def test_claude_command_golden():
    ctx = _ctx(PLANNER, _item_work(PLANNER), resume=False)
    cmd = roles.claude_command(ctx, role=PLANNER, prompt="P", system="S", tools="Bash,Read", allowed=["Read"],
                               model="opus", hook={"h": 1}, max_budget_usd=0.5)
    plugin_args, settings, tools = _skill_args(ctx, {"h": 1}, "Bash,Read")
    assert plugin_args and tools == "Bash,Read,Skill"
    assert cmd == ["claude", "-p", "P", "--output-format", "json", *LEGACY_ISOLATION, *plugin_args,
                   "--settings", settings, "--tools", tools, "--allowed-tools", "Read", "--permission-mode", "dontAsk",
                   "--append-system-prompt", "S", "--session-id", "sid", "--model", "opus",
                   "--max-budget-usd", "0.5"]


def test_runtime_for_is_claude_for_every_model():
    for model in (*CLAUDE_MODELS, None, "", "claude-sonnet-4-5", "something-else"):
        assert runtime_for(model) is CLAUDE


# -- parse_result -----------------------------------------------------------------------

PARSE_CASES = [
    (json.dumps({"session_id": "s", "is_error": False, "subtype": "success", "result": "ok",
                 "usage": {"input_tokens": 3}, "total_cost_usd": 0.1, "modelUsage": {"m": {}}}), "", 0),
    (json.dumps({"result": "partial", "subtype": "error_max_budget_usd"}), "warn", 1),
    (json.dumps({"result": ""}), "boom" * 1000, 2),
    (json.dumps({"is_error": False}), "", 3),
    (json.dumps([1, 2]), "err", 0),
    ("not json", "", 1),
    ("", "x" * 3000, 137),
    (None, None, None),
    ("", "", 0),
]


@pytest.mark.parametrize("stdout,stderr,rc", PARSE_CASES)
def test_parse_result_matches_the_old_json_handling(stdout, stderr, rc):
    assert ClaudeRuntime.parse_result(stdout, stderr, rc) == _legacy_parse(stdout, stderr, rc)


def _proc(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)


def test_wait_parses_through_the_runtime_by_default_and_takes_a_parse_callable():
    out = json.dumps({"session_id": "s", "result": "done", "total_cost_usd": 0.2})
    res, timed_out = _wait(_proc(f"print({out!r})"), 10)
    assert not timed_out and res == json.loads(out)
    seen = []
    res, _ = _wait(_proc("import sys; print('hi'); sys.exit(4)"), 10,
                   lambda o, e, rc: seen.append((o, e, rc)) or {"custom": True})
    assert res == {"custom": True} and seen == [("hi\n", "", 4)]


def test_wait_timeout_is_unchanged():
    res, timed_out = _wait(_proc("import time; time.sleep(30)"), 0.2, lambda *a: pytest.fail("parsed"))
    assert timed_out and res == {"is_error": True, "subtype": "timeout", "result": ""}


def test_runner_reads_the_parsed_result_as_before():
    res = ClaudeRuntime.parse_result(PARSE_CASES[0][0], "", 0)
    assert runner._usage(res) == runner._usage(_legacy_parse(PARSE_CASES[0][0], "", 0))
    assert runner._models(res) == runner._models(_legacy_parse(PARSE_CASES[0][0], "", 0))
