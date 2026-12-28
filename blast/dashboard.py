"""Dashboard logic: replay each task's board.jsonl into tasks for the inspector UI,
and append the human actions it offers (resolve a task).

HTTP lives in ``blast.server``; the UI page is ``static/dashboard.html``.
"""
from __future__ import annotations

import fcntl
import json
import re
import threading
import time
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .core import attachments
from .core import compact_record, entry_text, iter_board_records, summary_of, validate_summary, write_locked
from .core.common import (
    AGENT_STARTED,
    EVENT,
    ITEM_UPDATED,
    MSG,
    TASK_CREATED,
    TASK_UPDATED,
    apply_task_changes,
    task_number,
    match_task,
    new_record,
    next_record_id,
    task_label,
)
from .core.blackboard import apply_tag_change, normalize_tags
from .setup.config import new_task_max_cost
from .core.errors import TaskClosedError
from .setup.settings import (RUN_CLOSED, RUN_DRAFT, RUN_PAUSED, RUN_RUNNING, apply_settings, check_changes, merge_settings,
                            model_roles, read_settings, settings_path, write_settings)
from .setup.fleet import FleetDef, load_project_fleet
from .core.forms import core_values
from .core.transfer import project as project_transfers
from .setup.projects import PROJECT_ID_RE, TASK_DIR_RE, Project, resolve_task_ref
from .agents.prompting import task_total
from .agents.runtimes import CodexRuntime, is_codex
from .agents.runs import run_summary, running_keys, runs_summary
from .core.items import (
    review_cards,
    DIRECTOR_ROLES,
    HUMAN_ROLE,
    AUTO_TAG,
    drained_waiting,
    is_director_item,
    board,
    folded,
    held,
    DEFAULT_LIMITS,
    consecutive_auto_wakes,
    idle,
    item_schema,
    project_forms,
    project_output,
    items_of,
    stored_state,
    waits_how,
    why_idle,
)
from .core.runs import item_gits

RESOLVE_STATUSES = ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")


def ui_html() -> bytes:
    """The dashboard page, shipped inside the package."""
    return resources.files("blast_data.static").joinpath("dashboard.html").read_bytes()


_ASSET_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}


def static_asset(rel: str) -> Optional[Tuple[bytes, str]]:
    """A script or stylesheet under ``static``, as (bytes, content type); None if there is none.

    Only plain ``.js``/``.css`` files are served and the path may not climb out of the
    static folder, so this is not a general file server."""
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") or "\\" in p or p.startswith(".") for p in parts):
        return None
    ctype = _ASSET_TYPES.get(Path(parts[-1]).suffix)
    if ctype is None:
        return None
    node = resources.files("blast_data.static").joinpath(*parts)
    try:
        return node.read_bytes(), ctype
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None


