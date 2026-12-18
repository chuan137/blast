"""P2 red, B4: what each launcher receives follows the PermissionSnapshot that ``resolve()`` returns.

For explorer, reviewer and implementer: the Claude ``--tools``/``--allowed-tools`` lists, the Codex
``-s`` sandbox mode, ``features.shell_tool`` and ``writable_roots``, and the gateway's board verbs.
Expected values are written out by hand from what the launchers build today. Two counterexamples
edit one snapshot field and expect the launch to change with it.

Red today: ``core.sandbox.resolve`` and ``PermissionSnapshot`` do not exist, so each case stops at
``_snapshot()`` with a message that names the missing piece.

Open point for the implementer: Codex's reviewer is read-only with no writable root today. ``resolve()``
takes no runtime, so the no-shell Codex reduction (scratch off, no home root) must be applied somewhere
that keeps this expectation. The test records the current behaviour; it does not choose where.
"""
from __future__ import annotations

import dataclasses
import json
from dataclasses import replace

import pytest

from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

from blast.agents.gateway import call_gateway, run_gateway
from blast.agents.roles import spec_from_role
from blast.agents.runner import RunContext
from blast.agents.runtimes import CodexRuntime
from blast.core import sandbox
from blast.core.fleet import builtin_coding_fleet
from blast.core.items import Item, RoleTraits

FLEET = builtin_coding_fleet().roles
PROFILE_OF = {"explorer": "explorer", "reviewer": "reviewer", "implementer": "implementer"}
GATEWAY_OPS = ("context", "refs", "ref", "diff", "report", "ask")


def _snapshot(role, mode="normal"):
    resolve = getattr(sandbox, "resolve", None)
    assert resolve is not None, "core.sandbox.resolve is missing (P2): resolve(role, profile, mode, isolation)"
    return resolve(FLEET[role], PROFILE_OF[role], mode, "none")


def _record(snap):
    """The snapshot as the run's start record carries it."""
    return snap.snapshot() if hasattr(snap, "snapshot") else dataclasses.asdict(snap)


# -- Claude: --tools and --allowed-tools -----------------------------------------------------------

CLAUDE_LISTS = {
    "explorer": ("Bash,Read,Grep,Glob", ["Bash", "Read", "Grep", "Glob"]),
    "implementer": ("Bash,Read,Grep,Glob,Edit,Write", ["Bash", "Read", "Grep", "Glob", "Edit", "Write"]),
    "reviewer": ("", ["mcp__blast__read", "mcp__blast__search", "mcp__blast__glob", "mcp__blast__board"]),
}


def _claude_command(tmp_path, role, policy):
    ctx = RunContext(tmp_path, TEST_PROJECT, "t1", role, "agent", str(tmp_path), {"kind": "item"}, "s", False,
                     item="a", model="sonnet", policy=policy)
    return spec_from_role(FLEET[role]).command(ctx)


def _claude_rules(command):
    return command[command.index("--allowed-tools") + 1:command.index("--permission-mode")]


@pytest.mark.unit
@pytest.mark.parametrize("role", list(CLAUDE_LISTS))
def test_claude_tools_and_rules_are_the_snapshots_lists(tmp_path, role):
    command = _claude_command(tmp_path, role, _snapshot(role))
    tools, rules = CLAUDE_LISTS[role]
    assert command[command.index("--tools") + 1] == tools
    assert _claude_rules(command) == rules


@pytest.mark.unit
def test_a_claude_snapshot_without_a_shell_loses_bash_in_the_launch(tmp_path):
    snap = _snapshot("explorer")
    shelled = _claude_command(tmp_path, "explorer", snap)
    shell_less = _claude_command(tmp_path, "explorer", replace(snap, general_shell=False))
    assert shell_less != shelled
    assert "Bash" not in shell_less[shell_less.index("--tools") + 1].split(",")


# -- Codex: sandbox mode, shell tool, writable roots -----------------------------------------------

CODEX_MODE = {"explorer": "workspace-write", "implementer": "workspace-write", "reviewer": "read-only"}


def _codex_command(tmp_path, role, policy):
    home = tmp_path / "board"
    ctx = RunContext(home, "prj", "t1", role, "agent", str(tmp_path), {"kind": "item"}, "s", False, policy=policy)
    return CodexRuntime().build_command(ctx, system="S", prompt="P")


@pytest.mark.unit
@pytest.mark.parametrize("role", list(CODEX_MODE))
def test_codex_sandbox_shell_and_roots_are_the_snapshots(tmp_path, role):
    cmd = _codex_command(tmp_path, role, _snapshot(role))
    assert cmd[cmd.index("-s") + 1] == CODEX_MODE[role]
    assert ("features.shell_tool=false" in cmd) == (role == "reviewer")
    roots = [] if role == "reviewer" else [str((tmp_path / "board").resolve())]
    assert f"sandbox_workspace_write.writable_roots={json.dumps(roots)}" in cmd


@pytest.mark.unit
def test_a_codex_snapshot_without_a_shell_turns_the_shell_tool_off(tmp_path):
    snap = _snapshot("explorer")
    assert "features.shell_tool=false" not in _codex_command(tmp_path, "explorer", snap)
    assert "features.shell_tool=false" in _codex_command(tmp_path, "explorer", replace(snap, general_shell=False))


@pytest.mark.unit
def test_a_codex_snapshot_without_writes_runs_read_only(tmp_path):
    snap = replace(_snapshot("implementer"), workspace_write=False, scratch_write=False)
    cmd = _codex_command(tmp_path, "implementer", snap)
    assert cmd[cmd.index("-s") + 1] == "read-only"


@pytest.mark.unit
def test_codex_scoped_board_verbs_are_the_snapshots_board_ops(tmp_path):
    snap = _snapshot("reviewer")
    cmd = _codex_command(tmp_path, "reviewer", snap)
    config = next(a for a in cmd if a.startswith("mcp_servers.blast="))
    args = json.loads(config[config.index("args = ") + 7:config.index(", env_vars")])
    assert json.loads(args[-1])["board_ops"] == list(snap.board_ops)


# -- the gateway serves the snapshot's board verbs --------------------------------------------------

@pytest.mark.feature
@pytest.mark.parametrize("role", list(CLAUDE_LISTS))
def test_the_gateway_refuses_every_verb_the_snapshot_does_not_grant(tmp_path, role):
    snap = _snapshot(role)
    engine = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    tid = "t193"
    engine.declare_task(tid, title="Launch", auto=True)
    engine.add_items(tid, [Item("work", "Work", role)], roles={role: RoleTraits()}, author="human")
    launch = {"pid": 4242, "session_id": "s-1", "sandbox_policy": _record(snap)}
    sid = engine.start_run(tid, role, lambda *_: launch, timeout=60, item="work")["id"]
    with run_gateway(engine, tid, sid) as env:
        for op in GATEWAY_OPS:
            if op in snap.board_ops:
                continue  # served ops are not called here: they would write to the board
            with pytest.raises(ValueError, match="denied by run policy"):
                call_gateway(env, dict(project=TEST_PROJECT, task=tid, item="work", run=sid, op=op))
    engine.finish_run(tid, sid, "ok")
