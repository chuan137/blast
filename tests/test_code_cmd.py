"""``blast code`` (blast/cli/code.py): read-only git, every argument checked."""
import subprocess

import pytest

from blast.agents.roles import PLANNER_ALLOWED
from blast.agents.runtimes import COPILOT
from blast.cli import main
from blast.cli.code import Refused, git_argv
from blast.core.sandbox import SandboxPolicy


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "first"], cwd=root, check=True)
    (root / "a.txt").write_text("hello\nworld\n")
    (root / "pre.sh").write_text("#!/bin/sh\ntouch pwned\n")
    (root / "pre.sh").chmod(0o755)
    monkeypatch.chdir(root)
    return root


# One case per way past the prefix rules found by the explore report (t96.4, section 3), and variants.
BYPASSES = [
    ["log", "-1", "--output=../pwned"],
    ["show", "--output=pwned"],
    ["diff", "--output=pwned"],
    ["diff", "--output", "pwned"],
    ["log", "--outp=pwned"],
    ["grep", "--open-files-in-pager=touch pwned", "hello"],
    ["grep", "--open-files=touch pwned", "hello"],
    ["grep", "-Otouch pwned", "hello"],
    ["grep", "-O", "hello"],
    ["grep", "-nOtouch pwned", "hello"],
    ["grep", "--pre", "./pre.sh", "hello"],
    ["rg", "--pre", "./pre.sh", "hello"],
    ["-c", "core.pager=touch pwned", "log"],
    ["ENV=x", "diff"],
    ["branch", "x"],
    ["diff", "--ext-diff"],
    ["show", "--textconv"],
    ["diff", "--no-index", "a.txt", "pre.sh"],
    ["blame", "--contents=pre.sh", "a.txt"],
    ["log", "-n", "--output=pwned"],
    ["log", "-S", "--output=pwned"],
    ["grep", "-A", "-Otouch pwned", "hello"],
    [],
]


@pytest.mark.parametrize("args", BYPASSES, ids=[" ".join(a) or "empty" for a in BYPASSES])
def test_bypass_is_refused_and_does_nothing(repo, args, capfd):
    with pytest.raises(Refused):
        git_argv(args)
    assert main(["code", *args]) == 2
    assert not (repo / "pwned").exists() and not (repo.parent / "pwned").exists()


@pytest.mark.parametrize("args", [
    ["log", ";", "touch", "pwned"], ["log", "&&", "touch", "pwned"], ["log", "|", "tee", "pwned"],
    ["log", ">", "pwned"], ["log", "$(touch pwned)"], ["log", "`touch pwned`"],
])
def test_shell_syntax_is_literal_because_no_shell_runs(repo, args, capfd):
    assert main(["code", *args]) != 0
    assert not (repo / "pwned").exists()


def test_reading_works(repo, capfd):
    commands = [
        (["log", "--oneline", "-n", "5"], "first"),
        (["log", "-1", "--format=%s", "--", "a.txt"], "first"),
        (["log", "-Shello", "--stat"], "a.txt"),
        (["show", "--stat", "HEAD"], "a.txt"),
        (["diff", "-U1", "HEAD"], "+world"),
        (["diff", "--name-only"], "a.txt"),
        (["blame", "-L", "1,1", "a.txt"], "hello"),
        (["grep", "-ni", "HELLO"], "a.txt:1:hello"),
        (["grep", "-C2", "-e", "world", "--", "a.txt"], "world"),
    ]
    for args, expect in commands:
        assert main(["code", *args]) == 0, args
        assert expect in capfd.readouterr().out, args


def test_repository_external_diff_is_not_run(repo, monkeypatch, capfd):
    subprocess.run(["git", "config", "diff.external", "./pre.sh"], cwd=repo, check=True)
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "./pre.sh")
    assert main(["code", "diff"]) == 0
    assert "+world" in capfd.readouterr().out and not (repo / "pwned").exists()


def test_allow_lists_name_blast_code():
    assert "Bash(blast code:*)" in PLANNER_ALLOWED
    assert "shell(blast code:*)" in COPILOT.shell_rules(SandboxPolicy.preset("director"))
