"""blast CLI: common commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core import (
    BlastEngine,
    normalize_tags,
)
from ..core.common import (
    TITLE_MAX_CHARS, parse_ref, split_summary, summary_of, task_label,
    validate_summary,
)
from ..core.runs import RUN_ID_ENV
from ..core.items import (
    blocked_items,
)
from ..core.projects import (
    NoProjectError,
    default_home,
    list_projects,
    resolve_project,
)




CLOSED = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")


class CliError(Exception):
    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- helpers

_stdin_used = False  # reset by main(): one argument of a call may read stdin


def _read_stdin() -> str:
    global _stdin_used
    if _stdin_used:
        raise CliError("only one argument of a call may read stdin (-): pass the others inline, or write long text "
                       "as sections of --form -")
    _stdin_used = True
    return sys.stdin.read()


def _text(value: Optional[str]) -> Optional[str]:
    """Literal text, '-' for stdin, or '@path' for a file."""
    if value is None:
        return None
    if value == "-":
        return _read_stdin()
    if value.startswith("@") and len(value) > 1:
        p = Path(value[1:]).expanduser()
        try:
            return p.read_text(encoding="utf-8")
        except OSError as e:
            raise CliError(f"cannot read {p}: {e.strerror}")
    return value


def _json_arg(value: Optional[str], what: str) -> Any:
    raw = _text(value)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise CliError(f"{what} is not valid JSON: {e}")


def _split_ids(values: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        out.extend(x.strip() for x in v.split(",") if x.strip())
    return out


def _summary(text: Optional[str], points: Optional[List[str]] = None, *, what: str = "--summary",
             required: bool = True) -> Optional[Dict[str, Any]]:
    """``--summary TITLE`` and its ``--point``s as ``{"title", "points"}``: a multi-line text (or @file)
    splits, line 1 the title and every other non-empty line a point. None when not ``required`` and empty.
    A ``--reason`` or ``--note`` (``what``) may be one long line: its first sentence becomes the title
    (``summary_of``); a ``--summary`` title over 160 chars is refused."""
    if not (text or "").strip():
        if points:
            raise CliError(f"--point goes with {what}: the title comes first")
        if required:
            raise CliError(f"{what} is required: a one-line title (and --point for the details)")
        return None
    try:
        if what == "--summary":
            return validate_summary(split_summary(text, points))
        s = summary_of(text)
        return validate_summary({"title": s["title"], "points": s["points"] + [p for p in points or () if p.strip()]})
    except ValueError as e:
        raise CliError(f"{what}: {e}")


def _refs(eng: Optional[BlastEngine], values: Optional[List[str]]) -> List[Dict[str, str]]:
    """``--ref`` values (repeatable; comma-separated except in a URL) as typed refs (``parse_ref``)."""
    projects = [p.id for p in list_projects(eng.root)] if eng is not None and values else []
    out: List[Dict[str, str]] = []
    for v in values or []:
        parts = [v] if "://" in v else v.split(",")
        for x in parts:
            if x.strip():
                try:
                    out.append(parse_ref(x, projects))
                except ValueError as e:
                    raise CliError(f"--ref: {e}")
    return out


def _title_goal(text: str) -> tuple:
    """(title, goal) of free text a person typed as one thing (a question): text that fits a title is the
    title alone; else the title is its first line, cut at a sentence or a word, and the goal the whole text."""
    text = (text or "").strip()
    if "\n" not in text and len(text) <= TITLE_MAX_CHARS:
        return text, ""
    first = text.splitlines()[0].strip()
    if len(first) > TITLE_MAX_CHARS:
        m = re.search(r"[.!?](?=\s)", first[:TITLE_MAX_CHARS])
        first = first[:m.end()] if m and m.start() >= 16 else first[:TITLE_MAX_CHARS - 1].rsplit(" ", 1)[0] + "…"
    return first, text


def _author(args: argparse.Namespace, default: Optional[str] = None) -> str:
    """Who writes: --author, else $BLAST_AUTHOR (set for every agent run), else ``default``."""
    return args.author or os.environ.get("BLAST_AUTHOR") or default or "agent"


def _via(args: argparse.Namespace, author: str) -> Optional[str]:
    """Who typed a person's words for them: --via (empty: nobody), else "claude" when this runs inside an
    interactive Claude Code session ($CLAUDECODE) writing as someone other than an agent. Agent runs set
    $BLAST_AUTHOR and write as themselves, so they never get one."""
    given = getattr(args, "via", None)
    if given is not None:
        return given.strip() or None
    if os.environ.get("CLAUDECODE") and not os.environ.get("BLAST_AUTHOR") and author != "agent":
        return "claude"
    return None


def _typed_for_a_person() -> bool:
    """True inside an interactive Claude Code session ($CLAUDECODE), not an agent run ($BLAST_AUTHOR):
    what it declares is the person's goal, typed by Claude."""
    return bool(os.environ.get("CLAUDECODE")) and not os.environ.get("BLAST_AUTHOR")


