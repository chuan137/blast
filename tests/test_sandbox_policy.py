import dataclasses
import inspect
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

from blast.agents import isolation, tools_mcp
from blast.agents.roles import _claude_tools, spec_from_role
from blast.agents.runner import RunContext
from blast.agents.runtimes import CodexRuntime
from blast.cli import main
from blast.core.fleet import FleetError, builtin_coding_fleet, clear_cache, load_fleet, load_project_fleet
from blast.core.home_policy import ISOLATED, TRUSTED, HomePolicy
from blast.core.items import Item
from blast.core.projects import init_project
from blast.core import sandbox as sandbox_module
from blast.core.sandbox import BOARD_READ, TOOL_BOARD_OPS, SandboxPolicy, effective, resolve_isolation
from blast.policy import resolve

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
    if role == "reviewer":  # same narrow tool surface as Codex: no memory, no ask/yield/show/ls
        assert p.memory_ops == () and p.board_ops == TOOL_BOARD_OPS
        assert p.board_ops == effective(definition, runtime="codex").board_ops
        assert p.memory_ops == effective(definition, runtime="codex").memory_ops
        assert not p.general_shell and p.tool_surface == "mcp"
    else:
        assert p.memory_ops == ("query",)
        assert set(p.board_ops) == set(BOARD_READ) | {"report", "ask", "yield"} | (
            {"test run"} if writer else {"commit", "merge"} if role == "planner" else set())
    comment = SandboxPolicy.for_role(definition, comment=True)
    assert not comment.workspace_write and not comment.general_shell and not comment.code_tool
    assert set(comment.board_ops) <= set(BOARD_READ)  # a comment never widens
    assert comment.board_ops == (tuple(o for o in TOOL_BOARD_OPS if o in BOARD_READ) if role == "reviewer" else BOARD_READ)
    assert p.snapshot()["network_allowlist"] is None
    assert replace(p, network=()).snapshot()["network_allowlist"] == []


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_reviewer_comments_ignore_normal_turn_overrides(runtime):
    role = replace(REVIEWER, allowed=("Bash(blast bb:*)", "Bash(blast mem query:*)"))
    policy = effective(role, "comment", runtime=runtime)
    assert policy.board_ops == ("context", "refs", "ref", "diff")
    assert not policy.memory_ops and not policy.general_shell


def test_reviewer_and_custom_claude_overrides():
    reviewer = builtin_coding_fleet().roles["reviewer"]
    _, allowed = _claude_tools(effective(reviewer))
    assert "mcp__blast__board" in allowed and not any(r.startswith("Bash") for r in allowed)
    assert "merge" not in effective(reviewer).board_ops
    custom = replace(reviewer, capabilities="director", tools=("Read",), allowed=())
    assert _claude_tools(effective(custom)) == ("", ["mcp__blast__read"])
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
    assert isolation.enforcement(effective(REVIEWER, runtime="copilot"), "copilot")["general_shell"] == "tool"
    assert isolation.enforcement(effective(explorer, runtime="copilot"), "copilot")["general_shell"] == "none"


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
                               "memory_ops": [], "code_tool": False,
                               "read_tools": ["read", "search", "glob"]}
    narrowed = replace(policy, board_ops=("refs",), workspace_read=False)
    assert [t["name"] for t in tools_mcp.tools(granted(narrowed))] == ["board"]
    assert tools_mcp.tools({"board_ops": [], "workspace_read": False}) == []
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
    assert [t["name"] for t in tools_mcp.tools(granted)] == ["read", "search", "glob", "board", "mem", "git"]
    monkeypatch.setattr(tools_mcp, "_cli", lambda argv, stdin: " ".join(argv))
    assert tools_mcp.board(planner.board_ops, ["report", "--items", "-"]) == "bb report --items -"
    for args in (["report", "--items", "/etc/passwd"], ["report", "--flow"], ["report", "--item", "x"]):
        with pytest.raises(ValueError):
            tools_mcp.board(planner.board_ops, args)
    reviewer = effective(REVIEWER, runtime="codex").board_ops
    with pytest.raises(ValueError, match="unsupported board argument"):
        tools_mcp.board(reviewer, ["report", "--items", "-"])
    with pytest.raises(ValueError, match="not allowed"):
        tools_mcp.git(tmp_path, ["log", "--output=x"])


