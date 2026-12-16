"""One task's published cards and material headers, shared by prompts and the CLI."""
from __future__ import annotations

from pathlib import Path
from shlex import quote

from ..core.blackboard import entry_text
from ..core.items import fold, folded, stored_state
from ..core.projects import load_project
from ..core.runs import pair_runs
from .ref_index import ref_rows, task_files


def _cards(entries, items, excluded, current):
    for entry in entries:
        if entry.get("kind") != "msg" or entry.get("action") == "PROGRESS" or entry["id"] in excluded:
            continue
        key = entry.get("item") or entry.get("key")
        if current and key == current and entry["action"] == "ITEM":
            continue
        text = entry_text(entry) or entry.get("text") or ""
        note = entry.get("prompt")
        if note and note != text:
            text = f"{text}\n{note}".strip()
        if text:
            item = items.get(key)
            yield dict(id=entry["id"], item=key, action=entry["action"], text=text,
                       role=item.get("role") if item else entry.get("author"),
                       state=stored_state(item) if item else None)


def _headers(project, tid, entries, since, excluded):
    # Saved prompts recursively contain earlier context and are execution logs.
    snapshots = {e["prompt_ref"] for e in entries if e.get("prompt_ref")}
    try:
        root = project.refs_dir(tid)
        names = task_files(root)
    except (OSError, ValueError):
        return []
    files = []
    for name in names:
        ref = f"refs/{tid}/{name}"
        if ref in snapshots or ref in excluded:
            continue
        try:
            if since:
                # A copied file may preserve an older mtime. Unix ctime covers the copy.
                stat = (root / name).stat()
                if max(stat.st_mtime, stat.st_ctime) < since:
                    continue
        except OSError:
            continue
        files.append(name)
    return ref_rows(tid, root, files)


def task_context(eng, tid, *, state=None, records=None, since_seq=None, refs_since=None, cards_only=False,
                 exclude_ids=(), exclude_refs=(), current=None):
    """Use the caller's snapshot inside a board lock. Buddy counts raw records including patches."""
    if state is None:
        state = eng.get_blackboard_state(tid)
    if state.get("task", tid) != tid:
        raise ValueError("context must target the current task")
    entries = state["entries"] if records is None else records
    offset = since_seq or 0
    if refs_since is None and 0 < offset <= len(entries):
        refs_since = entries[offset - 1].get("timestamp")
    items = folded(state) if records is None else fold(entries)
    cards = list(_cards(entries[offset:], items, set(exclude_ids), current))
    refs = [] if cards_only else _headers(eng, tid, entries, refs_since, set(exclude_refs))
    return dict(task=tid, goal=state.get("goal") or "", constraints=list(state.get("constraints") or ()),
                cards=cards, refs=refs)


def format_context(data, *, include_goal=True):
    lines = []
    if include_goal:
        if data.get("goal"):
            lines.append(f"Goal: {data['goal']}")
        lines.extend(f"Constraint: {c}" for c in data.get("constraints") or ())
    if data["cards"]:
        lines.append("Cards (board order, current item state)")
        for card in data["cards"]:
            item = "".join(f" {card[k]}" for k in ("item", "role", "state") if card.get(k))
            lines.append(f"- {card['id']} {card['action']}{item}: {card['text']}")
    if data["refs"]:
        lines.append("References (read on demand)")
        for row in data["refs"]:
            lines.append(f"- {row['summary']} — `blast bb ref {quote(row['path'])}`")
    return "\n".join(lines)


def _baseline(entries, session):
    # Messages arriving during a previous turn were absent from its starting prompt.
    for run in reversed(pair_runs(entries)):
        finished = run["finished"] or {}
        if finished.get("outcome") == "ok" and (finished.get("session_id") or run["started"].get("session_id")) == session:
            return run["start_idx"] + 1
    return None


def context_lines(ctx, work):
    """Additional context after the manifest and targeted handoff blocks have been assembled."""
    state = ctx.board_state
    if state is None:
        return []
    transfer = work.get("transfer") or {}
    covered = set(transfer.get("indexed") or ())
    covered.update([transfer.get("ruling_id"), (work.get("reply") or {}).get("reply"),
                    (work.get("retry_note") or {}).get("retry")])
    covered.update(c.get("reply") for c in (work.get("reply") or {}).get("earlier") or ())
    covered.update(r.get("report") for r in ctx.disclosed if r.get("level") in ("summary", "full"))
    try:
        project = load_project(Path(ctx.home), ctx.project)
    except (OSError, ValueError):
        project = None
    data = task_context(project, ctx.task, state=state, current=ctx.item, cards_only=project is None,
                        since_seq=_baseline(state["entries"], ctx.session_id) if ctx.resume and not ctx.rebuild else None,
                        exclude_ids=covered, exclude_refs=(r.get("ref") for r in ctx.disclosed))
    # Directors already have a dedicated task declaration.
    return format_context(data, include_goal=not work.get("why") and not ctx.resume).splitlines()
