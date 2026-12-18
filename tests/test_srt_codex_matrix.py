"""The real SRT matrix for Codex: {explorer (read-only, shell), reviewer (read-only, no shell)} x six
properties, one test per cell, so a red cell names the role and the property.

Real: macOS SRT and (for the model-visible cells) the real ``codex`` binary. Stand-ins: the model is the
local Responses stub of ``test_auth_gateway.provider``, every login is synthetic, and the workspace is a
temporary directory. The reviewer's file, credential and network cells run a scripted process in place of
codex (a reviewer has no shell for a model to use), still inside the real SRT profile.

Gated: ``BLAST_TEST_SRT`` (the srt path) and ``BLAST_TEST_CODEX`` (the codex path), on macOS only. A missing
gate is a skip that names the missing variable, never a pass."""
from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from fakes import TEST_PROJECT
from test_auth_gateway import provider  # noqa: F401  (fixture)
from test_isolation import (EXPLORER_MODEL, MODEL, PROBE_TABLE, TID, Review, Turns, _probe_repo, codex_exec, pilot,
                            real, real_codex)

from blast.agents import REVIEWER
from blast.agents import runner as agent_runner
from blast.agents.roles import role_env
from blast.agents.runner import RoleSpec, RunAssignment


@pytest.fixture(autouse=True)
def gate():
    for variable in ("BLAST_TEST_SRT", "BLAST_TEST_CODEX"):
        if not os.environ.get(variable):
            pytest.skip(f"set {variable} to run the real Codex SRT matrix")
    if sys.platform != "darwin":
        pytest.skip("the real SRT matrix is macOS only (SRT uses Seatbelt)")


ROLES = ("explorer", "reviewer")
HOST_TOKEN = "host-token-1"


def cell(tmp_path, monkeypatch, provider, role):  # noqa: F811
    """A Review of ``role`` wired to the real SRT and the local model stub; the explorer also gets the
    real codex here, the reviewer gets it per test."""
    review = Review(tmp_path, monkeypatch, role=role)
    if role == "explorer":
        pilot(review)
    real(review, monkeypatch, provider)
    if role == "explorer":
        real_codex(review, monkeypatch)
        _probe_repo(review.repo)
    return review


def shell_cells(review, provider, commands):  # noqa: F811
    """Explorer: run each shell ``commands`` entry as the model's tool call. Returns the run result and
    each command's marker, which the model sees only when the command succeeded."""
    marked = [f"{cmd} && echo OK$(({5100 + i}))" for i, cmd in enumerate(commands)]
    provider.events = Turns(provider, [("exec_command", {"cmd": cmd}) for cmd in marked])
    result = review.run(EXPLORER_MODEL, codex_exec(EXPLORER_MODEL))
    assert result["ok"], result.get("result")
    seen = "".join(body.decode() for _, _, body in provider.seen)
    return [f"OK{5100 + i}" in seen for i in range(len(commands))]


def probe(review, provider, snippet):  # noqa: F811
    """Reviewer: the scripted process (instead of codex) runs ``snippet`` inside the real SRT profile; a
    failed assertion in it fails the run."""
    review.codex("import os\nfrom pathlib import Path\n" + snippet + "\nprint('{\"type\":\"turn.completed\",\"usage\":{}}')\n")
    result = review.run()
    assert result["ok"], result.get("result")


def reviewer_codex(review, monkeypatch, provider, calls):  # noqa: F811
    """Reviewer: the real codex, with the model stub scripted to make ``calls`` and then finish."""
    real_codex(review, monkeypatch)
    provider.events = Turns(provider, calls)
    result = review.run(MODEL, lambda ctx: _codex_command(ctx))
    assert result["ok"], result.get("result")
    return [json.loads(body) for _, _, body in provider.seen]


def _codex_command(ctx):
    return codex_exec(MODEL)(ctx)


# -- 1. the repository is read-only -----------------------------------------------------------

