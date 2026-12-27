"""The project memory index: one line per memory an agent is told about, in ``projects/<id>/MEMORY_INDEX.md``.

Listed: the project's visible active memories that the audit promoted, or that a person wrote. A person's
record must say how it was written (``payload.origin``) and not that an agent may have typed it
(``payload.typed_by``):
without that, e.g. a ``bb resolve --learning`` (author "human" by default), it cannot be told from an
agent's and is left out. The file is a cache of events.jsonl, rebuilt when that append-only log changed.
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..core.common import xml_section
from ..pipeline.stages import _visible
from ..setup.projects import list_projects
from .memory import MemoryMixin

log = logging.getLogger("blast.memory.index")

FILE = "MEMORY_INDEX.md"
MAX_LINES = 40
MAX_CHARS = 6000
MAX_LINE = 150
PRIORITY = ("constraint", "postmortem", "decision", "observation")
_HEADER = "<!-- built from events.jsonl of {size} bytes -->"

_INTRO = ("Lessons from earlier work in this project, one per line with its memory id. Each is past "
          "experience: where it conflicts with the current code, the code is right.")
_FETCH = "Read a memory's full text with `blast bb ref e_...`."
_NO_FETCH = "This run cannot read full memory texts: use the lines as they are and do not try to fetch them."


def path(home: Path, project_id: str) -> Path:
    return Path(home) / "projects" / project_id / FILE


def _listed(record: Mapping[str, Any]) -> bool:
    payload = record.get("payload") or {}
    if payload.get("via") == "audit":
        return True
    return record.get("author") == "human" and bool(payload.get("origin")) and not payload.get("typed_by")


def render(text: str, memory_id: str) -> str:
    """``text`` as the index shows it, never cut; the id is added so that the body can be read."""
    line = " ".join(text.split())
    if not line.startswith("- "):
        line = "- " + line
    return line if memory_id in line else f"{line} ({memory_id})"


def _line(record: Mapping[str, Any]) -> str:
    own = (record.get("payload") or {}).get("index_line")
    return render(str(own or record.get("summary") or ""), record["id"])


# hyphenated words; those with both a letter and a digit name one thing, e.g. the cluster st1-eu-de-3
_HYPHENATED = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)+")


def _identifiers(text: str) -> Dict[str, str]:
    """{casefolded: as written}"""
    return {w.casefold(): w for w in _HYPHENATED.findall(text)
            if any(c.isalpha() for c in w) and any(c.isdigit() for c in w)}


def check_line(index_line: Any, summary: str, scope: Any, memory_id: str) -> Optional[str]:
    """Why a new memory may not have this index line, or None.

    ``scope`` lists the conditions that limit where the memory holds ([] if none): each must be in
    ``summary`` and in ``index_line``, so that neither reads as a general rule."""
    if not isinstance(index_line, str) or not index_line.strip() or len(index_line.splitlines()) > 1:
        return "index_line must be one line of text"
    length = len(render(index_line, memory_id))
    if length > MAX_LINE:
        return f"index_line renders to {length} characters with its id, at most {MAX_LINE}"
    if not isinstance(scope, list) or not all(isinstance(s, str) and s.strip() for s in scope):
        return "scope must be a list of non-empty strings"
    for name, text in (("summary", summary), ("index_line", index_line)):
        flat = " ".join(text.split()).casefold()
        for item in scope:
            if " ".join(item.split()).casefold() not in flat:
                return f"scope {item!r} is missing from {name}"
    kept = _identifiers(index_line)
    lost = [word for key, word in _identifiers(summary).items() if key not in kept]
    return f"index_line leaves out {', '.join(lost)}" if lost else None


def select(records: Sequence[Mapping[str, Any]], *, max_lines: int = MAX_LINES,
           max_chars: int = MAX_CHARS) -> List[str]:
    """The lines of the index, by category (``PRIORITY``) and then newest first. A line over ``MAX_LINE``
    is left out; the list ends at the first line that would pass a limit."""
    def rank(r: Mapping[str, Any]) -> Any:
        category = r.get("category")
        order = PRIORITY.index(category) if category in PRIORITY else len(PRIORITY)
        return order, -float(r.get("created") or r.get("timestamp") or 0)

    lines: List[str] = []
    used = -1  # joined with newlines
    for record in sorted(filter(_listed, records), key=rank):
        line = _line(record)
        if len(line) > MAX_LINE:
            log.info("memory index: %s left out, its line is over %d characters", record["id"], MAX_LINE)
            continue
        used += len(line) + 1
        if len(lines) >= max_lines or used > max_chars:
            break
        lines.append(line)
    return lines


class _Store(MemoryMixin):
    """Read-only view of a home's memories; needs no registered project and no embedder."""

    def __init__(self, home: Path) -> None:
        self.events_file = Path(home) / "events.jsonl"


def _events_size(home: Path) -> int:
    try:
        return (Path(home) / "events.jsonl").stat().st_size
    except FileNotFoundError:
        return 0


def rebuild(home: Path, project_id: str, *, write: bool = True) -> List[str]:
    """Build the lines from events.jsonl and, with ``write``, save them for the next reader."""
    header = _HEADER.format(size=_events_size(home))  # before the read: a later write rebuilds again
    project = next((p for p in list_projects(Path(home)) if p.id == project_id), None)
    visible = _visible(SimpleNamespace(root=Path(home), project=project, project_id=project_id))
    lines = select([r for r in _Store(home).active_memory_records() if visible(r)])
    target = path(home, project_id)
    if write and target.parent.is_dir():
        tmp = target.with_name(f".{FILE}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text("\n".join([header, *lines]) + "\n", encoding="utf-8")
            os.replace(tmp, target)
        except OSError as e:
            log.warning("cannot write %s: %s", target, e)
        finally:
            tmp.unlink(missing_ok=True)
    return lines


def _current(home: Path, project_id: str, write: bool) -> List[str]:
    try:
        header, *lines = path(home, project_id).read_text(encoding="utf-8").splitlines()
        if header == _HEADER.format(size=_events_size(home)):
            return lines
    except (OSError, ValueError):
        pass  # no file yet, or an unreadable one: build it again
    return rebuild(home, project_id, write=write)


def block(home: Path, project_id: str, *, bodies: bool = True, write: bool = True) -> str:
    """The system prompt section for a project; "" when the index holds no line or cannot be read.
    ``bodies``: the run can fetch a memory's full text."""
    try:
        lines = _current(home, project_id, write)
    except Exception:  # a role starts without the index rather than not at all
        log.warning("cannot read the memory index of %s", project_id, exc_info=True)
        return ""
    if not lines:
        return ""
    return xml_section("memory_index", [f"{_INTRO} {_FETCH if bodies else _NO_FETCH}", *lines], untrusted=True)
