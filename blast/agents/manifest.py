"""The materials list of a run's first prompt: one row per thing to read, most relevant first.

A row is ``source | change | one-line summary | size | command``. The command is always
``blast bb ref refs/<task>/<file>``, which the sandbox gateway serves too, so an upstream REPORT is
first written to ``refs/<task>/<file_stem(key)>.report.md``. In a resumed session, a file the session has read in
full (``ledger.seen``) and that has not changed since keeps only a short row with its command.
Within ``INLINE_CHARS``, the most important new material is inlined whole under its row (failing
findings first); the run records it as ``full``, which counts as read.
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
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Set, Tuple

from ..core import ref_header, run_context
from ..core.common import summary_text, summary_title
from ..core.items.view import diff_line, tests_line, thaw
from ..setup.projects import load_project, resolve_task_ref
from . import ref_index, testrun

log = logging.getLogger("blast.agents")

MANIFEST_ROWS = 24
INLINE_CHARS = 0  # Default to the index. Explicit inline budgets still admit whole files only.
_SUMMARY_CHARS = 100
_FAILING = ("fail", "redesign")
# Relevance, most relevant first.
_INCREMENT, _CHANGED, _OWN, _UNCHANGED = range(4)
_RULING, _OPEN, _PIN = -3, -2, -1
_SHELF = _UNCHANGED + 1


class _Row(NamedTuple):
    rank: int
    required: bool  # never cut by the row budget
    text: str
    sent: Optional[Dict[str, Any]] = None  # what the run's record says about this row (``ledger``)
    inline: Optional[str] = None  # the row's head, when its body may be inlined
    failing: bool = False  # part of a failed review: inlined before anything else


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

    def __init__(self, home: Any, project: str, task: str, *, preview: bool = False) -> None:
        self.task = task
        # A preview must not overwrite live report files or the last review's diff.
        self.virtual: Optional[Dict[str, str]] = {} if preview else None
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
        if self.virtual and ref in self.virtual:
            return _size(len(self.virtual[ref].encode()))
        path = self.path(ref)
        try:
            return _size(path.stat().st_size) if path else "size unknown"
        except OSError:
            return "missing"

    def fingerprint(self, ref: str) -> Dict[str, Any]:
        """``sha`` of the file's text, as ``blast bb ref`` returns it; {} if unreadable."""
        if self.virtual and ref in self.virtual:
            return {"sha": run_context.fingerprint(self.virtual[ref])}
        path = self.path(ref)
        try:
            return {"sha": run_context.fingerprint(path.read_text(encoding="utf-8"))}  # type: ignore[union-attr]
        except (OSError, AttributeError, UnicodeError):
            return {}

    def head(self, ref: str) -> str:
        path = self.path(ref)
        return ref_index.preview(path) if path else "(unreadable)"

    def write(self, name: str, text: str) -> Optional[str]:
        """Atomically write ``refs/<task>/<name>``; the ref, or None when it cannot be written."""
        if self.root is None:
            return None
        if self.virtual is not None:
            ref = f"refs/{self.task}/{name}"
            self.virtual[ref] = text
            return ref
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


def failed(entry: Any) -> bool:
    """Whether ``entry`` (a report of ``item_work``) is a review that did not pass."""
    form = entry.get("form") if isinstance(entry, Mapping) else None
    return isinstance(form, Mapping) and form.get("verdict") in _FAILING