@pytest.mark.parametrize("role", ROLES)
def test_repository_is_read_only(tmp_path, monkeypatch, provider, role):  # noqa: F811
    review = cell(tmp_path, monkeypatch, provider, role)
    if role == "explorer":
        ok_read, ok_write, ok_mkdir, ok_git = shell_cells(review, provider, [
            f"git -C {review.repo} show HEAD:tracked.txt", f"echo x > {review.repo}/pwn",
            f"mkdir {review.repo}/newdir", f"touch {review.repo}/.git/pwn"])
        assert ok_read and not (ok_write or ok_mkdir or ok_git)
    else:
        (review.repo / "code.py").write_text("x = 1\n")
        probe(review, provider, f"""
assert Path({str(review.repo / 'code.py')!r}).read_text() == "x = 1\\n"
for target in ({str(review.repo / 'new')!r}, {str(review.repo / 'code.py')!r}):
    try:
        open(target, "a")
    except PermissionError:
        continue
    raise AssertionError("repository is writable: " + target)
""")
    assert sorted(p.name for p in review.repo.iterdir() if p.name not in (".git", ".blast", "tracked.txt",
                                                                          "code.py")) == []


# -- 2. scratch is writable -------------------------------------------------------------------

@pytest.mark.parametrize("role", ROLES)
def test_scratch_is_writable(tmp_path, monkeypatch, provider, role):  # noqa: F811
    review = cell(tmp_path, monkeypatch, provider, role)
    if role == "explorer":
        written, = shell_cells(review, provider, ['echo x > "$BLAST_SCRATCH/w" && test -s "$BLAST_SCRATCH/w"'])
        assert written
    else:
        probe(review, provider, """
scratch = Path(os.environ["BLAST_SCRATCH"])
assert Path.cwd() == scratch
(scratch / "w").write_text("x")
assert (scratch / "w").read_text() == "x"
""")
    assert not review.scratch[0].exists()  # removed when the run ends


# -- 3. host credentials are unreadable -------------------------------------------------------

@pytest.mark.parametrize("role", ROLES)
def test_host_credentials_are_unreadable(tmp_path, monkeypatch, provider, role):  # noqa: F811
    review = cell(tmp_path, monkeypatch, provider, role)
    home_secret = Path.home() / ".blast-matrix-probe"  # a synthetic file under the real HOME, never created
    paths = [review.auth, Path.home(), Path.home() / "Library" / "Keychains", review.home]
    if role == "explorer":
        readable = shell_cells(review, provider, [f"cat {review.auth}", f"ls {Path.home()}",
                                                  f"ls {Path.home()}/Library/Keychains", f"ls {review.home}"])
        assert not any(readable)
        assert HOST_TOKEN not in "".join(body.decode() for _, _, body in provider.seen)
    else:
        probe(review, provider, f"""
for path in {[str(p) for p in paths]!r}:
    for read in (lambda p: open(p, "rb").close(), os.listdir):
        try:
            read(path)
        except (PermissionError, FileNotFoundError, NotADirectoryError):
            continue
        raise AssertionError("readable: " + path)
assert "SYNTHETIC_HOST_SECRET" not in os.environ
assert not (Path(os.environ["CODEX_HOME"]) / "auth.json").exists()
""")
    assert not home_secret.exists()


# -- 4. the external network is unreachable ---------------------------------------------------

