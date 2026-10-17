"""Dashboard logic: replay blackboard.jsonl into topics for the inspector UI,
and append the human actions it offers (extend a topic's budget, resolve it).

HTTP lives in ``blast.server``; the UI page is ``blast/static/dashboard.html``.
"""
from __future__ import annotations

import fcntl
import time
import uuid
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Optional

from .core import SUMMARY_MAX_CHARS, BlastEngine, _iter_records, entry_text

RESOLVE_STATUSES = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")
DEFAULT_BUDGET = 3
LEGACY_TEXT_FIELDS = ("title", "content", "finding", "reason", "conclusion")


def ui_html() -> bytes:
    """The dashboard page, shipped inside the package."""
    return resources.files("blast").joinpath("static/dashboard.html").read_bytes()


def _read_records(blackboard_file: Path) -> List[Dict[str, Any]]:
    if not blackboard_file.exists():
        return []
    with open(blackboard_file, "r", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        try:
            return list(_iter_records(f, blackboard_file))
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _new_topic(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": r["topic"],
        "title": r.get("title", r["topic"]),
        "target": r.get("target", ""),
        "constraints": r.get("constraints", []),
        "status": r.get("status", "EXPLORING"),
        "budget_max_turns": r.get("budget_max_turns", DEFAULT_BUDGET),
        "turns_map": {},
        "files": set(),
    }


def replay_blackboard(blackboard_file: Path, refs_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Fold blackboard.jsonl into {"topics": [...], "files": {...}}.

    Records for a topic seen before its DECLARE_TOPIC are ignored."""
    topics: Dict[str, Dict[str, Any]] = {}  # insertion order = declaration order

    for r in _read_records(blackboard_file):
        tid = r.get("topic")
        if not tid:
            continue
        action = r.get("action")
        if action == "DECLARE_TOPIC":
            if tid not in topics:
                topics[tid] = _new_topic(r)
            else:  # re-declared: reopened, maybe with a new budget
                if "budget_max_turns" in r:
                    topics[tid]["budget_max_turns"] = r["budget_max_turns"]
                topics[tid]["status"] = "EXPLORING"
        t = topics.get(tid)
        if t is None:
            continue
        if action == "EXTEND_BUDGET":
            t["budget_max_turns"] = (t["budget_max_turns"] or DEFAULT_BUDGET) + r.get("additional_turns", 1)
            t["status"] = "EXPLORING"
        elif action == "RESOLVE_TOPIC":
            t["status"] = r.get("status", "RESOLVED")
            t["conclusion"] = entry_text(r)

        # The UI renders one text per entry: hand it the folded summary, so
        # records written before summary became the only text field read the same.
        if action != "DECLARE_TOPIC":
            r = {**{k: v for k, v in r.items() if k not in LEGACY_TEXT_FIELDS}, "summary": entry_text(r)}
        t["turns_map"].setdefault(r.get("turn", 1), []).append(r)
        for ref in r.get("refs", []):
            if isinstance(ref, str) and ("/" in ref or ref.endswith(".md")):
                t["files"].add(ref)

    topics_list = []
    for t in topics.values():
        turns_map = t.pop("turns_map")
        t["turns"] = [{"turn": n, "entries": turns_map[n], "anomalies": []} for n in sorted(turns_map)]
        t["total_turns"] = len(t["turns"])
        t["total_entries"] = sum(len(e) for e in turns_map.values())
        t["anomalies"] = []
        t["changed_files"] = []
        t["files"] = sorted(t["files"])
        topics_list.append(t)

    return {"topics": topics_list, "files": _load_ref_files(refs_dir)}


def _load_ref_files(refs_dir: Optional[Path]) -> Dict[str, Any]:
    files: Dict[str, Any] = {}
    if refs_dir:
        candidates = []
        if refs_dir.name == "refs":
            candidates.append(refs_dir.parent / "MEMORY.md")
        candidates.append(refs_dir / "MEMORY.md")
        for mem_p in candidates:
            if mem_p.is_file():
                try:
                    content = mem_p.read_text(encoding="utf-8", errors="replace")
                    files["MEMORY.md"] = {
                        "path": "MEMORY.md",
                        "filename": "MEMORY.md",
                        "content": content,
                        "lines": len(content.splitlines()),
                        "lang": "markdown",
                    }
                    break
                except OSError:
                    pass

    if not refs_dir or not refs_dir.is_dir():
        return files
    for p in sorted(refs_dir.glob("*.md")):
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        key = f"refs/{p.name}"
        files[key] = {
            "path": key,
            "filename": p.name,
            "content": content,
            "lines": len(content.splitlines()),
            "lang": "markdown",
        }
    return files


def _append_action(blackboard_file: Path, action: str, topic: str, author: str, **fields: Any) -> Dict[str, Any]:
    entry = {
        "entry_id": f"b_{uuid.uuid4().hex[:8]}",
        "topic": topic,
        "action": action,
        "author": author,
        **fields,
        "timestamp": time.time(),
    }
    blackboard_file.parent.mkdir(parents=True, exist_ok=True)
    BlastEngine._append(blackboard_file, entry)
    return entry


def _human_summary(summary: Optional[str], default: str) -> str:
    text = (summary or "").strip() or default
    if len(text) > SUMMARY_MAX_CHARS:
        raise ValueError(f"summary is {len(text)} chars (max {SUMMARY_MAX_CHARS})")
    return text


def extend_budget(blackboard_file: Path, topic: str, additional_turns: int = 1,
                  summary: Optional[str] = None, author: str = "human") -> Dict[str, Any]:
    if not topic:
        raise ValueError("missing topic")
    if isinstance(additional_turns, bool) or not isinstance(additional_turns, int) or additional_turns < 1:
        raise ValueError("additional_turns must be a positive integer")
    return _append_action(
        blackboard_file, "EXTEND_BUDGET", topic, author,
        additional_turns=additional_turns,
        summary=_human_summary(summary, f"Budget extended by {additional_turns} turn(s)"),
    )


def resolve_topic(blackboard_file: Path, topic: str, status: str = "RESOLVED",
                  summary: Optional[str] = None, author: str = "human") -> Dict[str, Any]:
    if not topic:
        raise ValueError("missing topic")
    status = str(status).upper()
    if status not in RESOLVE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(RESOLVE_STATUSES)}")
    return _append_action(
        blackboard_file, "RESOLVE_TOPIC", topic, author,
        status=status,
        summary=_human_summary(summary, f"Topic resolved as {status}"),
    )
