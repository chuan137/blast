"""Shared index summaries for bb refs, bb diff and handoffs."""
import json
import re
from pathlib import Path
from typing import Optional

from ..core import attachments
from ..core.handoff_note import is_note_file
from ..core.ref_header import HEADER_CHARS, SUMMARY_CHARS, ref_header


def task_files(root: Path) -> list[str]:
    """List regular task files without following links into other tasks; attachment meta is left out."""
    if root.is_symlink():
        raise ValueError(f"refusing linked refs directory for {root.parent.name}")
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                  if not p.is_symlink() and p.is_file() and not p.name.endswith(attachments.META_SUFFIX))


def published_files(root: Path, tid: str, entries):
    """Launch prompts recursively contain earlier context, and handoff notes repeat board records. Keep both
    out of discovery."""
    snapshots = {e["prompt_ref"] for e in entries if e.get("prompt_ref")}
    return [name for name in task_files(root) if f"refs/{tid}/{name}" not in snapshots and not is_note_file(name)]


def _diff_summary(sample: str, partial: bool) -> str:
    """Summarize a bounded prefix. Only count changes inside hunks."""
    names = []
    added = deleted = 0
    in_hunk = False
    for line in sample.splitlines():
        if line.startswith("diff --git "):
            names.append(line.rsplit(" b/", 1)[-1])
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk:
            added += line.startswith("+")
            deleted += line.startswith("-")
    label = "partial " if partial else ""
    files = "file" if len(names) == 1 else "files"
    return f"{label}{len(names)} {files}, +{added}/-{deleted}: {', '.join(names)}"


def preview(path: Path) -> str:
    """Bound the work per file even for large diffs and logs. An attachment or a non-text file is
    summarized by its meta, without reading it."""
    if attachments.classify(path)[0] != "text" or attachments.read_meta(path):
        try:
            info = attachments.describe(path)
        except OSError:
            return "(unreadable)"
        title = " ".join((info["description"] or info["original_name"]).split())
        title = "".join(c for c in title if c.isprintable())
        title = title[:99] + "…" if len(title) > 100 else title
        return f"{title} ({info['mime_type']}, {info['size']} bytes)"
    diff = path.suffix in (".diff", ".patch")
    limit = 64 * 1024 if diff else HEADER_CHARS
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            sample = stream.read(limit + 1)
    except OSError:
        return "(unreadable)"
    if diff and sample.startswith("diff --git "):
        text = _diff_summary(sample[:limit], len(sample) > limit)
    else:
        header = ref_header(sample)
        if header:
            return header
        text = " ".join(sample[:limit].split())
    return (text[:119] + "…" if len(text) > 120 else text) or "(empty)"


_TEST_CMD_CHARS = 60
_TEST_JSON_LIMIT = 2 ** 20


def _test_result(path: Path) -> Optional[dict]:
    """A ``blast bb test run`` result file, None when it is not one."""
    try:
        if path.stat().st_size > _TEST_JSON_LIMIT:
            return None
        res = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    ok = isinstance(res, dict) and all(isinstance(res.get(k), str) for k in ("cmd", "cwd", "tree"))
    return res if ok and "exit_code" in res else None


def _test_summary(res: dict) -> str:
    from . import testrun
    cmd = " ".join(res["cmd"].split())
    if len(cmd) > _TEST_CMD_CHARS:
        cmd = cmd[:_TEST_CMD_CHARS - 1] + "…"
    try:
        counts = testrun.summary_line(res)
    except KeyError:
        counts = f"exit {res['exit_code']} (counts not parsed)"
    return f"{counts}, tree {res['tree'][:8]}, cmd: {cmd}"


def ref_rows(tid, root: Path, files):
    """The directory listing. A test result is one summary line, and a ``<item>.tests.json`` copy is
    folded into the row of its cache entry ``tests/<cache_key>.json``."""
    from . import testrun
    results = {}
    for f in files:
        if f.endswith(".tests.json") or re.fullmatch(r"tests/[0-9a-f]+\.json", f):
            res = _test_result(root / f)
            if res:
                results[f] = res
    copies: dict = {}
    for f, res in results.items():
        entry = f"tests/{testrun.cache_key(res['cwd'], res['tree'], res['cmd'])}.json"
        if f.endswith(".tests.json") and entry in results:
            copies.setdefault(entry, []).append(f)
    folded = {f for names in copies.values() for f in names}
    rows = []
    for f in files:
        if f in folded:
            continue
        summary = _test_summary(results[f]) if f in results else preview(root / f)
        if f in copies:
            summary += f" (also {', '.join(copies[f])})"
        rows.append({"name": f, "path": f"refs/{tid}/{f}", "summary": summary})
    return rows


def summarize_diff(root, data):
    """Use recorded previews first. Only inspect task-local files missing a recorded summary."""
    tid = data["to"].split(".")[0]
    cache = {}
    for msg in data["messages"]:
        for ref in msg["refs"]:
            if ref["summary"]:
                summary = " ".join(str(ref["summary"]).split())
                ref["summary"] = summary[:SUMMARY_CHARS - 1] + "…" if len(summary) > SUMMARY_CHARS else summary
                ref["source"] = "record"
                continue
            name = ref["path"].removeprefix(f"refs/{tid}/")
            path = root / name if root else None
            if name not in cache:
                try:
                    valid = (path and not root.is_symlink() and path.resolve().is_relative_to(root.resolve())
                             and not path.is_symlink() and path.is_file())
                except (OSError, RuntimeError):
                    valid = False
                cache[name] = ref_rows(tid, root, [name])[0]["summary"] if valid else None
            ref["summary"] = cache[name] or "(unavailable)"
            ref["source"] = "current" if cache[name] else "missing"
    return data


def format_diff(data):
    lines = []
    for msg in data["messages"]:
        lines.append(f"### {msg['id']} · {msg.get('item') or msg['action']}")
        if msg["summary"]:
            lines.append(msg["summary"])
        for ref in msg["refs"]:
            label = " (current file)" if ref.get("source") == "current" else ""
            lines.append(f"- `{ref['path']}`{label} — {ref['summary']}")
    return "\n".join(lines) or "No new messages or refs."
