"""The materials list of a run's first prompt: one row per thing to read, most relevant first.

A row is ``source | change | one-line summary | size | command``. The command is always
``blast bb ref refs/<task>/<file>``, which the sandbox gateway serves too, so an upstream REPORT is
first written to ``refs/<task>/<file_stem(key)>.report.md``. In a resumed session, a file the session has read in
full (``ledger.seen``) and that has not changed since keeps only a short row with its command.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional

from ..core.common import summary_title
from ..core.items import diff_line, tests_line, thaw
from ..core.projects import load_project, resolve_task_ref
from . import testrun

log = logging.getLogger("blast.agents")

MANIFEST_ROWS = 24
_SUMMARY_CHARS = 100
# Relevance, most relevant first.
_INCREMENT, _CHANGED, _OWN, _UNCHANGED = range(4)


class _Row(NamedTuple):
    rank: int
    required: bool  # never cut by the row budget
    text: str
    sent: Optional[Dict[str, Any]] = None  # what the run's record says about this row (``ledger``)


def _one_line(text: Any, limit: int = _SUMMARY_CHARS) -> str:
    line = " ".join(str(text or "").split())
    return line[:limit - 1] + "…" if len(line) > limit else line


def file_stem(key: str) -> str:
    """The file name stem of item ``key``, one per key, also where the file system ignores case.
    A lower-case key stays readable (``/`` becomes ``+``); any other carries a hash after ``=``."""
    if len(key) <= 80 and re.fullmatch(r"[a-z0-9._@/-]+", key):
        return key.replace("/", "+")
    slug = re.sub(r"[^a-z0-9._-]", "_", key.lower())[:80]
    return f"{slug}={hashlib.sha256(key.encode()).hexdigest()[:12]}"


def _size(chars: int) -> str:
    return f"{chars} B" if chars < 1000 else f"{chars / 1000:.1f} kB"


class _Refs:
    """The task's refs directory. ``root`` is None when the project cannot be loaded."""

    def __init__(self, home: Any, project: str, task: str) -> None:
        self.task = task
        self.root: Optional[Path] = None
        try:
            self.project = load_project(Path(home), project)
            root = self.project.refs_dir(task)
            if not root.is_symlink():
                self.root = root
        except Exception:
            pass

    def path(self, ref: str) -> Optional[Path]:
        """The file of ``refs/<task>/<rest>``; None for anything outside this task's refs, by name or
        through a symlink (the check ``blast bb ref`` makes)."""
        parts = str(ref).split("/")
        if self.root is None or parts[:2] != ["refs", self.task] or ".." in parts:
            return None
        try:
            return resolve_task_ref(self.project, ref)
        except (ValueError, OSError, RuntimeError):
            return None

    def size(self, ref: str) -> str:
        path = self.path(ref)
        try:
            return _size(path.stat().st_size) if path else "size unknown"
        except OSError:
            return "missing"

    def fingerprint(self, ref: str) -> Dict[str, Any]:
        """``sha`` of the file's bytes and ``chars`` of its text, as ``blast bb ref`` counts them; {} if unreadable."""
        path = self.path(ref)
        try:
            data = path.read_bytes()  # type: ignore[union-attr]
            chars = len(path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
        except (OSError, AttributeError, UnicodeError):
            return {}
        return {"sha": hashlib.sha256(data).hexdigest()[:16], "chars": chars}

    def head(self, ref: str) -> str:
        path = self.path(ref)
        try:
            with path.open(encoding="utf-8", errors="replace") as stream:  # type: ignore[union-attr]
                return _one_line(stream.read(512))
        except (OSError, AttributeError):
            return "(unreadable)"

    def write(self, name: str, text: str) -> Optional[str]:
        """Atomically write ``refs/<task>/<name>``; the ref, or None when it cannot be written."""
        if self.root is None:
            return None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            # A fresh temporary file, then a rename: a symlink at either name is never followed.
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.root, suffix=".tmp",
                                             delete=False) as stream:
                stream.write(text)
            os.replace(stream.name, self.root / name)
        except OSError:
            log.warning("task %s: cannot write material %s", self.task, name, exc_info=True)
            return None
        return f"refs/{self.task}/{name}"

    def tests(self, key: str) -> Optional[str]:
        ref = f"refs/{self.task}/{key.replace('/', '_')}.tests.json"
        path = self.path(ref)
        return ref if path and path.is_file() else None


def _row(source: str, change: str, summary: str, size: str, ref: str) -> str:
    return f"- {source} | {change} | {summary} | {size} | `blast bb ref {shlex.quote(ref)}`"


def _tests_summary(refs: _Refs, ref: str) -> str:
    try:
        res = json.loads(refs.path(ref).read_text(encoding="utf-8"))  # type: ignore[union-attr]
        return testrun.summary_line(res)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "(unreadable)"


def _diff_summary(git: Mapping[str, Any]) -> str:
    return f"{len(git.get('files') or ())} files, +{git.get('added') or 0}/-{git.get('deleted') or 0}"


def _attached(entry: Mapping[str, Any]) -> List[str]:
    """The files a REPORT stored as field values or cited, in order."""
    values: List[Any] = []
    for value in (entry.get("form") or {}).values():
        values += value if isinstance(value, list) else [value]
    values += entry.get("refs") or []
    return list(dict.fromkeys(v["value"] for v in values
                              if isinstance(v, Mapping) and v.get("type") == "file" and isinstance(v.get("value"), str)))


