"""Candidate binary startup inside the existing Reviewer sandbox.

Set BLAST_TEST_SRT and BLAST_TEST_{CLAUDE,COPILOT,CODEX} to executable paths.
The fixture worker tests the gateways. The candidate runs only --version,
so success does not certify its model transport or MCP implementation.
"""
from dataclasses import replace
import os
from pathlib import Path
import shutil

import pytest

from blast.agents import isolation
from test_auth_gateway import provider  # noqa: F401
from test_isolation import Review, darwin, needs_srt, real


@darwin
@needs_srt
@pytest.mark.parametrize("name", ["CLAUDE", "COPILOT", "CODEX"])
def test_candidate_startup(tmp_path, monkeypatch, provider, name):  # noqa: F811
    key = f"BLAST_TEST_{name}"
    if not os.environ.get(key):
        pytest.skip(f"set {key} to the candidate executable")
    binary = Path(os.environ[key]).resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        pytest.fail(f"{key} must name an executable file")
    argv = [str(binary), "--version"]
    if binary.suffix == ".js":
        argv.insert(0, str(Path(shutil.which("node")).resolve(strict=True)))

    review = Review(tmp_path, monkeypatch)
    real(review, monkeypatch, provider)
    settings = isolation.srt_settings

    def with_candidate(policy, res):
        # Extend only this synthetic worker's executable list with the candidate.
        candidate = Path(argv[0])
        executables = {**res.executables, "runtime": (*res.executables["runtime"], candidate)}
        return settings(policy, replace(res, executables=executables,
                                        runtime_reads=(*res.runtime_reads, binary, candidate)))

    monkeypatch.setattr(isolation, "srt_settings", with_candidate)
    review.codex(f"""
import os, subprocess, sys
from pathlib import Path
assert "SYNTHETIC_HOST_SECRET" not in os.environ
version = subprocess.run({argv!r}, capture_output=True, text=True, timeout=20,
                         env={{k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR")}})
assert version.returncode == 0 and version.stdout.strip(), version.stderr[:500]
sys.path.insert(0, os.environ["BLAST_PYLIB"])
from blast.agents.tools_mcp import dispatch
from blast.core.sandbox import TOOL_BOARD_OPS
grant = dict(board_ops=TOOL_BOARD_OPS, workspace_read=True)
def call(args):
    return dispatch(Path({str(review.repo)!r}), grant, "tools/call",
                    dict(name="board", arguments=dict(args=args)))
assert call(["ask", "unavailable"])["isError"]
assert "fixture-ref" in str(call(["refs", "plan.md"]))
assert not call(["report", "--summary", "Smoke", "--field", "verdict=pass"])["isError"]
print('{{"type":"turn.completed","usage":{{}}}}')
""")
    result = review.run()
    if name == "COPILOT" and not result["ok"]:
        detail = result.get("result", "")
        if "TAR_ENTRY_ERROR(EPERM)" in detail and "plugins/browser-use/.mcp.json" in detail:
            pytest.xfail("Copilot native bootstrap cannot extract plugin configuration")
        if "openssl.cnf" in detail and "Operation not permitted" in detail:
            pytest.xfail("Copilot npm bootstrap cannot read OpenSSL configuration")
    assert result["ok"], result.get("result")
    assert sum(e["action"] == "REPORT" for e in review.entries) == 1
    assert not review.scratch[0].exists()
