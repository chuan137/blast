"""Runtime-neutral intended permissions. A run snapshot is not proof of OS isolation."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Optional, Tuple

from .fleet import CAPABILITY_PRESETS, RoleDef
from .home_policy import TRUSTED, HomePolicy

BOARD_READ = ("show", "context", "ref", "refs", "diff", "ls")
MEMORY_READ = ("query",)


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
    # One shared list for model and tools. None inherits runtime networking, () means offline.
    network_allowlist: Optional[Tuple[str, ...]] = None

    @classmethod
    def for_role(cls, role: RoleDef, *, comment: bool = False) -> SandboxPolicy:
        if comment:
            return cls.comment()
        return cls._build(role.capabilities, director=role.is_director, writes=role.writes)

    @classmethod
    def comment(cls) -> SandboxPolicy:
        return cls("comment", False, False, BOARD_READ)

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
        for section in (data, data["blast_home"]):
            for key, value in section.items():
                if isinstance(value, tuple):
                    section[key] = list(value)
        return data