def manifest_lines(home: Any, project: str, task: str, work: Mapping[str, Any],
                   render: Callable[[Mapping[str, Any]], List[str]], *, own: bool = True,
                   increment: Optional[Mapping[str, Any]] = None, seen: Optional[Mapping[str, Any]] = None,
                   disclosed: Optional[List[Dict[str, Any]]] = None, budget: bool = True) -> List[str]:
    """The ``<materials>`` lines of ``work`` (``core.items.item_work``); [] when there is nothing to read.

    ``render`` gives a REPORT's full text (``prompting.step_output_lines``). ``own``: include what
    this item itself left (a fresh session). ``increment``: the diff since this review's last one.
    ``seen``: what the resumed session read in full (``ledger.seen``); None shortens nothing.
    ``disclosed`` receives one record per row sent. ``budget`` False: no row is cut."""
    work = thaw(work)
    refs = _Refs(home, project, task)
    rows: List[_Row] = []
    listed: set = set()
    known = (seen or {}).get("materials") or set()

    def add(rank: int, required: bool, source: str, change: str, summary: str, ref: str,
            shorten: bool = True, **facts: Any) -> None:
        if ref in listed:
            return
        listed.add(ref)
        sent = {"ref": ref, "level": "line", **refs.fingerprint(ref), **facts}
        if shorten and (ref, sent.get("sha")) in known:
            text = f"- {source} | read in full earlier in this session | `blast bb ref {shlex.quote(ref)}`"
        else:
            text = _row(source, change, summary, refs.size(ref), ref)
        rows.append(_Row(rank, required, text, sent))

    def report(entry: Mapping[str, Any], rank: int, change: str, who: str) -> None:
        key, rid = str(entry.get("item")), entry.get("report")
        head = f"{who} REPORT {rid}" if rid else f"{who} (no REPORT)"
        title = _one_line(summary_title(entry.get("summary")) or "(no summary)")
        body = "\n".join([f"{key} ({'REPORT ' + rid if rid else 'no REPORT'})"] + render(entry)) + "\n"
        ref = refs.write(f"{file_stem(key)}.report.md", body)
        if ref:
            add(rank, True, head, change, title, ref, item=key, **({"report": rid} if rid else {}))
        else:  # no file to point at: keep the content in the prompt
            rows.append(_Row(rank, True, "\n".join([f"- {head} | {change} | {title}"] + ["    " + l for l in body.splitlines()[1:]]),
                             {"item": key, "level": "full", **({"report": rid} if rid else {})}))

    def outputs(entry: Mapping[str, Any], rank: int, change: str, who: str, mine: bool = False) -> None:
        key, git = str(entry.get("item")), entry.get("git") or {}
        if entry.get("report") or not mine:
            report(entry, rank, change, who)
        if diff_line(git):
            add(rank, True, f"{who} diff", change, _diff_summary(git), git["diff_ref"])
        cited = (tests_line(entry.get("form")) or "").split()  # "tests: <ref> (stats)"
        tests = cited[1] if len(cited) > 1 and refs.path(cited[1]) else refs.tests(key)
        if tests:
            add(rank, True, f"{who} tests", change, _tests_summary(refs, tests), tests)
        for ref in _attached(entry):
            if refs.path(ref):
                add(rank, False, f"{who} file", change, refs.head(ref), ref)

    if increment:
        add(_INCREMENT, True, "cumulative diff", "since your last review", _diff_summary(increment), increment["ref"],
            shorten=False, **({"base": increment["base"]} if increment.get("base") else {}))

    me = work.get("item")
    changed = set(work.get("changed") or ())
    if work.get("delegated"):
        changed.add(work["delegated"])
    done: set = {me}
    for entry in list(work.get("after") or ()) + list(work.get("before") or ()) + list(work.get("materials") or ()):
        key = entry.get("item")
        if key in done:
            continue
        done.add(key)
        if not work.get("ran_before"):
            rank, change = _CHANGED, "new"
        elif key in changed:
            rank, change = _CHANGED, "changed since your last run"
        else:
            rank, change = _UNCHANGED, "unchanged since your last run"
        outputs(entry, rank, change, f"`{key}`")

    if own and me:
        previous = {**(work.get("previous") or {}), "item": me}
        if work.get("own_git"):
            previous["git"] = work["own_git"]
        outputs(previous, _OWN, "your previous turn", "your own", mine=True)

    if not rows:
        return []
    rows.sort(key=lambda r: r.rank)  # stable: an entry's rows stay together
    room = MANIFEST_ROWS - sum(r.required for r in rows)
    out, omitted = [], 0
    for r in rows:
        if not r.required:
            if budget and room <= 0:
                omitted += 1
                continue
            room -= 1
        out.append(r.text)
        if r.sent and disclosed is not None:
            disclosed.append(r.sent)
    if omitted:
        out.append(f"{omitted} more not listed: see `blast bb refs`.")
    return ["What to read for this run, most relevant first (source | change | summary | size | command). "
            "Bodies are not included here: read the ones you need."] + out
