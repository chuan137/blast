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
from typing import Any, Dict, List, Mapping, Optional

from .common import summary_points, summary_title
from .items import BLOCKED, REPORT, YIELD, items_of, step_gits
from .items.view import attached_files, diff_line, tests_line, thaw

log = logging.getLogger("blast.core")

NOTE_ACTIONS = (REPORT, BLOCKED, YIELD)
_FINDINGS_CHARS = 600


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


def _summary(record: Mapping[str, Any]) -> List[str]:
    summary = thaw(record.get("summary"))
    title = summary_title(summary)
    return ([title] if title else []) + [f"- {p}" for p in summary_points(summary)]


def render(task_state: Mapping[str, Any], record: Mapping[str, Any]) -> str:
    """The note of ``record`` (a REPORT, BLOCKED or YIELD of ``task_state``): done, unresolved and blocked,
    refs to read first, next step."""
    entries = task_state.get("entries") or ()
    action, key, rid = record["action"], str(record.get("item")), str(record.get("id"))
    form = thaw(record.get("form")) or {}
    done: List[str] = []
    unresolved: List[str] = []
    if action == BLOCKED:
        unresolved = ["Blocked:", *_summary(record)]
        step = f"Resolve the blocker, then retry `{key}`."
    elif action == YIELD:
        done = _summary(record)
        items = items_of(entries)
        unresolved = ["Delegated to sub-items:"] + [
            f"- `{k}`" + (f": {items[k].title}" if k in items else "") for k in record.get("children") or ()]
        step = f"Continue `{key}` with the results of the sub-items."
    else:
        done = _summary(record)
        verdict = record.get("verdict") or form.get("verdict")
        if verdict:
            unresolved.append(f"Verdict: {verdict}")
        findings = form.get("findings")
        if str(verdict).lower() in ("fail", "redesign") and findings:
            text = findings.get("preview") if isinstance(findings, Mapping) else findings
            if text:
                unresolved.append(str(text)[:_FINDINGS_CHARS])
        nxt = record.get("next")
        nxt = ", ".join(map(str, nxt)) if isinstance(nxt, (list, tuple)) else nxt
        step = f"Next on the board: {nxt}." if nxt else "No next step is recorded."

    values = [rid, *attached_files(record)]
    values += [r["value"] for r in thaw(record.get("refs")) or () if r.get("type") == "record"]
    # Bare values: ``<materials>`` already gives the command of each row.
    refs = ["Read one with `blast bb ref <value>`:"] + [f"- `{v}`" for v in dict.fromkeys(values)]
    tests = tests_line(form)
    if tests:
        refs.append(f"- {tests}")
    diff = diff_line(step_gits(entries).get(key))
    if diff:
        refs.append(f"- {diff}")

    out = [f"Handoff from `{key}`: {action} {rid}"]
    for head, body in (("Done", done), ("Unresolved and blocked", unresolved), ("Read first", refs),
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