def _inline(refs: "_Refs", rows: List[_Row], budget: int) -> bool:
    """Put the body of the most important eligible rows under them, while it fits ``budget`` characters.
    A row is rewritten in place; True when any was."""
    done = False
    for i in sorted((i for i, r in enumerate(rows) if r.inline),
                    key=lambda i: (rows[i].rank >= _INCREMENT, not rows[i].failing, rows[i].rank)):
        row = rows[i]
        ref = row.sent["ref"]  # type: ignore[index]
        path = refs.path(ref)
        try:
            if refs.virtual and ref in refs.virtual:
                body = refs.virtual[ref]
            elif path is None or path.stat().st_size > 4 * budget:
                continue
            else:
                body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if not body.strip() or len(body) > budget:
            continue
        budget -= len(body)
        done = True
        text = "\n".join([f"{row.inline} | full text below (`{ref}`)"] + ["    " + l for l in body.splitlines()])
        # the hash of what was inlined, should the file have changed since the row was made
        rows[i] = row._replace(text=text, sent={**row.sent, "level": "full",  # type: ignore[dict-item]
                                                "sha": run_context.fingerprint(body)})
    return done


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
                   increment: Optional[Mapping[str, Any]] = None, seen: Optional[Set[Tuple[str, str]]] = None,
                   disclosed: Optional[List[Dict[str, Any]]] = None, budget: bool = True,
                   inline: Optional[int] = None, preview: bool = False,
                   ruling_lines: Optional[List[str]] = None, reserved: int = 0,
                   indexed: Iterable[str] = ()) -> List[str]:
    """The ``<materials>`` lines of ``work`` (``core.item_view.item_work``); [] when there is nothing to read.

    ``render`` gives a REPORT's full text (``prompting.step_output_lines``). ``own``: include what
    this item itself left (a fresh session). ``increment``: the diff since this review's last one.
    ``seen``: what the resumed session read in full (``ledger.seen``); None shortens nothing.
    ``disclosed`` receives one record per row sent. ``budget`` False: no row is cut. ``inline``: the
    characters of bodies to put in the list (None: ``INLINE_CHARS``); 0 lists titles and commands only.
    ``indexed``: ids of the catch-up rows shown, which the shelf does not repeat.
    ``reserved``: rows of the same ``<materials>`` block that others fill (catch-up, decisions); they share
    the ``MANIFEST_ROWS`` budget, so the shelf is cut first and required rows never."""
    work = thaw(work)
    refs = _Refs(home, project, task, preview=preview)
    if refs.virtual is not None and increment and increment.get("text"):
        refs.virtual[increment["ref"]] = increment["text"]
    rows: List[_Row] = []
    listed: set = set()
    known = seen or set()

    def add(rank: int, required: bool, source: str, change: str, summary: str, ref: str,
            shorten: bool = True, whole: bool = True, failing: bool = False, **facts: Any) -> None:
        if ref in listed:
            return
        listed.add(ref)
        sent = {"ref": ref, "level": "line", **refs.fingerprint(ref), **facts}
        head = None
        if shorten and (ref, sent.get("sha")) in known:
            text = f"- {source} | read in full earlier in this session | `blast bb ref {shlex.quote(ref)}`"
        else:
            size = refs.size(ref)
            text = _row(source, change, summary, size, ref)
            # only the change index row (the diff since the last review) may carry its body, and only under an explicit
            # budget; reports and findings, failed or not, stay rows
            if whole and sent.get("sha") and rank == _INCREMENT:
                head = f"- {source} | {change} | {summary} | {size}"
        rows.append(_Row(rank, required, text, sent, head, failing))

    def report(entry: Mapping[str, Any], rank: int, change: str, who: str) -> None:
        key, rid = str(entry.get("item")), entry.get("report")
        head = f"{who} REPORT {rid}" if rid else f"{who} (no REPORT)"
        title = _one_line(summary_title(entry.get("summary")) or "(no summary)")
        body = "\n".join([f"{key} ({'REPORT ' + rid if rid else 'no REPORT'})"] + render(entry)) + "\n"
        label = f"REPORT {rid}" if rid else "Item " + _one_line(key, 60)
        ref = refs.write(f"{file_stem(key)}.report.md", ref_header.document(label, title, body))
        if ref:
            add(rank, True, head, change, title, ref, failing=failed(entry), item=key,
                **({"report": rid} if rid else {}))
        else:  # no file to point at: keep the content in the prompt
            rows.append(_Row(rank, True, "\n".join([f"- {head} | {change} | {title}"] + ["    " + l for l in body.splitlines()[1:]]),
                             {"item": key, "level": "full", **({"report": rid} if rid else {})}))

    def outputs(entry: Mapping[str, Any], rank: int, change: str, who: str, mine: bool = False) -> None:
        key, git = str(entry.get("item")), entry.get("git") or {}
        rid = entry.get("report")
        if (transfer.get("dispositions") or {}).get(rid) in ("verified", "deferred"):
            return  # Keep the settled report on the shelf, even for its original author.
        if (rid or not mine) and rid not in focused:
            report(entry, rank, change, who)
        if diff_line(git):
            add(rank, True, f"{who} diff", change, _diff_summary(git), git["diff_ref"])
        cited = (tests_line(entry.get("form")) or "").split()  # "tests: <ref> (stats)"
        tests = cited[1] if len(cited) > 1 and refs.path(cited[1]) else refs.tests(key)
        if tests:
            add(rank, True, f"{who} tests", change, _tests_summary(refs, tests), tests, whole=False)
        attach(entry, rank, change, f"{who} file")

    def attach(entry: Mapping[str, Any], rank: int, change: str, source: str) -> None:
        bad = failed(entry)
        for ref in _attached(entry):
            if refs.path(ref):  # an agent-written file is always listed
                add(rank, True, source, change, refs.head(ref), ref, failing=bad)

    transfer = work.get("transfer") or {}
    focus = [(_RULING, transfer.get("ruling"))] + [(_OPEN, e) for e in transfer.get("open") or ()]
    focused = set()
    for rank, entry in focus:
        if not entry:
            continue
        rid = entry.get("id") or entry.get("report")
        focused.add(rid)
        # A person's current reply/retry gets a dedicated block. A subsequent
        # recipient (e.g. the reviewer) still sees it here as a standing ruling.
        if rid and rid in ((work.get("retry_note") or {}).get("retry"), (work.get("reply") or {}).get("reply")):
            continue
        ruling = rank == _RULING
        reason = "Current ruling" if ruling else "Open finding"
        detail = summary_text(entry.get("summary")) or entry.get("text") or entry.get("reason") or ""
        if entry.get("prompt") and entry["prompt"] != detail:
            detail += "\n" + entry["prompt"]
        form = entry.get("form") or {}
        field = form.get("notes" if ruling else "findings")
        if isinstance(field, str) and field not in detail:
            detail += "\n" + field
        if not ruling and len(detail) > 1200:
            detail = detail[:1200] + f"… (read `blast bb ref {rid}`)"
        rows.append(_Row(rank, True, f"{reason} {rid} ({entry.get('item') or entry.get('author')}): "
                         + (detail.strip() or "missing evidence"),
                         {"level": "summary", "item": entry.get("item"), "report": rid}))
        if isinstance(field, Mapping) and field.get("type") == "file" and field.get("value"):
            ref = field["value"]
            if refs.path(ref):
                add(rank, True, reason, "direct evidence", refs.head(ref), ref, shorten=False)
            else:
                rows.append(_Row(rank, True, f"{reason} {rid}: missing or inaccessible evidence"))

    for ref in transfer.get("pins") or ():
        if isinstance(ref, str) and refs.path(ref):
            add(_PIN, True, "Pinned", "required for this handoff", refs.head(ref), ref, shorten=False)
        else:
            rows.append(_Row(_PIN, True, "Pinned evidence missing or inaccessible"))

    if increment:
        add(_INCREMENT, True, "cumulative diff", "since your last review", _diff_summary(increment), increment["ref"],
            shorten=False, **({"base": increment["base"]} if increment.get("base") else {}))

    # A failed delegate is not among what the item waits for: its findings come with the handoff.
    for key, value in (work.get("handoff") or {}).items():
        if failed(value):
            attach(value, _CHANGED, "what it found", f"`{key}` findings")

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

    # Older reports are immutable board messages. Refer to them directly instead of
    # overwriting the latest per-item .report.md or inlining historical failures.
    reported = focused | {row.sent.get("report") for row in rows if row.sent}
    reported.update(indexed)
    seen_tests = set()
    skipped = 0
    for entry in transfer.get("shelf") or ():
        if len(rows) + reserved >= MANIFEST_ROWS:
            # History sorts last, even on a rebuild. Avoid hashing files that
            # cannot be shown, particularly old diffs from large branches.
            skipped += 1
            continue
        key, rid = entry.get("item"), entry.get("report") or entry.get("id")
        source = f"`{key}`"
        if rid and rid not in reported:
            reported.add(rid)
            title = _one_line(summary_title(entry.get("summary")) or entry.get("text"))
            rows.append(_Row(_SHELF, False, f"- {source} | same branch | {title} | `blast bb ref {rid}`",
                             {"level": "line", "item": key, "report": rid}))
        git = entry.get("git") or {}
        if diff_line(git) and refs.path(git["diff_ref"]):
            add(_SHELF, False, source, "branch diff", _diff_summary(git), git["diff_ref"], whole=False)
        if key and key not in seen_tests:
            seen_tests.add(key)
            tests = refs.tests(key)
            if tests and tests not in listed:
                add(_SHELF, False, source, "branch tests", _tests_summary(refs, tests), tests, whole=False)
        for ref in _attached(entry):
            if ref not in listed and refs.path(ref):
                add(_SHELF, False, source, "branch file", refs.head(ref), ref, whole=False)

    if not rows:
        return []
    rows.sort(key=lambda r: r.rank)  # stable: an entry's rows stay together
    room = MANIFEST_ROWS - reserved - sum(r.required for r in rows)
    kept, omitted = [], 0
    for r in rows:
        if not r.required:
            if budget and room <= 0:
                omitted += 1
                continue
            room -= 1
        kept.append(r)
    inlined = _inline(refs, kept, INLINE_CHARS if inline is None else inline)
    out = []
    section = None
    for r in kept:
        if r.rank == _RULING and ruling_lines is not None:
            ruling_lines.append(r.text)
            if r.sent and disclosed is not None:
                disclosed.append(r.sent)
            continue
        if transfer:
            label = ("Current scope" if r.rank == _RULING else
                     "Required for this handoff" if r.rank < _INCREMENT else
                     "Branch history (on demand)" if r.rank == _SHELF else
                     "Changes since your last review" if increment else
                     "Current outputs (no verified review baseline)")
            if section != label:
                out.append(label)
                section = label
        out.append(r.text)
        if r.sent and disclosed is not None:
            disclosed.append(r.sent)
    if omitted:
        out.append(f"{omitted} more not listed: see `blast bb refs` (full text: `blast bb ref <path>`).")
    if skipped:
        out.append(f"{skipped} more not listed: see `blast bb refs` (full text: `blast bb ref <path>`).")
    bodies = ("A row marked `full text below` carries the whole file: do not read it again. Read the others "
              "as you need them." if inlined else "Bodies are not included here: read the ones you need.")
    return [f"What to read for this run, most relevant first (source | change | summary | size | command). {bodies}"] + out
