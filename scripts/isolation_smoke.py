#!/usr/bin/env python3
"""Repeatable isolation smoke for each runtime (claude, copilot, codex) under the SRT launcher.

Uses only a temporary directory, a synthetic login file and a local stub standing in for the model
gateway. No real login is read or written. Per runtime it records:

  executable   resolved path and ``--version``
  policy       whether ``effective(..., isolated=True)`` accepts the runtime (else: refused before launch)
  probe        the launcher's own in-sandbox probe (home/login/Keychain reads, write denial, direct and
               loopback network denial, shell exec denial) followed by ``<exe> --version`` inside SRT
  mcp          whether an isolated no-shell policy would be tool_surface=mcp

Usage: python scripts/isolation_smoke.py [--json] [runtime ...]   (needs macOS, srt, node)
Exit status 0 when every row matches the expected outcome (accepted runtimes pass, others are refused).
"""
from __future__ import annotations

import http.server
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from blast.agents import isolation as iso  # noqa: E402
from blast.agents.auth_gateway import VIRTUAL_HOST  # noqa: E402
from blast.core.fleet import builtin_coding_fleet  # noqa: E402
from blast.core.sandbox import effective  # noqa: E402

RUNTIMES = {"claude": "claude", "copilot": "copilot", "codex": "codex"}


class Stub(http.server.BaseHTTPRequestHandler):
    """Answers every request 405, as the model gateway does for a GET."""
    def do_GET(self):
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


def executable(name: str) -> dict:
    path = shutil.which(name)
    if not path:
        return {"found": False}
    real = Path(path).resolve()
    out = subprocess.run([str(real), "--version"], capture_output=True, text=True, timeout=60)
    return {"found": True, "path": path, "real": str(real), "version": (out.stdout or out.stderr).strip().splitlines()[0:1]}


def policy_row(runtime: str, role: str) -> dict:
    try:
        p = effective(builtin_coding_fleet().roles[role], runtime=runtime, isolated=True)
        return {"accepted": True, "tool_surface": p.tool_surface, "general_shell": p.general_shell}
    except ValueError as exc:
        return {"accepted": False, "reason": str(exc)}


def sandbox_probe(runtime: str, exe: dict, tmp: Path) -> dict:
    """Run the launcher's probe in SRT, then ``<exe> --version``, with a synthetic login."""
    srt = shutil.which(os.environ.get("BLAST_SRT") or "srt")
    node = shutil.which("node")
    if not (srt and node and sys.platform == "darwin"):
        return {"ran": False, "reason": "needs macOS, node and srt"}
    library = Path(srt).resolve().with_name("index.js")
    home, scratch, cwd = tmp / "home", tmp / "scratch", tmp / "repo"
    for d in (home, scratch, scratch / "home", cwd):
        d.mkdir(parents=True, exist_ok=True)
    login = tmp / "login" / "auth.json"
    login.parent.mkdir()
    login.write_text('{"synthetic": true}')
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    canary = __import__("socket").create_server(("127.0.0.1", 0))
    port = server.server_address[1]
    binary = Path(exe["real"])
    # A script entry point (Copilot's npm loader) runs through node, which then needs its own grant.
    launcher = [str(binary)]
    extra = ()
    if binary.suffix == ".js":
        launcher = [str(Path(node).resolve()), str(binary)]
        extra = (Path(node).resolve(),)
    package = Path(iso.__file__).resolve().parents[1]
    runtime_reads = [Path(p).resolve() for p in (sys.prefix, sys.base_prefix, package, iso._codex_reads(binary), *(Path(p).parent for p in extra))]
    policy = effective(builtin_coding_fleet().roles["reviewer"], runtime="codex", isolated=True)
    res = iso.RunResources(
        cwd=cwd, git_dirs=(), home=home, scratch=scratch, system_reads=iso.SYSTEM_READS,
        runtime_reads=tuple(runtime_reads), board_socket=str(tmp / "none.sock"), auth_port=port, model="stub",
        executables={"python": (Path(sys.executable).resolve(),), "runtime": (binary, *extra)})
    settings = iso.srt_settings(policy, res)
    config = tmp / "policy.json"
    config.write_text(json.dumps(settings))
    spec = {"home": str(home), "user_home": str(Path.home().resolve()), "login": str(login),
            "scratch": None, "keychains": iso._unique([Path.home() / "Library" / "Keychains", "/Library/Keychains"]),
            "services": settings["blastDeniedServices"], "board": False, "shell": False,
            "read_only": [str(home), str(cwd)], "canary": canary.getsockname()[1], "port": port, "host": VIRTUAL_HOST}
    cmd = [sys.executable, "-I", "-S", "-c", iso._PROBE, json.dumps(spec), *launcher, "--version"]
    env = {"PATH": "/usr/bin:/bin", "HOME": str(scratch / "home"), "BLAST_MODEL_TOKEN": "synthetic",
           "TMPDIR": str(scratch), "CLAUDE_CODE_TMPDIR": str(scratch)}
    try:
        done = subprocess.run([node, str(iso._SRT_RUN), str(library), str(config), shlex.join(cmd)],
                              env=env, capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
        canary.close()
    return {"ran": True, "exit": done.returncode, "stdout": done.stdout.strip()[:200], "stderr": done.stderr.strip()[-400:]}


def main(argv) -> int:
    as_json = "--json" in argv
    names = [a for a in argv if not a.startswith("--")] or list(RUNTIMES)
    rows, bad = {}, 0
    for name in names:
        row = {"executable": executable(RUNTIMES[name]),
               "explorer": policy_row(name, "explorer"), "reviewer": policy_row(name, "reviewer")}
        expected = name == "codex"
        accepted = row["explorer"]["accepted"] and row["reviewer"]["accepted"]
        row["policy_matches_expectation"] = accepted == expected
        if row["executable"]["found"]:
            with tempfile.TemporaryDirectory(prefix="blast-smoke-", dir="/tmp") as t:
                row["probe"] = sandbox_probe(name, row["executable"], Path(t).resolve())
            row["probe_ok"] = row["probe"].get("ran") and row["probe"]["exit"] == 0
        else:
            row["probe_ok"] = False
        bad += not (row["policy_matches_expectation"] and row["probe_ok"])
        rows[name] = row
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        for name, r in rows.items():
            print(f"{name:8} exe={r['executable'].get('real')} policy_accepted={r['explorer']['accepted']}/"
                  f"{r['reviewer']['accepted']} probe_ok={r['probe_ok']} "
                  f"{'' if r['probe_ok'] else r.get('probe', {}).get('stderr', '')}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