@pytest.mark.parametrize("tools, allowed, shell, write", [
    (("Bash", "Read"), ("Bash", "Read"), True, False),
    (None, ("Bash(python:*)",), True, False),
    (None, ("Bash(blast:*)",), True, False),
    (None, ("Edit",), False, False),                     # allowed, but the tool is not offered
    (("Read",), None, False, False),
])
def test_claude_overrides_reach_the_command_and_the_snapshot_alike(tmp_path, tools, allowed, shell, write):
    role = replace(REVIEWER, tools=tools, allowed=allowed)
    policy = effective(role)
    enforced = isolation.enforcement(policy, "claude")
    assert (policy.general_shell, policy.workspace_write) == (shell, write)
    assert enforced["general_shell"] == ("none" if shell else "tool")
    assert enforced["workspace_write"] == ("none" if shell or write else "tool")

    def lists(command):
        at = command.index("--tools")
        end = command.index("--permission-mode")
        return command[at + 1], command[command.index("--allowed-tools") + 1:end]

    spec = spec_from_role(role)
    ctx = RunContext(tmp_path, TEST_PROJECT, "t1", "reviewer", "agent", str(tmp_path), {"kind": "item"}, "s", False,
                     item="a", model="sonnet", policy=policy)
    command = spec.command(ctx)
    snapshot = policy.snapshot()
    assert lists(command) == (",".join(snapshot["claude_tools"]), snapshot["claude_allowed"])
    ctx.work, ctx.policy = {"kind": "comment", "entry": {"id": "t1.1", "text": "why"}}, effective(role, "comment")
    assert lists(spec.command(ctx)) == _claude_tools(effective(REVIEWER, "comment"))
    # Codex has no counterpart to these lists.
    assert effective(role, runtime="codex") == effective(REVIEWER, runtime="codex")


@pytest.mark.parametrize("grants", [{"read": (".",)}, {"write": ("refs",)}])
def test_isolated_home_grants_are_refused(tmp_path, grants):
    home = HomePolicy(**{"mode": "isolated", "read": (), "write": (), **grants})
    assert home != ISOLATED
    with pytest.raises(ValueError, match="blast_home"):
        isolation.srt_settings(replace(ISOLATED_REVIEWER, blast_home=home), resources(tmp_path))


@pytest.mark.parametrize("runtime", ["repo/blast", ".", "link"])
def test_runtime_paths_cannot_restore_a_withheld_workspace(tmp_path, runtime):
    """A source checkout reviewing itself keeps its own package inside the repository."""
    (tmp_path / "repo" / "blast").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "repo" / "blast")
    res = replace(resources(tmp_path), runtime_reads=(tmp_path / runtime,))
    with pytest.raises(ValueError, match="workspace_read is off"):
        isolation.srt_settings(replace(ISOLATED_REVIEWER, workspace_read=False), res)
    assert isolation.srt_settings(ISOLATED_REVIEWER, res)


@pytest.mark.parametrize("tools, allowed, plugin", [
    (("Read", "Skill"), ("Skill",), False),
    (("Read", "Skill"), ("Skill",), True),
    (("Read",), ("Read",), True),
    (None, None, True),
    (None, None, False),
])
@pytest.mark.parametrize("mode", ["normal", "comment"])
def test_the_recorded_claude_lists_are_the_ones_launched(tmp_path, tools, allowed, plugin, mode):
    skill_dirs = ()
    if plugin:
        (tmp_path / "skills" / "note").mkdir(parents=True)
        (tmp_path / "skills" / "note" / "SKILL.md").write_text("---\nname: note\ndescription: d\n---\nText.\n")
        skill_dirs = (str(tmp_path / "skills"),)
    role = replace(REVIEWER, tools=tools, allowed=allowed, skill_dirs=skill_dirs)
    snapshot = effective(role, mode, plugin=plugin).snapshot()
    work = {"kind": "item"} if mode == "normal" else {"kind": "comment", "entry": {"id": "t1.1", "text": "why"}}
    ctx = RunContext(tmp_path, TEST_PROJECT, "t1", "reviewer", "agent", str(tmp_path), work, "s", False,
                     item="a", model="sonnet", skill_dirs=skill_dirs, policy=effective(role, mode, plugin=plugin))
    command = spec_from_role(role).command(ctx)
    listed = command[command.index("--tools") + 1]
    rules = command[command.index("--allowed-tools") + 1:command.index("--permission-mode")]
    assert (listed, rules) == (",".join(snapshot["claude_tools"]), snapshot["claude_allowed"])
    assert "Skill" not in rules and ("--plugin-dir" in command) == plugin
    if plugin:
        assert "Skill" in listed.split(",")


