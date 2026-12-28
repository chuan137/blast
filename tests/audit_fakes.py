"""Shared helpers for the Audit tests (plain module, imported by test_staging_audit_*.py and test_audit_engine.py).

Interface the implementer builds against (names are the tests' choice; see each test file's header):

    blast.memory.staging_audit.check_batch(raw, candidates, offered, code_root, outcome="RESOLVED")
        -> {"accepted": [decision, ...], "rejected": [{"ids": [...], "reason": str}, ...],
            "pending": [id, ...], "error": str or None}
    blast.memory.audit_engine.AuditEngine(model="sonnet", max_budget_usd=0.5, timeout=600,
                                          claude_bin="claude", popen=subprocess.Popen)
        .batches(items) -> [[...], ...]                     at most 10 items per batch
        .review(repo, prompt) -> {"text": str, "cost_usd": float, "commit": str}
    blast.memory.audit_engine.build_prompt(candidates, offered, outcome, commit, diff) -> str
    blast.memory.staging_audit / blast.memory.audit_engine raise nothing for a bad answer: the
        answer is reported through check_batch's "error" and the engine's AuditError.
    Command: blast mem audit [--task T | --lead] [--dry-run] [--retry-held] [--model M] [--limit N]
             Exit codes: 0 ok, 2 refused (e.g. an open task without --dry-run), 3 another audit runs here.
    Staging: <home>/projects/<id>/staging/audit.lock   the per-project audit lock (flock)
             <home>/projects/<id>/staging/audit.jsonl  the formal audit log: one JSON object per line
"""
import importlib
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from blast.pipeline import Memory
from blast.pipeline.stages import StagingSink
from fakes import FakeEmbedder, bound_engine

PROJECT = "test"
FAKE_KEY = "sk-TESTFAKEKEY0123456789abcd"  # fake credential, known format (sk-...)
ENV_TOKEN = "Qm4x7Lp2Vz9Rt5Wc8Nb3Hd6Jf1Ks0Gy"  # fake project env value, no known format


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


def staging_dir(home, project=PROJECT):
    return Path(home) / "projects" / project / "staging"


def audit_log(home, project=PROJECT):
    """The formal audit log: a list of parsed JSON objects (empty if it does not exist)."""
    path = staging_dir(home, project) / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def make_repo(path):
    """A git repo with two committed files; returns (path, HEAD sha)."""
    path = Path(path)
    (path / "src").mkdir(parents=True)
    (path / "docs").mkdir()
    (path / "src" / "app.py").write_text("PORT = 6380\n")
    (path / "docs" / "README.md").write_text("Redis runs on port 6380 in this repo.\n")
    git(path, "init", "-q")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path, git(path, "rev-parse", "HEAD")


def turn(tid, *, cwd, task=None, role=None, ended=1000.0, user=None, **kw):
    user = user or f"Remember: fact {tid} is worth keeping."
    return {"turn_id": tid, "session_id": f"s-{tid}", "project": PROJECT, "agent": "claude", "cwd": str(cwd),
            "extractor": "textstream", "user": user, "transcript": f"USER: {user}\nASSISTANT: Noted.",
            "tools": {}, "tool_errors": 0, "incomplete": False, "ended": ended,
            "task": task, "role": role, **kw}


def seed(home, tid, summary, *, cwd, task="t9", role="explorer", category="constraint", ended=1000.0,
         user=None, supersedes=()):
    """One candidate through the real sink; returns its id."""
    sink = StagingSink(home)
    out = sink.write(turn(tid, cwd=cwd, task=task, role=role, ended=ended, user=user),
                     [Memory(summary, category, ["redis"], list(supersedes))])
    return out[0]["id"]


class FakeClaude:
    """A fake ``claude`` executable on PATH. It records each call and prints the scripted answer as
    the ``claude -p --output-format json`` envelope. No model runs."""

    def __init__(self, bin_dir: Path):
        self.dir = bin_dir.parent / "fake-claude-state"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.bin_dir = bin_dir
        self.answer_file = self.dir / "answer.json"
        self.answer(json.dumps({"decisions": []}))

    def answer(self, text: str, cost: float = 0.03) -> None:
        self.answer_file.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                                "result": text, "total_cost_usd": cost}))

    def calls(self):
        p = self.dir / "argv.log"
        return [] if not p.exists() else p.read_text().splitlines()

    def call_count(self) -> int:
        return len(self.calls())

    def stdin_of_all_calls(self) -> str:
        p = self.dir / "stdin.log"
        return p.read_text() if p.exists() else ""

    def cwds(self):
        p = self.dir / "cwd.log"
        return [] if not p.exists() else p.read_text().splitlines()


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """Put a fake ``claude`` first on PATH for the test. Any real model call would fail this run."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    fake = FakeClaude(bin_dir)
    script = bin_dir / "claude"
    script.write_text(
        "#!/bin/sh\n"
        f"D='{fake.dir}'\n"
        "echo \"$*\" >> \"$D/argv.log\"\n"
        "pwd >> \"$D/cwd.log\"\n"
        "cat >> \"$D/stdin.log\"\n"
        "echo >> \"$D/stdin.log\"\n"
        f"cat '{fake.answer_file}'\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return fake


def run_cli(home, capsys, *args):
    """Run `blast --home H --project P mem audit ARGS` in-process; returns (exit code, stdout, stderr)."""
    from blast.cli import main
    argv = ["--home", str(home), "--project", PROJECT, "mem", "audit", *args]
    try:
        rc = main(argv)
    except SystemExit as e:  # argparse refusals
        rc = e.code if isinstance(e.code, int) else 1
    io = capsys.readouterr()
    return rc, io.out, io.err


def staged_status(home, cid, project=PROJECT):
    store = need("blast.memory.staging", "StagingStore")(home, project)
    rec = store.get(cid)
    return None if rec is None else rec["status"]


def official_rows(home, query="redis port"):
    """Every official memory as the store returns it (a list: a duplicate id shows twice), superseded included."""
    from blast import BlastEngine
    eng = BlastEngine(str(home), embedder=FakeEmbedder(), project=PROJECT)
    return eng.query_memories(query, top_k=200, active_only=False, gate=False)


def official(home, query="redis port"):
    """{memory id: derived status} of every official memory, superseded and deprecated included."""
    return {r["id"]: r["status"] for r in official_rows(home, query)}


@pytest.fixture
def audit_home(tmp_path, monkeypatch):
    """A home with project "test" registered. Official memory uses a fake embedder: no model loads."""
    import blast.core as core_mod
    monkeypatch.setattr(core_mod, "default_embedder", lambda: FakeEmbedder(), raising=False)
    bound_engine(tmp_path, FakeEmbedder())  # registers the project
    return tmp_path
