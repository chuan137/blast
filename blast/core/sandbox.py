"""The runtime-bound half of permissions. ``blast.policy`` decides them (``resolve``: no runtime);
``effective`` adds the runtime mappings on top (Codex without a shell, Claude's ``--tools`` and
``--allowed-tools`` lists) until the adapters take them over. The policy names are re-exported here for
older callers."""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Iterable, List, Mapping, Tuple

from ..policy import (BOARD_READ, GATEWAY_BOARD_OPS, GATEWAY_NETWORK, GIT_BOARD_OPS, LAUNCHER_PROCESSES, MEMORY_READ,
                      SHELL_PROCESSES, TOOL_BOARD_OPS, PermissionSnapshot, SandboxPolicy, load_profile,
                      profile_capabilities, resolve, resolve_isolation, role_profile_name)
from ..policy.engine import _narrowed, _role_profile
from .fleet import RoleDef
from .home_policy import ISOLATED, THROUGH_TOOLS, TRUSTED  # noqa: F401  (ISOLATED etc.: used by callers of this module)

# Claude's tools that read or change files, and the Bash rules that stay inside Blast's own commands.
CLAUDE_READ_TOOLS = ("Read", "Grep", "Glob")
CLAUDE_WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
# Claude's tools on files that no scoped tool stands for.
UNMAPPED_FILE_TOOLS = (*CLAUDE_WRITE_TOOLS, "NotebookRead", "LSP")
CLAUDE_BLAST_RULES = ("Bash(blast bb ", "Bash(blast bb:", "Bash(blast mem ", "Bash(blast code:", "Bash(blast code ")
# One Claude rule: a tool name (``mcp__server__tool`` included), optionally with one ``(argument)``.
_CLAUDE_RULE = re.compile(r"""[A-Za-z][A-Za-z0-9_-]*(\([^"']*\))?""")
# Every spelling of a rule for the whole Skill tool.
_ANY_SKILL = re.compile(r"Skill(\((\*|:\*)?\))?")



# Claude's read tool -> the scoped tool that does the same.
SCOPED_READS = {"Read": "read", "Grep": "search", "Glob": "glob"}


def scoped_tools(granted: Mapping) -> List[str]:
    """The names of the scoped tools (``agents.tools_mcp``) that ``granted`` (``board_ops``,
    ``memory_ops``, ``code_tool``, ``workspace_read``, ``read_tools``) offers."""
    reads = granted.get("read_tools", SCOPED_READS.values())
    names = [n for n in SCOPED_READS.values() if n in reads] if granted["workspace_read"] else []
    if granted["board_ops"]:
        names.append("board")
    if "query" in granted.get("memory_ops", ()):
        names.append("mem")
    if granted.get("code_tool"):
        names.append("git")
    return names


def scoped_grant(policy: PermissionSnapshot) -> dict:
    """What the scoped tools' server is told of ``policy``."""
    return {"board_ops": policy.board_ops, "workspace_read": policy.workspace_read,
            "memory_ops": policy.memory_ops, "code_tool": policy.code_tool, "read_tools": policy.read_tools}


def _claude_mcp_rules(policy: PermissionSnapshot) -> List[str]:
    return [f"mcp__blast__{name}" for name in scoped_tools(scoped_grant(policy))]


def claude_tool_lists(policy: PermissionSnapshot) -> Tuple[List[str], List[str]]:
    """Claude's ``--tools`` and ``--allowed-tools`` of ``policy``: without a general shell there
    is no ``Bash`` and no read tool of Claude's own (no path check confines those to the repository);
    the scoped MCP tools stand for them and for Blast's commands."""
    if policy.claude_tools is not None and policy.claude_allowed is not None:
        return list(policy.claude_tools), list(policy.claude_allowed)
    tools, allowed = _claude_command_lists(policy)
    if policy.general_shell:
        return tools, allowed
    tools = [t for t in tools[1:] if t not in SCOPED_READS]
    return tools, _claude_mcp_rules(policy) + tools


def _claude_command_lists(policy: PermissionSnapshot) -> Tuple[List[str], List[str]]:
    """The lists that name Blast's commands as Bash rules: what a role's overrides start from."""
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


def _without_shell(policy: PermissionSnapshot) -> PermissionSnapshot:
    """``policy``, which has no general shell, with no ``Bash`` and no read tool of Claude's own in
    the role's lists: the scoped tools' rules replace its Blast rules. Its read rules stay but name
    tools the run does not have. Raises ``ValueError`` for a grant the scoped tools cannot hold to:
    writing or another of Claude's file tools, or a read limited to some paths."""
    names = [t.partition("(")[0] for t in policy.claude_tools]
    unmapped = sorted({n for n in names if n in UNMAPPED_FILE_TOOLS})
    if policy.workspace_write or unmapped:
        raise ValueError(f"a role without a shell cannot have {', '.join(unmapped) or 'write access'}: the scoped "
                         "tools cannot do it, and Claude's own file tools are not confined to the repository")
    limited = [r for r in (*policy.claude_tools, *policy.claude_allowed)
               if "(" in r and r.partition("(")[0] in SCOPED_READS]
    if limited and policy.workspace_read:
        raise ValueError(f"a role without a shell cannot limit reads to paths ({', '.join(limited)}): "
                         "the scoped tools read the whole repository")
    # ``default`` holds Bash and every file tool: nothing of it stays.
    tools = [t for t in policy.claude_tools
             if t != "default" and t.partition("(")[0] not in ("Bash", *SCOPED_READS)]
    kept = [r for r in policy.claude_allowed
            if r.partition("(")[0] != "Bash" and not r.startswith("mcp__blast__")]
    return replace(policy, claude_tools=tuple(tools), claude_allowed=tuple(_claude_mcp_rules(policy) + kept))


