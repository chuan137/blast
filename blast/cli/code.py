"""``blast code log|show|blame|diff|grep``: read-only git for agents that may run nothing else.

A permission rule like ``Bash(git log:*)`` is a prefix match: ``--output=F`` writes a file and
``git grep -O<cmd>`` runs a command behind it. Here every argument the shell hands over is checked
against an allow list, option by option, and git runs without a shell, pager, external diff or
textconv. What is not listed is refused, including abbreviations of listed options. A history format
is a built-in name or a format string without a signature placeholder: ``%G?`` and the like make git
run the configured signature verifier.

An option's separate value never starts with ``-`` (except the pattern after ``grep -e``), so a
value git might not consume cannot turn into an unchecked option.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Tuple


@dataclass(frozen=True)
class Rules:
    flags: Tuple[str, ...]                 # exact options without a value
    attached: Tuple[str, ...] = ()         # long options as ``--name=VALUE``
    valued: Tuple[str, ...] = ()           # short options as ``-X VALUE`` or ``-XVALUE``
    patterns: Tuple[str, ...] = ()         # regexes of other whole-argument forms
    forced: Tuple[str, ...] = ()           # always passed to git, before the caller's arguments


_NUM = r"-[0-9]+"
_DIFF_FLAGS = ("-p", "-u", "--patch", "-s", "--no-patch", "--stat", "--numstat", "--shortstat", "--summary",
               "--name-only", "--name-status", "-w", "--ignore-all-space", "-b", "--ignore-space-change",
               "--word-diff", "-M", "-C", "--no-renames", "--patch-with-stat", "--check")
_DIFF_ATTACHED = ("--stat", "--unified", "--diff-filter", "--word-diff", "--color")
_DIFF_PATTERNS = (r"-U[0-9]+", r"-M[0-9]+%?", r"-C[0-9]+%?")
_NO_EXEC = ("--no-ext-diff", "--no-textconv")
_HISTORY_FLAGS = ("--oneline", "--graph", "--all", "--branches", "--tags", "--remotes", "--decorate",
                  "--no-decorate", "--abbrev-commit", "--first-parent", "--merges", "--no-merges", "--reverse",
                  "--follow", "-i", "--regexp-ignore-case", "--left-right", "--cherry-pick", "--no-color")
_HISTORY_ATTACHED = ("--since", "--until", "--after", "--before", "--author", "--committer", "--grep",
                     "--max-count", "--skip", "--format", "--pretty", "--date", "--decorate")
_HISTORY = Rules(flags=_DIFF_FLAGS + _HISTORY_FLAGS, attached=_DIFF_ATTACHED + _HISTORY_ATTACHED,
                 valued=("-n", "-S", "-G", "-L"), patterns=_DIFF_PATTERNS + (_NUM,), forced=_NO_EXEC)

# ``--format``/``--pretty`` values. Any other name is an alias from git's configuration.
_PRETTY_NAMES = ("oneline", "short", "medium", "full", "fuller", "reference", "email", "raw", "mboxrd")
_SIGNATURE = re.compile(r"%[-+ ]?G")  # also refuses the literal ``%%G``


def _safe_format(value: str) -> bool:
    if value and value not in _PRETTY_NAMES and "%" not in value and not value.startswith(("format:", "tformat:")):
        return False
    return not _SIGNATURE.search(value)


RULES = {
    "log": _HISTORY,
    "show": _HISTORY,
    "diff": Rules(flags=_DIFF_FLAGS + ("--cached", "--staged", "--merge-base", "--no-color", "--exit-code"),
                  attached=_DIFF_ATTACHED, patterns=_DIFF_PATTERNS, forced=_NO_EXEC),
    "blame": Rules(flags=("-w", "-M", "-C", "-s", "-e", "-l", "-f", "-n", "--porcelain", "--line-porcelain",
                          "--show-email", "--show-number", "--show-name", "--root", "--reverse"),
                   attached=("--since", "--date"), valued=("-L",), forced=("--no-textconv",)),
    "grep": Rules(flags=("--cached", "--untracked", "--heading", "--break", "--and", "--or", "--not",
                         "--all-match", "--count", "--files-with-matches", "--files-without-match",
                         "--name-only", "--line-number", "--column", "--show-function", "--function-context",
                         "--ignore-case", "--word-regexp", "--invert-match", "--extended-regexp",
                         "--fixed-strings", "--perl-regexp", "--full-name", "--no-color"),
                  attached=("--max-depth", "--max-count", "--context", "--after-context", "--before-context"),
                  valued=("-e", "-A", "-B", "-C"),
                  patterns=(r"-[niwlLcvEFPGIhHopWqz]+", _NUM), forced=("--no-textconv",)),
}

USAGE = ("usage: blast code log|show|blame|diff|grep [OPTIONS] [REV..] [-- PATH..]\n"
         "Read-only git. Only listed options are accepted; long options with a value are written --name=VALUE.")


class Refused(ValueError):
    pass


def git_argv(args: List[str]) -> List[str]:
    """The git command for ``blast code ARGS``, or ``Refused``."""
    if not args or args[0] not in RULES:
        raise Refused(f"unknown subcommand {args[0]!r}\n{USAGE}" if args else USAGE)
    sub, rest = args[0], args[1:]
    rules = RULES[sub]
    i = 0
    while i < len(rest):
        arg = rest[i]
        i += 1
        if arg == "--":
            break  # only paths (or a grep pattern) follow: git reads no option after it
        if not arg.startswith("-") or arg in rules.flags:
            continue
        name, eq, value = arg.partition("=")
        if eq and name in rules.attached:
            if name in ("--format", "--pretty") and not _safe_format(value):
                raise Refused(f"blast code {sub}: {arg!r} is not allowed: use a built-in format name or a format "
                              "string without %G (signature) placeholders")
            continue
        if any(re.fullmatch(p, arg) for p in rules.patterns):
            continue
        if arg in rules.valued:
            if i >= len(rest) or (rest[i].startswith("-") and arg != "-e"):
                raise Refused(f"blast code {sub}: {arg} needs a value (not starting with '-')")
            i += 1
            continue
        if not arg.startswith("--") and arg[:2] in rules.valued:
            continue  # -n5, -Sword, -L1,5:file
        raise Refused(f"blast code {sub}: option {arg!r} is not allowed")
    return ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "log.showSignature=false",
            "-c", "format.pretty=medium", "-c", "diff.autoRefreshIndex=false", sub, *rules.forced, *rest]


def main(args: List[str]) -> int:
    if args[:1] in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    try:
        cmd = git_argv(args)
    except Refused as e:
        print(e, file=sys.stderr)
        return 2
    sys.stdout.flush()
    return subprocess.run(cmd, env=git_env(), stdin=subprocess.DEVNULL).returncode


def git_env() -> dict:
    """The environment of the git command: no pager or external diff, nothing that writes."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_EXTERNAL_DIFF", "GIT_PAGER", "PAGER")}
    env.update(GIT_PAGER="cat", PAGER="cat", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    return env


__all__ = ["RULES", "Refused", "git_argv", "git_env", "main"]
