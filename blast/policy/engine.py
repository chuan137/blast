"""The permission engine: ``resolve`` is the one place that decides a run's permissions (a pure
function of role, profile, mode and isolation: no runtime), and ``resolve_isolation`` the one place
that chooses ``none`` or ``srt``. A snapshot is not proof of OS isolation: the runner records beside
it what enforces each field (``agents.isolation.enforcement``). Imports nothing from agents,
harness or cli; the runtime-bound mappings live in ``core.sandbox``."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Optional, Tuple

from ..core.home_policy import ISOLATED, THROUGH_TOOLS, TRUSTED, HomePolicy
from .config import CAPABILITY_PRESETS, Profile, legacy_profile, load_profile, profile_capabilities
from .lists import lower_claude_lists, split_claude_rules

BOARD_READ = ("show", "context", "ref", "refs", "diff", "ls")
MEMORY_READ = ("query",)
# The verbs of a reviewer's scoped tools (``tool_surface="mcp"``).
TOOL_BOARD_OPS = ("context", "refs", "ref", "diff", "report")  # a reviewer's tool surface
# What the run gateway serves: the reviewer's verbs plus ``ask`` (one human child of the run's item).
GATEWAY_BOARD_OPS = (*TOOL_BOARD_OPS, "ask")
# Verbs that need the repository's git written. A Codex run never had that, so its scoped tools,
# which run outside Codex's sandbox, do not carry them.
GIT_BOARD_OPS = ("commit", "merge")
# Process classes an isolated run may execute, resolved to paths at launch. ("any",) is unrestricted.
LAUNCHER_PROCESSES = ("python", "runtime", "runtime-helpers")
# Classes a general shell on an isolated run adds, each a fixed list of real paths (no network tool,
# no ``open``/``osascript``/``launchctl``/``sudo``/``security``).
SHELL_PROCESSES = ("shell", "coreutils", "git")
# Destinations of an isolated run: the model gateway and the board gateway.
GATEWAY_NETWORK = ("model", "board")

@dataclass(frozen=True)
class PermissionSnapshot:
    profile: str
    workspace_write: bool
    general_shell: bool
    board_ops: Tuple[str, ...]
    memory_ops: Tuple[str, ...] = MEMORY_READ
    code_tool: bool = False
    scratch_write: bool = True
    git_metadata_write: bool = False
    blast_home: HomePolicy = TRUSTED
    workspace_read: bool = True
    read_tools: Tuple[str, ...] = ("read", "search", "glob")  # of the scoped tools, with workspace_read
    process_exec: Tuple[str, ...] = ("any",)
    # None inherits the runtime's networking, () is offline, else classes of GATEWAY_NETWORK.
    network: Optional[Tuple[str, ...]] = None
    credentials: str = "host"       # host: the runtime's own login; gateway: a run bearer only
    keychain: str = "host"          # host | deny
    isolation: str = "none"         # none | srt
    tool_surface: str = "runtime"   # runtime: its own tools; mcp: scoped repository and board tools
    external_refs: bool = True      # may ask a person for a file of another task
    # A Claude run's final ``--tools``/``--allowed-tools``; None (other runtimes): derived from the fields above.
    claude_tools: Optional[Tuple[str, ...]] = None
    claude_allowed: Optional[Tuple[str, ...]] = None

    @property
    def isolated_processes(self) -> Tuple[str, ...]:
        return LAUNCHER_PROCESSES + SHELL_PROCESSES if self.general_shell else LAUNCHER_PROCESSES

    @classmethod
    def for_role(cls, role, *, comment: bool = False) -> PermissionSnapshot:
        from ..core.sandbox import effective  # the compatibility path; imported late, sandbox imports this module
        return effective(role, "comment" if comment else "normal")

    @classmethod
    def comment(cls) -> PermissionSnapshot:
        return cls("comment", False, False, BOARD_READ, external_refs=False)

    @classmethod
    def preset(cls, name: str) -> PermissionSnapshot:
        if name not in CAPABILITY_PRESETS:
            raise ValueError(f"unknown sandbox profile {name!r}")
        return cls.from_profile(legacy_profile(name, name == "workspace-write"))

    @classmethod
    def from_profile(cls, profile: Profile) -> PermissionSnapshot:
        label = profile_capabilities(profile)
        return cls(label, profile.workspace == "rw", profile.shell, profile.board_ops,
                   memory_ops=() if label == "reviewer" else MEMORY_READ, code_tool="commit" in profile.board_ops,
                   scratch_write=profile.scratch, network=profile.network)

    @property
    def board_direct_write(self) -> bool:
        return bool(self.blast_home.write)

    def snapshot(self) -> dict:
        """Use the same JSON types for in-memory and replayed start events."""
        data = asdict(self)
        data["board_direct_write"] = self.board_direct_write
        # Destination names exist only at launch; the launcher fills them in.
        data["network_allowlist"] = None if self.network is None else []
        for section in (data, data["blast_home"]):
            for key, value in section.items():
                if isinstance(value, tuple):
                    section[key] = list(value)
        return data


SandboxPolicy = PermissionSnapshot  # the name older callers use


def resolve_isolation(model: Optional[str] = None, *, history: bool = False,
                      **sources: Optional[str]) -> str:
    """The one place an isolation is chosen: ``none`` or ``srt``. ``sources`` are the declarations
    (``item``, ``role``, ``project``, ``assignment``), each unsaid (None), ``none`` or ``srt``;
    the old ``codex-srt`` model marker and a recorded isolated ``history`` count as srt. Any srt
    beside an explicit none is a contradiction and raises, naming both, before the model is
    canonicalized and before any command is built. Pure: no board, no runtime."""
    said = {name: value for name, value in sources.items() if value is not None}
    for name, value in said.items():
        if value not in ("none", "srt"):
            raise ValueError(f"isolation of {name} must be none or srt, got {value!r}")
    if (model or "").partition(":")[0] == "codex-srt":
        said["model"] = "srt"
    if history:
        said["history"] = "srt"
    nones = [n for n, v in said.items() if v == "none"]
    srts = [n for n, v in said.items() if v == "srt"]
    if nones and srts:
        raise ValueError(f"isolation conflict: {nones[0]} says none, {srts[0]} says srt"
                         + (f" (model {model!r})" if "model" in srts else ""))
    return "srt" if srts else "none"


def _narrowed(policy: PermissionSnapshot, narrowing) -> PermissionSnapshot:
    """Apply a role's inline ``sandbox`` block. It only narrows (the loader refuses a wider one);
    each field is intersected here too, so no declaration can grant what the profile did not."""
    changes = {}
    for key, value in narrowing:
        have = getattr(policy, key)
        if isinstance(have, bool):
            changes[key] = have and value
        elif key == "network":
            changes[key] = have if value is None else (tuple(value) if have is None else
                                                       tuple(v for v in have if v in value))
        else:
            changes[key] = tuple(v for v in have if v in value)
    return replace(policy, **changes) if changes else policy


def _role_profile(role, profile: str) -> Profile:
    """The profile ``profile`` names for ``role``: the role's own (project) file, what its old
    ``capabilities``/``writes`` stand for, or a built-in."""
    if role.profile_spec is not None and role.profile_spec.name == profile:
        return role.profile_spec
    legacy = legacy_profile(role.capabilities, role.writes)
    if legacy.name == profile:
        return legacy
    return load_profile(profile)


def role_profile_name(role) -> str:
    return role.profile or (role.profile_spec.name if role.profile_spec else None) or role.capabilities


def resolve(role, profile, mode, isolation) -> PermissionSnapshot:
    return _resolve(role, profile, mode, isolation, True)


def resolve_without_lists(role, profile, mode, isolation) -> PermissionSnapshot:
    """``resolve`` for a runtime that has no Claude lists: the role's ``tools``/``allowed`` are checked but
    grant nothing."""
    return _resolve(role, profile, mode, isolation, False)


def _resolve(role, profile, mode, isolation, claude_lists: bool) -> PermissionSnapshot:
    """The runtime-free permissions of one run: ``profile`` (a name), narrowed by the role's
    ``sandbox`` block, for ``mode`` (``normal`` or ``comment``) and ``isolation`` (``none`` or ``srt``,
    chosen by the caller through ``resolve_isolation``). Reads no runtime and no board. ``claude_lists``: the
    role's deprecated ``tools``/``allowed`` count (a caller whose adapter has no such lists says False;
    they are still checked)."""
    if mode not in ("normal", "comment"):
        raise ValueError(f"unknown run mode {mode!r}")
    if isolation not in ("none", "srt"):
        raise ValueError(f"isolation must be none or srt, got {isolation!r}")
    # A role's lists are checked on every turn, also where they do not apply.
    for entries in (role.tools, role.allowed):
        split_claude_rules(entries or ())
    lists = claude_lists and mode == "normal" and (role.tools is not None or role.allowed is not None)
    spec = _role_profile(role, profile)
    policy = PermissionSnapshot.comment() if mode == "comment" else PermissionSnapshot.from_profile(spec)
    policy = _narrowed(policy, role.sandbox)
    if profile_capabilities(spec) == "reviewer":
        if lists:  # a reviewer that declares its own lists starts from the read-only grant
            policy = _narrowed(replace(policy, memory_ops=MEMORY_READ, board_ops=load_profile("read-only").board_ops),
                               role.sandbox)
        else:  # scoped tools only, and in a comment turn no report
            policy = replace(policy, memory_ops=(),
                             board_ops=tuple(op for op in TOOL_BOARD_OPS if op in policy.board_ops))
    if not policy.general_shell:
        policy = replace(policy, tool_surface="mcp")
    if lists:  # tools/allowed are decided here, as fields; the adapters map them
        policy = lower_claude_lists(policy, role.tools, role.allowed)
    if isolation == "srt":
        # SRT fixes these two; a declared narrowing it would overwrite is a conflict, not a silent override.
        declared = dict(role.sandbox)
        if declared.get("network") is not None and tuple(declared["network"]) != tuple(GATEWAY_NETWORK):
            raise ValueError("isolation srt cannot keep sandbox network "
                             f"{list(declared['network'])!r}: SRT reaches the model only through the gateway")
        if declared.get("scratch_write") is False:
            raise ValueError("isolation srt cannot keep sandbox scratch_write false: SRT needs its temporary directory")
        # Only narrows: no memory (the board gateway serves none) and the verbs the gateway serves.
        policy = replace(policy, isolation="srt", blast_home=ISOLATED, network=GATEWAY_NETWORK,
                         process_exec=policy.isolated_processes,
                         credentials="gateway", keychain="deny", memory_ops=(), tool_surface="mcp",
                         board_ops=tuple(op for op in GATEWAY_BOARD_OPS if op in policy.board_ops),
                         scratch_write=True)  # SRT's own temporary directory
    return policy