def _grants(rules: Iterable[str], command: str) -> bool:
    """Whether a Bash rule of ``rules`` allows ``command`` with any arguments: it ends in a wildcard
    over a prefix of it. An exact or narrower rule does not."""
    for rule in rules:
        body = rule.partition("(")[2][:-1]
        for suffix in (":*", " *", "*"):
            if body.endswith(suffix):
                body = body[:-len(suffix)]
                if command == body or command.startswith(body + " "):
                    return True
                break
    return False


def _with_claude_overrides(policy: PermissionSnapshot, role: RoleDef) -> PermissionSnapshot:
    """``policy`` with the role's ``tools``/``allowed``, and the shell, file and code fields restated
    as what those lists grant. With a shell ``board_ops``/``memory_ops`` stay: the CLI checks them
    whatever Claude allows. Without one the scoped tools follow them, so they keep only what a
    Blast rule of the lists allows."""
    preset_tools, preset_allowed = _claude_command_lists(policy)
    tools = tuple(split_claude_rules(preset_tools if role.tools is None else role.tools))
    allowed = tuple(split_claude_rules(preset_allowed if role.allowed is None else role.allowed))
    names = {t.partition("(")[0] for t in tools}
    rules = [r for r in allowed if "default" in names or r.partition("(")[0] in names]
    bash = [r for r in rules if r.partition("(")[0] == "Bash"]
    shell = any(not r.startswith(CLAUDE_BLAST_RULES) for r in bash)
    code_tool = any(r.startswith(("Bash(blast code:", "Bash(blast code ")) for r in bash)
    if not shell:
        policy = replace(policy, board_ops=tuple(op for op in policy.board_ops if _grants(bash, f"blast bb {op}")),
                         memory_ops=tuple(op for op in policy.memory_ops if _grants(bash, f"blast mem {op}")))
        code_tool = _grants(bash, "blast code")
    reads = tuple(scoped for own, scoped in SCOPED_READS.items() if "default" in names or own in names)
    return replace(
        policy, claude_tools=tools, claude_allowed=allowed, general_shell=shell, read_tools=reads,
        workspace_write=any(r.partition("(")[0] in CLAUDE_WRITE_TOOLS for r in rules),
        workspace_read=shell or bool(reads),
        code_tool=code_tool)


def effective(role: RoleDef, mode: str = "normal", *, runtime: str = "claude",
              isolated: bool = False, plugin: bool = False) -> PermissionSnapshot:
    """The permissions of one run: ``resolve`` plus what depends on the runtime (Codex without a
    shell, Claude's lists), until the adapters take that over. ``mode`` is ``normal`` or ``comment``;
    ``runtime`` is the adapter's name, or ``external`` for a claimed session; ``isolated`` is the SRT
    launcher; ``plugin``: the run has role or project skills to load."""
    isolated = isolated or role.isolation == "srt"  # the role's own declaration, apart from its model
    if isolated and runtime != "codex":
        raise ValueError(f"SRT isolation is unavailable for {runtime}")
    if mode not in ("normal", "comment"):
        raise ValueError(f"unknown run mode {mode!r}")
    # A role's lists are checked on every turn, also where they do not apply.
    for entries in (role.tools, role.allowed):
        split_claude_rules(entries or ())
    name = role_profile_name(role)
    policy = resolve(role, name, mode, "srt" if isolated else "none")
    override = runtime == "claude" and mode == "normal" and (role.tools is not None or role.allowed is not None)
    if profile_capabilities(_role_profile(role, name)) == "reviewer" and (override or runtime not in ("claude", "codex")):
        # Only a Claude or Codex run is held to the reviewer's scoped verbs; a role's own lists and
        # other runtimes start from the read-only grant (the adapter step moves this out).
        wide = BOARD_READ if mode == "comment" else load_profile("read-only").board_ops
        policy = _narrowed(replace(policy, memory_ops=() if isolated else MEMORY_READ, board_ops=wide), role.sandbox)
        if isolated:
            policy = replace(policy, board_ops=tuple(op for op in GATEWAY_BOARD_OPS if op in policy.board_ops))
    if runtime == "external":  # a person's session: no worker questions or delegation, plus its chat and claim
        ops = tuple(op for op in policy.board_ops if op not in ("ask", "yield"))
        policy = replace(policy, board_ops=ops + ("chat", "claim"))
    # A Codex run without a general shell has no way to reach the board but scoped tools, and
    # needs no writable place of its own. (An SRT run keeps what resolve gave it.)
    if runtime == "codex" and not policy.general_shell and not isolated:
        policy = replace(policy, board_ops=tuple(op for op in policy.board_ops if op not in GIT_BOARD_OPS),
                         blast_home=THROUGH_TOOLS, scratch_write=False)
    # A comment turn keeps its own read-only lists.
    if override:
        policy = _with_claude_overrides(policy, role)
    # Without a general shell, a run's repository and board access is the scoped tools. Decided
    # after the role's lists, which may add or remove the shell; adapters only translate it.
    if not isolated:  # the lists may have added or removed the shell
        policy = replace(policy, tool_surface="runtime" if policy.general_shell else "mcp")
    elif not policy.general_shell:
        policy = replace(policy, tool_surface="mcp")
    if runtime == "claude":  # other runtimes have no counterpart to these lists
        if policy.claude_tools is not None and not policy.general_shell:
            policy = _without_shell(policy)
        tools, allowed = claude_skill_lists(*claude_tool_lists(policy), plugin)
        policy = replace(policy, claude_tools=tuple(tools), claude_allowed=tuple(allowed))
    return policy
