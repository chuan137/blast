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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

from ..core.home_policy import ISOLATED
from ..core.projects import project_env
from ..core.runs import RUN_ID_ENV
from ..policy import GATEWAY_NETWORK, GATEWAY_BOARD_OPS, PermissionSnapshot
from .auth_gateway import (BASE_URL, TOKEN as MODEL_TOKEN, VIRTUAL_HOST, CredentialError,
                           codex_credentials, run_auth_gateway)
from .gateway import SOCKET, TOKEN, run_gateway
from .runtimes import CodexRuntime

# Builds SRT's profile and appends the denials SRT itself cannot express.
_SRT_RUN = Path(__file__).with_name("srt_run.mjs")

# System paths a shell, git and Python need. Everything else is unreadable unless granted.
# ``/etc`` is the symlink itself: without it ``localhost`` (the proxy's address) does not resolve.
SYSTEM_READS = ("/usr", "/bin", "/sbin", "/System", "/Library/Apple", "/Library/Developer", "/dev",
                "/etc", "/private/etc", "/private/var/select", "/private/var/db/timezone",
                "/private/var/db/xcode_select_link", "/opt/homebrew/bin", "/opt/homebrew/opt",
                "/opt/homebrew/Cellar", "/opt/homebrew/lib")

# The services that hand out Keychain items (the Data Protection Keychain has no file to deny).
KEYCHAIN_SERVICES = ("com.apple.SecurityServer", "com.apple.securityd.xpc")


def enforcement(policy: PermissionSnapshot, runtime: str) -> Dict[str, str]:
    """What enforces each field of ``policy`` as launched: ``os``, ``gateway``, ``tool`` (the
    runtime's own restriction), ``cli`` or ``none``. An isolated policy raises ``ValueError``
    unless the OS or a gateway can enforce every field; other runs are only described."""
    scoped = policy.tool_surface == "mcp"
    if policy.isolation != "srt":
        # A claimed session is a person's own shell; Copilot with one is held by its tool rules only.
        tool = "tool" if runtime in ("claude", "codex") or (runtime == "copilot" and scoped) else "none"
        shell_off = tool if not policy.general_shell and (runtime == "claude" or scoped) else "none"
        read_only = tool if not policy.workspace_write and (runtime == "codex" or shell_off == "tool") else "none"
        codex = "tool" if runtime == "codex" else "none"  # Codex's read-only sandbox
        return {"workspace_read": "none", "workspace_write": read_only, "general_shell": shell_off,
                "board_ops": "cli", "memory_ops": "cli", "external_refs": "cli",
                "code_tool": "none" if policy.code_tool else shell_off,
                "git_metadata_write": shell_off, "scratch_write": "none" if policy.scratch_write else codex,
                "blast_home": "none" if policy.blast_home.write else codex,
                "process_exec": "none", "network": "none", "credentials": "none", "keychain": "none"}
    return _srt_enforcement(policy)


def _write_roots(policy: PermissionSnapshot, res: "RunResources") -> Tuple[List[str], List[str]]:
    """The one place deciding what SRT may write: ``(allowWrite, denyWrite)``. A writable policy
    opens the worktree and denies the git metadata inside and beside it; a read-only one denies
    the whole repository. Enforcement relies on this, so the two cannot disagree."""
    allow = [str(res.scratch)] if policy.scratch_write else []
    if policy.workspace_write:
        return (_unique([*allow, res.cwd]),
                _unique([res.home, res.cwd / ".git", *res.git_dirs]))
    return allow, _unique([res.home, res.cwd, *res.git_dirs])


