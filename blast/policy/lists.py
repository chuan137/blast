"""A role's Claude ``tools``/``allowed`` lists, lowered into permission fields. Pure: no runtime, no
board. ``lower_claude_lists`` states what the lists grant (shell, writes, reads, board and memory
verbs) as snapshot fields, so a role's lists are decided once, in ``resolve`` and at load, and the
adapters only map the result. Imports nothing from agents, harness or cli."""
from __future__ import annotations

import re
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