@pytest.mark.parametrize("entry, kept", [
    ("Read,Skill", ["Read"]),
    ("Skill Read", ["Read"]),
    ("Read, Skill(*),Skill()", ["Read"]),
    ("Bash(blast bb show:*),Skill", []),
    ("Skill(note),Bash(git log *)", ["Skill(note)", "Bash(git log *)"]),
    ("Bash(echo a, Skill)", ["Bash(echo a, Skill)"]),
])
def test_combined_claude_rules_never_carry_a_bare_skill(entry, kept):
    policy = effective(replace(REVIEWER, tools=("Read,Skill,Bash",), allowed=(entry,)))
    assert [r for r in policy.claude_allowed if not r.startswith("mcp__blast__")] == kept
    assert list(policy.claude_tools) == (["Read", "Skill", "Bash"] if policy.general_shell else ["Skill"])


def test_a_quoted_claude_rule_is_refused():
    with pytest.raises(ValueError, match="is not a Claude tool rule"):
        effective(replace(REVIEWER, allowed=('Bash(python -c "print(1)")',)))


@pytest.mark.parametrize("entry", ["Bash(echo (a), Skill)", "Bash(a) b), Skill", "Bash(echo, Skill"])
def test_claude_rules_that_read_two_ways_are_refused(entry):
    with pytest.raises(ValueError, match="cannot tell which Claude tool rules"):
        effective(replace(REVIEWER, allowed=(entry,)))
    with pytest.raises(ValueError, match="cannot tell which Claude tool rules"):  # on every runtime
        effective(replace(REVIEWER, allowed=(entry,)), runtime="codex")


@pytest.mark.parametrize("entry", ["Read,Bash", "Bash(blast bb show:*),Bash(python:*)"])
def test_a_combined_rule_counts_every_shell_rule_it_holds(entry):
    assert effective(replace(REVIEWER, allowed=(entry,))).general_shell


def test_an_unreadable_claude_rule_fails_the_start(tmp_path, monkeypatch):
    from blast.agents import runner as agent_runner

    engine = bound_engine(tmp_path, embedder=FakeEmbedder())
    engine.declare_task("t1", title="Read", auto=True)
    engine.add_items("t1", [Item("a", "Read", "explorer")], roles=engine.fleet().role_traits(), author="human")
    monkeypatch.setattr(agent_runner, "resolve",
                        lambda role, *a, **kw: resolve(replace(role, allowed=("Bash(x, Skill",)), *a, **kw))
    spec = agent_runner.RoleSpec("explorer", "agent", lambda ctx: pytest.fail("unexpected launch"),
                                 model="sonnet", timeout=30)
    out = agent_runner.run(tmp_path, TEST_PROJECT, agent_runner.RunAssignment(
        "t1", str(tmp_path), {"kind": "item"}, item="a"), spec)
    assert out["subtype"] == "spawn_failed" and "cannot tell which" in out["result"], out


# -- the gateway verbs: an isolated Codex explorer may ask a person, nothing else new ----------------

EXPLORER = builtin_coding_fleet().roles["explorer"]


def _gateway_ops():
    from blast.core import sandbox
    gateway_ops = getattr(sandbox, "GATEWAY_BOARD_OPS", None)  # missing until the gateway serves ask
    assert gateway_ops is not None, "sandbox.GATEWAY_BOARD_OPS is missing"
    return gateway_ops