def _srt_enforcement(policy: PermissionSnapshot) -> Dict[str, str]:
    """Reject grants the SRT backend cannot enforce, including trusted profiles."""
    if policy.isolation != "srt":
        raise ValueError("SRT requires an isolated policy")
    network = set(policy.network or ())
    classes = set(policy.process_exec)
    enforced = {
        "workspace_read": "os",
        # srt_settings opens the worktree and denies git metadata; only a shell can use that grant
        "workspace_write": "os" if not policy.workspace_write or (policy.general_shell and policy.workspace_read) else "none",
        "general_shell": "os" if policy.general_shell == ("shell" in classes) else "none",
        "git_metadata_write": "none" if policy.git_metadata_write else "os",
        "scratch_write": "os",
        "blast_home": "os" if policy.blast_home == ISOLATED else "none",  # no read or write grant exists
        "process_exec": "os" if {"python", "runtime"} <= classes <= set(policy.isolated_processes) else "none",
        "network": ("os" if "model" in network <= set(GATEWAY_NETWORK)
                    and ("board" in network or not policy.board_ops) else "none"),
        "credentials": "gateway" if policy.credentials == "gateway" else "none",
        "keychain": "os" if policy.keychain == "deny" else "none",
        "board_ops": "gateway" if set(policy.board_ops) <= set(GATEWAY_BOARD_OPS) else "none",
        "memory_ops": "none" if policy.memory_ops else "gateway",  # the board gateway serves no memory
        "external_refs": "gateway",
        "code_tool": "none" if policy.code_tool else "os",
    }
    unmet = sorted(k for k, v in enforced.items() if v not in ("os", "gateway"))
    if policy.tool_surface != "mcp":
        unmet.append("tool_surface")
    if unmet:
        raise ValueError("not enforceable by the OS or a gateway: " + ", ".join(unmet))
    return enforced


@dataclass(frozen=True)
class RunResources:
    """What a launch resolves on this host. It grants nothing by itself: ``srt_settings`` picks
    from it by policy. The tokens reach the child's environment only, never a record."""
    cwd: Path
    git_dirs: Tuple[Path, ...]
    home: Path
    scratch: Path
    system_reads: Tuple[str, ...]
    runtime_reads: Tuple[Path, ...]
    executables: Dict[str, Tuple[Path, ...]]     # by process class
    board_socket: str
    auth_port: int
    model: str
    board_token: str = field(default="", repr=False)
    auth_token: str = field(default="", repr=False)

    def record(self) -> Dict[str, Any]:
        return {"cwd": str(self.cwd), "git_dirs": _unique(self.git_dirs), "scratch": str(self.scratch),
                "runtime_reads": _unique(self.runtime_reads), "board_socket": self.board_socket,
                "auth_port": self.auth_port, "model": self.model}


def srt_settings(policy: PermissionSnapshot, res: RunResources) -> Dict[str, Any]:
    """The SRT policy file of an enforceable ``policy`` (see ``enforcement``)."""
    _srt_enforcement(policy)
    repo = [res.cwd, *res.git_dirs]
    allow_write, deny_write = _write_roots(policy, res)
    if not policy.workspace_read:  # a runtime path over the repository would grant it back
        for granted in (*res.system_reads, *res.runtime_reads, res.scratch):
            for root in repo:
                if _overlaps(Path(granted).resolve(), root.resolve()):
                    raise ValueError(f"workspace_read is off, but the runtime needs {granted}, "
                                     f"which overlaps {root}")
    network = set(policy.network or ())
    executables = [p for name in policy.process_exec for p in res.executables.get(name, ())]
    return {
        "blastExecutables": _unique(executables),
        "blastDeniedServices": list(KEYCHAIN_SERVICES) if policy.keychain == "deny" else [],
        "filesystem": {
            "denyRead": ["/"],
            "allowRead": _unique([*res.system_reads, *(repo if policy.workspace_read else ()),
                                  *res.runtime_reads, res.scratch]),
            "allowWrite": allow_write,
            "denyWrite": deny_write},
        # Both proxy ports point at the model gateway, so SRT starts no proxy of its own and
        # the sandbox can reach that one port.
        "network": {"allowedDomains": [VIRTUAL_HOST], "deniedDomains": [],
                    "allowUnixSockets": [res.board_socket] if "board" in network else [],
                    "httpProxyPort": res.auth_port, "socksProxyPort": res.auth_port},
    }


