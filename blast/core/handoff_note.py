"""The handoff note of a work item: what a REPORT, BLOCKED or YIELD record leaves to whoever goes on.

``render`` derives it from board records alone, so a fresh prompt renders it again and never reads the
file. ``refs/<task>/handoff-<stem>.md`` is a copy of the latest one, written after the record is on the
board; a failed write is only logged. The text quotes agents: a prompt carries it as untrusted.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .common import summary_title
from .forms import ARTIFACT_REF_RE
from .items import BLOCKED, REPORT, YIELD, step_gits
from .items.view import attached_files, tests_line, thaw

log = logging.getLogger("blast.core")

NOTE_ACTIONS = (REPORT, BLOCKED, YIELD)


def file_stem(key: str) -> str:
    """The file name stem of item ``key``, one per key, also where the file system ignores case.
    A lower-case key stays readable (``/`` becomes ``+``); any other carries a hash after ``=``."""
    if len(key) <= 80 and re.fullmatch(r"[a-z0-9._@/-]+", key):
        return key.replace("/", "+")
    slug = re.sub(r"[^a-z0-9._-]", "_", key.lower())[:80]
    return f"{slug}={hashlib.sha256(key.encode()).hexdigest()[:12]}"


def is_note_file(name: str) -> bool:
    """Whether ``name``, relative to a task's refs directory, is a handoff note."""
    return name.startswith("handoff-") and name.endswith(".md") and "/" not in name


def _readable(kind: Any, value: str) -> bool:
    """Whether ``blast bb ref <value>`` shows a ref in full: a board record, task, memory or refs file.
    A url, pr, commit or repo path stays in its record."""
    if kind == "file":
        return value == "MEMORY.md" or re.match(r"(?:[^/:]+:)?refs/", value) is not None
    return kind in ("record", "task", "memory")


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def render(task_state: Mapping[str, Any], record: Mapping[str, Any]) -> str:
    """The note of ``record`` (a REPORT, BLOCKED or YIELD of ``task_state``): an index of done, unresolved
    and blocked, refs by priority, next step. It quotes titles only; every body stays behind its ref."""
    entries = task_state.get("entries") or ()
    action, key, rid = record["action"], str(record.get("item")), str(record.get("id"))
    form = thaw(record.get("form")) or {}
    title = _one_line(summary_title(thaw(record.get("summary")))) or "(no summary)"
    rows: List[Tuple[int, str, str]] = [
        (1 if action in (BLOCKED, YIELD) else 2, rid, f"the {action} of `{key}` in full")]
    done = [f"- {title} ({rid})"]
    unresolved: List[str] = []
    if action == BLOCKED:
        done, unresolved = [], [f"- Blocked: {title} ({rid})"]
        step = f"Resolve the blocker, then retry `{key}`."
    elif action == YIELD:
        children = ", ".join(f"`{k}`" for k in record.get("children") or ())
        unresolved = [f"- Delegated to: {children}"]
        step = f"Continue `{key}` with the results of the sub-items."
    else:
        verdict = _one_line(record.get("verdict") or form.get("verdict"))
        if verdict.lower() in ("fail", "redesign"):
            found = attached_files({"form": {"findings": form.get("findings")}})
            where = next((v for v in found if _readable("file", v)), rid)
            rows.append((1, where, "review findings"))
            unresolved = [f"- Verdict: {verdict}; details in `{where}`"]
        elif verdict:
            unresolved = [f"- Verdict: {verdict} ({rid})"]
        nxt = record.get("next")
        nxt = ", ".join(map(str, nxt)) if isinstance(nxt, (list, tuple)) else nxt
        step = f"Next on the board: {nxt}." if nxt else "No next step is recorded."

    for name, value in form.items():
        rows += [(2, v, f"form field `{name}`")
                 for v in attached_files({"form": {name: value}}) if _readable("file", v)]
    diff = (step_gits(entries).get(key) or {}).get("diff_ref")
    if diff:
        rows.append((2, diff, f"diff of `{key}`"))
    tests = ARTIFACT_REF_RE.search(tests_line(form) or "")
    if tests:
        rows.append((3, tests.group(2), "test results"))
    rows += [(3, str(r.get("value")), "cited by the record") for r in thaw(record.get("refs")) or ()
             if _readable(r.get("type"), str(r.get("value")))]

    refs: Dict[str, str] = {}
    for rank, value, use in sorted(rows, key=lambda row: row[0]):  # stable: the first of a value ranks highest
        refs.setdefault(value, f"- P{rank} `{value}` — {use}")

    out = [f"Handoff from `{key}`: {action} {rid}. Read the P1 refs first and the others only as needed, "
           "with `blast bb ref <value>`."]
    for head, body in (("Done", done), ("Unresolved and blocked", unresolved), ("Read first", list(refs.values())),
                       ("Next step", [step])):
        out += ["", f"## {head}", *(body or ["(nothing recorded)"])]
    return "\n".join(out) + "\n"


def write(refs_dir: Path, task_state: Mapping[str, Any], records: List[Dict[str, Any]]) -> None:
    """Write the note of each REPORT, BLOCKED or YIELD in ``records`` (later ones win). Call under the
    board lock, after the records are on the board. Never raises: the board write has happened."""
    for record in records:
        if record.get("action") not in NOTE_ACTIONS or not record.get("item"):
            continue
        temp: Optional[str] = None
        try:
            if refs_dir.is_symlink():
                raise OSError(f"refusing linked refs directory {refs_dir}")
            text = render(task_state, record)
            refs_dir.mkdir(parents=True, exist_ok=True)
            # A fresh temporary file, then a rename: a symlink at either name is never followed.
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=refs_dir, suffix=".tmp",
                                             delete=False) as stream:
                temp = stream.name
                stream.write(text)
            os.replace(temp, refs_dir / f"handoff-{file_stem(str(record['item']))}.md")
        except Exception:
            log.warning("cannot write the handoff note of %s", record.get("id"), exc_info=True)
            if temp:
                Path(temp).unlink(missing_ok=True)
