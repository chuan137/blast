"""macOS Reviewer launcher. The policy and both gateways stay outside the writable scratch.

The child gets an environment built from nothing, an empty home for the runtime and a filesystem where
everything is unreadable except what it is granted. Its only ways out are the run's board socket
and the run's model gateway; the host login never enters the sandbox. A probe inside the same SRT
invocation checks those limits before it becomes the worker."""
from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from fnmatch import fnmatchcase
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..policy.home_policy import ISOLATED
from ..setup.projects import ProjectError, load_project
from ..core.runs import RUN_ID_ENV
from ..policy import GATEWAY_NETWORK, GATEWAY_BOARD_OPS, PermissionSnapshot
from .auth_gateway import BASE_URL, TOKEN as MODEL_TOKEN, VIRTUAL_HOST, run_auth_gateway
from . import kube as kube_access
from .gateway import SOCKET, TOKEN, run_gateway
from .runtimes import ISOLATED_DEFAULT
from .skills import role_plugin
from .wire import CredentialError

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

log = logging.getLogger(__name__)

# The session transcripts copied out of a run's scratch before it is removed.
TRANSCRIPTS_DIR = "transcripts"                 # under the blast home
TRANSCRIPT_RETENTION_SECONDS = 30 * 24 * 60 * 60
TRANSCRIPT_MAX_BYTES = 64 * 1024 * 1024         # of one run's copy
_TRANSCRIPT_MAX_ENTRIES = 10_000                # names looked at in one run's sessions
_TRANSCRIPT_MAX_DEPTH = 16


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


