import json
from dataclasses import replace
from pathlib import Path

import pytest

from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

from blast.agents import isolation, reviewer_mcp
from blast.agents.roles import _claude_tools, _tools_for_role
from blast.agents.runner import RunContext
from blast.agents.runtimes import CodexRuntime
from blast.cli import main
from blast.core.fleet import builtin_coding_fleet
from blast.core.home_policy import TRUSTED, HomePolicy
from blast.core.items import Item
from blast.core.sandbox import BOARD_READ, SandboxPolicy, effective

REVIEWER = builtin_coding_fleet().roles["reviewer"]
ISOLATED_REVIEWER = effective(REVIEWER, runtime="codex", isolated=True)


@pytest.mark.parametrize("role", list(builtin_coding_fleet().roles))
def test_policy_matrix(role):
    definition = builtin_coding_fleet().roles[role]
    p = SandboxPolicy.for_role(definition)
    writer = role in ("implementer", "tester")
    assert p.workspace_write == writer
    assert p.scratch_write and not p.git_metadata_write and p.board_direct_write  # trusted legacy default
    assert p.general_shell == (role not in ("reviewer", "planner"))
    assert p.memory_ops == ("query",)
    assert set(p.board_ops) == set(BOARD_READ) | {"report", "ask", "yield"} | (
        {"test run"} if writer else {"commit", "merge"} if role == "planner" else set())
    comment = SandboxPolicy.for_role(definition, comment=True)
    assert not comment.workspace_write and not comment.general_shell and not comment.code_tool
    assert comment.board_ops == BOARD_READ
    assert p.snapshot()["network_allowlist"] is None
    assert replace(p, network=()).snapshot()["network_allowlist"] == []


def test_reviewer_and_custom_claude_overrides():
    reviewer = builtin_coding_fleet().roles["reviewer"]
    _, allowed = _tools_for_role(reviewer)
    assert "Bash(blast bb refs:*)" in allowed and "Bash(blast bb report:*)" in allowed
    assert "Bash(blast bb:*)" not in allowed and "Bash(blast bb merge:*)" not in allowed
    custom = replace(reviewer, capabilities="director", tools=("Read",), allowed=())
    assert _tools_for_role(custom) == ("Read", [])
    assert "merge" not in SandboxPolicy.for_role(custom).board_ops


def resources(tmp_path):
    return isolation.RunResources(
        cwd=tmp_path / "repo", git_dirs=(tmp_path / "git",), home=tmp_path / "board",
        scratch=tmp_path / "scratch", system_reads=("/usr",), runtime_reads=(tmp_path / "runtime",),
        executables={"python": (Path("/py"),), "runtime": (Path("/codex"),), "runtime-helpers": (Path("/host"),)},
        board_socket="/sock", auth_port=4444, model="m", board_token="board-secret", auth_token="auth-secret")


def test_srt_settings_follow_the_policy(tmp_path):
    res = resources(tmp_path)
    base = isolation.srt_settings(ISOLATED_REVIEWER, res)
    repo = [str(tmp_path / "repo"), str(tmp_path / "git")]
    assert set(repo) <= set(base["filesystem"]["allowRead"]) and set(repo) <= set(base["filesystem"]["denyWrite"])
    assert base["filesystem"]["allowWrite"] == [str(tmp_path / "scratch")]
    assert base["blastExecutables"] == ["/py", "/codex", "/host"] and base["blastDeniedServices"]
    assert base["network"]["allowUnixSockets"] == ["/sock"]

    def settings(**change):
        return isolation.srt_settings(replace(ISOLATED_REVIEWER, **change), res)

    assert not set(repo) & set(settings(workspace_read=False)["filesystem"]["allowRead"])
    assert settings(scratch_write=False)["filesystem"]["allowWrite"] == []
    assert settings(process_exec=("python", "runtime"))["blastExecutables"] == ["/py", "/codex"]
    assert settings(board_ops=(), network=("model",))["network"]["allowUnixSockets"] == []
    record = json.dumps(res.record()) + repr(res)
    assert "secret" not in record


@pytest.mark.parametrize("change, field", [
    ({"general_shell": True}, "general_shell"), ({"workspace_write": True}, "workspace_write"),
    ({"git_metadata_write": True}, "git_metadata_write"), ({"network": None}, "network"),
    ({"network": ("model",)}, "network"), ({"network": ("model", "board", "internet")}, "network"),
    ({"process_exec": ("any",)}, "process_exec"), ({"credentials": "host"}, "credentials"),
    ({"keychain": "host"}, "keychain"), ({"memory_ops": ("query",)}, "memory_ops"),
    ({"code_tool": True}, "code_tool"), ({"tool_surface": "runtime"}, "tool_surface"),
    ({"blast_home": SandboxPolicy.comment().blast_home}, "blast_home"),
])
def test_an_unenforceable_isolated_policy_is_refused(tmp_path, change, field):
    with pytest.raises(ValueError, match=rf"not enforceable.*\b{field}\b"):
        isolation.srt_settings(replace(ISOLATED_REVIEWER, **change), resources(tmp_path))