def _read_records(board: Path) -> List[Dict[str, Any]]:
    if not board.exists():
        return []
    with open(board, "r", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        try:
            return list(iter_board_records(f, board))
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _new_task(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": r["task"],
        "worktree": bool(r.get("worktree")),  # its items run in <root>/.worktrees/<task>
        "max_cost_usd": None,  # the settings file's (apply_settings): the cap on what its runs may spend
        "max_attempts": None,  # the file's: runs per item, over each item's own limit (None: theirs)
        "director": None,  # "planner" | "none" (settings file): the role that directs the task (none: a person)
        "models": {},  # the file's: role -> the model its items run on unless they name one
        "title": r.get("title", r["task"]),
        "flow": r.get("flow"),  # a flow task: its director is never woken
        "goal": r.get("goal") or "",
        "constraints": list(r.get("constraints") or []),
        "refs": list(r.get("refs") or []),  # typed source refs (projects.md §4.8)
        "summary": r.get("summary"),  # {"title", "points"}: what a carried task says, or None
        "tags": list(r.get("tags") or []),
        "links": [],
        "run": RUN_DRAFT,  # the settings file decides (apply_settings)
        "outcome": None,
        "events": [],
        "messages": [],  # the task's messages in board order: the one group of ``turns`` below
        "files": set(),
        "records": [],  # every record of the task, in board order (dropped after replay)
    }


def _modified_files(r: Dict[str, Any]) -> List[str]:
    """Paths an entry says it changed (files_modified / changed_files / data.file)."""
    out = []
    for f in list(r.get("files_modified") or []) + list(r.get("changed_files") or []):
        f = f.get("path") if isinstance(f, dict) else f
        if isinstance(f, str) and f:
            out.append(f)
    data = r.get("data")
    if isinstance(data, dict) and isinstance(data.get("file"), str) and data["file"]:
        out.append(data["file"])
    return out


def task_ids(project: Project) -> List[str]:
    """The ``tasks/t<n>`` directories of ``project``, in number order."""
    try:
        names = [p.name for p in project.tasks_dir.iterdir() if p.is_dir() and TASK_DIR_RE.match(p.name)]
    except OSError:
        return []
    return sorted(names, key=lambda n: int(n[1:]))


def board_files(project: Project) -> List[Path]:
    return [project.board_file(t) for t in task_ids(project)]


def replay_blackboard(project: Project, memory_md: Optional[Path] = None) -> Dict[str, Any]:
    """Fold every ``tasks/*/board.jsonl`` of one project into {"tasks": [...], "files": {...}}.

    Each task also gets its work items (``items``, ``waiting_on_person``, ``blocked``, ``held``, ``idle``;
    see ``items_view``).

    Each task gets its messages as ``turns`` (the cards) and its events as ``events``
    (task updates, agent runs), both in board order; every record carries
    ``seq``, its line position in the file, so the UI can interleave them. Agent runs are
    also folded into ``runs`` (one flat summary per run) and ``active_run`` (the live one,
    or None). Metadata (title, tags, budget, ...) is replayed from TASK_CREATED and
    TASK_UPDATED events.

    files holds the project's tasks/*/refs/*.md (as refs/<task>/<name>), any cross-project <project>:refs/<task>/*.md
    cited by tasks, and the shared MEMORY.md (memory_md, which lives at the
    home root).
    Records for a task seen before its TASK_CREATED are ignored."""
    tasks, referenced = fold_blackboard(project)
    return {"tasks": tasks, "files": _load_ref_files(project, memory_md, referenced)}


def _project_fleet(project: Project) -> FleetDef:
    """Resolve ``project``'s active fleet from its ``$BLAST_HOME`` and roots."""
    home = project.dir.parent.parent if project.dir.parent.name == "projects" else None
    return load_project_fleet(home, project=project)


def _closing(records: Sequence[Mapping[str, Any]], stored: Mapping[str, Mapping[str, Any]]) -> bool:
    """Track only outstanding requests. A later turn cannot inherit an old close."""
    requests = {r["id"] for r in records if r.get("action") == "HUMAN_REPLY" and r.get("side") == "close"}
    return any(stored_state(it) in ("open", "running")
               and ((it.get("why") or {}).get("side") == "close" or it.get("reply") in requests)
               for it in stored.values())


def _steps_finished(task: Mapping[str, Any]) -> bool:
    items = task["items"]
    return not task["active_run"] and (
        task["drained_waiting"] or (bool(items) and all(item["state"] == "done" for item in items))
    )


def _overview(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Derive the home section and completion actions from the same folded task."""
    run = task["run"]
    if run == "closed":
        return {"overview_section": "done", "inbox_completion": []}

    needs_person = bool(task["waiting_on_person"] or task["blocked"])
    items = task["items"]
    can_progress = task["active_run"] or any(item["state"] == "ready" for item in items)
    finished = _steps_finished(task)
    completion = []
    if not needs_person and finished:
        if task["worktree"] and not task.get("merge"):
            completion.append("merge")
        if "design" in task["tags"]:
            completion.append("design")

    section = None
    if run == "running" and can_progress:
        section = "running"
    elif needs_person or completion or run == "paused":
        section = "waiting"
    elif run == "running":
        section = "running"
    return {"overview_section": section, "inbox_completion": completion}


def _conclusion(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Board facts only. A Buddy suggestion cannot grant merge readiness."""
    if task["run"] == "closed":
        return {"state": "done" if task.get("outcome") == "RESOLVED" else "closed"}
    events = task["events"]
    ended = {e.get("started") for e in events if e.get("action") == "AGENT_FINISHED"}
    decided = {e.get("request") for e in events if e.get("action") == "POLICY_DECISION"}
    for e in events:
        if e.get("action") == "POLICY_REQUEST" and e.get("started") not in ended and e["id"] not in decided:
            return {"state": "decision", "action": "policy", "blocks_merge": True, "request": e["id"], "reason": "有文件读取请求等待授权。"}
    for field, reason in (("blocked", "受阻，需要你处理"), ("waiting_on_person", "等待你的答复")):
        if task[field]:
            key = task[field][0]
            item = next(i for i in task["items"] if i["key"] == key)
            detail = item["result"] if field == "blocked" else item["headline"]
            line = str(detail or "").strip().split("\n", 1)[0]
            if len(line) > 80:
                line = line[:79] + "…"
            return {"state": "decision", "action": "item", "blocks_merge": True, "item": key,
                    "reason": f"{key} {reason}" + (f" · {line}" if line else "。")}
    if task["run"] in ("paused", "draft"):
        return {"state": task["run"]}
    if "merge" in task["inbox_completion"]:
        return {"state": "decision", "action": "changes", "reason": "步骤已完成，请检查分支改动并决定是否合并。"}
    if _steps_finished(task):
        return {"state": "done"}
    if task["active_run"]:
        return {"state": "running"}
    if any(item["state"] == "ready" for item in task["items"]):
        return {"state": "queued"}
    # Nothing is running and nothing can start: say so instead of 运行中.
    if task["worktree"] and not task.get("merge"):
        return {"state": "idle", "action": "changes", "reason": "没有步骤在运行；分支改动尚未合并。"}
    return {"state": "idle", "reason": "没有步骤在运行。"}


def fold_blackboard(project: Project, only: str | None = None) -> Tuple[List[Dict[str, Any]], set[str]]:
    """The tasks of ``replay_blackboard`` and the refs their entries cite (what files can be opened).
    ``only`` folds just that task's board."""
    fleet = _project_fleet(project)
    d_roles = fleet.director_roles()
    tasks: Dict[str, Dict[str, Any]] = {}  # insertion order = creation order
    referenced_files: set[str] = set()

    for owner, seq, r in ((owner, seq, r) for owner in task_ids(project) if only in (None, owner)
                          for seq, r in enumerate(_read_records(project.board_file(owner)))):
        if not isinstance(r, dict):
            continue
        tid, kind, action = r.get("task"), r.get("kind"), r.get("action")
        if tid != owner or kind not in (MSG, EVENT):  # a board holds its own task's records
            continue
        if action == TASK_CREATED and tid not in tasks:
            tasks[tid] = _new_task(r)
        t = tasks.get(tid)
        if t is None:
            continue
        r = {**r, "seq": seq}
        if action == AGENT_STARTED and is_codex(r.get("model")) and (r.get("sandbox_policy") or {}).get("isolation") != "srt" and r.get("role"):
            # Ordinary Codex stores its sessions outside the checkout. SRT scratch is temporary.
            run_dir = CodexRuntime.persistent_run_dir(project.dir.parent.parent, project.id, tid, r["role"])
            r["codex_home"] = str(run_dir / "codex_home")
        t["records"].append(r)
        for ref in r.get("refs") or []:  # a task's source refs, an item's, a message's attachments
            if isinstance(ref, dict) and ref.get("type") == "file" and ref.get("value"):
                t["files"].add(ref["value"])
                referenced_files.add(ref["value"])
        if kind == EVENT:
            if action == ITEM_UPDATED:  # item state (docs/design/item-state.md): not a thread event
                continue
            t["events"].append(r)
            if action == TASK_UPDATED:
                apply_task_changes(t, r.get("changes") or {})
            continue

        if action == "RESOLVE_TASK":
            t["conclusion"] = entry_text(r)
        t["messages"].append(r)
        for f in _modified_files(r):
            t["files"].add(f)

    tasks_list = []
    for t in tasks.values():
        apply_settings(t, read_settings(project.dir, t["id"], director_roles=d_roles))  # the file wins over the board
        t["number"] = task_number(t["id"])
        t["label"] = task_label(t["id"])
        messages = t.pop("messages")
        t["turns"] = [{"turn": 1, "entries": messages}] if messages else []  # one group: no record carries a turn
        t["total_turns"] = len(t["turns"])
        t["total_entries"] = len(messages)
        t["changed_files"] = []
        t["files"] = sorted(t["files"])
        t["runs"] = runs_summary(t["events"])
        t["active_run"] = next((r for r in reversed(t["runs"]) if r["active"]), None)
        t.update(items_view(t.pop("records"), t, t["run"], fleet=fleet))
        t.update(_overview(t))
        t["timeline_status"] = _conclusion(t)
        t["model_roles"] = {role: list(ms) for role, ms in fleet.model_roles().items()}  # the choices for t["models"]
        t["director_roles"] = list(d_roles)
        t["fleet_roles"] = {n: {"label": r.display_name, "verdict_field": r.verdict} for n, r in fleet.roles.items()}
        t["close_mode"] = fleet.close_mode
        tasks_list.append(t)

    # Links are stored on the task they start from; every task also shows the ones that point at it.
    by_id = {t["id"]: t for t in tasks_list}
    for t in tasks_list:
        t["linked_from"] = [{"type": x["type"], "task": o["id"]} for o in tasks_list for x in o.get("links") or []
                            if x.get("task") == t["id"]]
        t["blocked_by"] = [x["task"] for x in t["linked_from"]
                           if x["type"] == "blocks" and not (by_id[x["task"]]["run"] == "closed" and by_id[x["task"]]["outcome"] == "RESOLVED")]
    return tasks_list, referenced_files


def _form_view(it: Any, fit: Dict[str, Any], templates: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The same resolved input and output definitions used in item_work."""
    try:
        schema = item_schema(it, templates)
    except ValueError:
        schema = None
    return {"has_form": schema is not None, **project_forms(schema or (), fit.get("form_values"))}


def work_item_counts(items: List[Dict[str, Any]], director_roles: Optional[Sequence[str]] = None) -> Dict[str, int]:
    """``{"done", "total"}`` over the task's worker items: top-level director turns and dropped
    items are left out, so progress reads ``N/M done``."""
    work = [i for i in items
            if not is_director_item(i, director_roles if director_roles is not None else DIRECTOR_ROLES)
            and i.get("state") != "dropped"]
    return {"done": sum(1 for i in work if i.get("state") == "done"), "total": len(work)}


def _core_result(item: Mapping[str, Any],
                 stored: Mapping[str, Mapping[str, Any]]) -> Optional[Tuple[Any, Optional[Dict[str, Any]]]]:
    """``(value, field meta)`` of the step's result, or None when it has none: the first filled ``core``
    field of its form; without a form (legacy records) the ``verdict`` value, with no meta."""
    form = item["output_form"]
    if not form["fields"]:
        value = (stored.get(item["key"], {}).get("form_values") or {}).get("verdict")
        return (value, None) if value else None
    for name, value in core_values(form["fields"], form["values"]).items():
        f = next(x for x in form["fields"] if x["name"] == name)
        return value, {k: f[k] for k in ("name", "type", "core", "halt_on", "tones") if k in f}
    return None


def _roll_up_threads(items: List[Dict[str, Any]], entries: List[Dict[str, Any]],
                     stored: Mapping[str, Mapping[str, Any]]) -> None:
    """Give each role-less thread root (docs/design/branch-routing-and-waterfall.md §3.3A) what its
    thread adds up to: ``thread_git`` (``task_total`` over its descendants' diffs: ``files``, ``added``,
    ``deleted``, ``steps``; None when nothing changed), ``thread_verdict`` (the value of the first filled
    ``core`` field of its latest-reported done step that has one, else None) and ``thread_verdict_field``
    (that field's ``name``/``type``/``core``/``halt_on``/``tones``; None without a form schema). A step
    without a form is read by the legacy ``verdict`` name. The root's own ``git`` stays its own (none),
    so task-wide totals count each step once."""
    at = {r.get("id"): i for i, r in enumerate(entries)}
    reported = {r.get("item"): at[r.get("id")] for r in entries if r.get("action") == "REPORT"}
    kids: Dict[Any, List[Dict[str, Any]]] = {}
    for it in items:
        kids.setdefault(it.get("parent"), []).append(it)

    def below(key: str) -> List[Dict[str, Any]]:
        out = []
        for c in kids.get(key, []):
            out += [c] + below(c["key"])
        return out

    for it in items:
        if it.get("role"):
            continue
        desc = below(it["key"])
        if it.get("review"):
            it["review_steps"] = [c["key"] for c in desc if (c.get("git") or {}).get("diff_ref")]
        # an item's ``git`` lists its files as records; ``task_total`` takes paths
        it["thread_git"] = task_total({c["key"]: {**c["git"], "files": [
            f.get("path") if isinstance(f, dict) else f for f in c["git"].get("files") or []]}
            for c in desc if c.get("git")})
        found = [(reported.get(c["key"], -1), _core_result(c, stored)) for c in desc if c.get("state") == "done"]
        found = sorted((x for x in found if x[1]), key=lambda x: x[0])
        it["thread_verdict"], it["thread_verdict_field"] = found[-1][1] if found else (None, None)


def _wakes_stopped(task: Mapping[str, Any], fleet: Optional[FleetDef], idle_now: bool) -> bool:
    """Whether the harness will not wake the director for what it has not seen: woken the most times
    in a row, or the task is idle and ``reconcile_idle`` waits or closes instead."""
    from .harness.handlers import Wake, director_role, reconcile_idle
    roles = fleet.director_roles() if fleet is not None else DIRECTOR_ROLES
    default = getattr(fleet, "director", "none")
    default = default if default != "none" else tuple(roles)[0]
    role = director_role(task, default, director_roles=roles)
    if task.get("flow") or consecutive_auto_wakes(task["entries"], role) >= DEFAULT_LIMITS.directors:
        return True
    return idle_now and not isinstance(reconcile_idle(task, role=role, director_roles=roles,
                                               halt_rules=fleet.halt_rules() if fleet is not None else None), Wake)


def items_view(records: List[Dict[str, Any]], meta: Dict[str, Any], run: Optional[str] = None, *,
               fleet: Optional[FleetDef] = None) -> Dict[str, Any]:
    """A task's work items for the dashboard (docs/design/work-items.md, Reading the board):
    ``items`` in board order, each with its ``state`` (core.items), ``waits_for`` ("answer"
    when it waits on a person, else None) and ``result`` (the REPORT or BLOCKED
    headline, with its ``result_points``); ``waiting_on_person`` (keys); ``blocked`` (keys of the
    blocked items, each waiting for a person to retry or drop it); ``held`` (the reason the task was paused, or None); ``idle``
    (why the open task is idle, or None).

    The stored state is passed through: each item also carries ``attempts``, ``turns``,
    ``cost_usd`` and ``resolved`` from the fold (docs/design/item-state.md, Reading).
    ``records`` holds the task's ITEM_UPDATED patches; ``entries`` leaves them out."""
    patches = [r for r in records if r.get("action") == "ITEM_UPDATED"]
    entries = [r for r in records if r.get("action") != "ITEM_UPDATED"]
    task = {"entries": entries, "patches": patches, "max_cost_usd": meta.get("max_cost_usd"), "run": run,
            "director": meta.get("director"), "flow": meta.get("flow")}  # who directs the task
    items = items_of(entries)
    d_roles = fleet.director_roles() if fleet is not None else None
    h_rules = fleet.halt_rules() if fleet is not None else None
    templates = fleet.templates() if fleet is not None else None
    if not items:
        return {"items": [], "closing": False, "waiting_on_person": [], "blocked": [], "held": None, "idle": None, "drained_waiting": False,
                "wakes_stopped": False, "work_item_counts": work_item_counts([], d_roles)}
    running = running_keys(entries)
    bkw: Dict[str, Any] = {}
    if d_roles is not None:
        bkw["director_roles"] = d_roles
    if h_rules is not None:
        bkw["halt_rules"] = h_rules
    with_runs, plain = board(task, running, **bkw), board(task, (), **bkw)  # one pass each, not one per item
    stored = folded(task)
    transfers = project_transfers(task, stored)
    last: Dict[tuple, Dict[str, Any]] = {}
    added: Dict[str, Dict[str, Any]] = {}  # the declaration, unaffected by later revisions
    queued = set(with_runs.director_queue)
    for r in entries:
        if r.get("action") == "ITEM" and isinstance(r.get("key"), str) and not r.get("revises"):
            added.setdefault(r["key"], r)
        if r.get("action") in ("REPORT", "BLOCKED") and isinstance(r.get("item"), str):
            last[(r["action"], r["item"])] = r
    reviews = review_cards(entries)
    git = item_gits(entries)  # each item's cumulative git summary (the reader step_gits and the CLI use)
    out = []
    for key, it in items.items():
        fit = stored.get(key, {})
        state = with_runs.state(key)
        person = plain.on_person(key)
        rec = last.get(("REPORT", key)) if state == "done" else last.get(("BLOCKED", key)) if state == "blocked" else None
        output = project_output(rec, git.get(key), bool(fit.get("declined")))
        declaration = added.get(key, {})
        out.append({"key": key, "headline": it.title, "input_prompt": it.input_prompt,
                    **({"review": reviews[key]} if key in reviews else {}),
                    "transfer": transfers[key], **({"review_state": fit["review_state"]} if fit.get("review_state") else {}),
                    "output": output, **_form_view(it, fit, templates),
                    "refs": [dict(r) for r in it.refs], **({"why": dict(it.why)} if it.why else {}),
                    "role": it.role, "model": it.model, "after": list(it.after),
                    "group": it.group, "final": it.final, "by": it.by, "under": it.under,
                    "added_at": declaration.get("timestamp"), "added_by": declaration.get("author"),
                    "added_id": declaration.get("id"), "state": state,
                    **({"queued": True} if state == "waiting" and key in queued else {}),
                    "waits_for": "answer" if person else None,  # only a ``human`` item waits for a person
                    "result": output["title"], "result_points": output["points"],
                    "attempts": int(fit.get("attempts") or 0), "turns": int(fit.get("turns") or 0),
                    "cost_usd": float(fit.get("cost_usd") or 0.0),
                    "resolved": fit.get("resolved"), **({"declined": True} if fit.get("declined") else {}),
                    "parent": it.parent, "next": it.next, "next_chosen": fit.get("next_chosen"),
                    "yields": int(fit.get("yields") or 0), "stored": stored_state(fit),
                    "template": it.template,
                    "git": git.get(key)})
    _roll_up_threads(out, entries, stored)
    hold = next((r for r in reversed(entries)
                 if r.get("action") == TASK_UPDATED and (r.get("changes") or {}).get("run")), None)
    closed = meta.get("run") == "closed"
    is_idle = meta.get("run") != "closed" and idle(task, running, **bkw)
    return {"items": out, "closing": not closed and _closing(entries, stored),
            "drained_waiting": meta.get("run") != "closed" and drained_waiting(task, running, director_roles=d_roles if d_roles is not None else DIRECTOR_ROLES),
            "wakes_stopped": meta.get("run") != "closed" and _wakes_stopped(task, fleet, is_idle),
            "work_item_counts": work_item_counts(out, d_roles), "waiting_on_person": [] if closed else [i["key"] for i in out if i["waits_for"]],
            "blocked": [] if closed else [i["key"] for i in out if i["state"] == "blocked"],  # each waits for a retry or a drop
            "held": (hold.get("reason") or "Paused") if held(task) and hold else None,
            "idle": why_idle(task).kind if is_idle else None}


def _ref_sources(
    project: Optional[Project],
    memory_md: Optional[Path] = None,
    referenced_files: Optional[set[str]] = None,
) -> Dict[str, Tuple[Path, str]]:
    """The files the file list offers, as key -> (path on disk, display name): the shared MEMORY.md,
    every task's ``refs/*.md`` (key ``refs/<task>/<name>``), and cross-project
    ``<project>:refs/<task>/<name>`` that tasks cite."""
    files: Dict[str, Tuple[Path, str]] = {}
    if memory_md and memory_md.is_file():
        files["MEMORY.md"] = (memory_md, "MEMORY.md")
    if project is None:
        return files
    for tid in task_ids(project):
        for p in sorted(project.refs_dir(tid).glob("*")):
            if p.name.startswith(".") or p.name.endswith(attachments.META_SUFFIX) or p.is_symlink() or not p.is_file():
                continue
            files[f"refs/{tid}/{p.name}"] = (p, f"{tid}/{p.name}")

    pdir_root = memory_md.parent / "projects" if memory_md is not None else project.dir.parent
    if pdir_root.is_dir() and referenced_files:
        for ref in sorted(referenced_files):
            pid, sep, rest = ref.partition(":")
            if not (sep and rest and PROJECT_ID_RE.match(pid)):
                continue
            other_dir = (pdir_root / pid).resolve()
            if not (other_dir / "project.json").is_file():
                continue
            try:
                target = resolve_task_ref(Project(id=pid, dir=other_dir), rest)
            except ValueError:
                continue
            if target.is_file() and target.suffix == ".md":
                files[ref] = (target, f"{pid}:{target.name}")
    return files


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _entry(key: str, name: str, content: str) -> Dict[str, Any]:
    return {"path": key, "filename": name, "content": content, "lines": len(content.splitlines()), "lang": "markdown"}


def _load_ref_files(
    project: Optional[Project],
    memory_md: Optional[Path] = None,
    referenced_files: Optional[set[str]] = None,
) -> Dict[str, Any]:
    files: Dict[str, Any] = {}
    for key, (path, name) in _ref_sources(project, memory_md, referenced_files).items():
        if path.suffix != ".md":
            entry = _file_entry(key, name, path)
        else:
            content = _read_text(path)
            entry = None if content is None else _entry(key, name, content)
        if entry is not None:
            files[key] = entry
    return files


def _file_entry(key: str, name: str, path: Path) -> Optional[Dict[str, Any]]:
    """The entry of a file that is not markdown: its type and meta, never its content."""
    try:
        info = attachments.describe(path)
    except OSError:
        return None
    lang = _LANGS.get(path.suffix.lower(), "diff" if path.suffix in (".diff", ".patch") else "plaintext")
    return {"path": key, "filename": name, "lang": lang, **info}


_line_counts: Dict[Tuple[str, int, int], int] = {}
_cache_lock = threading.Lock()


def _line_count(path: Path) -> Optional[int]:
    """Lines in a file, read again only when its size or modification time changed."""
    try:
        st = path.stat()
    except OSError:
        return None
    sig = (str(path), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if sig in _line_counts:
            return _line_counts[sig]
    content = _read_text(path)
    if content is None:
        return None
    n = len(content.splitlines())
    with _cache_lock:
        if len(_line_counts) > 4096:
            _line_counts.clear()
        _line_counts[sig] = n
    return n


def ref_listing(
    project: Optional[Project],
    memory_md: Optional[Path] = None,
    referenced_files: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """The file list without the files: what the sidebar shows (name, lines). A listed file has
    ``lazy`` set; its text comes from ``read_ref`` when it is opened."""
    files: Dict[str, Any] = {}
    for key, (path, name) in _ref_sources(project, memory_md, referenced_files).items():
        if path.suffix != ".md":
            entry = _file_entry(key, name, path)
            if entry is not None:
                files[key] = {**entry, "lazy": True}
            continue
        n = _line_count(path)
        if n is not None:
            files[key] = {"path": key, "filename": name, "lines": n, "lang": "markdown", "lazy": True}
    return files


def read_ref(
    project: Optional[Project],
    memory_md: Optional[Path],
    referenced_files: Optional[set[str]],
    key: str,
) -> Optional[Dict[str, Any]]:
    """One listed file with its text, or None when ``key`` is not in the listing. An image or binary
    has no text: its entry has an empty content, and /api/file serves its bytes. A text file that is
    not markdown has the size limit of /api/file (ProjectFileError 413)."""
    source = _ref_sources(project, memory_md, referenced_files).get(key)
    if not source:
        return None
    path, name = source
    entry = None if path.suffix == ".md" else _file_entry(key, name, path)
    if entry is not None and entry["kind"] != "text":
        return {**entry, "content": ""}
    if entry is not None:
        _check_ref_size(entry["size"], key)
    content = _read_text(path)
    if content is None:
        return None
    if entry is None:
        return _entry(key, name, content)
    return {**entry, "content": content, "lines": len(content.splitlines())}


def model_defaults(specs: Any) -> Dict[str, str]:
    """role -> the model the server runs it on when neither task nor item names one (its spec's
    model); roles the server does not run, or lets Claude Code pick for, are left out."""
    return {name: spec.model for name, spec in dict(specs or {}).items() if spec.model}


def settings_view(home: Path, pinned: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The server-wide settings for the page: every editable key with its live value (default < settings.json
    < pinned flag, computed now from the file) and where it came from, then the read-only server and
    environment rows. ``pinned``: the explicit flags of the in-process server; None reads them from
    server.json, where the running server wrote them at start (nothing editable is cached there)."""
    from .core import liveness
    from .setup import config

    server = liveness.status(home)
    info = server.pop("info")
    if pinned is None:
        pinned = info.get("pinned") or {}
    resolved = config.resolve(config.read_config(home), pinned, home=home)
    keys: List[Dict[str, Any]] = []
    for dotted, k in config.keys_for(home).items():
        value, source = resolved[dotted]
        row: Dict[str, Any] = {"key": dotted, "label": k.label, "value": value, "default": k.default,
                               "source": source, "editable": source != config.SOURCE_FLAG, "effect": k.effect}
        if source == config.SOURCE_FLAG:
            row["flag"] = k.flag
        if k.type == "model":
            row["choices"] = list(config.model_choices(k.role or "", home=home))
        elif k.type == "effort":
            row["choices"] = list(config.EFFORTS)
        else:
            row["min"], row["max"] = k.min, k.max
        keys.append(row)
    keys.extend(info.get("readonly") or [])
    return {"keys": keys, "server": server, "file": str(config.config_path(home))}


_fold_cache: Dict[str, Tuple[Tuple[Any, ...], List[Dict[str, Any]], set[str]]] = {}


def fold_signature(project: Project) -> Tuple[Any, ...]:
    """What the fold depends on: each task board and settings file, in number order, plus
    the project's active fleet identity so fleet edits refresh the cache."""
    fleet = _project_fleet(project)
    sig: List[Any] = [("fleet", fleet.name, tuple((n, r.form_version, r.models, r.can_direct) for n, r in fleet.roles.items()))]
    for tid in task_ids(project):
        for path in (project.board_file(tid), settings_path(project.dir, tid)):
            try:
                st = path.stat()
                sig.append((path, st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append((path, 0, 0))
    return tuple(sig)


def cached_fold(project: Project) -> Tuple[List[Dict[str, Any]], set[str]]:
    """``fold_blackboard``, remembered until a task board or settings file changes, a task
    directory appears, or the fleet changes.

    Several requests read the same boards (the page load asks three times); only the first
    replays them. The result is shared: callers must not change it."""
    sig = fold_signature(project)
    key = str(project.dir)
    with _cache_lock:
        hit = _fold_cache.get(key)
        if hit and hit[0] == sig:
            return hit[1], hit[2]
    tasks, referenced = fold_blackboard(project)
    with _cache_lock:
        if len(_fold_cache) > 16:
            _fold_cache.clear()
        _fold_cache[key] = (sig, tasks, referenced)
    return tasks, referenced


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


def ref_file(project: Project, path: str) -> Path:
    """The file ``refs/<task>/…`` names, inside the task's refs directory."""
    try:
        target = resolve_task_ref(project, path)
    except ValueError:
        raise ProjectFileError(404, f"{path} not found") from None
    if not target.is_file():
        raise ProjectFileError(404, f"{path} not found")
    return target


def read_bytes_capped(target: Path, path: str) -> bytes:
    """The bytes of an image or binary file, up to the attachment size limit."""
    with target.open("rb") as stream:
        data = stream.read(attachments.MAX_FILE_BYTES + 1)
    if len(data) > attachments.MAX_FILE_BYTES:
        raise ProjectFileError(413, f"{path} is too large to show")
    return data


def _check_ref_size(size: int, path: str) -> None:
    if size > MAX_PROJECT_FILE_BYTES * 8:
        raise ProjectFileError(413, f"{path} is too large to show")


def read_ref_diff(project: Project, path: str) -> Dict[str, Any]:
    """A ``refs/<task>/…`` text file (a run's ``<item>.diff``, a ``.log``, a ``.md``), read-only, inside
    the task's refs directory."""
    target = ref_file(project, path)
    _check_ref_size(target.stat().st_size, path)
    lang = {".diff": "diff", ".md": "markdown", ".json": "json", ".jsonl": "json"}.get(target.suffix, "plaintext")
    return {"path": path, "filename": target.name, "lang": lang,
            "content": target.read_text(encoding="utf-8", errors="replace")}


def read_project_file(roots: List[str], path: str) -> Dict[str, Any]:
    """Read one file a task cites from the project's workspace, for the file panel.

    path is what the agent wrote: relative to one of the project's roots (first root
    that has it wins) or absolute inside one, optionally with a line suffix
    (``core.py:120``, ``core.py#L120``). Read-only and scoped: the resolved file
    (symlinks followed) must sit inside a root, and hidden paths (.git, .env, .venv, …),
    binaries and files over MAX_PROJECT_FILE_BYTES are refused. An image (up to the attachment size
    limit) is answered as {"filename", "mime_type", "data": bytes} instead.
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
            kind, mime = attachments.classify(real)
            if kind == "image":
                return {"filename": real.name, "mime_type": mime, "data": read_bytes_capped(real, path)}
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


def find_task(project: Project, query: str) -> str:
    """The dashboard's version of BlastEngine.find_task: an id, t12 / 12 / #12, or title
    words. Raises LookupError listing every match when several titles match, and
    UnknownTaskError (a KeyError) when nothing matches."""
    tasks = {t["id"]: t for t in fold_blackboard(project)[0]}
    return match_task(query, tasks)


def _append_action(project: Project, task: str, build: Any) -> Dict[str, Any]:
    """Append a human action under the board's LOCK_EX, numbered like every other record of
    the task, so it never collides with an agent writing at the same time.
    ``build(meta, label, records)`` returns (kind, action, fields) from the task's replayed
    metadata, its label (tN) and its records."""
    try:
        board = project.board_file(task)
    except ValueError:
        raise ValueError(f"unknown task {task!r}") from None
    if not board.parent.is_dir():
        raise ValueError(f"unknown task {task!r}")
    with open(board, "a+", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            records: List[Dict[str, Any]] = []
            meta: Optional[Dict[str, Any]] = None
            for r in iter_board_records(f, board):
                if not isinstance(r, dict) or r.get("task") != task or r.get("kind") not in (MSG, EVENT):
                    continue
                if meta is None and r.get("action") == TASK_CREATED:
                    meta = _new_task(r)
                if meta is None:
                    continue
                records.append(r)
                if r.get("action") == TASK_UPDATED:
                    apply_task_changes(meta, r.get("changes") or {})
            if meta is None:
                raise ValueError(f"unknown task {task!r}")
            label = task_label(task)
            kind, action, fields, *after = build(meta, label, records)
            entry = new_record(kind, action, next_record_id(label, records, kind), task, **fields)
            write_locked(f, compact_record(entry))
            for step in after:  # the settings file, written after its copy on the board
                step()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return entry


def _human_summary(summary: Any, default: str) -> Dict[str, Any]:
    """What a person typed as a summary: ``{"title", "points"}`` as it is, or a note split into one
    (line 1 the title, the other lines points)."""
    if isinstance(summary, dict):
        return validate_summary(summary)
    return validate_summary(summary_of((summary or "").strip() or default))


TASK_STATES = ("start", "pause", "resume")


def task_config(project: Project, task: str, *, state: Optional[str] = None,
                max_cost_usd: Any = None, max_attempts: Any = ..., models: Any = None, director: Any = ...,
                add_tags: Any = None, remove_tags: Any = None, author: str = "human") -> Dict[str, Any]:
    """A person's settings for one task, each change one record of the board.

    ``state``: "start" runs it (``run: running``; its planner is on duty unless its director is none), "pause" holds it
    (nothing new starts; runs in flight finish), "resume" releases the hold. ``max_cost_usd``: the
    spend cap, a positive number. ``max_attempts``: runs per item, over each item's own limit
    (None: each item's own). ``models``: {role: model} the task's roles run on unless an item names
    one (a role left out or "" uses its default). ``add_tags`` / ``remove_tags``: tags to add and
    remove (the retired auto tag is not a tag to edit). Everything is checked
    before anything is written.
    Returns the last record written; ValueError when a value is refused or nothing would change."""
    if not task:
        raise ValueError("missing task")
    if state is not None and state not in TASK_STATES:
        raise ValueError(f"state must be one of {', '.join(TASK_STATES)}")
    raw: Dict[str, Any] = {}
    if max_cost_usd is not None:
        raw["max_cost_usd"] = max_cost_usd
    if max_attempts is not ...:
        raw["max_attempts"] = max_attempts
    if models is not None:
        raise ValueError("configure role models in project settings")
    if director is not ...:
        raw["director"] = director
    d_roles = _project_fleet(project).director_roles()
    changes = check_changes(raw, director_roles=d_roles, fleet=_project_fleet(project))
    tags_add, tags_remove = [], []
    if add_tags or remove_tags:
        for name, given in (("add_tags", add_tags), ("remove_tags", remove_tags)):
            if given is not None and (not isinstance(given, list) or not all(isinstance(t, str) for t in given)):
                raise ValueError(f"{name} must be a list of tags")
        tags_add, tags_remove = normalize_tags(add_tags), normalize_tags(remove_tags)
        if AUTO_TAG in tags_add or AUTO_TAG in tags_remove:
            raise ValueError(f"the {AUTO_TAG!r} tag is retired: start a task with state=start, not a tag")
        both = sorted(set(tags_add) & set(tags_remove))
        if both:
            raise ValueError(f"tag(s) both added and removed: {', '.join(both)}")
    if not changes and not tags_add and not tags_remove and state is None:
        raise ValueError("nothing to change")

    last: Dict[str, Any] = {}
    if tags_add or tags_remove:
        def build_tags(meta, label, records):
            have = list(meta.get("tags") or [])
            tags = apply_tag_change(have, tags_add, tags_remove)
            if tags == have:
                raise ValueError("nothing to change")
            went, came = [t for t in have if t not in tags], [t for t in tags if t not in have]
            return EVENT, TASK_UPDATED, {"author": author, "changes": {"tags": tags},
                                         "reason": "Task settings: tags " + " ".join([f"+{t}" for t in came] + [f"-{t}" for t in went])}
        try:
            last = _append_action(project, task, build_tags)
        except ValueError:
            if not changes and state is None:
                raise
    if changes or state is not None:
        def build_settings(meta, label, records):
            current = read_settings(project.dir, task, director_roles=d_roles)
            apply_settings(meta, current)
            now = {"run": meta["run"], "max_cost_usd": meta.get("max_cost_usd"),
                   "max_attempts": meta.get("max_attempts"), "models": meta.get("models") or {},
                   "director": meta.get("director")}
            want = dict(changes)
            if state is not None:
                run = now["run"]
                if state == "start" and run in (RUN_PAUSED, RUN_RUNNING):
                    raise ValueError("the task already runs" if run == RUN_RUNNING
                                     else "the task is paused: resume it")
                if state == "pause" and run != RUN_RUNNING:
                    raise ValueError("the task is already paused" if run == RUN_PAUSED else
                                     "the task is closed: resume it" if run == RUN_CLOSED else "the task is not started")
                if state == "start" and run == RUN_CLOSED:
                    raise ValueError("the task is closed: resume it")
                if state == "resume" and run not in (RUN_PAUSED, RUN_CLOSED):
                    raise ValueError("the task is not paused or closed")
                want["run"] = RUN_PAUSED if state == "pause" else RUN_RUNNING
            # only what differs is a change (a save of an unchanged form writes nothing)
            diff = {k: v for k, v in want.items() if now.get(k) != v and not (v is None and now.get(k) in (None, {}))}
            if not diff:
                raise ValueError("nothing to change")
            if (now["run"], diff.get("run")) == (RUN_DRAFT, RUN_RUNNING) and diff.get("max_cost_usd", now["max_cost_usd"]) is None:
                diff["max_cost_usd"] = new_task_max_cost(project.dir.parent.parent)
            fields = {"author": author, "changes": diff}
            note = {"start": "Started: the planner runs it", "pause": "Paused", "resume": "Resumed"}.get(state)
            if note:
                fields["reason"] = note
            return EVENT, TASK_UPDATED, fields, lambda: write_settings(project.dir, task, merge_settings(current, diff), director_roles=d_roles)
        last = _append_action(project, task, build_settings)
    return last


def resolve_task(project: Project, task: str, outcome: str = "RESOLVED",
                  summary: Any = None, author: str = "human") -> Dict[str, Any]:
    if not task:
        raise ValueError("missing task")
    outcome = str(outcome).upper()
    if outcome not in RESOLVE_STATUSES:
        raise ValueError(f"outcome must be one of {', '.join(RESOLVE_STATUSES)}")
    text = _human_summary(summary, f"Task resolved as {outcome}")

    d_roles = _project_fleet(project).director_roles()

    def build(meta, label, records):
        current = read_settings(project.dir, task, director_roles=d_roles)
        if current.get("run") == RUN_CLOSED:
            raise TaskClosedError(f"task {task!r} is already closed ({current.get('outcome')})")
        return (MSG, "RESOLVE_TASK", {"author": author, "outcome": outcome, "run": RUN_CLOSED, "summary": text},
                lambda: write_settings(project.dir, task, merge_settings(current, {"run": RUN_CLOSED, "outcome": outcome}), director_roles=d_roles))
    return _append_action(project, task, build)


DRAFT_MATERIAL_MAX_CHARS = 5000
DRAFT_SUBJECT_MAX_CHARS = 72
DRAFT_SYSTEM = (
    "You write a git commit message. Use only the facts given in the input; never infer or add anything else. "
    "Do not state line counts or diff statistics. Format: a subject line of at most 72 characters starting with "
    "the task prefix given, then a blank line, then a short body. Output the message only, with no code fences "
    "or commentary."
)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _draft_message(text: str, task: str) -> str:
    """A model's answer as a commit message: no code fence, a ``tNNN:`` subject of at most 72
    characters, a blank line, the body. "" when there is nothing usable."""
    lines = [ln.rstrip() for ln in (text or "").strip().split("\n") if not ln.startswith("```")]
    while lines and not lines[0]:
        lines.pop(0)
    if not lines:
        return ""
    subject = lines[0].strip()
    if not subject.startswith(f"{task}:"):
        subject = f"{task}: {subject}"
    body = "\n".join(lines[1:]).strip()
    return _clip(subject, DRAFT_SUBJECT_MAX_CHARS) + (f"\n\n{body}" if body else "")


def _task_material(t: Dict[str, Any], items: List[Dict[str, Any]]) -> List[str]:
    """The shared context of a model call about a task: its title and first goal paragraph."""
    goal = str(t.get("goal") or "").strip().split("\n\n")[0]
    return [f"Task title: {' '.join(str(t.get('title') or 'changes').split())}"] + ([f"Goal: {_clip(goal, 800)}"] if goal else [])


def _task_context(project: Project, task: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """The folded task (read-only; only its own board) and its non-director items, for a commit draft."""
    t = next((x for x in fold_blackboard(project, only=task)[0] if x["id"] == task), None)
    if t is None:
        raise ValueError(f"unknown task {task!r}")
    directors = set(t.get("director_roles") or ())
    return t, [i for i in t.get("items") or [] if not is_director_item(i, directors)]


def commit_draft_action(project: Project, task: str, *, engine: Any) -> Dict[str, Any]:
    """A drafted commit message for ``task``: ``{"message", "source": "llm"|"template", "error"?}``.
    The template (subject plus one line per done item's report title) answers when the task has no
    director, or the engine fails. Read-only: nothing is written or committed."""
    from .harness.gitstate import task_git_state
    if not task:
        raise ValueError("missing task")
    t, items = _task_context(project, task)
    title = " ".join(str(t.get("title") or "changes").split())
    subject = _clip(f"{task}: {title}", DRAFT_SUBJECT_MAX_CHARS)
    body = "\n".join(f"- {i['result']}" for i in items if i.get("state") == "done" and i.get("result"))
    template = {"message": subject + (f"\n\n{body}" if body else ""), "source": "template"}
    if t.get("director") == "none":
        return template
    try:
        worktree = bool(t.get("worktree"))
        st = task_git_state(list(project.roots), task, worktree)
        paths: List[str] = []
        if worktree:
            from .harness.gitstate import task_diff
            paths = [f["path"] for f in task_diff(list(project.roots), task, t.get("merge"))["files"]]
        else:  # no task branch: what is uncommitted is what a commit would take
            paths = [f["path"] for f in st["files"]]
        parts = [f"Task prefix: {task}:"] + _task_material(t, items)
        if paths:
            parts.append(_clip("Changed files:\n" + "\n".join(paths), 1500))
        reports = [f"- {i['result']}" + "".join(f"\n  - {p}" for p in i.get("result_points") or [])
                   for i in items if i.get("state") == "done" and i.get("result")]
        if reports:
            parts.append("Step reports:\n" + "\n".join(reports))
        answer = engine.complete(DRAFT_SYSTEM, _clip("\n\n".join(parts), DRAFT_MATERIAL_MAX_CHARS))
        message = _draft_message(answer, task)
        if not message:
            raise ValueError("the model returned an empty draft")
    except Exception as e:  # a draft is a convenience: any failure falls back to the template
        return {**template, "error": str(e)}
    return {"message": message, "source": "llm"}


def commit_task_action(project: Project, task: str, *, message: str = "", author: str = "human") -> Dict[str, Any]:
    """Commit uncommitted changes in ``task``'s checkout (its worktree if worktree task, else repo root)."""
    from .core import BlastEngine
    from .harness.gitstate import commit_task
    if not task:
        raise ValueError("missing task")
    eng = BlastEngine(project.dir.parent.parent, project=project.id)
    tasks = eng.get_blackboard_state()["tasks"]
    if task not in tasks:
        raise ValueError(f"unknown task {task!r}")
    t = tasks[task]
    msg = (message or "").strip() or f"{task}: {t.get('title') or 'changes'}"
    return commit_task(list(project.roots), task, bool(t.get("worktree")), msg,
                       home=project.dir.parent.parent)


def merge_task_action(project: Project, task: str, *, message: str = "", keep_worktree: bool = False,
                      author: str = "human") -> Dict[str, Any]:
    """Commit (if dirty) and merge a worktree task's branch into the main checkout, recording the merge."""
    from .core import BlastEngine
    from .harness.gitstate import merge_task
    if not task:
        raise ValueError("missing task")
    eng = BlastEngine(project.dir.parent.parent, project=project.id)
    tasks, _ = fold_blackboard(project, only=task)
    if not tasks:
        raise ValueError(f"unknown task {task!r}")
    t = tasks[0]
    status = t["timeline_status"]
    if status.get("blocks_merge"):
        raise ValueError(status["reason"] + " 暂不能合并。")
    msg = (message or "").strip() or f"{task}: {t.get('title') or 'changes'}"
    rec = merge_task(list(project.roots), task, bool(t.get("worktree")),
                     commit_message=msg, remove_worktree=not keep_worktree, home=project.dir.parent.parent)
    eng.record_merge(task, rec["commit"], base=rec["base"] or "", branch=rec["branch"] or "",
                     from_sha=rec["from"] or "", author=author)
    return rec
