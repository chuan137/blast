"""The explorer on codex-srt: a general shell bounded by the OS (SRT) and an allowlist of executable
classes, with the scoped tools for the board and no memory. Policy-level only: no SRT, no Codex.

The probe table run under real SRT and Codex is in tests/test_isolation.py (BLAST_TEST_SRT and
BLAST_TEST_CODEX). Every refusal below is checked after the accepted baseline passes, so a refusal
test cannot pass on a policy that is refused for some other reason."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

from blast.agents import isolation
from blast.agents.runner import RunContext
from blast.agents.runtimes import CodexRuntime
from blast.setup.fleet import builtin_coding_fleet, load_fleet
from blast.policy.home_policy import ISOLATED, TRUSTED
from blast.setup.projects import add_root
from policy_helpers import run_policy
from blast.setup.settings import check_role_models

EXPLORER = builtin_coding_fleet().roles["explorer"]
SHELL_CLASSES = ("shell", "coreutils", "git")
GATEWAY_BOARD = {"context", "diff", "refs", "ref", "report", "ask"}
OVERRIDE = ("schema: role.blast/v1\nname: explorer\n"
            "models: [haiku, sonnet, opus, codex, codex:gpt-6.2-sol]\nisolation: srt\n")


def shell_policy():
    return run_policy(EXPLORER, runtime="codex", isolated=True)


def resources(tmp_path):
    """Resolved host paths. The shell classes hold real paths, as ``prepare`` resolves them."""
    return isolation.RunResources(
        cwd=tmp_path / "repo", git_dirs=(tmp_path / "git",), home=tmp_path / "board",
        scratch=tmp_path / "scratch", system_reads=("/usr",), runtime_reads=(tmp_path / "runtime",),
        executables={"python": (Path("/py"),), "runtime": (Path("/codex"),),
                     "runtime-helpers": (Path("/host"),),
                     "shell": (Path("/bin/zsh"), Path("/bin/sh"), Path("/bin/bash")),
                     "coreutils": (Path("/bin/cat"), Path("/bin/ls")),
                     "git": (Path("/Library/Developer/CommandLineTools/usr/bin/git"),)},
        board_socket="/sock", auth_port=4444, model="m", board_token="board-secret",
        auth_token="auth-secret")


def project_explorer(tmp_path, override=OVERRIDE):
    """The explorer as the project of ``tmp_path`` sees it, with ``override`` in its ``.blast`` roles."""
    home, repo = tmp_path / "board", tmp_path / "repo"
    path = repo / ".blast" / "roles" / "explorer"
    path.mkdir(parents=True)
    (path / "role.yaml").write_text(override)
    engine = bound_engine(home, embedder=FakeEmbedder())
    add_root(home, TEST_PROJECT, str(repo))
    return engine.fleet().roles["explorer"]


# -- the accepted policy ----------------------------------------------------------------

@pytest.mark.unit
def test_explorer_on_codex_srt_gets_a_general_shell_bounded_by_process_classes():
    policy = shell_policy()
    assert policy.general_shell is True
    assert set(SHELL_CLASSES) <= set(policy.process_exec)
    assert "any" not in policy.process_exec
    assert policy.memory_ops == ()
    assert policy.tool_surface == "mcp"
    assert set(policy.board_ops) <= GATEWAY_BOARD
    assert not policy.workspace_write and not policy.git_metadata_write
    assert policy.isolation == "srt" and policy.blast_home == ISOLATED
    assert policy.credentials == "gateway" and policy.keychain == "deny"


@pytest.mark.unit
def test_the_os_enforces_the_shell_policy_and_the_gateway_the_board_verbs(tmp_path):
    enforced = isolation.enforcement(shell_policy(), "codex")
    assert enforced["general_shell"] == "os"
    assert set(enforced.values()) <= {"os", "gateway"}
    assert isolation.srt_settings(shell_policy(), resources(tmp_path))


@pytest.mark.unit
def test_srt_allows_the_shell_classes_as_resolved_paths_only(tmp_path):
    allowed = isolation.srt_settings(shell_policy(), resources(tmp_path))["blastExecutables"]
    assert {"/bin/zsh", "/bin/sh", "/bin/bash"} <= set(allowed)
    assert "/Library/Developer/CommandLineTools/usr/bin/git" in allowed
    assert "/usr/bin/git" not in allowed and "any" not in allowed


@pytest.mark.unit
def test_srt_rejects_a_trusted_policy_before_compiling_settings(tmp_path):
    with pytest.raises(ValueError, match="isolated policy"):
        isolation.srt_settings(run_policy(EXPLORER, runtime="codex"), resources(tmp_path))


# -- the refusals -----------------------------------------------------------------------

UNSAFE = [
    ({"process_exec": ("any",)}, "process_exec any"),
    ({"process_exec": (*SHELL_CLASSES, "any")}, "process_exec any beside the shell"),
    ({"process_exec": (*SHELL_CLASSES, "curl")}, "curl with the shell"),
    ({"process_exec": (*SHELL_CLASSES, "nc")}, "nc with the shell"),
    ({"process_exec": (*SHELL_CLASSES, "ssh")}, "ssh with the shell"),
    ({"process_exec": (*SHELL_CLASSES, "open")}, "open with the shell"),
    ({"process_exec": (*SHELL_CLASSES, "osascript")}, "osascript with the shell"),
    ({"process_exec": (*SHELL_CLASSES, "launchctl")}, "launchctl with the shell"),
    ({"process_exec": (*SHELL_CLASSES, "sudo")}, "sudo with the shell"),
    ({"process_exec": (*SHELL_CLASSES, "security")}, "security with the shell"),
    # workspace_write with a shell is enforceable since P5 (srt_settings opens only the worktree); see
    # tests/test_sandbox_policy.py for the writable matrix.
    ({"git_metadata_write": True}, "shell with git metadata write"),
    ({"memory_ops": ("query",)}, "memory ops"),
    ({"board_ops": (*GATEWAY_BOARD, "yield")}, "yield beyond the gateway"),
    ({"board_ops": (*GATEWAY_BOARD, "show")}, "show beyond the gateway"),
    ({"board_ops": (*GATEWAY_BOARD, "ls")}, "ls beyond the gateway"),
    ({"process_exec": ("python", "runtime", "runtime-helpers", "git")}, "general shell without a shell class"),
    ({"process_exec": ("python", "runtime", "runtime-helpers", "coreutils")}, "coreutils without a shell class"),
    ({"general_shell": False}, "shell classes without a general shell"),
    ({"general_shell": False, "process_exec": ("python", "runtime", "runtime-helpers", "git")},
     "git class without a general shell"),
    ({"blast_home": TRUSTED}, "blast_home not isolated"),
    ({"credentials": "host"}, "host credentials"),
    ({"keychain": "host"}, "keychain not denied"),
    ({"network": ("model", "board", "internet")}, "network beyond model and board"),
]


@pytest.mark.unit
@pytest.mark.parametrize("change, label", UNSAFE, ids=[label for _, label in UNSAFE])
def test_the_shell_policy_refuses_each_unsafe_grant(tmp_path, change, label):
    isolation.srt_settings(shell_policy(), resources(tmp_path))  # the baseline is accepted
    with pytest.raises(ValueError):
        isolation.srt_settings(replace(shell_policy(), **change), resources(tmp_path))
    with pytest.raises(ValueError):
        isolation.enforcement(replace(shell_policy(), **change), "codex")


# -- the Codex command --------------------------------------------------------------------

@pytest.mark.unit
def test_isolated_codex_with_a_shell_keeps_the_shell_and_still_closes_sub_agents(tmp_path):
    ctx = RunContext(tmp_path, "prj", "t1", "explorer", "agent", str(tmp_path), {}, "s", False,
                     policy=shell_policy())
    command = CodexRuntime().build_command(ctx, system="S", prompt="P")
    assert "Your shell is available" in " ".join(command)
    assert "no shell" not in " ".join(command)
    for flag in ("features.multi_agent=false", "features.multi_agent_v2=false", "agents.enabled=false"):
        assert flag in command, flag
    assert "features.shell_tool=false" not in command and "features.unified_exec=false" not in command


# -- the model gate ---------------------------------------------------------------------

@pytest.mark.unit
def test_the_builtin_explorer_still_offers_no_codex_srt():
    assert not any(m.partition(":")[0] == "codex-srt" for m in EXPLORER.models)
    with pytest.raises(ValueError):
        check_role_models({"explorer": "codex-srt:gpt-6.2-sol"}, builtin_coding_fleet())


@pytest.mark.unit
def test_a_project_override_may_declare_codex_srt_for_the_explorer(tmp_path):
    role = project_explorer(tmp_path)
    assert "codex:gpt-6.2-sol" in role.models and role.isolation == "srt"
    assert {"haiku", "sonnet", "opus", "codex"} <= set(role.models)
    assert role.capabilities == "read-only"


def _user_explorer(home, body):
    fdir = home / "fleets" / "mine"
    (fdir / "roles" / "explorer").mkdir(parents=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / "explorer" / "role.yaml").write_text(f"schema: role.blast/v1\nname: explorer\n{body}")
    return load_fleet("mine", home)


@pytest.mark.unit
def test_a_user_fleet_that_gives_the_explorer_codex_srt_is_refused_not_filtered(tmp_path):
    """The model gate follows where the role came from: only the reviewer may offer codex-srt. A user
    fleet that lists it for the explorer fails with a message; it is not dropped in silence."""
    with pytest.raises(ValueError, match=r"explorer.*codex-srt|codex-srt.*explorer"):
        _user_explorer(tmp_path / "list", "models: [haiku, codex-srt:gpt-6.2-sol]\n")
    fleet = _user_explorer(tmp_path / "ok", "models: [haiku]\n")
    with pytest.raises(ValueError):
        check_role_models({"explorer": "codex-srt:gpt-6.2-sol"}, fleet)


@pytest.mark.unit
def test_a_user_fleet_that_declares_isolation_srt_for_the_explorer_is_refused(tmp_path):
    """An explorer cannot be isolated by a user fleet: the declaration fails loudly, never silently."""
    with pytest.raises(ValueError, match=r"explorer.*isolation.*(srt|cannot|not)|isolation.*srt.*explorer"):
        _user_explorer(tmp_path / "iso", "isolation: srt\n")
