"""macOS Reviewer launcher. The policy and both gateways stay outside the writable scratch.

The child gets an environment built from nothing, an empty CODEX_HOME and a filesystem where
everything is unreadable except what it is granted. Its only ways out are the run's board socket
and the run's model gateway; the host login never enters the sandbox. A probe inside the same SRT
invocation checks those limits before it becomes the worker."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

from ..core.projects import project_env
from ..core.runs import RUN_ID_ENV
from .auth_gateway import (BASE_URL, TOKEN as MODEL_TOKEN, VIRTUAL_HOST, CredentialError,
                           codex_credentials, run_auth_gateway)
from .gateway import SOCKET, run_gateway
from .runtimes import CodexRuntime

# Builds SRT's profile and appends the denials SRT itself cannot express.
_SRT_RUN = Path(__file__).with_name("srt_run.mjs")

# System paths a shell, git and Python need. Everything else is unreadable unless granted.
# ``/etc`` is the symlink itself: without it ``localhost`` (the proxy's address) does not resolve.
SYSTEM_READS = ("/usr", "/bin", "/sbin", "/System", "/Library/Apple", "/Library/Developer", "/dev",
                "/etc", "/private/etc", "/private/var/select", "/private/var/db/timezone",
                "/private/var/db/xcode_select_link", "/opt/homebrew/bin", "/opt/homebrew/opt",
                "/opt/homebrew/Cellar", "/opt/homebrew/lib")

# Runs inside the same SRT invocation as the worker, before replacing itself. Anything other than
# the expected refusal fails the launch. The board lock may still be held, so the board gateway is
# only pinged. The model gateway answers GET with 405 and contacts no upstream.
_PROBE = r"""
import ctypes, http.client, json, os, socket, subprocess, sys, tempfile
spec, *cmd = sys.argv[1:]
spec = json.loads(spec)

def refused(what, action):
    try:
        action()
    except PermissionError:
        return
    sys.exit("SRT did not restrict " + what)

def read(path):
    with open(path, "rb"):
        pass

def write(directory):
    with tempfile.TemporaryFile(dir=directory):
        pass

def connect(address):
    with socket.socket() as client:
        client.settimeout(2)
        try:
            client.connect(address)
        except PermissionError:
            raise
        except OSError:
            pass