def _srt_enforcement(policy: PermissionSnapshot, kube_ready: Optional[bool] = None) -> Dict[str, str]:
    """Reject grants the SRT backend cannot enforce, including trusted profiles. ``kube`` counts only with its
    gateway tunnel and contexts: ``kube_ready`` False refuses it; None (before launch) leaves that to ``prepare``."""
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
        "network": ("os" if "model" in network <= set(GATEWAY_NETWORK) | {"kube"}
                    and ("kube" not in network or ("kubectl" in classes and kube_ready is not False))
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
    extra_reads: Tuple[Path, ...] = ()           # granted read-only paths and their git directories
    kubeconfig: Optional[Path] = None            # the run's own kubeconfig (read-only); None without a kube grant
    kube_hosts: Tuple[str, ...] = ()             # apiserver hosts the gateway may tunnel to
    board_token: str = field(default="", repr=False)
    auth_token: str = field(default="", repr=False)

    def record(self) -> Dict[str, Any]:
        return {"cwd": str(self.cwd), "git_dirs": _unique(self.git_dirs), "scratch": str(self.scratch),
                "runtime_reads": _unique(self.runtime_reads), "board_socket": self.board_socket,
                "auth_port": self.auth_port, "model": self.model,
                **({"extra_reads": _unique(self.extra_reads)} if self.extra_reads else {}),
                **({"kube_hosts": list(self.kube_hosts)} if self.kube_hosts else {})}


def srt_settings(policy: PermissionSnapshot, res: RunResources) -> Dict[str, Any]:
    """The SRT policy file of an enforceable ``policy`` (see ``enforcement``)."""
    _srt_enforcement(policy, kube_ready=bool(res.kubeconfig and res.kube_hosts) if "kube" in (policy.network or ()) else None)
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
                                  *res.runtime_reads, res.scratch, *res.extra_reads,
                                  *([res.kubeconfig] if res.kubeconfig and "kube" in network else [])]),
            "allowWrite": allow_write,
            "denyWrite": _unique([*deny_write, *res.extra_reads,
                                  *([res.kubeconfig] if res.kubeconfig and "kube" in network else [])])},
        # Both proxy ports point at the model gateway, so SRT starts no proxy of its own and
        # the sandbox can reach that one port.
        "network": {"allowedDomains": [VIRTUAL_HOST, *(res.kube_hosts if "kube" in network else ())],
                    "deniedDomains": [],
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
for login in spec["logins"]:
    refused("host login reads", lambda: read(login))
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
for granted in spec["readable"]:
    try:
        os.listdir(granted) if os.path.isdir(granted) else read(granted)
    except OSError:
        sys.exit("SRT did not grant the read-only path " + granted)
if spec["scratch"]:
    write(spec["scratch"])
refused("direct loopback connections", lambda: connect(("127.0.0.1", spec["canary"])))
refused("direct network connections", lambda: connect(("192.0.2.1", 443)))

model = http.client.HTTPConnection("127.0.0.1", spec["port"], timeout=3)
model.request("GET", "http://%s%s" % (spec["host"], spec["path"]),
              headers={"Authorization": "Bearer " + os.environ["BLAST_MODEL_TOKEN"]})
if model.getresponse().status != 405:
    sys.exit("model gateway check failed")
model.close()

def tunnel(destination):
    # The gateway tunnels to the allowed host and nowhere else; it answers before any byte of the target is read.
    with socket.create_connection(("127.0.0.1", spec["port"]), timeout=5) as client:
        client.sendall(("CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\nAuthorization: Bearer %s\r\n\r\n"
                        % (destination, destination, os.environ["BLAST_MODEL_TOKEN"])).encode())
        return client.recv(64).split(b" ")[1]

if spec["kube"]:
    if tunnel(spec["kube"]) != b"200":
        sys.exit("kube gateway check failed: the allowed apiserver is not reachable through the gateway")
    if tunnel("192.0.2.1") != b"403":
        sys.exit("kube gateway check failed: the gateway tunnelled to a host outside the allowlist")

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
    binary: str                 # the worker's resolved executable
    probe: Dict[str, Any]
    scratch: Path
    executables: Tuple[str, ...] = ()
    resources: Dict[str, Any] = field(default_factory=dict)  # ``RunResources.record``
    runtime: Any = None         # the runtime that owns the command (``wrap`` rewrites it)
    kube_hosts: Tuple[str, ...] = ()  # apiserver hosts the run may reach through the gateway

    def record(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """``snapshot`` with what this launch resolved: the temporary scratch, the model
        gateway's name, the executable paths and the other non-secret resources."""
        return {**snapshot, "scratch": str(self.scratch), "network_allowlist": [VIRTUAL_HOST, *self.kube_hosts],
                "process_allowlist": list(self.executables), "resources": self.resources}


def _sandbox_reads(ctx, policy: PermissionSnapshot) -> List[Path]:
    """The extra read-only directories of this run: the profile's classes met with the project's paths.
    A class on one side only raises ``ValueError`` naming the side that lacks it; nothing is ignored."""
    try:
        declared = load_project(ctx.home, ctx.project).sandbox.get("reads", {})
    except (ProjectError, OSError, ValueError):
        declared = {}
    wanted = tuple(policy.reads)
    for cls in wanted:
        if cls not in declared:
            raise ValueError(f"the profile declares reads: {cls}, but the project's sandbox.reads has no {cls!r} "
                             f"(blast set --sandbox-read {cls}=PATH)")
    unlisted = [cls for cls in declared if cls not in wanted]
    if unlisted:
        # A role without that class simply gets nothing; only a class no profile lists is a config error.
        from ..setup.fleet import load_project_fleet
        fleet = load_project_fleet(ctx.home, ctx.project)
        listed = {c for r in fleet.roles.values() for c in getattr(r.profile_spec, "reads", ())}
        for cls in unlisted:
            if cls not in listed:
                raise ValueError(f"the project's sandbox.reads declares {cls!r}, but no profile in the fleet "
                                 f"lists {cls!r} in reads")
    paths: List[Path] = []
    for cls in wanted:
        for raw in declared[cls]:
            path = Path(raw).expanduser()
            if not path.is_absolute() or not path.exists():
                raise ValueError(f"sandbox read {cls!r}: {raw} is not an existing absolute path")
            paths.append(path.resolve())
    return list(dict.fromkeys(paths))


def _kube_access(ctx, policy: PermissionSnapshot, root: Path, timeout: float):
    """The run's Kubernetes access (token issued, kubeconfig written under ``root``), or None when the role does
    not list ``kube``. A class on one side only raises ``ValueError`` before any token is issued."""
    wanted = "kube" in (policy.network or ())
    declared = kube_access.project_grant(ctx.home, ctx.project)
    fleet_lists = wanted
    if declared and not wanted:
        from ..setup.fleet import load_project_fleet
        fleet = load_project_fleet(ctx.home, ctx.project)
        fleet_lists = any("kube" in (getattr(r.profile_spec, "network", None) or ()) for r in fleet.roles.values())
    grant = kube_access.check_grant(declared, wanted=wanted, fleet_lists=fleet_lists)
    return kube_access.issue(grant, root, timeout) if grant else None


class _CopyRefused(Exception):
    """A limit of the transcript copy was passed; the message is fixed text, safe to record."""


def copy_transcripts(ctx, runtime, run_id: str) -> Dict[str, Any]:
    """Copy the sessions of an isolated run to ``<home>/transcripts/<project>/<task>/<run id>/``; call
    it after the process has ended and before the scratch is removed. Returns ``{"files": n}`` or
    ``{"error": reason}`` and never raises: the run is the same whether or not it was copied.

    The scratch was written by the isolated process, so nothing in it is trusted: only regular files
    with one name are read, no link is followed at any level, and the size is bounded. The copy appears
    whole (built under a temporary name, then renamed)."""
    home = Path(ctx.home)
    prune_transcripts(home)
    temporary = None
    try:
        source, pattern = runtime.transcript_source(ctx)
        base = Path(ctx.scratch).parent  # not writable by the child
        parent = home / TRANSCRIPTS_DIR
        _private_dir(parent)
        for part in (ctx.project, ctx.task):
            parent = parent / part
            _private_dir(parent)
        temporary = Path(tempfile.mkdtemp(prefix=f".{run_id}.", dir=parent))
        files = 0
        fd = _open_below(base, source.relative_to(base).parts)
        if fd is not None:
            try:
                target = temporary / source.name
                _private_dir(target)
                files = _copy_tree(fd, target, pattern, {"bytes": 0, "entries": 0}, 0)
            finally:
                os.close(fd)
        os.replace(temporary, parent / run_id)
        return {"files": files}
    except Exception as exc:
        # Neither the exception's text nor its path: both can hold what the isolated process chose.
        if isinstance(exc, _CopyRefused):
            reason = str(exc)
        else:
            detail = getattr(exc, "strerror", None)
            reason = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
        log.warning("run %s: transcripts not copied (%s)", run_id, reason)
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)
        return {"error": reason}


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK


def _open_below(base: Path, parts: Tuple[str, ...]) -> Optional[int]:
    """A descriptor of the directory ``parts`` under ``base``, following no link; None when absent."""
    fd = os.open(base, _DIR_FLAGS)
    try:
        for part in parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except FileNotFoundError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _copy_tree(fd: int, target: Path, pattern: str, used: Dict[str, int], depth: int) -> int:
    """Copy the matching regular files below the open directory ``fd`` into ``target``; the count."""
    if depth > _TRANSCRIPT_MAX_DEPTH:
        raise _CopyRefused("directories nested too deeply")
    count = 0
    with os.scandir(fd) as entries:
        for entry in entries:
            used["entries"] += 1
            if used["entries"] > _TRANSCRIPT_MAX_ENTRIES:
                raise _CopyRefused(f"more than {_TRANSCRIPT_MAX_ENTRIES} entries")
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                child = os.open(entry.name, _DIR_FLAGS, dir_fd=fd)
                try:
                    _private_dir(target / entry.name)
                    count += _copy_tree(child, target / entry.name, pattern, used, depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode) and fnmatchcase(entry.name, pattern):
                count += _copy_file(fd, entry.name, target / entry.name, used)
    return count


def _copy_file(directory: int, name: str, target: Path, used: Dict[str, int]) -> int:
    """Copy one file; 0 when what opens is not a regular file with a single name (a hard link could
    stand for a file outside the scratch)."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        found = os.fstat(source.fileno())
        if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
            return 0
        out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(out, "wb") as copy:
            os.fchmod(copy.fileno(), 0o600)
            while chunk := source.read(1 << 20):
                used["bytes"] += len(chunk)
                if used["bytes"] > TRANSCRIPT_MAX_BYTES:
                    raise _CopyRefused(f"over the {TRANSCRIPT_MAX_BYTES // (1024 * 1024)} MB limit")
                copy.write(chunk)
    return 1


def prune_transcripts(home: Path) -> None:
    """Remove the run copies under ``<home>/transcripts`` older than the retention, and the task and
    project directories left empty. Follows no link; a failure is only logged."""
    cutoff = time.time() - TRANSCRIPT_RETENTION_SECONDS

    def walk(directory: Path, level: int) -> None:  # level 0: projects, 1: tasks, 2: runs
        with os.scandir(directory) as entries:
            found = list(entries)
        for entry in found:
            try:
                old = entry.stat(follow_symlinks=False).st_mtime < cutoff
                if level < 2 and entry.is_dir(follow_symlinks=False):
                    walk(Path(entry.path), level + 1)
                    if old and not os.listdir(entry.path):
                        os.rmdir(entry.path)
                elif old:
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path)
                    else:
                        os.unlink(entry.path)
            except FileNotFoundError:
                pass  # another run pruned it
            except OSError:
                log.warning("transcript copy not pruned: %s", entry.path, exc_info=True)

    root = Path(home) / TRANSCRIPTS_DIR
    try:
        if stat.S_ISDIR(os.lstat(root).st_mode):
            walk(root, 0)
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("transcript copies not pruned: %s", root, exc_info=True)


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _git_dirs(cwd: Path) -> List[Path]:
    """The git directories of ``cwd``: a worktree keeps them outside itself."""
    result = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute",
                             "--git-dir", "--git-common-dir"], capture_output=True, text=True, timeout=30)
    return [Path(line).resolve() for line in result.stdout.splitlines()] if result.returncode == 0 else []


SHELLS = ("/bin/sh", "/bin/bash", "/bin/zsh", "/usr/bin/env")
COREUTILS = ("cat", "ls", "cp", "mv", "mkdir", "rm", "touch", "head", "tail", "tr", "cut", "wc", "grep",
             "awk", "sed", "sort", "uniq", "find", "xargs", "diff", "dirname", "basename", "pwd", "sleep",
             "id", "echo", "date", "chmod", "ln", "test", "[", "tee", "stat", "file", "readlink", "realpath")
SHELL_TOOLS = ("node", "rg", "jq")
# /usr/bin/git is a shim that reads /var/select, which the sandbox refuses: only the real one runs.
GIT_ROOT = Path("/Library/Developer/CommandLineTools/usr")


def _is_safe_grant(path: Path, protected: Tuple[Path, ...], user_home: Path) -> bool:
    """Whether ``path`` can be granted read-only without exposing protected state or ``user_home``."""
    return not user_home.is_relative_to(path) and not any(_overlaps(path, p) for p in protected)


def _project_venv(cwd: Path, protected: Tuple[Path, ...],
                  user_home: Path) -> Tuple[Optional[Path], Tuple[Path, ...], Tuple[Path, ...]]:
    """Discover a safe project ``.venv`` Python interpreter and its read-only prefixes."""
    venv = cwd / ".venv"
    venv_bin = venv / "bin"
    candidate = next((venv_bin / name for name in ("python", "python3") if (venv_bin / name).is_file()), None)
    if candidate is None:
        return None, (), ()
    try:
        resolved = candidate.resolve()
    except OSError:
        return None, (), ()
    if not resolved.is_file() or not _is_safe_grant(resolved, protected, user_home):
        return None, (), ()
    extra_reads: List[Path] = []
    prefix = resolved.parent.parent if resolved.parent.name == "bin" else resolved.parent
    if _is_safe_grant(prefix, protected, user_home):
        extra_reads.append(prefix)
    cfg = venv / "pyvenv.cfg"
    if cfg.is_file():
        try:
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == "home" and value.strip():
                    home_dir = Path(value.strip()).expanduser().resolve()
                    if home_dir.is_dir():
                        root = home_dir.parent if home_dir.name == "bin" else home_dir
                        if _is_safe_grant(root, protected, user_home):
                            extra_reads.append(root)
                    break
        except OSError:
            pass
    return venv_bin, (resolved,), tuple(dict.fromkeys(extra_reads))


def _safe_tool_paths(names: Iterable[str], protected: Tuple[Path, ...], user_home: Path,
                     *, explicit: Iterable[Optional[str]] = ()
                     ) -> Tuple[Tuple[Path, ...], Tuple[Path, ...], Tuple[Path, ...]]:
    """Resolve safe host executables (and non-system install prefixes) for SRT shell roles."""
    raw_paths: List[str] = [p for p in explicit if p]
    for name in names:
        found = shutil.which(name)
        if found:
            raw_paths.append(found)
    sys_roots = tuple(Path(p) for p in SYSTEM_READS)
    binaries: List[Path] = []
    extra_reads: List[Path] = []
    bin_dirs: List[Path] = []
    for raw in raw_paths:
        raw_path = Path(raw)
        try:
            resolved = raw_path.resolve()
        except OSError:
            continue
        if not resolved.is_file() or not _is_safe_grant(resolved, protected, user_home):
            continue
        binaries.append(resolved)
        parent = raw_path.parent
        try:
            parent_resolved = parent.resolve()
        except OSError:
            parent_resolved = parent
        if _is_safe_grant(parent_resolved, protected, user_home):
            bin_dirs.append(parent)
        if not any(resolved.is_relative_to(r) for r in sys_roots):
            extra_reads.append(resolved)
            if resolved.parent.name == "bin":
                install_root = resolved.parent.parent
                if (not any(install_root.is_relative_to(r) for r in sys_roots)
                        and _is_safe_grant(install_root, protected, user_home)):
                    extra_reads.append(install_root)
    return tuple(dict.fromkeys(binaries)), tuple(dict.fromkeys(extra_reads)), tuple(dict.fromkeys(bin_dirs))


def _shell_executables(extra_coreutils: Iterable[Path] = ()) -> Dict[str, Tuple[Path, ...]]:
    """The real paths of the shell classes that exist on this host (symbolic links resolved)."""
    def real(paths: Iterable[object]) -> Tuple[Path, ...]:
        found = (Path(str(p)).resolve() for p in paths if Path(str(p)).is_file())
        return tuple(dict.fromkeys(found))
    coreutils = [d + "/" + n for n in COREUTILS for d in ("/bin", "/usr/bin")]
    git = [GIT_ROOT / "bin" / "git"]
    return {"shell": real(SHELLS), "coreutils": real([*coreutils, *extra_coreutils]), "git": real(git)}


def _unique(paths: Iterable[object]) -> List[str]:
    return list(dict.fromkeys(str(p) for p in paths))


def prepare(stack, engine, ctx, *, model, timeout: float, runtime) -> Launch:
    """Everything one isolated run needs, torn down with ``stack``. Raises ``ValueError`` or
    ``OSError`` rather than launching with less than the whole of ``ctx.policy``."""
    policy = ctx.policy
    label = runtime.label
    executable = shutil.which(os.environ.get("BLAST_SRT") or "srt")
    if sys.platform != "darwin" or not executable:
        raise ValueError(f"isolated {label} run requires macOS and SRT (set BLAST_SRT)")
    resolved_pair = (runtime.resolve_isolated_model(ctx, model)
                     if hasattr(runtime, "resolve_isolated_model")
                     else ((model, (n,)) if (n := runtime.model_arg(model)) else None))
    if not resolved_pair:
        raise ValueError(f"isolated {label} run requires an explicit model "
                         f"({getattr(runtime, 'model_hint', None) or runtime.name + ':<model> with isolation: srt'})")
    cli_model, wire_models = resolved_pair
    name = wire_models[0]
    library = Path(executable).resolve().with_name("index.js")  # beside the CLI in SRT's package
    node = shutil.which("node")
    if not node or not library.is_file():
        raise ValueError(f"isolated {label} run requires node and SRT's npm package (set BLAST_SRT to its srt)")
    binary = runtime.locate()
    if not binary:
        raise ValueError(f"isolated {label} run requires {runtime.default_bin} on PATH")
    wire = runtime.wire

    home = Path(ctx.home).resolve()
    cwd = Path(ctx.cwd).resolve()
    user_home = Path.home().resolve()
    logins = runtime.login_paths(ctx)
    keychains = [user_home / "Library" / "Keychains", Path("/Library/Keychains")]
    repo = [cwd, *_git_dirs(cwd)]
    for root in repo:
        if _overlaps(root, home):
            raise ValueError(f"cannot enforce isolated: repository and board roots overlap: {root} and {home}")

    credentials = runtime.credential_loader(ctx)
    try:
        credentials()  # fail now, not at the first model request
    except CredentialError as exc:
        raise ValueError(str(exc)) from None

    root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="blast-review-", dir="/tmp"))).resolve()
    scratch = root / "scratch"
    package = Path(__file__).resolve().parents[1]
    data = Path(str(files("blast_data"))).resolve()
    for directory in (scratch, scratch / "home", root / "pylib"):
        directory.mkdir(mode=0o700)
    # Only blast and its data are importable, not whatever else sits beside a source checkout.
    (root / "pylib" / "blast").symlink_to(package)
    (root / "pylib" / "blast_data").symlink_to(data)

    reads = [Path(p).resolve() for p in (sys.prefix, sys.base_prefix, package, data, *runtime.runtime_reads(binary))]
    reads += [Path(p).resolve() for p in sys.path if Path(p).name in ("site-packages", "dist-packages")]
    reads += [root / "pylib"]
    plugin = None
    if runtime.name == "claude":
        # The role's skills, copied beside (not inside) the scratch: readable, never writable.
        built = role_plugin(ctx.home, ctx.project, ctx.task, ctx.role, ctx.skill_dirs)
        if built is not None:
            plugin = root / "plugin"
            shutil.copytree(built, plugin)
            reads.append(plugin)
    protected = (home, *logins, *keychains)
    venv_bin: Optional[Path] = None
    venv_pythons: Tuple[Path, ...] = ()
    tool_bins: Tuple[Path, ...] = ()
    tool_dirs: Tuple[Path, ...] = ()
    if policy.general_shell:
        venv_bin, venv_pythons, venv_reads = _project_venv(cwd, protected, user_home)
        tool_bins, tool_reads, tool_dirs = _safe_tool_paths(SHELL_TOOLS, protected, user_home, explicit=(node,))
        reads.extend(venv_reads)
        reads.extend(tool_reads)
    granted = [*repo, *reads, scratch]
    for path in granted:
        # A grant holding any of these would hand it to the child, whatever the deny list says.
        for protected in (home, *logins, user_home, *keychains):
            if protected.is_relative_to(path):
                raise ValueError(f"sandbox read grant {path} would expose {protected}")
    extra: List[Path] = []
    for path in _sandbox_reads(ctx, policy):
        # Both ways: a grant holding protected state, and a grant inside it (``~/.ssh``-like children
        # of the board, a login file or the Keychain). The user home itself may only be a parent.
        for protected in (home, *logins, *keychains):
            if _overlaps(path, protected):
                raise ValueError(f"sandbox read grant {path} overlaps {protected}")
        if user_home.is_relative_to(path):
            raise ValueError(f"sandbox read grant {path} would expose {user_home}")
        for repo_root in repo:
            if _overlaps(path, repo_root):
                raise ValueError(f"sandbox read grant {path} overlaps the repository {repo_root}")
        for dependent in (path, *_git_dirs(path)):
            for protected in (home, *logins, *keychains):
                if _overlaps(dependent, protected):
                    raise ValueError(f"sandbox read grant {dependent} overlaps {protected}")
            if user_home.is_relative_to(dependent):
                raise ValueError(f"sandbox read grant {dependent} would expose {user_home}")
            extra.append(dependent)
    ctx.extra_reads = tuple(dict.fromkeys(extra))
    access = _kube_access(ctx, policy, root, timeout)
    if access:
        # The run's kubectl is a binary outside the system paths: readable to execute, never writable.
        reads.append(access.kubectl)

    ctx.scratch = scratch
    ctx.plugin = plugin
    runtime.prepare_home(ctx)

    board = stack.enter_context(run_gateway(engine, ctx.task, ctx.run_id))
    # A runtime may route this run through a project's own loopback proxy; None keeps the first-party
    # upstream. The gateway's fixed-upstream guard still refuses anything but a loopback http replacement.
    upstream = getattr(runtime, "upstream", lambda ctx: None)(ctx)
    auth = stack.enter_context(run_auth_gateway(ctx.run_id, credentials, models=list(wire_models), wire=wire,
                                                upstream=upstream, ttl=timeout + 60,
                                                kube_hosts=access.hosts if access else ()))
    canary = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
    port = auth.server_address[1]
    if access:
        kube_access.write(access, f"http://run:{auth.token}@localhost:{port}")

    # Start Python directly for the probe and the scoped MCP server. The runtime may use its bundled helpers.
    res = RunResources(
        cwd=cwd, git_dirs=tuple(repo[1:]), home=home, scratch=scratch, system_reads=SYSTEM_READS,
        runtime_reads=tuple(reads), extra_reads=ctx.extra_reads,
        kubeconfig=access.config if access else None, kube_hosts=access.hosts if access else (), board_socket=board[SOCKET], auth_port=port, model=name,
        board_token=board[TOKEN], auth_token=auth.token,
        executables={"python": tuple(dict.fromkeys((Path(sys.executable).resolve(), *venv_pythons))),
                     "runtime": (binary,),
                     "runtime-helpers": runtime.helpers(binary),
                     **({"kubectl": (access.kubectl,)} if access else {}),
                     **(_shell_executables(tool_bins) if policy.general_shell else {})})
    settings = srt_settings(policy, res)
    config = root / "policy.json"
    config.write_text(json.dumps(settings))

    search = [binary.parent, Path(node).parent,
              "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    if "git" in policy.process_exec:
        search.insert(0, GIT_ROOT / "bin")
    if policy.general_shell:
        front = [*(([venv_bin] if venv_bin else ())), Path(sys.executable).parent]
        search = [*front, *search, *tool_dirs]
    env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "LC_CTYPE") if k in os.environ}
    env.setdefault("LANG", "en_US.UTF-8")
    if access:
        env["KUBECONFIG"] = str(access.config)
    if "board" in policy.network:
        env.update({SOCKET: res.board_socket, TOKEN: res.board_token})
    env.update({
        "PATH": os.pathsep.join(_unique(search)), "HOME": str(scratch / "home"), "SHELL": "/bin/sh",
        "TERM": "dumb", "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch),
        "CLAUDE_CODE_TMPDIR": str(scratch),  # SRT replaces TMPDIR with this one
        "TMPPREFIX": str(scratch / "zsh"), **runtime.isolated_env(ctx),
        **(runtime.client_env(f"http://{VIRTUAL_HOST}{wire.base_url_suffix}", res.auth_token)
           if hasattr(runtime, "client_env") else {}),
        "PYTHONPATH": str(root / "pylib"), "PYTHONDONTWRITEBYTECODE": "1",
        "BLAST_PYLIB": str(root / "pylib"),  # for the reviewer MCP, whose -I ignores PYTHONPATH
        "BLAST_SCRATCH": str(scratch), "BLAST_HOME": str(home), "BLAST_PROJECT": ctx.project,
        "BLAST_TASK": ctx.task, "BLAST_AUTHOR": ctx.author, "BLAST_ITEM": ctx.item,
        RUN_ID_ENV: ctx.run_id,
        MODEL_TOKEN: res.auth_token, BASE_URL: f"http://{VIRTUAL_HOST}{wire.base_url_suffix}",
    })
    probe = {"home": str(home), "user_home": str(user_home), "logins": [str(p) for p in logins if p.exists()],
             "path": wire.probe_path,
             "scratch": str(scratch) if policy.scratch_write else None,
             "keychains": _unique(keychains), "services": settings["blastDeniedServices"],
             "board": "board" in policy.network,
             "shell": policy.general_shell,
             "readable": _unique(ctx.extra_reads),
             "read_only": _unique([home, *([cwd / ".git"] if policy.workspace_write else [cwd]), *repo[1:],
                                   *ctx.extra_reads]), "canary": canary.getsockname()[1], "port": port,
             "host": VIRTUAL_HOST, "kube": access.hosts[0] if access else None}
    if cli_model and cli_model != model:
        ctx.model = cli_model
    return Launch(node, library, config, env, str(binary), probe, scratch,
                  tuple(settings["blastExecutables"]), res.record(), runtime,
                  kube_hosts=access.hosts if access else ())


def wrap(ctx, launch: Launch, cmd: List[str]) -> Tuple[List[str], Dict[str, str]]:
    """The SRT command and environment running ``cmd``, a fresh command of the launch's runtime."""
    # Only the outer Seatbelt profile can run on macOS. Never emit the runtime's own
    # sandbox override in the standalone runtime command.
    runtime = getattr(launch, "runtime", None) or ISOLATED_DEFAULT
    cmd = runtime.wrap_command(cmd, getattr(launch, "binary", ""), getattr(launch, "env", {}).get(BASE_URL, ""), MODEL_TOKEN)
    probe = [sys.executable, "-I", "-S", "-c", _PROBE, json.dumps(launch.probe)]
    return ([launch.node, str(_SRT_RUN), str(launch.library), str(launch.config), shlex.join(probe + cmd)],
            dict(launch.env))
