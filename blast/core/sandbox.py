"""Runtime-neutral intended permissions. ``effective`` is the one place that decides them; runtime
adapters translate and enforce. A run snapshot is not proof of OS isolation: the runner records
beside it what enforces each field (``agents.isolation.enforcement``)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Optional, Tuple

from .fleet import CAPABILITY_PRESETS, RoleDef
from .home_policy import ISOLATED, TRUSTED, HomePolicy

BOARD_READ = ("show", "context", "ref", "refs", "diff", "ls")
MEMORY_READ = ("query",)
# The verbs a restricted tool surface (``tool_surface="mcp"``) may carry.
TOOL_BOARD_OPS = ("context", "refs", "ref", "diff", "report")
# Process classes an isolated run may execute, resolved to paths at launch. ("any",) is unrestricted.
LAUNCHER_PROCESSES = ("python", "runtime", "runtime-helpers")
# Destinations of an isolated run: the model gateway and the board gateway.
GATEWAY_NETWORK = ("model", "board")


@dataclass(frozen=True)
class SandboxPolicy:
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
    process_exec: Tuple[str, ...] = ("any",)
    # None inherits the runtime's networking, () is offline, else classes of GATEWAY_NETWORK.
    network: Optional[Tuple[str, ...]] = None
    credentials: str = "host"       # host: the runtime's own login; gateway: a run bearer only
    keychain: str = "host"          # host | deny
    isolation: str = "none"         # none | srt
    tool_surface: str = "runtime"   # runtime: its own tools; mcp: scoped repository and board tools
    external_refs: bool = True      # may ask a person for a file of another task

    @classmethod
    def for_role(cls, role: RoleDef, *, comment: bool = False) -> SandboxPolicy:
        return effective(role, "comment" if comment else "normal")

    @classmethod
    def comment(cls) -> SandboxPolicy:
        return cls("comment", False, False, BOARD_READ, external_refs=False)

    @classmethod
    def preset(cls, name: str) -> SandboxPolicy:
        if name not in CAPABILITY_PRESETS:
            raise ValueError(f"unknown sandbox profile {name!r}")
        return cls._build(name, director=name == "director", writes=name == "workspace-write")

    @classmethod
    def _build(cls, profile: str, *, director: bool, writes: bool) -> SandboxPolicy:
        writes = writes and not director
        ops = ("report", "ask", "yield") + BOARD_READ
        if director:
            ops += ("commit", "merge")
        elif writes and profile == "workspace-write":
            ops += ("test run",)
        return cls(profile, writes, profile in ("read-only", "workspace-write", "custom"),
                   ops, code_tool=profile == "director")

    @property
    def board_direct_write(self) -> bool:
        return self.blast_home.mode == "trusted"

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


def effective(role: RoleDef, mode: str = "normal", *, runtime: str = "claude",
              isolated: bool = False) -> SandboxPolicy:
    """The permissions of one run. ``mode`` is ``normal`` or ``comment``; ``runtime`` is the
    adapter's name, or ``external`` for a claimed session; ``isolated`` is the SRT launcher."""
    if mode not in ("normal", "comment"):
        raise ValueError(f"unknown run mode {mode!r}")
    policy = (SandboxPolicy.comment() if mode == "comment" else
              SandboxPolicy._build(role.capabilities, director=role.is_director, writes=role.writes))
    if runtime == "external":  # a person's session: no worker questions or delegation, plus its chat and claim
        ops = tuple(op for op in policy.board_ops if op not in ("ask", "yield"))
        policy = replace(policy, board_ops=ops + ("chat", "claim"))
    # The Codex reviewer works through scoped tools, which carry no memory access.
    if runtime == "codex" and role.capabilities == "reviewer" and not policy.general_shell:
        policy = replace(policy, tool_surface="mcp", memory_ops=(),
                         board_ops=tuple(op for op in TOOL_BOARD_OPS if op in policy.board_ops))
    if isolated:
        policy = replace(policy, isolation="srt", blast_home=ISOLATED, process_exec=LAUNCHER_PROCESSES,
                         network=GATEWAY_NETWORK, credentials="gateway", keychain="deny")
    return policy
