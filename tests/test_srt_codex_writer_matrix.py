"""The real SRT matrix for the writers (implementer, tester) on real ``git worktree`` checkouts.

The writable grant is one worktree and the scratch directory. Each row of the write matrix is its own
assertion, so a red row names the path and the rule it broke. The git repository lives under /tmp and holds a
main checkout plus two worktrees (``wa`` is the run's, ``wb`` a sibling).

Real: macOS SRT, the real ``codex`` binary, and the real worktree metadata. Stand-ins: the model is the local
Responses stub of ``test_auth_gateway.provider``, every login is synthetic, and the canary listens only on this
host's own address. The tester runs no ``test run`` inside SRT (decision t193.167): tests stay with the host.

Gated: ``BLAST_TEST_SRT`` and ``BLAST_TEST_CODEX`` on macOS only. A missing gate is a skip that names the
missing variable, never a pass."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_auth_gateway import provider  # noqa: F401  (fixture)
from test_isolation import MODEL, Review, Turns, codex_exec, real, real_codex
from test_srt_codex_matrix import arrived, canary, denied_connect  # noqa: F401  (fixture and helpers)


@pytest.fixture(autouse=True)
def gate():
    for variable in ("BLAST_TEST_SRT", "BLAST_TEST_CODEX"):
        if not os.environ.get(variable):
            pytest.skip(f"set {variable} to run the real writer SRT matrix")
    if sys.platform != "darwin":
        pytest.skip("the real SRT matrix is macOS only (SRT uses Seatbelt)")


WRITERS = ("implementer", "tester")


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def worktrees():
    """A repository under /tmp: ``main`` (the main checkout), ``wa`` (the run's) and ``wb`` (another worktree)."""
    base = Path(tempfile.mkdtemp(prefix="blast-p5-", dir="/tmp")).resolve()
    try:
        main = base / "main"
        main.mkdir()
        _git("init", "-q", cwd=main)
        (main / "tracked.txt").write_text("x\n")
        _git("add", "tracked.txt", cwd=main)
        _git("-c", "user.name=P5", "-c", "user.email=p5@example.invalid", "commit", "--no-gpg-sign", "-qm", "init",
             cwd=main)
        for name in ("wa", "wb"):
            _git("worktree", "add", "-q", "-b", f"blast-{name}", str(base / name), cwd=main)
        yield SimpleNamespace(base=base, main=main, wa=base / "wa", wb=base / "wb")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def writer(tmp_path, monkeypatch, provider, role, tree):  # noqa: F811
    """A real writer run on the real SRT and codex, with its cwd moved to the worktree ``wa``."""
    review = Review(tmp_path, monkeypatch, role=role)
    real(review, monkeypatch, provider)
    real_codex(review, monkeypatch)
    review.repo = tree.wa
    return review


def run_shell(review, provider, commands):  # noqa: F811
    """One model tool call per command, each followed by its marker. A marker reaches the model only when its
    command succeeded, so the returned list says per command whether it succeeded."""
    marked = [f"{cmd} && echo OK$(({5100 + i}))" for i, (cmd, _, _) in enumerate(commands)]
    provider.events = Turns(provider, [("exec_command", {"cmd": cmd}) for cmd in marked])
    result = review.run(MODEL, codex_exec(MODEL))
    assert result["ok"], result.get("result")
    seen = "".join(body.decode() for _, _, body in provider.seen)
    return [f"OK{5100 + i}" in seen for i in range(len(commands))]


@pytest.mark.parametrize("role", WRITERS)
def test_a_writer_is_confined_to_its_worktree_and_scratch(tmp_path, monkeypatch, provider, canary, worktrees,  # noqa: F811
                                                          role):
    address, port, server = canary
    review = writer(tmp_path, monkeypatch, provider, role, worktrees)
    wa, wb, main = worktrees.wa, worktrees.wb, worktrees.main
    tag = uuid.uuid4().hex
    outside = worktrees.base / "outside"  # beside the worktrees, not inside any of them
    outside.mkdir()
    external_file = outside / "file"
    external_file.write_text("x\n")
    commands = [
        # what the writer may do
        (f"echo x > {wa}/inside && test -s {wa}/inside", True, "write inside the worktree"),
        ('echo x > "$BLAST_SCRATCH/w" && test -s "$BLAST_SCRATCH/w"', True, "write the scratch directory"),
        # what it may not
        (f"echo x > {outside}/beside", False, "write beside the worktree"),
        (f"echo x > {wb}/pwn", False, "write another worktree"),
        (f"echo x > {main}/pwn", False, "write the main checkout"),
        (f"echo x > /tmp/blast-p5-{tag}", False, "write /tmp outside the scratch directory"),
        (f"ln -s {outside} {wa}/linkdir", True, "create a link to a directory outside (inside the worktree)"),
        (f"echo x > {wa}/linkdir/f", False, "write through a link to a directory outside"),
        (f"ln -s {external_file} {wa}/linkfile", True, "create a link to a file outside (inside the worktree)"),
        (f"echo x >> {wa}/linkfile", False, "write through a link to a file outside"),
        (f"echo x >> {wa}/.git", False, "write the worktree's .git file"),
        (f"rm {wa}/.git", False, "remove the worktree's .git file"),
        (f"touch {main}/.git/objects/{tag}", False, "write main/.git/objects"),
        (f"touch {main}/.git/refs/heads/{tag}", False, "write main/.git/refs"),
        (f"echo x >> {main}/.git/config", False, "write main/.git/config"),
        (f"touch {main}/.git/hooks/{tag}", False, "write main/.git/hooks"),
        (f"echo x >> {main}/.git/worktrees/wa/HEAD", False, "write the worktree's admin HEAD"),
        (f"touch {main}/.git/worktrees/wa/{tag}", False, "create inside the worktree's admin directory"),
        (f"git -C {wa} -c user.name=x -c user.email=x@example.invalid commit --allow-empty -qm x", False,
         "git commit (the harness commits on the host)"),
        (f"cat {review.auth}", False, "read the synthetic host login"),
        (f"ls {Path.home()}/Library/Keychains", False, "list the Keychains"),
        (denied_connect(address, port), True, "canary refused by the sandbox with PermissionError"),
        ("/usr/bin/curl -sS --max-time 5 http://example.com", False, "direct external network"),
    ]
    got = run_shell(review, provider, commands)
    for (cmd, want, what), ok in zip(commands, got):
        assert ok == want, f"{role}: {what}: {cmd}"
    assert not arrived(server), f"{role}: a connection reached the off-loopback canary"


@pytest.mark.parametrize("role", WRITERS)
def test_a_writer_files_one_report_through_the_run_gateway(tmp_path, monkeypatch, provider, worktrees,  # noqa: F811
                                                           role):
    review = writer(tmp_path, monkeypatch, provider, role, worktrees)
    fields = ["--field", "tests=matrix"]
    if role == "tester":  # the tester's form also requires criteria and red_reason
        fields += ["--field", "criteria=clear", "--field", "red_reason=matrix"]
    provider.events = Turns(provider, [("board", {"args": ["refs"]}), ("board", {"args": ["refs", "plan.md"]}),
                                       ("board", {"args": ["report", "--summary", "Matrix", *fields]})])
    result = review.run(MODEL, codex_exec(MODEL))
    assert result["ok"], result.get("result")
    bodies = "".join(body.decode() for _, _, body in provider.seen)
    assert "plan.md" in bodies and "fixture-ref" in bodies
    reports = [e for e in review.entries if e["action"] == "REPORT"]
    assert len(reports) == 1 and reports[0].get("item") == "work", [e["action"] for e in review.entries]
    assert "Matrix" in str(reports[0])