def _is_open(t: Dict[str, Any]) -> bool:
    return t["run"] != "closed"


def _closed_label(outcome: Optional[str]) -> str:
    """How a closed task reads everywhere: ``closed · OUTCOME``."""
    return f"closed · {outcome}" if outcome else "closed"


def _resolve_task(eng: BlastEngine, given: Optional[str]) -> str:
    """TASK as typed: an id (t12), a number (12, #12) or words of its title."""
    tid = given or os.environ.get("BLAST_TASK")
    if tid:
        try:
            return eng.find_task(tid)
        except LookupError as e:
            raise CliError(f"{e} (blast bb ls --all)")
    tasks = eng.get_blackboard_state()["tasks"]
    open_ids = [k for k, t in tasks.items() if _is_open(t)]
    if len(open_ids) == 1:
        return open_ids[0]
    if not open_ids:
        raise CliError("no open task; pass TASK or declare one (blast bb declare)")
    raise CliError("several open tasks, pass one: " + "; ".join(f"{k} {tasks[k]['title']!r}" for k in open_ids))


def _label(t: Dict[str, Any]) -> str:
    """The task id, t<n>."""
    return task_label(t["task"])


def _flag(t: Dict[str, Any]) -> str:
    """A task's status as the data says it: ``blocked`` for an open task holding a live blocked item
    (it waits for a person to retry or drop it; derived, docs/design/blocked-item-report.md §2.3), else
    its run setting (draft, running, paused), or once closed its outcome (RESOLVED, ABANDONED,
    BUDGET_LIMITED)."""
    if t["run"] == "closed":
        return t["outcome"] or "closed"
    return "blocked" if blocked_items(t) else t["run"]


def _agent_run() -> Optional[Dict[str, Optional[str]]]:
    """The agent run this process belongs to (None for a person): what the engine's report, block
    and yield check their target item against."""
    run_id, item = os.environ.get(RUN_ID_ENV), os.environ.get("BLAST_ITEM")
    return {"run_id": run_id, "item": item} if run_id or item else None


# --------------------------------------------------------------------------- bb commands

def _tags(values: Optional[List[str]]) -> List[str]:
    """Repeatable, comma-separable tag options, normalized (lowercase, stripped).
    An empty piece ("", " ", "a,,b") is an error, not silently dropped."""
    try:
        return normalize_tags([piece for v in values or [] for piece in v.split(",")])
    except ValueError as e:
        raise CliError(str(e))


def _derive_key(title: str, taken) -> str:
    """A short key from ``title``: its first words, lowercase, `-` separated, made unique
    against ``taken`` with -2, -3, ..."""
    words = re.findall(r"[a-z0-9]+", title.lower())
    base = "-".join(words[:4])[:32].strip("-") or "item"
    key, n = base, 2
    while key in taken:
        key, n = f"{base}-{n}", n + 1
    return key


# --------------------------------------------------------------------------- projects

def _home(args) -> Path:
    return default_home(args.home)


def _project_arg(args) -> Optional[str]:
    return getattr(args, "project_sub", None) or getattr(args, "project", None)


def _engine(args) -> BlastEngine:
    """An engine on the resolved project. Commands with project_mode="optional" fall back
    to an unbound engine (long-term memory only) when no project matches."""
    home = default_home(args.home)
    try:
        proj, _ = resolve_project(home, explicit=_project_arg(args))
    except NoProjectError:
        if getattr(args, "project_mode", "required") == "optional":
            return BlastEngine(str(home), project="")
        raise
    return BlastEngine(str(home), project=proj.id)
