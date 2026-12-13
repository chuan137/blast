"""macOS Reviewer launcher. Keep policy and gateway outside the writable scratch."""
import json
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

from .gateway import SOCKET, run_gateway

CODEX_DOMAINS = ("api.openai.com", "chatgpt.com", "auth.openai.com")

# Runs inside the same SRT invocation as the worker, before replacing itself.
# The board lock may still be held, so only check gateway authentication here.
_PROBE = r"""
import json, os, socket, sys, tempfile
home, scratch, cwd, *cmd = sys.argv[1:]
try:
    os.listdir(home)
except PermissionError:
    pass
else:
    sys.exit("SRT did not restrict BLAST_HOME reads")
for directory in (home, cwd):
    try:
        with tempfile.TemporaryFile(dir=directory):
            pass
    except PermissionError:
        continue
    sys.exit("SRT did not restrict writes to " + directory)
with tempfile.TemporaryFile(dir=scratch):
    pass
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(3)
    client.connect(os.environ["BLAST_GATEWAY_SOCKET"])
    client.sendall(json.dumps({"op": "ping", "token": os.environ["BLAST_GATEWAY_TOKEN"]}).encode() + b"\n")
    with client.makefile("rb") as stream:
        if json.loads(stream.readline(256)) != {"result": "pong"}:
            sys.exit("gateway authentication failed")
os.execvp(cmd[0], cmd)
"""


def prepare(stack, engine, ctx, access):
    executable = shutil.which(os.environ.get("BLAST_SRT") or "srt")
    if sys.platform != "darwin" or not executable:
        raise ValueError("isolated Codex Reviewer requires macOS and SRT (set BLAST_SRT)")
    root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="blast-review-", dir="/tmp"))).resolve()
    scratch = root / "scratch"
    scratch.mkdir(mode=0o700)
    gateway = stack.enter_context(run_gateway(engine, ctx.task, ctx.run_id))
    home = Path(ctx.home).resolve()
    reads = []
    for relative in access.read:
        if relative in access.write:
            continue
        path = home / relative
        if path.resolve() != path:
            raise ValueError("symlink in sandbox read grant")
        reads.append(str(path))
    config = root / "policy.json"
    config.write_text(json.dumps({
        "filesystem": {"denyRead": [str(home)], "allowRead": reads,
                       "allowWrite": [str(scratch)], "denyWrite": [str(home), str(Path(ctx.cwd).resolve())]},
        "network": {"allowedDomains": CODEX_DOMAINS, "deniedDomains": [],
                    "allowUnixSockets": [gateway[SOCKET]]},
    }))
    ctx.scratch = scratch
    return executable, config, gateway


def wrap(ctx, launch, cmd, env):
    executable, config, gateway = launch
    scratch = str(ctx.scratch)
    for key in list(env):
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            del env[key]
    env.update(gateway, BLAST_SCRATCH=scratch, TMPDIR=scratch, TMP=scratch, TEMP=scratch,
               PYTHONDONTWRITEBYTECODE="1")
    # Only the outer Seatbelt profile can run on macOS. Never emit this
    # override in the standalone runtime command.
    cmd = list(cmd)
    if (not cmd or not Path(cmd[0]).name.startswith("codex") or cmd[1:2] != ["exec"]
            or cmd[2:3] == ["resume"] or cmd.count("-s") != 1):
        raise ValueError("unexpected Codex exec command")
    index = cmd.index("-s") + 1
    if cmd[index:index + 1] != ["workspace-write"]:
        raise ValueError("unexpected Codex sandbox mode")
    cmd[index] = "danger-full-access"
    probe = [sys.executable, "-I", "-S", "-c", _PROBE, str(Path(ctx.home).resolve()), scratch, ctx.cwd]
    return [executable, "-s", str(config), "-c", shlex.join(probe + cmd)]
