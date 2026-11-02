"""Dashboard logic: replay blackboard.jsonl into tasks for the inspector UI,
and append the human actions it offers (extend a task's budget, resolve it).

HTTP lives in ``blast.server``; the UI page is ``blast/static/dashboard.html``.
"""
from __future__ import annotations

import fcntl
import re
import time
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Optional

from .core import SUMMARY_MAX_CHARS, _iter_board_records, apply_tag_change, entry_text, next_entry_id, write_locked
from .core.common import (
    assign_numbers,
    fold_task_numbers,
    match_task,
    number_tasks_record,
    task_label,
)
from .core.projects import PROJECT_ID_RE
from .core.runs import RUN_ACTIONS, pair_runs, run_summary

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
            return list(_iter_board_records(f, blackboard_file))
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _new_task(r: Dict[str, Any]) -> Dict[str, Any]:
    plan = r.get("plan") if isinstance(r.get("plan"), dict) else {}
    return {
        "id": r["task"],
        "parent": plan.get("parent"),  # a plan step: the auto task whose plan declared it
        "step": plan.get("step"),
        "role": plan.get("role"),
        "model": plan.get("model"),
        "stage": plan.get("stage"),
        "plan_entry": plan.get("plan_entry"),
        "max_cost_usd": r.get("max_cost_usd"),  # an auto task's cap on what its runs may spend
        "title": r.get("title", r["task"]),
        "target": r.get("target", ""),
        "constraints": r.get("constraints", []),
        "tags": list(r.get("tags") or []),
        "status": r.get("status", "EXPLORING"),
        "budget_max_turns": r.get("budget_max_turns", DEFAULT_BUDGET),
        "current_turn": 1,
        "turns_map": {},
        "run_records": [],
        "files": set(),
    }


def _modified_files(r: Dict[str, Any]) -> List[str]:
    """Paths an entry says it changed (files_modified / changed_files / data.file)."""
    out = []
    for f in list(r.get("files_modified") or []) + list(r.get("changed_files") or []):
        f = f.get("path") if isinstance(f, dict) else f
        if isinstance(f, str) and f:
            out.append(f)
    if r.get("action") not in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
        data = r.get("data")
        if isinstance(data, dict) and isinstance(data.get("file"), str) and data["file"]:
            out.append(data["file"])
    return out


def replay_blackboard(blackboard_file: Path, refs_dir: Optional[Path] = None,
                      memory_md: Optional[Path] = None) -> Dict[str, Any]:
    """Fold one project's blackboard.jsonl into {"tasks": [...], "files": {...}}.

    Agent run records (AGENT_STARTED/FINISHED) are not turn entries: each task gets
    them as ``runs`` (one flat summary per run) and ``active_run`` (the live one, or None).

    files holds the project's refs/*.md, any cross-project <project>:refs/*.md
    cited by tasks, and the shared MEMORY.md (memory_md, which lives at the
    home root, not beside the project's refs/).
    Records for a task seen before its DECLARE_TASK are ignored."""
    tasks: Dict[str, Dict[str, Any]] = {}  # insertion order = declaration order
    referenced_files: set[str] = set()

    records = _read_records(blackboard_file)
    numbers, _ = fold_task_numbers(records)
    for r in records:
        tid = r.get("task")
        if not tid:
            continue
        action = r.get("action")
        if action == "DECLARE_TASK":
            if tid not in tasks:
                tasks[tid] = _new_task(r)
            else:  # re-declared: reopened, maybe with a new budget
                if "budget_max_turns" in r:
                    tasks[tid]["budget_max_turns"] = r["budget_max_turns"]
                tasks[tid]["status"] = "EXPLORING"
                tasks[tid]["tags"] = apply_tag_change(tasks[tid]["tags"], add=r.get("tags"))
        t = tasks.get(tid)
        if t is None:
            continue
        if action == "EXTEND_BUDGET":
            t["budget_max_turns"] = (t["budget_max_turns"] or DEFAULT_BUDGET) + r.get("additional_turns", 1)
            t["status"] = "EXPLORING"
        elif action == "TAG_TASK":
            t["tags"] = apply_tag_change(t["tags"], r.get("add"), r.get("remove"))
        elif action == "RESOLVE_TASK":
            t["status"] = r.get("status", "RESOLVED")
            t["conclusion"] = entry_text(r)
        elif action in RUN_ACTIONS:  # run bookkeeping: folded into t["runs"], not a card
            t["run_records"].append(r)
            continue

        # The UI renders one text per entry: hand it the folded summary, so
        # records written before summary became the only text field read the same.
        if action != "DECLARE_TASK":
            r = {**{k: v for k, v in r.items() if k not in LEGACY_TEXT_FIELDS}, "summary": entry_text(r)}

        raw_turn = r.get("turn")
        if isinstance(raw_turn, int) and not isinstance(raw_turn, bool) and raw_turn > 0:
            turn_num = raw_turn
            t["current_turn"] = max(t["current_turn"], turn_num)
        else:
            turn_num = t["current_turn"]
        t["turns_map"].setdefault(turn_num, []).append(r)
        for ref in r.get("refs", []):
            if isinstance(ref, str) and ("/" in ref or ref.endswith(".md")):
                t["files"].add(ref)
                referenced_files.add(ref)
        for f in _modified_files(r):
            t["files"].add(f)

    tasks_list = []
    for t in tasks.values():
        t["number"] = numbers.get(t["id"])  # None until a write records one
        t["label"] = task_label(t["id"], t["number"])
        t.pop("current_turn", None)
        turns_map = t.pop("turns_map")
        t["turns"] = [{"turn": n, "entries": turns_map[n], "anomalies": []} for n in sorted(turns_map)]
        t["total_turns"] = len(t["turns"])
        t["total_entries"] = sum(len(e) for e in turns_map.values())
        t["anomalies"] = []
        t["changed_files"] = []
        t["files"] = sorted(t["files"])
        t["runs"] = [run_summary(run) for run in pair_runs(t.pop("run_records"))]
        t["active_run"] = next((r for r in reversed(t["runs"]) if r["active"]), None)
        tasks_list.append(t)

    return {"tasks": tasks_list, "files": _load_ref_files(refs_dir, memory_md, referenced_files)}