def test_gateway_board_ops_are_the_reviewer_verbs_plus_ask():
    from blast.core import sandbox
    assert set(_gateway_ops()) == set(sandbox.TOOL_BOARD_OPS) | {"ask"}
    assert "ask" not in sandbox.TOOL_BOARD_OPS  # the reviewer's own verbs stay as they were
    assert not {"yield", "show", "ls"} & set(_gateway_ops())


def test_isolated_codex_explorer_gets_ask_and_no_yield_show_or_ls():
    policy = effective(EXPLORER, runtime="codex", isolated=True)
    assert "ask" in policy.board_ops, policy.board_ops
    assert not {"yield", "show", "ls"} & set(policy.board_ops)
    assert set(policy.board_ops) <= set(_gateway_ops())


def test_enforcement_does_not_report_board_ops_for_an_isolated_explorer_with_ask():
    policy = effective(EXPLORER, runtime="codex", isolated=True)
    assert "ask" in policy.board_ops, policy.board_ops
    assert isolation.enforcement(policy, "codex")["board_ops"] == "gateway"


def test_reviewer_and_comment_policies_still_have_no_ask():
    assert ISOLATED_REVIEWER.board_ops == ("context", "refs", "ref", "diff", "report")
    assert "ask" not in SandboxPolicy.comment().board_ops and "ask" not in ISOLATED_REVIEWER.board_ops


# -- declarative profiles: `profile:` and an inline `sandbox:` block (P1) ---------------------------

def user_role(home, role, body):
    """Load a user fleet that extends the coding fleet and overrides ``role`` with ``body`` (YAML text).
    Keys the override omits are inherited from the built-in role, as the loader always does."""
    fdir = home / "fleets" / "mine"
    (fdir / "roles" / role).mkdir(parents=True, exist_ok=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / role / "role.yaml").write_text(f"schema: role.blast/v1\nname: {role}\n{body}")
    clear_cache()
    return load_fleet("mine", home).roles[role]


# The original built-in declarations, written out here so the legacy side never depends on the
# built-in roles, which already use profiles.
ORIGINAL_DECLARATIONS = {
    "explorer": ("read-only", False), "reviewer": ("reviewer", False),
    "implementer": ("workspace-write", True), "tester": ("workspace-write", True),
    "planner": ("director", False),
}


@pytest.mark.unit
@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("role", list(ORIGINAL_DECLARATIONS))
def test_a_same_named_profile_gives_the_legacy_policy(tmp_path, role, runtime):
    capabilities, writes = ORIGINAL_DECLARATIONS[role]
    legacy = user_role(tmp_path / "legacy", role, f"capabilities: {capabilities}\nwrites: {str(writes).lower()}\n")
    profiled = user_role(tmp_path / "profile", role, f"profile: {role}\n")
    assert effective(profiled, runtime=runtime).snapshot() == effective(legacy, runtime=runtime).snapshot()


@pytest.mark.unit
def test_the_profile_decides_the_policy_not_the_inherited_capabilities(tmp_path):
    """The reviewer override inherits ``capabilities: reviewer``; a profile must still win over it."""
    legacy = builtin_coding_fleet().roles["reviewer"]
    explorer_profile = user_role(tmp_path, "reviewer", "profile: explorer\n")
    assert effective(explorer_profile).snapshot() != effective(legacy).snapshot()
    assert effective(explorer_profile).general_shell is True


@pytest.mark.unit
@pytest.mark.parametrize("body, field", [
    ("profile: read-only\nsandbox:\n  workspace_write: true\n", "workspace_write"),
    ("profile: reviewer\nsandbox:\n  general_shell: true\n", "general_shell"),
])
def test_an_inline_sandbox_cannot_widen_a_profile(tmp_path, body, field):
    role = "reviewer" if "reviewer" in body else "explorer"
    with pytest.raises(ValueError, match=field):
        user_role(tmp_path, role, body)