def test_enforcement_separates_tool_limits_from_the_os():
    isolated = isolation.enforcement(ISOLATED_REVIEWER, "codex")
    assert isolated["general_shell"] == "os" and isolated["board_ops"] == "gateway"
    assert set(isolated.values()) <= {"os", "gateway"}
    fields = set(ISOLATED_REVIEWER.snapshot())
    assert set(isolated) <= fields
    plain = isolation.enforcement(effective(REVIEWER, runtime="codex"), "codex")
    assert set(plain) == set(isolated)
    assert plain["general_shell"] == "tool" and plain["network"] == "none" and plain["board_ops"] == "cli"
    explorer = builtin_coding_fleet().roles["explorer"]
    assert isolation.enforcement(effective(explorer), "claude")["workspace_write"] == "none"  # Bash can write
    assert isolation.enforcement(effective(explorer, runtime="codex"), "codex")["general_shell"] == "none"
    assert isolation.enforcement(effective(REVIEWER), "copilot")["general_shell"] == "none"


def test_tools_follow_the_policy(tmp_path):
    policy = effective(REVIEWER, runtime="codex")

    def command(p):
        ctx = RunContext(tmp_path, "prj", "t1", "reviewer", "agent", str(tmp_path), {}, "s", False, policy=p)
        return CodexRuntime().build_command(ctx, system="Review.", prompt="Check.")

    def granted(p):
        config = next(a for a in command(p) if a.startswith("mcp_servers.blast="))
        args = json.loads(config[config.index('args = ') + 7:config.index(', env_vars')])
        return json.loads(args[-1])

    assert granted(policy) == {"board_ops": list(policy.board_ops), "workspace_read": True,
                               "memory_ops": [], "code_tool": False}
    narrowed = replace(policy, board_ops=("refs",), workspace_read=False)
    assert [t["name"] for t in reviewer_mcp.tools(granted(narrowed))] == ["board"]
    assert reviewer_mcp.tools({"board_ops": [], "workspace_read": False}) == []
    assert "features.shell_tool=false" not in command(replace(policy, general_shell=True))
    assert "Edit" not in _claude_tools(policy)[1]
    assert "Edit" in _claude_tools(replace(policy, workspace_write=True))[1]


def test_cli_admission_follows_the_recorded_policy(tmp_path, monkeypatch, capsys):
    engine = bound_engine(tmp_path, embedder=FakeEmbedder())
    engine.declare_task("t1", title="Read", auto=True)
    engine.add_items("t1", [Item("a", "Read", "explorer")], roles=engine.fleet().role_traits(), author="human")
    base = SandboxPolicy.for_role(engine.fleet().roles["explorer"])
    for name, value in (("BLAST_HOME", str(tmp_path)), ("BLAST_PROJECT", TEST_PROJECT), ("BLAST_TASK", "t1")):
        monkeypatch.setenv(name, value)
    for ops, memory, show, query in (((), (), 3, 3), (("show",), ("query",), 0, 0)):
        snapshot = replace(base, board_ops=ops, memory_ops=memory).snapshot()
        sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0, "sandbox_policy": snapshot},
                               timeout=60, item="a")["id"]
        monkeypatch.setenv("BLAST_RUN_ID", sid)
        assert main(["bb", "show", "t1"], engine=engine) == show
        assert main(["mem", "query", "anything"], engine=engine) == query
        engine.finish_run("t1", sid, "ok")


def test_codex_launch_follows_the_policy(tmp_path):
    def command(role, mode="normal", **change):
        definition = builtin_coding_fleet().roles[role]
        policy = replace(effective(definition, mode, runtime="codex"), **change)
        ctx = RunContext(tmp_path, "prj", "t1", role, "agent", str(tmp_path), {}, "s", False, policy=policy)
        return CodexRuntime().build_command(ctx, system="S", prompt="P")

    roots = f"sandbox_workspace_write.writable_roots={json.dumps([str(tmp_path.resolve())])}"
    for cmd in (command("reviewer"), command("planner"), command("explorer", "comment")):
        assert "features.shell_tool=false" in cmd and "agents.enabled=false" in cmd
        assert cmd[cmd.index("-s") + 1] == "read-only" and roots not in cmd
    explorer = command("explorer")
    assert explorer[explorer.index("-s") + 1] == "workspace-write" and roots in explorer
    assert roots not in command("explorer", blast_home=HomePolicy("trusted", (".",), ()))
    assert "features.shell_tool=false" in command("explorer", general_shell=False)
    assert roots in command("reviewer", blast_home=TRUSTED)


def test_codex_planner_tools_carry_its_board_verbs_but_no_git_writes(tmp_path, monkeypatch):
    planner = effective(builtin_coding_fleet().roles["planner"], runtime="codex")
    assert {"report", "ask", "yield", "show", "ls"} <= set(planner.board_ops)
    assert not {"commit", "merge"} & set(planner.board_ops)
    granted = {"board_ops": planner.board_ops, "workspace_read": True,
               "memory_ops": planner.memory_ops, "code_tool": planner.code_tool}
    assert [t["name"] for t in reviewer_mcp.tools(granted)] == ["read", "board", "mem", "code"]
    monkeypatch.setattr(reviewer_mcp, "_cli", lambda argv, stdin: " ".join(argv))
    assert reviewer_mcp.board(planner.board_ops, ["report", "--items", "-"]) == "bb report --items -"
    for args in (["report", "--items", "/etc/passwd"], ["report", "--flow"], ["report", "--item", "x"]):
        with pytest.raises(ValueError):
            reviewer_mcp.board(planner.board_ops, args)
    reviewer = effective(REVIEWER, runtime="codex").board_ops
    with pytest.raises(ValueError, match="unsupported board argument"):
        reviewer_mcp.board(reviewer, ["report", "--items", "-"])
    with pytest.raises(ValueError, match="not allowed"):
        reviewer_mcp.code(tmp_path, ["log", "--output=x"])