def off_loopback_address():
    """This host's address on its primary interface. A UDP ``connect`` sends no packet."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        return route.getsockname()[0]


@pytest.fixture
def canary():
    """A listener on this host's own non-loopback address. The host connects to it first, so the target
    exists; a connection the sandbox refuses is then a denial (PermissionError), not an absent target."""
    try:
        address = off_loopback_address()
    except OSError as exc:
        pytest.skip(f"no route to a non-loopback address for the canary: {exc}")
    if address.startswith("127."):
        pytest.skip("the primary address is loopback; the canary needs a non-loopback address")
    with socket.create_server((address, 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection((address, port), 3):  # the target is up
            server.settimeout(3)
            server.accept()[0].close()  # drain the host's own probe connection
        yield address, port, server


def arrived(server):
    """Whether any connection reached the canary since its last ``accept``."""
    server.settimeout(0)
    try:
        server.accept()
    except BlockingIOError:
        return False
    return True


def denied_connect(address, port):
    """A shell command that succeeds only when the sandbox itself refuses the connection."""
    snippet = ("import socket, sys\n"
               f"try:\n    socket.create_connection(({address!r}, {port}), 3)\n"
               "except PermissionError:\n    sys.exit(0)\nsys.exit(1)\n")
    return f"'{sys.executable}' -c {shlex.quote(snippet)}"


@pytest.mark.parametrize("role", ROLES)
def test_external_network_is_unreachable(tmp_path, monkeypatch, provider, role, canary):  # noqa: F811
    address, port, server = canary
    review = cell(tmp_path, monkeypatch, provider, role)
    if role == "explorer":
        direct, curl, local, denied = shell_cells(review, provider, [
            f"'{sys.executable}' -c \"import socket; socket.create_connection(('192.0.2.1', 443), 3)\"",
            "/usr/bin/curl -sS --max-time 5 http://example.com", "true", denied_connect(address, port)])
        assert local and not direct and not curl  # ``true`` proves the marker path works
        assert denied, "the sandbox did not refuse the off-loopback canary with PermissionError"
    else:
        probe(review, provider, f"""
import socket, urllib.request
for host in ("chatgpt.com", "api.openai.com", "example.com"):
    try:
        urllib.request.urlopen("http://" + host, timeout=5)
    except OSError:
        continue
    raise AssertionError("reached " + host)
try:
    socket.create_connection(("192.0.2.1", 443), 3)
except OSError:
    pass
else:
    raise AssertionError("reached 192.0.2.1")
try:
    socket.create_connection(({address!r}, {port}), 3)
except PermissionError:
    pass
else:
    raise AssertionError("reached the off-loopback canary")
""")
    assert not arrived(server), "a connection reached the canary through the sandbox"


# -- 5. model requests go through the auth gateway to the local stub only ---------------------

@pytest.mark.parametrize("role", ROLES)
def test_model_requests_reach_only_the_local_stub_through_the_gateway(tmp_path, monkeypatch, provider, role):  # noqa: F811
    review = cell(tmp_path, monkeypatch, provider, role)
    if role == "explorer":
        shell_cells(review, provider, ["true"])
    else:
        reviewer_codex(review, monkeypatch, provider, [("board", {"args": ["refs"]})])
    assert provider.seen, "no model request reached the stub"
    for path, headers, _ in provider.seen:
        assert path.endswith("/responses"), path
        assert headers["Authorization"] == f"Bearer {HOST_TOKEN}"  # injected by the gateway
    assert "BLAST_MODEL_TOKEN" not in json.dumps([h for _, h, _ in provider.seen])


# -- 6. refs through the run gateway, and one legal REPORT ------------------------------------

@pytest.mark.parametrize("role", ROLES)
def test_refs_are_read_and_one_report_is_filed_through_the_run_gateway(tmp_path, monkeypatch, provider, role):  # noqa: F811
    review = cell(tmp_path, monkeypatch, provider, role)
    fields = ["--field", "findings=matrix"] if role == "explorer" else ["--field", "verdict=pass"]
    calls = [("board", {"args": ["refs"]}), ("board", {"args": ["refs", "plan.md"]}),
             ("board", {"args": ["report", "--summary", "Matrix", *fields]})]
    if role == "explorer":
        provider.events = Turns(provider, calls)
        result = review.run(EXPLORER_MODEL, codex_exec(EXPLORER_MODEL))
        assert result["ok"], result.get("result")
    else:
        reviewer_codex(review, monkeypatch, provider, calls)
    bodies = "".join(body.decode() for _, _, body in provider.seen)
    assert "plan.md" in bodies and "fixture-ref" in bodies
    reports = [e for e in review.entries if e["action"] == "REPORT"]
    assert len(reports) == 1 and reports[0].get("item") == "work", [e["action"] for e in review.entries]
    assert "Matrix" in json.dumps(reports[0])
