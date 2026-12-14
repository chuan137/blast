"""Message ranges on one blackboard, independent of file access and prompt formatting."""
from __future__ import annotations

import re
from collections.abc import Mapping

from .common import summary_text
from .items import directors_of, folded
from .runs import pair_runs
from .transfer import _root_of, project


def range_task(spec: str) -> str:
    match = re.fullmatch(r"(t[1-9]\d*)\.\d+\.\.\1\.\d+", spec)
    if not match:
        raise ValueError("use two message IDs from the same task, e.g. t12.3..t12.9")
    return match[1]


def _files(value):
    if isinstance(value, Mapping):
        if value.get("type") == "file" and isinstance(value.get("value"), str):
            yield value
        else:
            for child in value.values():
                yield from _files(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _files(child)


def _report_diffs(entries):
    """Attach the recorded Git statistics to the report of that run, never the latest item's diff."""
    result = {}
    for run in pair_runs(entries):
        git = ((run["finished"] or {}).get("data") or {}).get("git") or {}
        if not git.get("diff_ref"):
            continue
        key = run["started"].get("item")
        for record in reversed(entries[run["start_idx"] + 1:run["finish_idx"]]):
            if record.get("item") == key and record.get("action") == "REPORT":
                result[record["id"]] = {
                    "type": "file", "value": git["diff_ref"],
                    "preview": f"{len(git.get('files') or [])} files, +{git.get('added', 0)}/-{git.get('deleted', 0)}",
                }
                break
    return result


def message_diff(task, spec, scope=None, *, members=None):
    """Select publications in (start, end]. File previews on a report survive path reuse."""
    tid = range_task(spec)
    start, end = spec.split("..")
    entries = task["entries"]
    positions = {e["id"]: i for i, e in enumerate(entries) if e.get("kind") == "msg"}
    for rid in (start, end):
        if rid not in positions:
            raise ValueError(f"unknown message {rid}")
    if positions[start] > positions[end]:
        raise ValueError("range must be in board order")
    if scope is not None:
        items = folded(task)
        if not isinstance(scope, str) or scope not in items:
            raise ValueError(f"unknown scope {scope!r}")
        roles = directors_of(task)
        root = _root_of(items, scope, roles)
        members = {k for k, c in project(task, items).items()
                   if _root_of(items, k, roles) == root or root in c["scopes"]}
    diffs = _report_diffs(entries)
    rows = []
    for msg in entries[positions[start] + 1:positions[end] + 1]:
        if msg.get("kind") != "msg":
            continue
        key = msg.get("item") or msg.get("key")
        if members is not None and key not in members and not members.intersection(msg.get("keys") or ()):
            continue
        files = {}
        for ref in _files([diffs.get(msg["id"]), msg.get("form"), msg.get("refs"), msg.get("returns")]):
            path = ref["value"]
            if path.startswith(f"refs/{tid}/") and ".." not in path.split("/"):
                files.setdefault(path, ref.get("preview") or "")
        for path in msg.get("pins") or ():
            if path.startswith(f"refs/{tid}/") and ".." not in path.split("/"):
                files.setdefault(path, "")
        summary = msg.get("prompt") or summary_text(msg.get("summary")) or msg.get("input_prompt") or ""
        if msg.get("action") == "ITEM":
            summary = summary.splitlines()[0][:160] if summary else ""
        # Progress telemetry repeats tool output and carries no handoff unless it published a file.
        if msg.get("action") == "PROGRESS" and not files:
            continue
        if summary or files:
            rows.append(dict(id=msg["id"], item=key, action=msg["action"], summary=summary,
                             refs=[dict(path=p, summary=s) for p, s in files.items()]))
    return {"from": start, "to": end, "scope": scope, "messages": rows}