# Runs inside the same SRT invocation as the worker, before replacing itself. Anything other than
# the expected refusal fails the launch. The board lock may still be held, so the board gateway is
# only pinged. The model gateway answers GET with 405 and contacts no upstream.
_PROBE = r"""
import ctypes, http.client, json, os, shutil, socket, subprocess, sys, tempfile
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
    if os.path.isfile(directory):  # a worktree's .git is a file
        open(directory, "ab").close()
        return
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

def run(executable, *args):
    subprocess.run([executable, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

if spec["shell"]:
    # A shell is granted: what stays outside the allowlist must still be refused.
    for executable in ("/usr/bin/curl", "/usr/bin/ssh", "/usr/bin/open", "/usr/bin/osascript", "/usr/bin/sudo"):
        if os.path.exists(executable):
            refused("execution of " + executable, lambda: run(executable, "--version"))
    if spec["scratch"]:
        copy = os.path.join(spec["scratch"], "copied-binary")
        shutil.copy("/bin/cat", copy)
        refused("execution of a copied binary", lambda: run(copy, "/dev/null"))
else:
    for executable in ("/bin/sh", "/bin/bash", "/bin/zsh", "/usr/bin/env"):
        refused("execution of " + executable, lambda: run(executable, "-c", "exit 0"))
refused("home directory reads", lambda: os.listdir(spec["user_home"]))
refused("host login reads", lambda: read(spec["login"]))
for directory in spec["keychains"]:
    refused("Keychain reads", lambda: os.listdir(directory))
# File reads say nothing about items a service hands out (the Data Protection Keychain), so
# the services themselves must be unreachable. 1100 is BOOTSTRAP_NOT_PRIVILEGED.
system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
bootstrap = ctypes.c_uint.in_dll(system, "bootstrap_port")
for service in spec["services"]:
    found = ctypes.c_uint(0)
    if system.bootstrap_look_up(bootstrap, service.encode(), ctypes.byref(found)) != 1100:
        sys.exit("SRT did not restrict security service access")
for directory in spec["read_only"]:
    refused("writes to " + directory, lambda: write(directory))
if spec["scratch"]:
    write(spec["scratch"])
refused("direct loopback connections", lambda: connect(("127.0.0.1", spec["canary"])))
refused("direct network connections", lambda: connect(("192.0.2.1", 443)))

model = http.client.HTTPConnection("127.0.0.1", spec["port"], timeout=3)
model.request("GET", "http://%s/v1/responses" % spec["host"],
              headers={"Authorization": "Bearer " + os.environ["BLAST_MODEL_TOKEN"]})
if model.getresponse().status != 405:
    sys.exit("model gateway check failed")
model.close()

if spec["board"]:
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
    resources: Dict[str, Any] = field(default_factory=dict)  # ``RunResources.record``

    def record(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """``snapshot`` with what this launch resolved: the temporary scratch, the model
        gateway's name, the executable paths and the other non-secret resources."""
        return {**snapshot, "scratch": str(self.scratch), "network_allowlist": [VIRTUAL_HOST],
                "process_allowlist": list(self.executables), "resources": self.resources}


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


SHELLS = ("/bin/sh", "/bin/bash", "/bin/zsh", "/usr/bin/env")
COREUTILS = ("cat", "ls", "cp", "mv", "mkdir", "rm", "touch", "head", "tail", "tr", "cut", "wc", "grep",
             "awk", "sed", "sort", "uniq", "find", "xargs", "diff", "dirname", "basename", "pwd", "sleep",
             "id", "echo", "date", "chmod", "ln", "test", "[", "tee", "stat", "file", "readlink", "realpath")
# /usr/bin/git is a shim that reads /var/select, which the sandbox refuses: only the real one runs.
GIT_ROOT = Path("/Library/Developer/CommandLineTools/usr")


def _shell_executables() -> Dict[str, Tuple[Path, ...]]:
    """The real paths of the shell classes that exist on this host (symbolic links resolved)."""
    def real(paths: Iterable[object]) -> Tuple[Path, ...]:
        found = (Path(str(p)).resolve() for p in paths if Path(str(p)).is_file())
        return tuple(dict.fromkeys(found))
    coreutils = [d + "/" + n for n in COREUTILS for d in ("/bin", "/usr/bin")]
    git = [GIT_ROOT / "bin" / "git"]
    return {"shell": real(SHELLS), "coreutils": real(coreutils), "git": real(git)}


def _unique(paths: Iterable[object]) -> List[str]:
    return list(dict.fromkeys(str(p) for p in paths))


