"""Runtime-neutral intended permissions. ``effective`` is the one place that decides them; runtime
adapters translate and enforce. A run snapshot is not proof of OS isolation: the runner records
beside it what enforces each field (``agents.isolation.enforcement``)."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from typing import Iterable, List, Optional, Tuple

from .fleet import CAPABILITY_PRESETS, RoleDef
from .home_policy import ISOLATED, THROUGH_TOOLS, TRUSTED, HomePolicy

BOARD_READ = ("show", "context", "ref", "refs", "diff", "ls")
MEMORY_READ = ("query",)
# The verbs of a reviewer's scoped tools (``tool_surface="mcp"``).
TOOL_BOARD_OPS = ("context", "refs", "ref", "diff", "report")
# Verbs that need the repository's git written. A Codex run never had that, so its scoped tools,
# which run outside Codex's sandbox, do not carry them.
GIT_BOARD_OPS = ("commit", "merge")
# Process classes an isolated run may execute, resolved to paths at launch. ("any",) is unrestricted.
LAUNCHER_PROCESSES = ("python", "runtime", "runtime-helpers")
# Destinations of an isolated run: the model gateway and the board gateway.
GATEWAY_NETWORK = ("model", "board")
# Claude's tools that read or change files, and the Bash rules that stay inside Blast's own commands.
CLAUDE_READ_TOOLS = ("Read", "Grep", "Glob")
CLAUDE_WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
CLAUDE_BLAST_RULES = ("Bash(blast bb ", "Bash(blast bb:", "Bash(blast mem ", "Bash(blast code:", "Bash(blast code ")
# One Claude rule: a tool name (``mcp__server__tool`` included), optionally with one ``(argument)``.
_CLAUDE_RULE = re.compile(r"""[A-Za-z][A-Za-z0-9_-]*(\([^"']*\))?""")
# Every spelling of a rule for the whole Skill tool.
_ANY_SKILL = re.compile(r"Skill(\((\*|:\*)?\))?")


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
    # A Claude run's final ``--tools``/``--allowed-tools``; None (other runtimes): derived from the fields above.
    claude_tools: Optional[Tuple[str, ...]] = None
    claude_allowed: Optional[Tuple[str, ...]] = None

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


def claude_tool_lists(policy: SandboxPolicy) -> Tuple[List[str], List[str]]:
    """Claude's ``--tools`` and ``--allowed-tools`` of ``policy``."""
    if policy.claude_tools is not None and policy.claude_allowed is not None:
        return list(policy.claude_tools), list(policy.claude_allowed)
    tools = ["Bash", *CLAUDE_READ_TOOLS]
    if policy.workspace_write:
        tools.extend(["Edit", "Write"])
    if policy.general_shell:
        return tools, list(tools)
    allowed = [f"Bash(blast bb {op}:*)" for op in policy.board_ops]
    allowed.extend(f"Bash(blast mem {op}:*)" for op in policy.memory_ops)
    if policy.code_tool:
        allowed.append("Bash(blast code:*)")
    return tools, allowed + tools[1:]


def split_claude_rules(entries: Iterable[str]) -> List[str]:
    """The rules Claude reads from ``entries``: it separates them by commas and spaces outside
    parentheses. An entry that is unbalanced, or that splits differently depending on whether
    nested parentheses are counted, raises ``ValueError``. So does a rule outside the grammar
    (``_is_claude_rule``): each rule becomes a command argument, never an option of its own."""
    rules: List[str] = []
    for entry in entries:
        if not entry.isprintable():  # a newline, tab or other control character
            raise ValueError(f"Claude tool rule {entry!r} holds a control character")
        readings = []
        for nested in (True, False):
            depth, parts = 0, [""]
            for char in entry:
                if char == "(":
                    depth = depth + 1 if nested else 1
                elif char == ")":
                    depth -= 1
                    if depth < 0 and nested:
                        break
                    depth = max(depth, 0)
                if depth == 0 and (char == "," or char.isspace()):
                    parts.append("")
                else:
                    parts[-1] += char
            readings.append((depth, [p for p in parts if p]))
        if readings[0] != readings[1] or readings[0][0] or entry.count("(") != entry.count(")"):
            raise ValueError(f"cannot tell which Claude tool rules {entry!r} holds; list each rule separately")
        for rule in readings[0][1]:
            if not _is_claude_rule(rule):
                raise ValueError(f"{rule!r} is not a Claude tool rule: write Tool, Tool(argument) or "
                                 "mcp__server__tool, without quotes")
        rules.extend(readings[0][1])
    return rules


def _is_claude_rule(rule: str) -> bool:
    if not _CLAUDE_RULE.fullmatch(rule):
        return False
    depth = 0
    for i, char in enumerate(rule):
        depth += (char == "(") - (char == ")")
        if char == ")" and depth == 0 and i != len(rule) - 1:  # text after the argument
            return False
    return True


def claude_skill_lists(tools: Iterable[str], allowed: Iterable[str], plugin: bool) -> Tuple[List[str], List[str]]:
    """Claude's lists for a run with (``plugin``) or without skills of its own. ``Skill`` is offered
    with them but never allowed bare: that rule lets a skill's own ``allowed-tools`` run commands the
    role may not (a plain skill runs without any rule)."""
    tools = split_claude_rules(tools)
    if plugin and "Skill" not in tools:
        tools.append("Skill")
    return tools, [rule for rule in split_claude_rules(allowed) if not _ANY_SKILL.fullmatch(rule)]


def _with_claude_overrides(policy: SandboxPolicy, role: RoleDef) -> SandboxPolicy:
    """``policy`` with the role's ``tools``/``allowed``, and the shell, file and code fields restated
    as what those lists grant. ``board_ops``/``memory_ops`` stay: the CLI checks them whatever Claude allows."""
    preset_tools, preset_allowed = claude_tool_lists(policy)
    tools = tuple(split_claude_rules(preset_tools if role.tools is None else role.tools))
    allowed = tuple(split_claude_rules(preset_allowed if role.allowed is None else role.allowed))
    names = {t.partition("(")[0] for t in tools}
    rules = [r for r in allowed if "default" in names or r.partition("(")[0] in names]
    bash = [r for r in rules if r.partition("(")[0] == "Bash"]
    shell = any(not r.startswith(CLAUDE_BLAST_RULES) for r in bash)
    return replace(
        policy, claude_tools=tools, claude_allowed=allowed, general_shell=shell,
        workspace_write=any(r.partition("(")[0] in CLAUDE_WRITE_TOOLS for r in rules),
        workspace_read=shell or "default" in names or bool(names & set(CLAUDE_READ_TOOLS)),
        code_tool=any(r.startswith(("Bash(blast code:", "Bash(blast code ")) for r in bash))


def effective(role: RoleDef, mode: str = "normal", *, runtime: str = "claude",
              isolated: bool = False, plugin: bool = False) -> SandboxPolicy:
    """The permissions of one run. ``mode`` is ``normal`` or ``comment``; ``runtime`` is the
    adapter's name, or ``external`` for a claimed session; ``isolated`` is the SRT launcher;
    ``plugin``: the run has role or project skills to load."""
    if mode not in ("normal", "comment"):
        raise ValueError(f"unknown run mode {mode!r}")
    policy = (SandboxPolicy.comment() if mode == "comment" else
              SandboxPolicy._build(role.capabilities, director=role.is_director, writes=role.writes))
    if runtime == "external":  # a person's session: no worker questions or delegation, plus its chat and claim
        ops = tuple(op for op in policy.board_ops if op not in ("ask", "yield"))
        policy = replace(policy, board_ops=ops + ("chat", "claim"))
    # A Codex run without a general shell has no way to reach the board but scoped tools, and
    # needs no writable place of its own.
    if runtime == "codex" and not policy.general_shell:
        reviewer = role.capabilities == "reviewer"  # its tools carry no memory access
        ops = (tuple(op for op in TOOL_BOARD_OPS if op in policy.board_ops) if reviewer else
               tuple(op for op in policy.board_ops if op not in GIT_BOARD_OPS))
        policy = replace(policy, board_ops=ops, blast_home=THROUGH_TOOLS,
                         scratch_write=False, memory_ops=() if reviewer else policy.memory_ops)
    if runtime == "claude":  # other runtimes have no counterpart to these lists
        # A comment turn keeps its own read-only lists.
        if mode == "normal" and (role.tools is not None or role.allowed is not None):
            policy = _with_claude_overrides(policy, role)
        tools, allowed = claude_skill_lists(*claude_tool_lists(policy), plugin)
        policy = replace(policy, claude_tools=tuple(tools), claude_allowed=tuple(allowed))
    # Without a general shell, a run's repository and board access is the scoped tools. Decided
    # after the role's lists, which may add or remove the shell; adapters only translate it.
    if not policy.general_shell:
        policy = replace(policy, tool_surface="mcp")
    if isolated:
        policy = replace(policy, isolation="srt", blast_home=ISOLATED, process_exec=LAUNCHER_PROCESSES,
                         network=GATEWAY_NETWORK, credentials="gateway", keychain="deny",
                         scratch_write=True)  # SRT's own temporary directory
    return policy
