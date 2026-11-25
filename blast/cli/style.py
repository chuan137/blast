"""Terminal color for ``blast`` output.

Color is on only when stdout is a terminal, ``NO_COLOR`` is unset and ``TERM`` is not ``dumb``;
``FORCE_COLOR`` turns it on anyway. Agents run ``blast`` through a pipe, so what they read stays
plain text. Pad a cell first (``f"{x:<8}"``), then color it, so columns stay aligned.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from typing import List, Optional

_CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "blue": "34",
          "magenta": "35", "cyan": "36"}


def enabled() -> bool:
    if os.environ.get("FORCE_COLOR"):
        return True
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


_ANSI = re.compile(r"\033\[[0-9;]*m")


def width() -> Optional[int]:
    """The terminal's width when stdout is a terminal, else None (no wrapping or cutting)."""
    try:
        if not sys.stdout.isatty():
            return None
    except (AttributeError, ValueError):
        return None
    return max(40, shutil.get_terminal_size().columns)


def visible_len(text: str) -> int:
    return len(_ANSI.sub("", text))


def wrap(text: str, indent: str = "", first: str = "", *styles: str) -> List[str]:
    """``first + text`` wrapped to the terminal, later lines indented by ``indent``; explicit
    newlines are kept (each later line prefixed with ``indent``, blank lines left empty).
    ``styles`` color the text (each line's part), not the prefix."""
    w = width()
    raw_lines = text.splitlines() if "\n" in text else [text]
    out: List[str] = []
    for li, ln in enumerate(raw_lines):
        prefix = first if li == 0 else indent
        if not ln.strip():
            out.append(first.rstrip() if li == 0 and first.strip() else "")
            continue
        if w is None or visible_len(prefix) + len(ln) <= w:
            out.append(prefix + paint(ln, *styles))
            continue
        lead = ln[:len(ln) - len(ln.lstrip(" "))]
        cont = indent + lead + ("  " if re.match(r"^(?:[-*+•]|\d+[.)])\s+", ln.lstrip(" ")) else "")
        rows: List[List[str]] = [[]]
        used = visible_len(prefix) + len(lead)
        for word in ln.split():
            if rows[-1] and used + 1 + len(word) > w:
                rows.append([])
                used = len(cont)
            used += len(word) + (1 if rows[-1] else 0)
            rows[-1].append(word)
        for ri, r in enumerate(rows):
            p = (prefix + lead) if ri == 0 else cont
            out.append(p + paint(" ".join(r), *styles))
    return out


def fit(lines: List[str]) -> List[str]:
    """Each line cut to the terminal width with an ellipsis (ANSI codes kept intact); unchanged
    when stdout is not a terminal."""
    w = width()
    if w is None:
        return lines
    return [_cut(line, w) if visible_len(line) > w else line for line in lines]


def _cut(line: str, w: int) -> str:
    out, seen, pos = [], 0, 0
    for m in _ANSI.finditer(line):
        chunk = line[pos:m.start()]
        if seen + len(chunk) >= w:
            out.append(chunk[:w - 1 - seen])
            return "".join(out) + "…" + ("\033[0m" if enabled() else "")
        out.append(chunk)
        out.append(m.group())
        seen += len(chunk)
        pos = m.end()
    chunk = line[pos:]
    out.append(chunk[:max(0, w - 1 - seen)])
    return "".join(out) + "…" + ("\033[0m" if enabled() else "")


def paint(text: str, *styles: str) -> str:
    """``text`` wrapped in the ANSI codes of ``styles`` when color is on, else ``text``."""
    codes = ";".join(_CODES[s] for s in styles if s in _CODES)
    if not codes or not text or not enabled():
        return text
    return f"\033[{codes}m{text}\033[0m"


STATUS_STYLE = {"RESOLVED": ("green",), "ABANDONED": ("red",), "BUDGET_LIMITED": ("yellow",),
                "draft": ("dim",), "running": ("blue", "bold"), "paused": ("yellow", "bold"),
                "blocked": ("red", "bold")}

STATE_STYLE = {"running": ("blue", "bold"), "ready": ("cyan",), "waiting": ("dim",),
               "blocked": ("red", "bold"), "done": ("green",), "dropped": ("dim",)}

ACTION_STYLE = {"REPORT": ("green",), "BLOCKED": ("red",), "DROP": ("dim",), "RETRY": ("yellow",),
                "RESOLVE_TASK": ("bold",), "HUMAN_REPLY": ("yellow",), "ITEM": ("dim",)}


def status(text: str, width: int = 0) -> str:
    word = text.strip()
    if word.startswith("closed · "):  # a closed task is styled by its outcome
        word = word[len("closed · "):]
    return paint(f"{text:<{width}}", *STATUS_STYLE.get(word, ()))


def state(text: str, width: int = 0) -> str:
    return paint(f"{text:<{width}}", *STATE_STYLE.get(text.strip(), ()))


def action(text: str, width: int = 0) -> str:
    return paint(f"{text:<{width}}", *ACTION_STYLE.get(text.strip(), ()))
