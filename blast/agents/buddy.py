"""Buddy: a task's read-only adviser (docs/design/buddy-ui.md §3.2-3.3).

One thread per task in ``tasks/<T>/buddy.jsonl``, apart from ``board.jsonl``: a Buddy turn reads the board
and the repository and writes only its own file, so it never wakes the scheduler. A ``chat`` turn answers a
person; a ``digest`` turn sums up a board milestone (``BuddyDigestWatcher``). Both resume one claude session
and are told only what the board gained since the last turn (``board_seq``: records of the board seen).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..core.common import ITEM_UPDATED, apply_task_changes, iter_board_records, summary_points, summary_title
from ..core.items import (DIRECTOR_ROLES, HUMAN_ROLE, drained_waiting, folded, item_schema, items_of,
                          stored_state)
from ..core.projects import Project, list_projects, load_project
from ..core.runs import item_gits
from ..core.settings import RUN_RUNNING, apply_settings, read_settings
from .roles import role_env
from .runner import RunContext, kill_group
from .runs import running_keys
from .runtimes import CLAUDE, is_codex, is_copilot

log = logging.getLogger("blast.buddy")

TARGET_KINDS = ("task", "item", "diff")
DEFAULT_MODEL = "sonnet"
TURN_TIMEOUT = 300.0
DEBOUNCE_SECS = 1.5
POLL_SECS = 0.5
PROMPT_MAX_CHARS = 60_000
HISTORY_MAX_CHARS = 6_000
GUARD = Path(__file__).with_name("buddy_guard.py")

TOOLS = "Read,Grep,Glob,Bash"
ALLOWED = ["Read", "Grep", "Glob", "Bash(blast bb show:*)", "Bash(blast bb ref:*)", "Bash(blast mem query:*)",
           "Bash(blast code:*)",
           *(f"Bash(git {pre}{sub}:*)" for pre in ("", "-C * ")
             for sub in ("status", "log", "show", "diff", "worktree", "branch"))]

SYSTEM = """You are Buddy, the read-only adviser of one task on a blast board. You answer the person and sum up \
what happened. You can read files and run only: blast bb show|ref, blast mem query, blast code, and git \
[-C dir] status|log|show|diff|worktree list|branch. One command at a time, no pipes. You change nothing: no \
files, no board. The board is given to you as <board_snapshot>, later turns as <board_delta> (what is new since \
your last turn). Check the repository when the board does not answer. Be brief and concrete.
When there is something the person could do with one click, end your reply with
<buddy_actions>[...]</buddy_actions>: a JSON array of
{"type": "dispatch", "label": str, "message": str}  (an instruction for the planner), or
{"type": "todos", "title": str, "items": [{"id": str, "text": str, "cmd"?: str, "required"?: bool}]}  (steps the
person does by hand). Leave the block out otherwise."""

# over the repository's config, for every git a turn runs
GIT_CONFIG = (("core.fsmonitor", "false"), ("core.hooksPath", os.devnull), ("log.showSignature", "false"),
              ("diff.ignoreSubmodules", "all"),
              ("diff.autoRefreshIndex", "false"))  # git diff writes the index despite GIT_OPTIONAL_LOCKS

DIGEST_REQUEST = ("The board reached a milestone. Sum it up in 2-4 plain sentences: what was just finished, the "
                  "conclusion or blocker, and what happens next or which to-do waits for the person.")


class BuddyError(RuntimeError):
    """The model run of a turn failed; nothing was written."""


# -- storage ----------------------------------------------------------------------------

def buddy_file(project: Project, task: str) -> Path:
    return project.task_dir(task) / "buddy.jsonl"


def _legacy_file(project: Project, task: str) -> Path:
    return project.task_dir(task) / "sidetasks.jsonl"


def buddy_task_id(project: Project, task: str) -> str:
    """``task`` (t12 / 12 / #12) as an existing task id, from the directory alone. KeyError when there is none."""
    tid = "t" + task.lstrip("t#") if task.lstrip("t#").isdigit() else task
    try:
        if project.task_dir(tid).is_dir():
            return tid
    except ValueError:
        pass
    raise KeyError(f"unknown task {task!r}")


def _read_turns(path: Path) -> List[Dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            turn = json.loads(line)
        except ValueError:
            continue  # a line torn by a crash
        if isinstance(turn, dict):
            out.append({"kind": "chat", **turn})  # a sidetasks.jsonl line has no kind: it is a chat
    return out


def _thread(project: Project, task: str) -> List[Dict[str, Any]]:
    """Every record of the thread: its turns and its ``cursor`` lines (a ``board_seq`` without a turn)."""
    f = buddy_file(project, task)
    return _read_turns(f if f.exists() else _legacy_file(project, task))


def buddy_turns(project: Project, task: str) -> List[Dict[str, Any]]:
    """The thread's turns; the old ``sidetasks.jsonl`` while there is no ``buddy.jsonl`` yet."""
    return [t for t in _thread(project, task) if t["kind"] != "cursor"]


def board_cursor(project: Project, task: str) -> Optional[int]:
    """The ``board_seq`` the thread has reached; None before it has one."""
    return _last(_thread(project, task), "board_seq")


def append_buddy_turn(project: Project, task: str, turn: Mapping[str, Any]) -> Dict[str, Any]:
    """Append one turn (given an ``id`` and ``ts``). The first one carries the old side thread over."""
    f = buddy_file(project, task)
    old = [] if f.exists() else _read_turns(_legacy_file(project, task))
    rec = {"id": f"b{len(_thread(project, task)) + 1}", "ts": time.time(), **turn}
    with open(f, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write("".join(json.dumps(t, ensure_ascii=False) + "\n" for t in [*old, rec]))
    return rec


def buddy_clear(project: Project, task: str) -> None:
    buddy_file(project, task).unlink(missing_ok=True)
    _legacy_file(project, task).unlink(missing_ok=True)


def _last(turns: List[Dict[str, Any]], key: str) -> Any:
    return next((t[key] for t in reversed(turns) if t.get(key) is not None), None)


def signature(project: Project) -> Tuple[Any, ...]:
    """Changes when any task's Buddy thread does (the dashboard's live stream)."""
    out = []
    for f in sorted(project.tasks_dir.glob("t*/buddy.jsonl")):
        try:
            st = f.stat()
        except OSError:
            continue
        out.append((f.parent.name, st.st_mtime_ns, st.st_size))
    return tuple(out)


# -- the board as context ---------------------------------------------------------------

def _records(project: Project, task: str) -> List[Dict[str, Any]]:
    board = project.board_file(task)
    if not board.exists():
        return []
    with open(board, "r", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        try:
            return [r for r in iter_board_records(f, board) if isinstance(r, dict)]
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _task_of(project: Project, task: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The task's metadata and board, as ``core.items`` reads them."""
    created = next((r for r in records if r.get("action") == "TASK_CREATED"), {})
    meta: Dict[str, Any] = {k: created.get(k) for k in ("title", "goal", "constraints", "refs", "worktree", "flow")}
    for r in records:
        if r.get("action") == "TASK_UPDATED":
            apply_task_changes(meta, r.get("changes") or {})
    apply_settings(meta, read_settings(project.dir, task))
    meta["id"] = task
    meta["entries"] = [r for r in records if r.get("action") != ITEM_UPDATED]
    meta["patches"] = [r for r in records if r.get("action") == ITEM_UPDATED]
    return meta


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _summary_lines(summary: Any) -> List[str]:
    return [summary_title(summary), *(f"  - {p}" for p in summary_points(summary))]


def _snapshot(t: Mapping[str, Any]) -> str:
    entries = t["entries"]
    out = [f"Task {t['id']}: {t.get('title')}", f"Goal:\n{t.get('goal') or ''}"]
    if t.get("constraints"):
        out.append("Constraints:\n" + "\n".join(f"- {c}" for c in t["constraints"]))
    if t.get("refs"):
        out.append("Refs: " + _json(t["refs"]))
    for r in entries:
        if r.get("action") == "CHECKPOINT":
            out.append("\n".join([f"CHECKPOINT {r.get('id')}:", *_summary_lines(r.get("summary"))]))
    reports = {r.get("item"): r for r in entries if r.get("action") in ("REPORT", "BLOCKED")}
    stored, gits = folded(t), item_gits(entries)
    todos = []
    for key, it in items_of(entries).items():
        fit = stored.get(key, {})
        state = stored_state(fit)
        lines = [f"Item {key} [{state}] role={it.role}: {it.title}"]
        rec = reports.get(key)
        if rec is not None:
            lines.append(f"{rec['action']}:")
            lines += _summary_lines(rec.get("summary"))
        if fit.get("form_values"):
            lines.append("form_values: " + _json(fit["form_values"]))
        git = gits.get(key)
        if git:
            lines.append("diff: " + _json({k: git[k] for k in ("diff_ref", "turn_files", "files") if git.get(k)}))
        out.append("\n".join(lines))
        if it.role == HUMAN_ROLE and state == "open":
            todos.append(f"- {key}: {it.title}")
    if todos:
        out.append("Open to-dos of the person:\n" + "\n".join(todos))
    # too long: every part gets an equal share, so none is left out
    share = PROMPT_MAX_CHARS // len(out) if sum(map(len, out)) > PROMPT_MAX_CHARS else PROMPT_MAX_CHARS
    return "\n\n".join(_clip(part, share) for part in out)


def _delta_line(r: Mapping[str, Any]) -> Optional[str]:
    action, item = r.get("action"), r.get("item") or r.get("key")
    changes = r.get("changes") or {}
    if action == ITEM_UPDATED:
        if "form_values" not in changes:
            return None
        return f"to-do values of {item}: {_json(changes['form_values'])}"
    if action == "TASK_UPDATED":
        if changes.get("merge"):
            return "MERGED " + _json(changes["merge"])
        told = {k: changes[k] for k in ("title", "goal", "constraints", "run") if k in changes}
        return f"TASK_UPDATED {_json(told)}" if told else None
    if action in ("PROGRESS", "AGENT_STARTED", "AGENT_FINISHED", "TASK_CREATED"):
        return None
    head = " ".join(str(x) for x in (action, r.get("id"), item, f"by {r.get('author')}") if x)
    if action == "ITEM":
        return f"{head} role={r.get('role')}: {r.get('title')}\n{r.get('goal') or ''}".rstrip()
    lines = [head, *_summary_lines(r.get("summary"))]
    if r.get("form_values") or r.get("form"):
        lines.append("form: " + _json(r.get("form_values") or r.get("form")))
    return "\n".join(x for x in lines if x)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _delta(records: List[Dict[str, Any]], since_seq: int, reach: int = 0) -> Tuple[str, int]:
    """(the lines of the records after ``since_seq`` that fit, whole record by record, oldest first; the seq
    of the last record covered). What does not fit is for the next turn, but the record ``reach`` is always
    covered: when the records up to it are too long together, each gets an equal share."""
    lines: List[str] = []
    size, covered = 0, since_seq
    for seq, r in enumerate(records[since_seq:], since_seq + 1):
        line = _delta_line(r)
        if line:
            line = _clip(line, PROMPT_MAX_CHARS)  # one record that is too long by itself
            if lines and seq > reach and size + len(line) > PROMPT_MAX_CHARS:
                break
            lines.append(line)
            size += len(line) + 2
        covered = seq
    if size > PROMPT_MAX_CHARS:
        share = max(1, PROMPT_MAX_CHARS // len(lines))
        lines = [_clip(line, share) for line in lines]
    return "\n\n".join(lines), covered


def build_buddy_prompt(project: Project, task: str, since_seq: Optional[int], *, target: Optional[Mapping[str, Any]] = None,
                       question: Optional[str] = None,
                       digest_of: Optional[List[Tuple[int, str]]] = None) -> Tuple[str, int, Optional[str]]:
    """(the prompt of one turn, the board_seq it covers, the milestone a digest is of: the latest of
    ``digest_of`` within that board_seq). ``since_seq`` None: a first turn, which gets the
    whole ``<board_snapshot>`` (and the thread so far); else only ``<board_delta>`` of the records after it,
    as many of them as fit (``_delta``).
    ValueError for a target that names no item or path."""
    records = _records(project, task)
    t = _task_of(project, task, records)
    seq = len(records)
    parts: List[str] = []
    if since_seq is None:
        parts.append(f'<board_snapshot seq="{seq}">\n{_snapshot(t)}\n</board_snapshot>')
        prior = "\n\n".join(
            (f"Q: {h.get('question')}\n" if h.get("kind") == "chat" else "Digest:\n") + f"A: {h.get('answer')}"
            for h in buddy_turns(project, task))
        if prior:
            parts.append(f"<previous_conversation>\n{prior[-HISTORY_MAX_CHARS:]}\n</previous_conversation>")
    else:
        body, covered = _delta(records, since_seq, digest_of[0][0] if digest_of else 0)
        if covered < seq:
            body += (f"\n\n({seq - covered} newer records are not shown yet; they come with a later turn. "
                     f"blast bb show {task} has the current state.)")
        parts.append(f'<board_delta from_seq="{since_seq}" to_seq="{covered}">\n{body}\n</board_delta>')
        seq = covered
    basis = next((rid for n, rid in reversed(digest_of or []) if n <= seq), None)
    if digest_of:
        parts.append(f'<digest_request basis="{basis}">\n{DIGEST_REQUEST}\n</digest_request>')
    else:
        kind = (target or {}).get("kind")
        if kind == "item":
            it = items_of(t["entries"]).get(target.get("item"))
            if it is None:
                raise ValueError(f"unknown item {target.get('item')!r}")
            report = next((r for r in reversed(t["entries"])
                           if r.get("action") in ("REPORT", "BLOCKED") and r.get("item") == it.key), None)
            lines = [f"The question is about item {it.key}: {it.title}", f"Brief: {_clip(it.goal or '', 1500)}"]
            if report:
                lines += ["Report:", *_summary_lines(report.get("summary"))]
            parts.append("\n".join(lines))
        elif kind == "diff":
            if not str(target.get("path") or "").strip():
                raise ValueError("a diff target needs a path")
            parts.append(f"The question is about the changes of the file {target['path']}: read its diff.")
        parts.append(f"<question>\n{question}\n</question>")
    return "\n\n".join(parts), seq, basis


# -- actions ----------------------------------------------------------------------------

_ACTIONS_RE = re.compile(r"\s*<buddy_actions>(.*?)</buddy_actions>\s*\Z", re.S)


def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _proposal(p: Any) -> bool:
    if not isinstance(p, dict):
        return False
    if p.get("type") == "dispatch":
        return _text(p.get("label")) and _text(p.get("message"))
    items = p.get("items")
    return (p.get("type") == "todos" and _text(p.get("title")) and isinstance(items, list) and bool(items)
            and all(isinstance(i, dict) and _text(i.get("id")) and _text(i.get("text")) for i in items))


def parse_actions(reply: str) -> Tuple[str, List[Dict[str, Any]]]:
    """(the reply without its trailing ``<buddy_actions>`` block, the well-formed proposals of it)."""
    m = _ACTIONS_RE.search(reply)
    if m is None:
        return reply.strip(), []
    try:
        found = json.loads(m.group(1))
    except ValueError:
        found = []
    return reply[:m.start()].strip(), [p for p in found if _proposal(p)] if isinstance(found, list) else []


# -- the runner -------------------------------------------------------------------------

def buddy_cwd(project: Project, task: str, worktree: bool) -> str:
    """The task's worktree when it is there, else the project's first root."""
    roots = [Path(r).expanduser().resolve() for r in project.roots]
    if not roots:
        raise BuddyError(f"project {project.id!r} has no root")
    if worktree:
        for root in roots:
            if (root / ".worktrees" / task).is_dir():
                return str(root / ".worktrees" / task)
    return str(roots[0])


def git_env(env: Mapping[str, str]) -> Dict[str, str]:
    """``env`` with Git kept from writing: no index refresh, no fsmonitor, no hooks, no external diff."""
    out = {k: v for k, v in env.items() if k != "GIT_EXTERNAL_DIFF"}
    out["GIT_OPTIONAL_LOCKS"] = "0"
    first = int(out.get("GIT_CONFIG_COUNT") or 0)
    for n, (key, value) in enumerate(GIT_CONFIG, first):
        out[f"GIT_CONFIG_KEY_{n}"], out[f"GIT_CONFIG_VALUE_{n}"] = key, value
    out["GIT_CONFIG_COUNT"] = str(first + len(GIT_CONFIG))
    return out


def run_process(cmd: List[str], cwd: str, env: Mapping[str, str], timeout: float,
                cancel: threading.Event) -> Optional[Tuple[str, str, int]]:
    """(stdout, stderr, returncode) of ``cmd``; None when ``cancel`` was set and the process killed."""
    proc = subprocess.Popen(cmd, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=0.2)
            return out, err, proc.returncode
        except subprocess.TimeoutExpired:
            if cancel.is_set() or time.monotonic() >= deadline:
                kill_group(proc)
                out, err = proc.communicate()
                return None if cancel.is_set() else (out, f"timed out after {timeout:.0f}s", 124)


class _TaskState:
    def __init__(self) -> None:
        self.lock = threading.Lock()  # one turn per task at a time
        self.mutex = threading.Lock()  # guards the fields below
        self.running: Optional[str] = None  # "chat" | "digest"
        self.chats = 0  # chats waiting for the lock
        self.cancel = threading.Event()


class BuddyRunner:
    def __init__(self, home: Path, *, run: Optional[Callable[..., Optional[Tuple[str, str, int]]]] = None,
                 claude_bin: str = "claude", timeout: float = TURN_TIMEOUT) -> None:
        self.home = Path(home)
        self.run = run or run_process
        self.claude_bin = claude_bin
        self.timeout = timeout
        self._states: Dict[Tuple[str, str], _TaskState] = {}
        self._guard = threading.Lock()

    def _state(self, project: Project, task: str) -> _TaskState:
        with self._guard:
            return self._states.setdefault((project.id, task), _TaskState())

    def shutdown(self) -> None:
        """Kill the turns in flight: their processes are in their own groups and would outlive the server."""
        with self._guard:
            states = list(self._states.values())
        for st in states:
            st.cancel.set()
        for st in states:
            if st.lock.acquire(timeout=2):
                st.lock.release()

    def running(self, project: Project, task: str) -> Optional[str]:
        return self._state(project, task).running

    def model(self, project: Project) -> str:
        m = project.models.get("buddy")
        return m if m and not is_codex(m) and not is_copilot(m) else DEFAULT_MODEL

    def command(self, project: Project, task: str, *, prompt: str, cwd: str, session_id: str,
                resume: bool) -> Tuple[List[str], Dict[str, str]]:
        """The claude command and environment of one turn. ``kind: comment`` also makes the ``blast`` CLI
        refuse board writes; the PreToolUse hook is what holds Bash to read-only commands."""
        ctx = RunContext(home=self.home, project=project.id, task=task, role="buddy", author="claude-buddy",
                         cwd=cwd, work={"kind": "comment"}, session_id=session_id, resume=resume,
                         model=self.model(project))
        guard = f"{shlex.quote(sys.executable)} {shlex.quote(str(GUARD))}"
        hook = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": guard}]}]}}
        system = SYSTEM + (f"\nAnswer in the language {project.lang!r}." if project.lang else "")
        cmd = CLAUDE.build_command(ctx, prompt=prompt, system=system, tools=TOOLS, allowed=ALLOWED, hook=hook,
                                   model=ctx.model, bin=self.claude_bin)
        return cmd, git_env(role_env(ctx))

    def _turn(self, project: Project, task: str, cancel: threading.Event, **ask: Any) -> Optional[Dict[str, Any]]:
        """Run one turn, resuming the thread's session when it was started in this cwd; a failed resume
        starts over with the whole snapshot. The turn's fields (not yet written), None when cancelled."""
        turns = _thread(project, task)
        records = _records(project, task)
        cwd = buddy_cwd(project, task, bool(_task_of(project, task, records).get("worktree")))
        sid, since = _last(turns, "session_id"), _last(turns, "board_seq")
        resume = bool(sid) and since is not None and _last(turns, "cwd") == cwd
        while True:
            prompt, seq, basis = build_buddy_prompt(project, task, since if resume else None, **ask)
            session = sid if resume else str(uuid.uuid4())
            cmd, env = self.command(project, task, prompt=prompt, cwd=cwd, session_id=session, resume=resume)
            try:
                done = self.run(cmd, cwd, env, self.timeout, cancel)
            except OSError as e:
                raise BuddyError(f"cannot start claude: {e}") from e
            if done is None:
                return None
            res = CLAUDE.parse_result(*done)
            if not res.get("is_error"):
                break
            if not resume:
                raise BuddyError(f"claude failed ({res.get('subtype')}): {str(res.get('result'))[-500:]}")
            resume = False
        answer, proposals = parse_actions(str(res.get("result") or ""))
        total = res.get("total_cost_usd")  # the session's total so far
        total = float(total) if isinstance(total, (int, float)) else 0.0
        before = float(_last(turns, "session_cost_usd") or 0.0) if resume else 0.0
        return {**({"basis_id": basis} if basis else {}), "answer": answer, "proposals": proposals, "board_seq": seq,
                "session_id": res.get("session_id") or session, "cwd": cwd, "model": self.model(project),
                "cost_usd": max(0.0, total - before), "session_cost_usd": total}

    def chat(self, project: Project, task: str, question: Any, target: Any = None) -> Dict[str, Any]:
        """Answer a person. A running digest is stopped (this turn covers its records). ValueError for a bad
        request, BuddyError for a failed run; either way nothing is written."""
        question = str(question or "").strip()
        target = {"kind": "task"} if target is None else target
        if not question or not isinstance(target, dict) or target.get("kind") not in TARGET_KINDS:
            raise ValueError("need a question and a target of kind task|item|diff")
        build_buddy_prompt(project, task, None, target=target, question=question)  # refuse before waiting
        st = self._state(project, task)
        with st.mutex:
            st.chats += 1
            if st.running == "digest":
                st.cancel.set()
        with st.lock:
            with st.mutex:
                st.chats -= 1
                st.running, st.cancel = "chat", threading.Event()
            try:
                turn = self._turn(project, task, st.cancel, target=target, question=question)
                if turn is None:
                    raise BuddyError("the turn was cancelled")
                return append_buddy_turn(project, task, {"kind": "chat", "target": target, "question": question, **turn})
            finally:
                st.running = None

    def digest(self, project: Project, task: str, floor: int = 0) -> str:
        """Sum up the milestones newer than the thread's ``board_seq`` (and ``floor``). "busy" (try again
        later: a turn is running or a chat is waiting), "none" (nothing to sum up), "done" or "failed"."""
        st = self._state(project, task)
        if not st.lock.acquire(blocking=False):
            return "busy"
        try:
            with st.mutex:
                if st.chats:
                    return "busy"
                st.running, st.cancel = "digest", threading.Event()
            seen = max(floor, board_cursor(project, task) or 0)
            found = milestones(project, task, seen)
            if not found:
                return "none"
            try:
                turn = self._turn(project, task, st.cancel, digest_of=found)
            except BuddyError as e:
                log.warning("digest %s:%s: %s", project.id, task, e)
                return "failed"
            if turn is None:
                return "busy"
            append_buddy_turn(project, task, {"kind": "digest", "from_seq": seen, **turn})
            log.info("digest %s:%s basis=%s cost=$%.5f", project.id, task, turn["basis_id"], turn["cost_usd"])
            return "done"
        finally:
            st.running = None
            st.lock.release()

    def clear(self, project: Project, task: str) -> None:
        st = self._state(project, task)
        with st.mutex:
            st.cancel.set()
        with st.lock:
            buddy_clear(project, task)
            # what was on the board stays summed up: only the conversation is forgotten
            append_buddy_turn(project, task, {"kind": "cursor", "board_seq": len(_records(project, task))})

    def ensure_cursor(self, project: Project, task: str, seq: int) -> None:
        """Save where digests of ``task`` start from, so a restart finds it. Does nothing when the thread has
        a cursor or a turn is running (the next look tries again)."""
        st = self._state(project, task)
        if st.lock.acquire(blocking=False):
            try:
                if board_cursor(project, task) is None:
                    append_buddy_turn(project, task, {"kind": "cursor", "board_seq": seq})
            finally:
                st.lock.release()


# -- milestones -------------------------------------------------------------------------

def _is_checklist(it: Any) -> bool:
    try:
        return any(f.type == "boolean" and f.fill == "input" for f in item_schema(it) or ())
    except ValueError:
        return False


def milestones(project: Project, task: str, since_seq: int) -> List[Tuple[int, str]]:
    """(seq, record id) of the milestones after ``since_seq``: a REPORT or BLOCKED of an agent's or a
    container item (or the REPORT that settled a to-do list), a YIELD of a director, a CHECKPOINT, a merge,
    and a DROP that left the task waiting for a person."""
    records = _records(project, task)
    if len(records) <= since_seq:
        return []
    t = _task_of(project, task, records)
    items = items_of(t["entries"])
    drained = None
    out = []
    for seq, r in enumerate(records[since_seq:], since_seq + 1):
        action, it = r.get("action"), items.get(r.get("item"))
        if action in ("REPORT", "BLOCKED"):
            hit = it is None or it.role != HUMAN_ROLE or (action == "REPORT" and _is_checklist(it))
        elif action == "YIELD":
            hit = it is not None and it.role in DIRECTOR_ROLES
        elif action == "CHECKPOINT":
            hit = True
        elif action == "TASK_UPDATED":
            hit = bool((r.get("changes") or {}).get("merge"))
        elif action == "DROP":
            if drained is None:
                drained = drained_waiting(t, running_keys(t["entries"]), director_roles=DIRECTOR_ROLES)
            hit = drained
        else:
            hit = False
        if hit:
            out.append((seq, str(r.get("id"))))
    return out


class BuddyDigestWatcher:
    """Looks at every project's boards; ``DEBOUNCE_SECS`` after one grows, has the runner digest its new
    milestones. Each task's start is saved in its thread (``ensure_cursor``), so a restart loses nothing. A task
    first seen at startup starts from the end of its board, unless it is running: then all of it is new."""

    def __init__(self, runner: BuddyRunner, *, debounce: float = DEBOUNCE_SECS, poll: float = POLL_SECS,
                 spawn: Optional[Callable[[Callable[[], None]], None]] = None) -> None:
        self.runner = runner
        self.debounce = debounce
        self.poll = poll
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, name="blast-buddy-digest", daemon=True).start())
        self._stamps: Optional[Dict[Tuple[str, str], Tuple[int, int]]] = None
        self._floor: Dict[Tuple[str, str], int] = {}  # board_seq not to digest again
        self._due: Dict[Tuple[str, str], float] = {}
        self._inflight: set = set()
        self._now = 0.0  # the last tick's clock
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _boards(self) -> Dict[Tuple[str, str], Tuple[int, int]]:
        out = {}
        for p in list_projects(self.runner.home):
            for board in p.tasks_dir.glob("t*/board.jsonl"):
                try:
                    st = board.stat()
                except OSError:
                    continue
                out[(p.id, board.parent.name)] = (st.st_mtime_ns, st.st_size)
        return out

    def tick(self, now: Optional[float] = None) -> None:
        now = self._now = time.monotonic() if now is None else now
        stamps = self._boards()
        for key, stamp in stamps.items():
            first = self._stamps is None
            if first or self._stamps.get(key) != stamp:
                project = load_project(self.runner.home, key[0])
                cursor = board_cursor(project, key[1])
                if cursor is None:  # a board that appeared while watching is all new
                    whole = not first or read_settings(project.dir, key[1]).get("run") == RUN_RUNNING
                    cursor = 0 if whole else len(_records(project, key[1]))
                    self.runner.ensure_cursor(project, key[1], cursor)
                    self._floor.setdefault(key, cursor)
                if not first or cursor < len(_records(project, key[1])):
                    self._due.setdefault(key, now + self.debounce)  # not pushed back: PROGRESS never stops it
        self._stamps = stamps
        for key, due in list(self._due.items()):
            if due <= now and key not in self._inflight:
                del self._due[key]
                self._inflight.add(key)
                self.spawn(lambda key=key: self._digest(key))

    def _digest(self, key: Tuple[str, str]) -> None:
        pid, task = key
        try:
            project = load_project(self.runner.home, pid)
            seq = len(_records(project, task))
            outcome = self.runner.digest(project, task, self._floor.get(key, 0))
            if outcome in ("busy", "done"):  # done: a long delta may have left milestones for another turn
                self._due.setdefault(key, self._now + self.debounce)
            elif outcome in ("none", "failed"):
                self._floor[key] = seq  # one try per milestone
        except Exception:  # noqa: BLE001 - one task's trouble must not stop the others
            log.exception("digest %s:%s failed", pid, task)
        finally:
            self._inflight.discard(key)

    def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("buddy watcher tick failed")
            if self._stop.wait(self.poll):
                return

    def start(self) -> "BuddyDigestWatcher":
        self._thread = threading.Thread(target=self._loop, name="blast-buddy-watcher", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
