"""PreToolUse hook of a Buddy turn: the one Bash command it may run is a single read-only one, and the
only files it may write are the documents under its worktree's docs/ (``doc_path_allowed``).

Allow rules such as ``Bash(git log:*)`` are text matches: they also pass ``git log --output=F`` and
``git branch -D x``. This script reads the whole command and exits 2 (deny) unless it is on the list.
A read must not run a program of the repository either: Git is refused in a repository whose own config
names one (a filter, an external diff, a textconv ...). The rest (index refresh, fsmonitor, hooks) the
turn's environment switches off (``readonly.git_env``).
Run by file path, so it imports only the standard library.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, List, Mapping

BOARD_READS = ("context", "show", "ls", "ref", "refs", "diff")

# long options of status|log|show|diff that write a file or run a command; git also takes abbreviations
_GIT_UNSAFE = ("--output", "--ext-diff", "--textconv")
_BRANCH_FLAGS = ("-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "-l", "--list", "--show-current",
                 "--no-color", "-i", "--ignore-case", "--no-abbrev")
_BRANCH_FILTERS = ("--contains", "--no-contains", "--merged", "--no-merged", "--points-at")
_BRANCH_ATTACHED = ("--sort=", "--format=", "--abbrev=", "--column=", "--color=") + tuple(f + "=" for f in _BRANCH_FILTERS)


def _plain(command: str) -> bool:
    """One simple command: no chaining, redirect, substitution or brace expansion outside quotes."""
    quote = ""
    escaped = False
    for c in command:
        if c in "\n\r":
            return False
        if escaped:
            escaped = False
        elif quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\":
            escaped = True
        elif c in "$`":
            return False
        elif quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c in ";&|<>(){}":
            return False
    return not quote and not escaped


def _git_allowed(args: List[str]) -> bool:
    while len(args) >= 2 and args[0] == "-C":
        args = args[2:]
    if not args:
        return False
    sub, rest = args[0], args[1:]
    if sub in ("status", "log", "show", "diff"):
        for a in rest:
            name = a.split("=", 1)[0]
            if len(name) > 3 and name != "--text" and any(u.startswith(name) for u in _GIT_UNSAFE):
                return False
        return True
    if sub == "worktree":
        return rest[:1] == ["list"] and all(a in ("--porcelain", "-v", "--verbose", "-z") for a in rest[1:])
    if sub == "branch":
        listing = "--list" in rest or "-l" in rest
        prev = ""
        for a in rest:
            if a.startswith("-"):
                if a not in _BRANCH_FLAGS + _BRANCH_FILTERS and not a.startswith(_BRANCH_ATTACHED):
                    return False
            elif not listing and prev not in _BRANCH_FILTERS:
                return False  # a bare name creates a branch
            prev = a
        return True
    return False


# config keys whose value Git runs while it reads
_PROGRAM_KEYS = r"^(filter\..*\.(clean|smudge|process)|diff\.external|diff\..*\.(command|textconv)|gpg\.(.*\.)?program)$"


def repo_runs_programs(chdir: List[str]) -> bool:
    """Does the config of the repository itself (not the person's own) name a program? ``chdir``: ``-C`` args."""
    try:
        res = subprocess.run(["git", *chdir, "config", "--show-scope", "--includes", "--get-regexp", _PROGRAM_KEYS],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return any(line.split("\t", 1)[0] in ("local", "worktree") for line in res.stdout.splitlines())


def bash_allowed(command: str) -> bool:
    if not _plain(command):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if argv[:2] == ["blast", "code"]:
        return not repo_runs_programs([])  # its own allow list checks every argument (blast/cli/code.py)
    if len(argv) >= 3 and argv[:2] == ["blast", "bb"] and argv[2] in BOARD_READS:
        # bb ref --attach writes a file; argparse also takes it abbreviated (--att) or as --attach=F
        return argv[2] != "ref" or not any(len(n) > 2 and "--attach".startswith(n)
                                           for n in (a.split("=", 1)[0] for a in argv[3:]))
    if argv[:3] in (["blast", "mem", "query"], ["blast", "mem", "stale"]):
        return True
    if argv[:1] != ["git"] or not _git_allowed(argv[1:]):
        return False
    n = 1
    while argv[n] == "-C":
        n += 2
    return not repo_runs_programs(argv[1:n])


# documents an agent takes as instructions: never written, wherever they sit under docs/
_PROMPT_FILES = frozenset(("claude.md", "claude.local.md", "agents.md", "gemini.md", "skill.md", "protocol.md",
                           "role.md"))
DOC_TOOLS = ("Write", "Edit", "MultiEdit")


def _doc_name(rel: Path) -> bool:
    """``rel`` (relative to docs/) names a Markdown document that is neither hidden nor a prompt file."""
    parts = rel.parts
    return (bool(parts) and rel.suffix == ".md" and not any(p.startswith(".") for p in parts)
            and parts[-1].casefold() not in _PROMPT_FILES)


def doc_path_allowed(file_path: str, doc_root: str, cwd: str) -> bool:
    """May a Buddy turn write ``file_path``? Only a ``.md`` document under ``<cwd>/docs`` reached through
    no symlink (docs/design/buddy-pipeline.md §3.2)."""
    if not file_path or not doc_root or not cwd:
        return False
    docs = Path(cwd) / "docs"
    real_docs = Path(cwd).resolve() / "docs"
    if docs.is_symlink() or Path(doc_root).resolve() != real_docs:
        return False
    target = Path(file_path)
    if not target.is_absolute():
        target = Path(cwd) / target
    if ".." in target.parts:
        return False
    for base in (docs, Path(doc_root), real_docs):
        if target.is_relative_to(base):
            rel = target.relative_to(base)
            break
    else:
        return False
    here = base
    for part in rel.parts:  # every existing directory below docs/, and the file itself
        here = here / part
        if here.is_symlink():
            return False
    real = target.resolve()
    return _doc_name(rel) and real.is_relative_to(real_docs) and _doc_name(real.relative_to(real_docs))


def tool_allowed(tool_name: str, tool_input: Mapping[str, Any], env: Mapping[str, str]) -> bool:
    if tool_name == "Bash":
        command = tool_input.get("command")
        return isinstance(command, str) and bash_allowed(command)
    if tool_name in DOC_TOOLS:
        path = tool_input.get("file_path")
        return isinstance(path, str) and doc_path_allowed(
            path, env.get("BLAST_BUDDY_DOC_ROOT", ""), env.get("BLAST_BUDDY_CWD", ""))
    return False


def main() -> int:
    """0 allows the tool call, 2 denies it. Anything that goes wrong denies: another exit code would let
    the call through."""
    try:
        data = json.load(sys.stdin)
        if tool_allowed(data["tool_name"], data["tool_input"], os.environ):
            return 0
        sys.stderr.write(f"Buddy may not do this. Bash: one of blast bb {'|'.join(BOARD_READS)}, blast mem query|stale, blast "
                         "code, git [-C dir] status|log|show|diff|worktree list|branch (listing), without pipes or "
                         "redirects (Git is refused in a repository whose config runs filters or diff programs: use "
                         "Read and Grep there). Writing: only docs/**/*.md of a task's worktree, when this turn "
                         "has Edit and Write; never prompt files such as CLAUDE.md.\n")
    except BaseException as e:  # noqa: B036 - fail closed
        sys.stderr.write(f"Buddy guard failed, so the call is denied: {type(e).__name__}: {e}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