refused("BLAST_HOME reads", lambda: os.listdir(spec["home"]))
for executable in ("/bin/sh", "/bin/bash", "/bin/zsh", "/usr/bin/env"):
    refused("execution of " + executable, lambda: subprocess.run([executable, "-c", "exit 0"],
                                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
refused("home directory reads", lambda: os.listdir(spec["user_home"]))
refused("host login reads", lambda: read(spec["login"]))
for directory in spec["keychains"]:
    refused("Keychain reads", lambda: os.listdir(directory))
# File reads say nothing about items a service hands out (the Data Protection Keychain), so
# the services themselves must be unreachable. 1100 is BOOTSTRAP_NOT_PRIVILEGED.
system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
bootstrap = ctypes.c_uint.in_dll(system, "bootstrap_port")
for service in (b"com.apple.SecurityServer", b"com.apple.securityd.xpc"):
    found = ctypes.c_uint(0)
    if system.bootstrap_look_up(bootstrap, service, ctypes.byref(found)) != 1100:
        sys.exit("SRT did not restrict security service access")
for directory in spec["read_only"]:
    refused("writes to " + directory, lambda: write(directory))
write(spec["scratch"])
refused("direct loopback connections", lambda: connect(("127.0.0.1", spec["canary"])))
refused("direct network connections", lambda: connect(("192.0.2.1", 443)))

model = http.client.HTTPConnection("127.0.0.1", spec["port"], timeout=3)
model.request("GET", "http://%s/v1/responses" % spec["host"],
              headers={"Authorization": "Bearer " + os.environ["BLAST_MODEL_TOKEN"]})
if model.getresponse().status != 405:
    sys.exit("model gateway check failed")
model.close()

with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(3)
    client.connect(os.environ["BLAST_GATEWAY_SOCKET"])
    client.sendall(json.dumps({"op": "ping", "token": os.environ["BLAST_GATEWAY_TOKEN"]}).encode() + b"\n")
    with client.makefile("rb") as stream:
        if json.loads(stream.readline(256)) != {"result": "pong"}:
            sys.exit("gateway authentication failed")
os.execv(cmd[0], cmd)
"""


@dataclass
class Launch:
    node: str                   # runs ``srt_run.mjs``
    library: Path               # SRT's JavaScript entry point
    config: Path                # its policy, outside everything the child can write
    env: Dict[str, str]         # the child's whole environment
    codex: str                  # the worker's resolved executable
    probe: Dict[str, Any]
    scratch: Path
    executables: Tuple[str, ...] = ()

    def record(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """``snapshot`` with what this launch actually enforces: the temporary scratch is the
        only writable place and the model gateway the only destination."""
        return {**snapshot, "scratch": str(self.scratch), "network_allowlist": [VIRTUAL_HOST],
                "process_allowlist": list(self.executables)}


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _git_dirs(cwd: Path) -> List[Path]:
    """The git directories of ``cwd``: a worktree keeps them outside itself."""
    result = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute",
                             "--git-dir", "--git-common-dir"], capture_output=True, text=True, timeout=30)
    return [Path(line).resolve() for line in result.stdout.splitlines()] if result.returncode == 0 else []


def _codex_reads(binary: Path) -> Path:
    """The install directory of a release or npm package layout, else the binary's own directory."""
    package = binary.parent.parent
    if binary.parent.name == "bin" and (package.parent.name == "releases" or (package / "package.json").is_file()):
        return package
    return binary.parent


def _unique(paths: Iterable[object]) -> List[str]:
    return list(dict.fromkeys(str(p) for p in paths))


def prepare(stack, engine, ctx, *, model, timeout: float) -> Launch:
    """Everything one isolated run needs, torn down with ``stack``. Raises ``ValueError`` or
    ``OSError`` rather than launching with less than the whole policy."""
    executable = shutil.which(os.environ.get("BLAST_SRT") or "srt")
    if sys.platform != "darwin" or not executable:
        raise ValueError("isolated Codex Reviewer requires macOS and SRT (set BLAST_SRT)")
    name = CodexRuntime.model_arg(model)
    if not name:
        raise ValueError("isolated Codex Reviewer requires an explicit model (codex-srt:<model>)")
    library = Path(executable).resolve().with_name("index.js")  # beside the CLI in SRT's package
    node = shutil.which("node")
    if not node or not library.is_file():
        raise ValueError("isolated Codex Reviewer requires node and SRT's npm package (set BLAST_SRT to its srt)")
    codex = shutil.which(CodexRuntime.default_bin)
    if not codex:
        raise ValueError("isolated Codex Reviewer requires codex on PATH")
    codex = str(Path(codex).resolve())

    home = Path(ctx.home).resolve()
    cwd = Path(ctx.cwd).resolve()
    user_home = Path.home().resolve()
    codex_dir = (project_env(home, ctx.project).get("CODEX_HOME") or os.environ.get("CODEX_HOME")
                 or user_home / ".codex")
    login = (Path(codex_dir).expanduser() / "auth.json").resolve()
    keychains = [user_home / "Library" / "Keychains", Path("/Library/Keychains")]
    repo = [cwd, *_git_dirs(cwd)]
    for root in repo:
        if _overlaps(root, home):
            raise ValueError(f"repository and board roots overlap: {root} and {home}")

    credentials = codex_credentials(login)
    try:
        credentials()  # fail now, not at the first model request
    except CredentialError as exc:
        raise ValueError(str(exc)) from None

    root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="blast-review-", dir="/tmp"))).resolve()
    scratch = root / "scratch"
    package = Path(__file__).resolve().parents[1]
    for directory in (scratch, scratch / "home", root / "pylib"):
        directory.mkdir(mode=0o700)
    # Only the blast package is importable, not whatever else sits beside a source checkout.
    (root / "pylib" / "blast").symlink_to(package)

    runtime = [Path(p).resolve() for p in (sys.prefix, sys.base_prefix, package, _codex_reads(Path(codex)))]
    runtime += [Path(p).resolve() for p in sys.path if Path(p).name in ("site-packages", "dist-packages")]
    runtime += [root / "pylib"]
    granted = [*repo, *runtime, scratch]
    for path in granted:
        # A grant holding any of these would hand it to the child, whatever the deny list says.
        for protected in (home, login, user_home, *keychains):
            if protected.is_relative_to(path):
                raise ValueError(f"sandbox read grant {path} would expose {protected}")

    ctx.scratch = scratch
    CodexRuntime.write_home(ctx)

    board = stack.enter_context(run_gateway(engine, ctx.task, ctx.run_id))
    auth = stack.enter_context(run_auth_gateway(ctx.run_id, credentials, models=[name], ttl=timeout + 60))
    canary = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
    port = auth.server_address[1]

    config = root / "policy.json"
    # Start Python directly for the probe and reviewer MCP. Codex may use its bundled helpers.
    executables = [Path(sys.executable).resolve(), Path(codex)]
    for name in ("codex-code-mode-host", "codex-exec-server"):
        helper = Path(codex).with_name(name)
        if helper.is_file() and not helper.is_symlink():
            executables.append(helper)
    allowed = tuple(_unique(executables))
    config.write_text(json.dumps({
        "blastExecutables": allowed,
        "filesystem": {"denyRead": ["/"],
                       "allowRead": _unique([*SYSTEM_READS, *granted]),
                       "allowWrite": [str(scratch)],
                       "denyWrite": _unique([home, *repo])},
        # Both proxy ports point at the model gateway, so SRT starts no proxy of its own and
        # the sandbox can reach that one port.
        "network": {"allowedDomains": [VIRTUAL_HOST], "deniedDomains": [],
                    "allowUnixSockets": [board[SOCKET]], "httpProxyPort": port, "socksProxyPort": port},
    }))

    search = [Path(codex).parent, Path(node).parent,
              "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "LC_CTYPE") if k in os.environ}
    env.setdefault("LANG", "en_US.UTF-8")
    env.update(board)
    env.update({
        "PATH": os.pathsep.join(_unique(search)), "HOME": str(scratch / "home"), "SHELL": "/bin/sh",
        "TERM": "dumb", "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch),
        "CLAUDE_CODE_TMPDIR": str(scratch),  # SRT replaces TMPDIR with this one
        "TMPPREFIX": str(scratch / "zsh"), "CODEX_HOME": str(CodexRuntime.codex_home(ctx)),
        "PYTHONPATH": str(root / "pylib"), "PYTHONDONTWRITEBYTECODE": "1",
        "BLAST_SCRATCH": str(scratch), "BLAST_HOME": str(home), "BLAST_PROJECT": ctx.project,
        "BLAST_TASK": ctx.task, "BLAST_AUTHOR": ctx.author, "BLAST_ITEM": ctx.item,
        RUN_ID_ENV: ctx.run_id,
        MODEL_TOKEN: auth.token, BASE_URL: f"http://{VIRTUAL_HOST}/v1",
    })
    probe = {"home": str(home), "user_home": str(user_home), "login": str(login), "scratch": str(scratch),
             "keychains": _unique(keychains),
             "read_only": _unique([home, cwd]), "canary": canary.getsockname()[1], "port": port,
             "host": VIRTUAL_HOST}
    return Launch(node, library, config, env, codex, probe, scratch, allowed)


def wrap(ctx, launch: Launch, cmd: List[str]) -> Tuple[List[str], Dict[str, str]]:
    """The SRT command and environment running ``cmd``, a fresh ``codex exec``."""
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
    provider = {"name": "blast", "base_url": launch.env[BASE_URL], "wire_api": "responses",
                "env_key": MODEL_TOKEN}
    overrides = ['model_provider="blast"', "model_providers.blast.requires_openai_auth=false",
                 *(f"model_providers.blast.{k}={json.dumps(v)}" for k, v in provider.items())]
    cmd[0:2] = [launch.codex, "exec", *(a for o in overrides for a in ("-c", o))]
    probe = [sys.executable, "-I", "-S", "-c", _PROBE, json.dumps(launch.probe)]
    return ([launch.node, str(_SRT_RUN), str(launch.library), str(launch.config), shlex.join(probe + cmd)],
            dict(launch.env))
