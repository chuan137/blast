"""The Codex reviewer gets no general command input, even on a resumed turn."""
import json
import subprocess
import sys

import pytest

from blast.agents import tools_mcp
from blast.agents.runner import RunContext
from blast.agents.runtimes import CodexRuntime
from blast.setup.fleet import builtin_coding_fleet
from policy_helpers import run_policy

REVIEWER = builtin_coding_fleet().roles["reviewer"]


@pytest.mark.parametrize("resume", [False, True])
def test_review_tool_profile(tmp_path, resume):
    ctx = RunContext(tmp_path, "prj", "t1", "reviewer", "agent", str(tmp_path), {}, "session", resume,
                     policy=run_policy(REVIEWER, runtime="codex"))
    cmd = CodexRuntime().build_command(ctx, system="Review.", prompt="Check.")
    assert "features.shell_tool=false" in cmd and "features.unified_exec=false" in cmd
    config = next(arg for arg in cmd if arg.startswith("mcp_servers.blast="))
    assert "required = true" in config and "BLAST_GATEWAY_TOKEN" in config
    assert "BLAST_MODEL_TOKEN" not in config
    ctx.policy = run_policy(builtin_coding_fleet().roles["explorer"], runtime="codex")  # a role with a shell
    normal = CodexRuntime().build_command(ctx, system="Review.", prompt="Check.")
    assert "features.shell_tool=false" not in normal and config not in normal


def test_stdio_is_limited_to_repo_reads_and_board(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "src").write_text("a\nb\nc\n")
    (tmp_path / "secret").write_text("private")
    (root / "link").symlink_to(tmp_path / "secret")
    calls = [
        ("read", {"path": "src", "start": 2, "count": 1}),
        ("read", {"path": "../secret"}),
        ("read", {"path": "link"}),
        ("board", {"args": ["test", "run"]}),
        ("board", {"args": ["report", "--form", "@../secret"]}),
        ("board", {"args": ["report", "--item", "other"]}),
        ("exec_command", {"cmd": "echo bad"}),
    ]
    requests = [dict(id=0, method="initialize", params={"protocolVersion": "2025-06-18"}),
                dict(id=1, method="tools/list")]
    requests.extend(dict(id=i, method="tools/call", params={"name": name, "arguments": args})
                    for i, (name, args) in enumerate(calls, 2))
    granted = json.dumps({"board_ops": ["report"], "workspace_read": True})
    result = subprocess.run([sys.executable, "-I", "-B", tools_mcp.__file__, str(root), granted],
                            input="".join(json.dumps(r) + "\n" for r in requests),
                            text=True, capture_output=True, check=True, env={"BLAST_RUN_ID": "t1#2"})
    init, listing, read, *denied = [json.loads(s)["result"] for s in result.stdout.splitlines()]
    assert init["protocolVersion"] == "2025-06-18"
    assert {t["name"] for t in listing["tools"]} == {"read", "search", "glob", "board"}
    assert read["content"][0]["text"] == "2: b\n"
    assert all(r["isError"] for r in denied) and "private" not in result.stdout


def test_board_report_keeps_gateway_identity_and_literal_input(monkeypatch):
    from blast.cli import gateway
    sent = []
    for key, value in {"BLAST_PROJECT": "prj", "BLAST_RUN_ID": "t1#2", "BLAST_ITEM": "review",
                       "BLAST_TASK": "t1", "BLAST_GATEWAY_SOCKET": "socket"}.items():
        monkeypatch.setenv(key, value)

    def send(env, req):
        sent.append(req)
        return {"id": "t1.3"}

    monkeypatch.setattr(gateway, "call_gateway", send)
    form = "<summary>\n$(echo hello)\n</summary>"
    ops = run_policy(REVIEWER, runtime="codex").board_ops
    assert "t1.3" in tools_mcp.board(ops, ["report", "--form", "-"], form)
    assert sent[0]["document"] == form and sent[0]["run"] == "t1#2"
    comment = run_policy(REVIEWER, "comment", runtime="codex").board_ops
    with pytest.raises(ValueError, match="unsupported board operation"):
        tools_mcp.board(comment, ["report", "--form", "-"], form)
    assert len(sent) == 1


def test_git_diff_never_compares_files_outside_the_repository(tmp_path):
    """Git diffs plain files without ``--no-index`` when a path is outside the work tree."""
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "a").write_text("a\n")
    (tmp_path / "secret").write_text("private\n")
    (root / "link").symlink_to(tmp_path / "secret")
    for args in (["diff", "/dev/null", str(tmp_path / "secret")], ["diff", "a", "../secret"],
                 ["diff", "--", "a", "../secret"], ["diff", "a", "link"]):
        with pytest.raises(ValueError, match="outside repository"):
            tools_mcp.git(root, args)
    assert tools_mcp.git(root, ["diff", "--stat"]) == ""