@pytest.mark.unit
def test_declared_policy_sources_must_agree(tmp_path):
    assert user_role(tmp_path / "ok", "explorer", "profile: explorer\ncapabilities: read-only\nwrites: false\n")
    with pytest.raises(ValueError, match=r"profile.*capabilities|capabilities.*profile"):
        user_role(tmp_path / "bad", "explorer", "profile: explorer\ncapabilities: workspace-write\nwrites: true\n")


@pytest.mark.unit
def test_an_inline_sandbox_may_narrow_the_profile(tmp_path):
    base = effective(user_role(tmp_path / "base", "explorer", "profile: explorer\n"))
    narrow = effective(user_role(tmp_path / "narrow", "explorer",
                                 "profile: explorer\nsandbox:\n  memory_ops: []\n"))
    assert base.memory_ops == ("query",) and narrow.memory_ops == ()
    assert narrow.snapshot() != base.snapshot() and not narrow.workspace_write


# -- SRT must not widen a declared narrowing: refuse before the command, never overwrite (gate t193.20)

@pytest.mark.unit
@pytest.mark.parametrize("body, field", [
    ("isolation: srt\nsandbox:\n  network: []\n", "network"),
    ("isolation: srt\nsandbox:\n  scratch_write: false\n", "scratch_write"),
])
def test_srt_refuses_narrowings_it_cannot_keep(tmp_path, body, field):
    role = user_role(tmp_path, "reviewer", body)
    with pytest.raises(ValueError, match=field):
        effective(role, runtime="codex")


# -- P2 red: resolve(role, profile, mode, isolation) -> frozen PermissionSnapshot (B3) ----------

PROFILE_OF = {"explorer": "explorer", "reviewer": "reviewer", "implementer": "implementer",
              "tester": "tester", "planner": "director"}
_READS = {"read", "search", "glob"}
# The runtime-free fields as the policies stand before P2, written out by hand (effective() under the
# claude runtime). scratch_write and blast_home are left out: no-shell Codex runs change them, and
# resolve() takes no runtime.
_COMMON = dict(git_metadata_write=False, workspace_read=True, read_tools=_READS, process_exec={"any"},
               network=None, credentials="host", keychain="host", isolation="none")
_BOARD_READ = {"show", "context", "ref", "refs", "diff", "ls"}
_WRITER_NORMAL = {"report", "ask", "yield", "show", "context", "ref", "refs", "diff", "ls", "test run"}
BASELINE = {
    ("explorer", "normal"): dict(_COMMON, workspace_write=False, general_shell=True,
                                 board_ops={"report", "ask", "yield", "show", "context", "ref", "refs", "diff", "ls"},
                                 memory_ops={"query"}, code_tool=False, tool_surface="runtime", external_refs=True),
    ("explorer", "comment"): dict(_COMMON, workspace_write=False, general_shell=False, board_ops=_BOARD_READ,
                                  memory_ops={"query"}, code_tool=False, tool_surface="mcp", external_refs=False),
    ("reviewer", "normal"): dict(_COMMON, workspace_write=False, general_shell=False,
                                 board_ops={"context", "refs", "ref", "diff", "report"}, memory_ops=set(),
                                 code_tool=False, tool_surface="mcp", external_refs=True),
    ("reviewer", "comment"): dict(_COMMON, workspace_write=False, general_shell=False,
                                  board_ops={"context", "refs", "ref", "diff"}, memory_ops=set(),
                                  code_tool=False, tool_surface="mcp", external_refs=False),
    ("implementer", "normal"): dict(_COMMON, workspace_write=True, general_shell=True, board_ops=_WRITER_NORMAL,
                                    memory_ops={"query"}, code_tool=False, tool_surface="runtime",
                                    external_refs=True),
    ("implementer", "comment"): dict(_COMMON, workspace_write=False, general_shell=False, board_ops=_BOARD_READ,
                                     memory_ops={"query"}, code_tool=False, tool_surface="mcp", external_refs=False),
    ("tester", "normal"): dict(_COMMON, workspace_write=True, general_shell=True, board_ops=_WRITER_NORMAL,
                               memory_ops={"query"}, code_tool=False, tool_surface="runtime", external_refs=True),
    ("tester", "comment"): dict(_COMMON, workspace_write=False, general_shell=False, board_ops=_BOARD_READ,
                                memory_ops={"query"}, code_tool=False, tool_surface="mcp", external_refs=False),
    ("planner", "normal"): dict(_COMMON, workspace_write=False, general_shell=False,
                                board_ops={"report", "ask", "yield", "show", "context", "ref", "refs", "diff", "ls",
                                           "commit", "merge"},
                                memory_ops={"query"}, code_tool=True, tool_surface="mcp", external_refs=True),
    ("planner", "comment"): dict(_COMMON, workspace_write=False, general_shell=False, board_ops=_BOARD_READ,
                                 memory_ops={"query"}, code_tool=False, tool_surface="mcp", external_refs=False),
}