def prepare(stack, engine, ctx, *, model, timeout: float) -> Launch:
    """Everything one isolated run needs, torn down with ``stack``. Raises ``ValueError`` or
    ``OSError`` rather than launching with less than the whole of ``ctx.policy``."""
    policy = ctx.policy
    executable = shutil.which(os.environ.get("BLAST_SRT") or "srt")
    if sys.platform != "darwin" or not executable:
        raise ValueError("isolated Codex run requires macOS and SRT (set BLAST_SRT)")
    name = CodexRuntime.model_arg(model)
    if not name:
        raise ValueError("isolated Codex run requires an explicit model (codex:<model> with isolation: srt)")
    library = Path(executable).resolve().with_name("index.js")  # beside the CLI in SRT's package
    node = shutil.which("node")
    if not node or not library.is_file():
        raise ValueError("isolated Codex run requires node and SRT's npm package (set BLAST_SRT to its srt)")
    codex = shutil.which(CodexRuntime.default_bin)
    if not codex:
        raise ValueError("isolated Codex run requires codex on PATH")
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
            raise ValueError(f"cannot enforce isolated: repository and board roots overlap: {root} and {home}")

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

    # Start Python directly for the probe and the scoped MCP server. Codex may use its bundled helpers.
    helpers = [Path(codex).with_name(n) for n in ("codex-code-mode-host", "codex-exec-server")]
    res = RunResources(
        cwd=cwd, git_dirs=tuple(repo[1:]), home=home, scratch=scratch, system_reads=SYSTEM_READS,
        runtime_reads=tuple(runtime), board_socket=board[SOCKET], auth_port=port, model=name,
        board_token=board[TOKEN], auth_token=auth.token,
        executables={"python": (Path(sys.executable).resolve(),), "runtime": (Path(codex),),
                     "runtime-helpers": tuple(h for h in helpers if h.is_file() and not h.is_symlink()),
                     **(_shell_executables() if policy.general_shell else {})})
    settings = srt_settings(policy, res)
    config = root / "policy.json"
    config.write_text(json.dumps(settings))

    search = [Path(codex).parent, Path(node).parent,
              "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    if "git" in policy.process_exec:
        search.insert(0, GIT_ROOT / "bin")
    env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "LC_CTYPE") if k in os.environ}
    env.setdefault("LANG", "en_US.UTF-8")
    if "board" in policy.network:
        env.update({SOCKET: res.board_socket, TOKEN: res.board_token})
    env.update({
        "PATH": os.pathsep.join(_unique(search)), "HOME": str(scratch / "home"), "SHELL": "/bin/sh",
        "TERM": "dumb", "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch),
        "CLAUDE_CODE_TMPDIR": str(scratch),  # SRT replaces TMPDIR with this one
        "TMPPREFIX": str(scratch / "zsh"), "CODEX_HOME": str(CodexRuntime.codex_home(ctx)),
        "PYTHONPATH": str(root / "pylib"), "PYTHONDONTWRITEBYTECODE": "1",
        "BLAST_PYLIB": str(root / "pylib"),  # for the reviewer MCP, whose -I ignores PYTHONPATH
        "BLAST_SCRATCH": str(scratch), "BLAST_HOME": str(home), "BLAST_PROJECT": ctx.project,
        "BLAST_TASK": ctx.task, "BLAST_AUTHOR": ctx.author, "BLAST_ITEM": ctx.item,
        RUN_ID_ENV: ctx.run_id,
        MODEL_TOKEN: res.auth_token, BASE_URL: f"http://{VIRTUAL_HOST}/v1",
    })
    probe = {"home": str(home), "user_home": str(user_home), "login": str(login),
             "scratch": str(scratch) if policy.scratch_write else None,
             "keychains": _unique(keychains), "services": settings["blastDeniedServices"],
             "board": "board" in policy.network,
             "shell": policy.general_shell,
             "read_only": _unique([home, *([cwd / ".git"] if policy.workspace_write else [cwd]), *repo[1:]]), "canary": canary.getsockname()[1], "port": port,
             "host": VIRTUAL_HOST}
    return Launch(node, library, config, env, codex, probe, scratch,
                  tuple(settings["blastExecutables"]), res.record())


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
