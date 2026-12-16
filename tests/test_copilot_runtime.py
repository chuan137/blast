"""CopilotRuntime (blast/agents/runtimes.py): the reviewer on ``copilot -p``, read-only tool surface."""
import json

from blast.agents import REVIEWER, REVIEWER_AUTHOR
from blast.agents.runner import RunContext
from blast.agents.runtimes import CLAUDE, CODEX, COPILOT, COPILOT_TOOLS, CopilotRuntime, is_copilot, runtime_for
from blast.core.fleet import builtin_coding_fleet
from blast.core.items import model_allowed
from blast.core.sandbox import effective
from blast.core.settings import model_roles
from fakes import reviewer_spec


def _ctx(resume=False, model="copilot:gpt-5"):
    return RunContext(home="/h", project="p", task="t1", role=REVIEWER, author="copilot-reviewer", cwd="/repo",
                      work={"kind": "item", "item": "r", "title": "R"}, session_id="s-1", resume=resume,
                      model=model, item="r",
                      policy=effective(builtin_coding_fleet().roles[REVIEWER], runtime="copilot"))


def test_runtime_for_picks_copilot_only_for_its_alias():
    assert runtime_for("copilot") is COPILOT and runtime_for("copilot:gpt-5") is COPILOT
    assert runtime_for("codex") is CODEX and runtime_for("opus") is CLAUDE
    assert not is_copilot("copilotx") and runtime_for("copilotx") is CLAUDE
    assert CopilotRuntime.author(REVIEWER_AUTHOR) == "copilot-reviewer"


def test_only_non_writing_reviewer_admits_copilot():
    assert "copilot" in model_roles()["reviewer"] and "copilot" not in model_roles()["implementer"]
    workers = builtin_coding_fleet().worker_roles()
    assert model_allowed("copilot:gpt-5", workers["reviewer"].models)
    assert not model_allowed("copilot:gpt-5", workers["implementer"].models)
    assert not model_allowed("copilot:", ("copilot",))


def test_command_restricts_tools_to_reading():
    cmd = COPILOT.build_command(_ctx(), prompt="P", system="S", model="copilot:gpt-5")
    assert cmd[0] == "copilot" and "blast MCP tools only" in cmd[cmd.index("-p") + 1]
    at = cmd.index("--available-tools") + 1
    available = ["view", "grep", "glob", "blast-read", "blast-search", "blast-glob", "blast-board", "blast-mem"]
    assert cmd[at:at + len(available)] == available and cmd[at + len(available)].startswith("--")
    server = json.loads(cmd[cmd.index("--additional-mcp-config") + 1])["mcpServers"]["blast"]
    assert server["args"][2].endswith("tools_mcp.py") and "report" in json.loads(server["args"][-1])["board_ops"]
    assert not {"edit", "create", "write"} & set(COPILOT_TOOLS)
    allowed = {a.removeprefix("--allow-tool=") for a in cmd if a.startswith("--allow-tool=shell")}
    assert "--deny-tool=write" in cmd and not allowed  # no shell rule: the board is a scoped tool
    assert "--allow-tool=blast(board)" in cmd and "--allow-tool=blast(git)" not in cmd
    assert "--allow-all" not in cmd and "--allow-all-tools" not in cmd and "--yolo" not in cmd
    assert "--session-id=s-1" in cmd and cmd[cmd.index("--model") + 1] == "gpt-5"
    assert "--resume=s-1" in COPILOT.build_command(_ctx(resume=True), prompt="P", system="S", model="copilot")
    assert "--model" not in COPILOT.build_command(_ctx(), prompt="P", system="S", model="copilot")
    assert COPILOT.prompt_of(cmd).startswith("S\n") and COPILOT.prompt_of(cmd).endswith("\n\nP")


def test_a_copilot_run_with_a_shell_keeps_its_shell_rules():
    ctx = _ctx()
    ctx.policy = effective(builtin_coding_fleet().roles["explorer"], runtime="copilot")
    cmd = COPILOT.build_command(ctx, prompt="P", system="S")
    assert cmd[cmd.index("--available-tools") + 1:][:len(COPILOT_TOOLS)] == list(COPILOT_TOOLS)
    assert "--allow-tool=shell(blast bb report:*)" in cmd and "--additional-mcp-config" not in cmd


def test_reviewer_builds_a_copilot_command_for_a_copilot_model(monkeypatch):
    from blast.agents import roles
    monkeypatch.setattr(roles, "worker_prompt", lambda ctx: "P")
    monkeypatch.setattr(roles, "worker_system", lambda ctx, role, role_instructions=None: "S")
    cmd = reviewer_spec().command(_ctx())
    assert cmd[0] == "copilot" and "--available-tools" in cmd


def _events(*evs):
    return "\n".join(json.dumps(e) for e in evs)


def test_parse_result():
    out = _events({"type": "session.start", "data": {"sessionId": "s"}},
                  {"type": "assistant.message", "data": {"content": "done"}},
                  {"type": "assistant.message", "data": {"content": ""}},
                  {"type": "result", "sessionId": "s", "exitCode": 0})
    assert COPILOT.parse_result(out, "", 0) == {"session_id": "s", "is_error": False, "subtype": "success",
                                                "result": "done"}
    bad = COPILOT.parse_result(out, "", 1)
    assert bad["is_error"] and bad["subtype"] == "exit_1"
    assert COPILOT.parse_result("", "boom", 0)["subtype"] == "no_result"
    assert COPILOT.parse_result("", "cannot resume session", 1)["subtype"] == "resume_failed"