def _resolve():
    resolve = getattr(sandbox_module, "resolve", None)
    assert resolve is not None, "core.sandbox.resolve is missing (P2): resolve(role, profile, mode, isolation)"
    return resolve


def _norm(value):
    return frozenset(value) if isinstance(value, (list, tuple, set, frozenset)) else value


@pytest.mark.unit
def test_resolve_takes_no_runtime_argument():
    assert tuple(inspect.signature(_resolve()).parameters) == ("role", "profile", "mode", "isolation")


@pytest.mark.unit
def test_permission_snapshot_is_a_frozen_dataclass():
    snapshot_type = getattr(sandbox_module, "PermissionSnapshot", None)
    assert snapshot_type is not None, "core.sandbox.PermissionSnapshot is missing (P2)"
    assert dataclasses.is_dataclass(snapshot_type) and snapshot_type.__dataclass_params__.frozen
    snap = _resolve()(REVIEWER, PROFILE_OF["reviewer"], "normal", "none")
    with pytest.raises((AttributeError, TypeError)):  # dataclasses.FrozenInstanceError is an AttributeError
        snap.general_shell = True


@pytest.mark.unit
@pytest.mark.parametrize("role, mode", list(BASELINE))
def test_resolve_matches_the_recorded_runtime_free_policy(role, mode):
    snap = _resolve()(builtin_coding_fleet().roles[role], PROFILE_OF[role], mode, "none")
    for field, want in BASELINE[(role, mode)].items():
        assert _norm(getattr(snap, field)) == _norm(want), f"{role}/{mode}: {field}"


@pytest.mark.unit
@pytest.mark.parametrize("role, mode", list(BASELINE))
def test_the_recorded_baseline_is_todays_effective_policy(role, mode):
    # Guards the hand-written table above: it must describe what effective() gives today, claude runtime.
    policy = effective(builtin_coding_fleet().roles[role], mode, runtime="claude")
    for field, want in BASELINE[(role, mode)].items():
        assert _norm(getattr(policy, field)) == _norm(want), f"{role}/{mode}: {field}"


# -- P5 red: a writable SRT policy opens its own worktree and nothing else (F1-F3). Read-only is unchanged.

WRITERS = ("implementer", "tester")


def writer_policy(role):
    return resolve(builtin_coding_fleet().roles[role], role, "normal", "srt")


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repo(path):
    path.mkdir(parents=True)
    _git("init", "-q", cwd=path)
    (path / "f.txt").write_text("x\n")
    _git("add", "f.txt", cwd=path)
    _git("-c", "user.name=P5", "-c", "user.email=p5@example.invalid", "commit", "--no-gpg-sign", "-qm", "init",
         cwd=path)
    return path.resolve()


def _worktree(main, name):
    path = main.parent / name
    _git("worktree", "add", "-q", "-b", name, str(path), cwd=main)
    return path.resolve()


# F1: the settings of a writable policy (plain repository and ``git worktree add``, one case each)

