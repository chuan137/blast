"""A role's Claude ``tools``/``allowed`` lists, lowered into permission fields. Pure: no runtime, no
board. ``lower_claude_lists`` states what the lists grant (shell, writes, reads, board and memory
verbs) as snapshot fields, so a role's lists are decided once, in ``resolve`` and at load, and the
adapters only map the result. Imports nothing from agents, harness or cli."""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Iterable, List, Mapping, Tuple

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


def scoped_grant(policy) -> dict:
    """What the scoped tools' server is told of ``policy``."""
    return {"board_ops": policy.board_ops, "workspace_read": policy.workspace_read,
            "memory_ops": policy.memory_ops, "code_tool": policy.code_tool, "read_tools": policy.read_tools}


def claude_mcp_rules(policy) -> List[str]:
    return [f"mcp__blast__{name}" for name in scoped_tools(scoped_grant(policy))]




def claude_command_lists(policy) -> Tuple[List[str], List[str]]:
    """The lists that name Blast's commands as Bash rules: what a role's lists start from."""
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



def _without_shell(policy):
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
    return replace(policy, claude_tools=tuple(tools), claude_allowed=tuple(claude_mcp_rules(policy) + kept))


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


def lower_claude_lists(policy, tools, allowed):
    """``policy`` with a role's ``tools``/``allowed`` (None: the preset's own) stated as fields: the
    shell, file, read and code fields, and the final Claude lists. With a shell ``board_ops`` and
    ``memory_ops`` stay: the CLI checks them whatever Claude allows. Without one the scoped tools
    follow them, so they keep only what a Blast rule of the lists allows. A normal-mode step of
    ``resolve``; it reads no runtime. Raises ``ValueError`` for a rule outside the grammar and for a
    grant the scoped tools cannot hold to."""
    preset_tools, preset_allowed = claude_command_lists(policy)
    tools = tuple(split_claude_rules(preset_tools if tools is None else tools))
    allowed = tuple(split_claude_rules(preset_allowed if allowed is None else allowed))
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
    policy = replace(
        policy, claude_tools=tools, claude_allowed=allowed, general_shell=shell, read_tools=reads,
        workspace_write=any(r.partition("(")[0] in CLAUDE_WRITE_TOOLS for r in rules),
        workspace_read=shell or bool(reads), code_tool=code_tool,
        tool_surface="runtime" if shell else "mcp")
    return policy if shell else _without_shell(policy)