def _load_ref_files(
    refs_dir: Optional[Path],
    memory_md: Optional[Path] = None,
    referenced_files: Optional[set[str]] = None,
) -> Dict[str, Any]:
    files: Dict[str, Any] = {}
    candidates = [memory_md] if memory_md else []
    if refs_dir:
        if refs_dir.name == "refs":
            candidates.append(refs_dir.parent / "MEMORY.md")
        candidates.append(refs_dir / "MEMORY.md")
    if candidates:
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

    if refs_dir and refs_dir.is_dir():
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

    pdir_root = None
    if memory_md is not None:
        pdir_root = memory_md.parent / "projects"
    elif refs_dir is not None and refs_dir.parent.parent.name == "projects":
        pdir_root = refs_dir.parent.parent

    if pdir_root and pdir_root.is_dir() and referenced_files:
        for ref in sorted(referenced_files):
            pid, sep, rest = ref.partition(":")
            if not (sep and rest and PROJECT_ID_RE.match(pid)):
                continue
            other_dir = (pdir_root / pid).resolve()
            if not (other_dir / "project.json").is_file():
                continue
            target = (other_dir / rest).resolve()
            try:
                target.relative_to(other_dir)
            except ValueError:
                continue
            if target.is_file() and target.suffix == ".md":
                try:
                    content = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                files[ref] = {
                    "path": ref,
                    "filename": f"{pid}:{target.name}",
                    "content": content,
                    "lines": len(content.splitlines()),
                    "lang": "markdown",
                }
    return files


MAX_PROJECT_FILE_BYTES = 512 * 1024
_LINE_SUFFIX = re.compile(r"^(.*?)(?::(\d+)(?:[-:]\d+)?|#L(\d+)(?:-L?\d+)?)$")
_LANGS = {
    ".py": "python", ".md": "markdown", ".markdown": "markdown", ".js": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript", ".json": "json", ".jsonl": "json",
    ".toml": "ini", ".ini": "ini", ".cfg": "ini", ".yml": "yaml", ".yaml": "yaml", ".sh": "bash",
    ".bash": "bash", ".zsh": "bash", ".html": "xml", ".xml": "xml", ".svg": "xml", ".css": "css",
    ".sql": "sql", ".go": "go", ".rs": "rust", ".java": "java", ".rb": "ruby", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp",
}


class ProjectFileError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _within(path: Path, root: Path) -> Optional[Path]:
    try:
        return path.relative_to(root)
    except ValueError:
        return None