@pytest.mark.unit
@pytest.mark.parametrize("layout", ["repo", "worktree"])
@pytest.mark.parametrize("role", WRITERS)
def test_a_writable_srt_settings_open_the_worktree_and_its_scratch(tmp_path, role, layout):
    main = _repo(tmp_path / "main")
    cwd = main if layout == "repo" else _worktree(main, "wa")
    git = tuple(Path(p) for p in isolation._git_dirs(cwd))
    res = replace(resources(tmp_path), cwd=cwd, git_dirs=git)
    fs = isolation.srt_settings(writer_policy(role), res)["filesystem"]
    assert str(cwd) in fs["allowWrite"] and str(tmp_path / "scratch") in fs["allowWrite"]
    assert {str(tmp_path / "board"), str(cwd / ".git"), *map(str, git)} <= set(fs["denyWrite"])
    assert str(cwd) not in fs["denyWrite"]


@pytest.mark.unit
def test_a_read_only_srt_settings_keep_the_repository_read_only(tmp_path):
    cwd = _repo(tmp_path / "repo")
    git = tuple(Path(p) for p in isolation._git_dirs(cwd))
    res = replace(resources(tmp_path), cwd=cwd, git_dirs=git)
    assert isolation.srt_settings(ISOLATED_REVIEWER, res) == {
        "blastExecutables": ["/py", "/codex", "/host"],
        "blastDeniedServices": ["com.apple.SecurityServer", "com.apple.securityd.xpc"],
        "filesystem": {
            "denyRead": ["/"],
            "allowRead": ["/usr", str(cwd), str(cwd / ".git"), str(tmp_path / "runtime"), str(tmp_path / "scratch")],
            "allowWrite": [str(tmp_path / "scratch")],
            "denyWrite": [str(tmp_path / "board"), str(cwd), str(cwd / ".git")],
        },
        "network": {"allowedDomains": [isolation.VIRTUAL_HOST], "deniedDomains": [], "allowUnixSockets": ["/sock"],
                    "httpProxyPort": 4444, "socksProxyPort": 4444},
    }


# F2: the enforcement of a writable policy

@pytest.mark.unit
@pytest.mark.parametrize("role", WRITERS)
def test_a_writable_srt_policy_is_enforced_by_the_os(role):
    assert isolation._srt_enforcement(writer_policy(role))["workspace_write"] == "os"


@pytest.mark.unit
@pytest.mark.parametrize("role", WRITERS)
def test_a_writable_srt_policy_still_refuses_git_metadata_writes(role):
    with pytest.raises(ValueError, match="git_metadata_write"):
        isolation._srt_enforcement(replace(writer_policy(role), git_metadata_write=True))


@pytest.mark.unit
def test_a_writable_profile_cannot_declare_git_metadata_writes_under_srt(tmp_path):
    with pytest.raises(ValueError, match="git_metadata_write"):
        role = user_role(tmp_path, "implementer", "sandbox:\n  git_metadata_write: true\n")
        isolation._srt_enforcement(effective(role, runtime="codex", isolated=True))


# F3: who may declare srt, and the default

@pytest.mark.unit
@pytest.mark.parametrize("role", WRITERS)
def test_a_built_in_writer_is_not_isolated_by_default(role):
    declared = builtin_coding_fleet().roles[role].isolation
    assert declared is None
    assert resolve_isolation("codex:m", role=declared) == "none"


@pytest.mark.unit
@pytest.mark.parametrize("role", WRITERS)
def test_a_user_fleet_cannot_declare_srt_on_a_built_in_writer(tmp_path, role):
    with pytest.raises(FleetError, match="cannot declare isolation: srt"):
        user_role(tmp_path, role, "isolation: srt\n")


@pytest.mark.unit
@pytest.mark.parametrize("role", WRITERS)
def test_a_project_override_may_isolate_a_writer_and_the_os_enforces_it(tmp_path, role):
    repo = tmp_path / "repo"
    (repo / ".blast" / "roles" / role).mkdir(parents=True)
    (repo / ".blast" / "roles" / role / "role.yaml").write_text(
        f"schema: role.blast/v1\nname: {role}\nisolation: srt\n")
    init_project(tmp_path, "app", roots=[str(repo)])
    clear_cache()
    definition = load_project_fleet(tmp_path, "app").roles[role]
    assert definition.isolation == "srt"
    assert isolation._srt_enforcement(effective(definition, runtime="codex", isolated=True))["workspace_write"] == "os"
