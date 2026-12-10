"""PreToolUse hook of a Buddy turn: the one Bash command it may run is a single read-only one.

Allow rules such as ``Bash(git log:*)`` are text matches: they also pass ``git log --output=F`` and
``git branch -D x``. This script reads the whole command and exits 2 (deny) unless it is on the list.
A read must not run a program of the repository either: Git is refused in a repository whose own config
names one (a filter, an external diff, a textconv ...). The rest (index refresh, fsmonitor, hooks) the
turn's environment switches off (``buddy.git_env``).
Run by file path, so it imports only the standard library.
"""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
from typing import List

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
    if argv[:3] in (["blast", "bb", "show"], ["blast", "bb", "ref"], ["blast", "mem", "query"]):
        return True
    if argv[:1] != ["git"] or not _git_allowed(argv[1:]):
        return False
    n = 1
    while argv[n] == "-C":
        n += 2
    return not repo_runs_programs(argv[1:n])


def main() -> int:
    try:
        data = json.load(sys.stdin)
        command = data["tool_input"]["command"]
    except (ValueError, KeyError, TypeError):
        command = None
    if isinstance(command, str) and bash_allowed(command):
        return 0
    sys.stderr.write("Buddy is read-only: run one of blast bb show|ref, blast mem query, blast code, "
                     "git [-C dir] status|log|show|diff|worktree list|branch (listing), without pipes or redirects. "
                     "Git is also refused in a repository whose config runs filters or diff programs: use Read and Grep there.\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