def read_project_file(roots: List[str], path: str) -> Dict[str, Any]:
    """Read one file a task cites from the project's workspace, for the file panel.

    path is what the agent wrote: relative to one of the project's roots (first root
    that has it wins) or absolute inside one, optionally with a line suffix
    (``core.py:120``, ``core.py#L120``). Read-only and scoped: the resolved file
    (symlinks followed) must sit inside a root, and hidden paths (.git, .env, .venv, …),
    binaries and files over MAX_PROJECT_FILE_BYTES are refused.
    Raises ProjectFileError with an HTTP status code."""
    if not isinstance(path, str) or not path.strip() or len(path) > 1024 or "\0" in path:
        raise ProjectFileError(400, "path must be a non-empty string")
    if not roots:
        raise ProjectFileError(404, "project has no workspace roots (blast project add-root)")
    path = path.strip()
    attempts = [(path, None)]
    m = _LINE_SUFFIX.match(path)
    if m and m.group(1):
        attempts.append((m.group(1), int(m.group(2) or m.group(3))))

    resolved_roots = [Path(r).expanduser().resolve() for r in roots]
    for candidate, line in attempts:
        p = Path(candidate)
        for root in resolved_roots:
            target = p if p.is_absolute() else root / p
            rel = _within(target, root)  # as written: absolute paths must name this root
            if rel is None:
                continue
            if any(part.startswith(".") and part != ".." for part in rel.parts):
                raise ProjectFileError(403, f"{path} is a hidden path; not shown")
            if not target.exists():
                continue
            real = target.resolve()
            real_rel = _within(real, root)
            if real_rel is None:
                raise ProjectFileError(403, f"{path} resolves outside the project's workspace")
            if any(part.startswith(".") for part in real_rel.parts):
                raise ProjectFileError(403, f"{path} is a hidden path; not shown")
            if not real.is_file():
                raise ProjectFileError(400, f"{path} is not a file")
            size = real.stat().st_size
            if size > MAX_PROJECT_FILE_BYTES:
                raise ProjectFileError(413, f"{path} is {size // 1024} KB; the panel shows files up to "
                                            f"{MAX_PROJECT_FILE_BYTES // 1024} KB")
            data = real.read_bytes()
            if b"\0" in data[:8192]:
                raise ProjectFileError(415, f"{path} looks binary; not shown")
            content = data.decode("utf-8", errors="replace")
            return {
                "path": path,
                "filename": real.name,
                "content": content,
                "lines": len(content.splitlines()),
                "lang": _LANGS.get(real.suffix.lower(), "plaintext"),
                "line": line,
                "root": str(root),
                "rel": str(real_rel),
                "project_file": True,
            }
    raise ProjectFileError(404, f"{path} not found in the project's workspace")


def find_task(blackboard_file: Path, query: str) -> str:
    """The dashboard's version of BlastEngine.find_task: an id, t12 / 12 / #12, or title
    words. Raises LookupError listing every match when several titles match, and
    UnknownTaskError (a KeyError) when nothing matches."""
    tasks = {t["id"]: t for t in replay_blackboard(blackboard_file)["tasks"]}
    return match_task(query, tasks)


def _task_entries(records: List[Dict[str, Any]], task: str) -> List[Dict[str, Any]]:
    """The records replay counts as ``task``'s entries: its first DECLARE_TASK and after."""
    out: List[Dict[str, Any]] = []
    for r in records:
        if r.get("task") == task and (out or r.get("action") == "DECLARE_TASK"):
            out.append(r)
    return out


def _append_action(blackboard_file: Path, action: str, task: str, author: str, **fields: Any) -> Dict[str, Any]:
    """Append a human action, numbered like every other entry of the task (tN.<seq>) under
    the board's LOCK_EX, so it never collides with an agent writing at the same time. Like
    every engine write, it first numbers tasks that have no number yet (one NUMBER_TASKS
    record), so the dashboard and the CLI hand out the same numbers."""
    blackboard_file.parent.mkdir(parents=True, exist_ok=True)
    with open(blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            records = list(_iter_board_records(f, blackboard_file))
            numbers, pending = fold_task_numbers(records)
            if pending:
                assigned = assign_numbers(numbers, pending)
                write_locked(f, number_tasks_record(assigned))
                numbers.update(assigned)
            entry = {
                "entry_id": next_entry_id(task, _task_entries(records, task), numbers.get(task)),
                "task": task,
                "action": action,
                "author": author,
                **fields,
                "timestamp": time.time(),
            }
            write_locked(f, entry)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return entry


def _human_summary(summary: Optional[str], default: str) -> str:
    text = (summary or "").strip() or default
    if len(text) > SUMMARY_MAX_CHARS:
        raise ValueError(f"summary is {len(text)} chars (max {SUMMARY_MAX_CHARS})")
    return text


def extend_budget(blackboard_file: Path, task: str, additional_turns: int = 1,
                  summary: Optional[str] = None, author: str = "human") -> Dict[str, Any]:
    if not task:
        raise ValueError("missing task")
    if isinstance(additional_turns, bool) or not isinstance(additional_turns, int) or additional_turns < 1:
        raise ValueError("additional_turns must be a positive integer")
    return _append_action(
        blackboard_file, "EXTEND_BUDGET", task, author,
        additional_turns=additional_turns,
        summary=_human_summary(summary, f"Budget extended by {additional_turns} turn(s)"),
    )


def resolve_task(blackboard_file: Path, task: str, status: str = "RESOLVED",
                  summary: Optional[str] = None, author: str = "human") -> Dict[str, Any]:
    if not task:
        raise ValueError("missing task")
    status = str(status).upper()
    if status not in RESOLVE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(RESOLVE_STATUSES)}")
    return _append_action(
        blackboard_file, "RESOLVE_TASK", task, author,
        status=status,
        summary=_human_summary(summary, f"Task resolved as {status}"),
    )
