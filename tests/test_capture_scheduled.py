"""Scheduled agent runs go through ``blast wrap`` so their turns reach the LTM pipeline."""
import json
import os
import subprocess
import sys
from pathlib import Path

from blast.agents.runner import NO_CAPTURE_ENV, captured


def _fake_claude(d):
    d.mkdir(exist_ok=True)
    f = d / "claude"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    return f


def test_claude_runs_through_blast_wrap(tmp_path):
    cmd = [str(_fake_claude(tmp_path / "bin")), "-p", "hi", "--output-format", "json"]
    assert captured(cmd, {}) == [sys.executable, "-m", "blast.cli", "wrap", "--", *cmd]
    bare = ["claude", "-p", "hi"]   # found on the child's PATH
    assert captured(bare, {"PATH": str(tmp_path / "bin")})[:4] == [sys.executable, "-m", "blast.cli", "wrap"]


def test_other_commands_the_opt_out_and_a_missing_claude_run_as_given(tmp_path):
    assert captured([sys.executable, "fake.py"], {}) == [sys.executable, "fake.py"]
    cmd = [str(_fake_claude(tmp_path / "bin")), "-p", "hi"]
    assert captured(cmd, {NO_CAPTURE_ENV: "1"}) == cmd
    assert captured(["/nonexistent/claude", "-p"], {}) == ["/nonexistent/claude", "-p"]   # SpawnFailed as before


def test_wrap_keeps_the_agents_stdout_and_exit_code_and_publishes_the_session(tmp_path):
    """The runner reads claude's JSON result from stdout and its exit code: wrap must pass both on,
    and the session shows up on the home's extract channel."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text("#!" + sys.executable + "\nimport json, os, sys\n"
                    "print(json.dumps({'result': 'ok', 'proxied': bool(os.environ.get('HTTPS_PROXY') or "
                    "os.environ.get('ANTHROPIC_BASE_URL'))}))\nsys.exit(3)\n")
    fake.chmod(0o755)
    home = tmp_path / "home"
    env = {k: v for k, v in os.environ.items() if k not in ("BLAST_BUS_URL", "ANTHROPIC_BASE_URL")}
    env.update(BLAST_HOME=str(home), BLAST_PROJECT="p")
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    p = subprocess.run(captured([str(fake), "-p", "hi"], env), env=env, cwd=tmp_path,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 3
    assert json.loads(p.stdout) == {"result": "ok", "proxied": True}
    channel = "\n".join(f.read_text() for f in home.rglob("*.jsonl") if "extract" in str(f))
    assert "session.started" in channel and "session.ended" in channel
