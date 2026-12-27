"""Collect finished turns from the agents' session transcripts, without hooks or the proxy
(docs/design/pipeline-skills.md §6.1). ``scan_once`` is one incremental pass; only the inputs and
projects its caller names are collected.

    explorer  a session an explorer run of the project's board started: its task from the session, its
              role and item from the last run that began no later than the turn
    lead      a person's session (entrypoint ``cli``) whose working directories all belong to the project;
              only its main file, without sidechain records. A board run is never lead input.

Claude Code's transcripts give both. Two further sources give ``explorer`` turns:

    <home>/runs/<project>/<task>/<role>/codex_home/sessions/   Codex rollouts of runs not isolated:
            project, task and role from the path, the run (and item) from when the turn began
    <home>/transcripts/<project>/<task>/<run id>/              the copy of an isolated run's sessions

A turn is published when the next prompt follows it; the last one once it has been quiet long enough.
State lives in ``<home>/transcript-scan`` (offsets, turn ids and counts, never text), apart from the
hook's ``capture/``. A turn is published before the state says so, and the bus position noted before
the publish tells a restarted scan whether it arrived; the LTM ledger drops any repeat by ``turn_id``.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..bus import Bus
from ..core.common import AGENT_FINISHED, AGENT_STARTED, TASK_ID_RE, iter_board_records
from ..setup.projects import Project, list_projects, project_for_path
from ..core.runs import pair_runs
from .extractor import CHANNEL
from .interactive import _head, _lines, _load, _resume_at, _save, session_files, transcript_root
from .native import EXTRACTOR, ClaudeTranscript, CodexRollout, Identity, _id
from .textstream import _redact, env_secrets

log = logging.getLogger("blast.extract.scan")

EXPLORER, LEAD = "explorer", "lead"  # a board role is its input's name; "lead" is no board role here
COLLECTOR = "transcript"  # marks the turns this scanner published
STATE_DIR = "transcript-scan"  # in the blast home
RUN_QUIET = 30            # an ended run's last turn: its file must be this old
LEAD_QUIET = 30 * 60      # a person's last turn, after its reply ended
IDLE = 2 * 60 * 60        # any last turn with no sign that it ended
RUN_GRACE = 60            # a Codex turn may begin this long after its run is recorded as ended
COPIES_DIR = "transcripts"  # in the blast home (blast.agents.isolation.TRANSCRIPTS_DIR)

# The run a turn belongs to, from when it began: the run, or why it is not collected ("": not counted).
RunOf = Callable[[float], Any]

Counts = Dict[str, Dict[str, Any]]


def load_counts(home: Path) -> Counts:
    """Per project (``""``: no project): turns collected, and sessions or runs skipped by reason."""
    state = _load(Path(home) / STATE_DIR / "counts.json")
    out: Counts = {}
    for project, n in (state.get("collected") or {}).items():
        out.setdefault(project, {"collected": 0, "skipped": {}})["collected"] = n
    for project, reason in (state.get("skipped") or {}).values():
        skipped = out.setdefault(project, {"collected": 0, "skipped": {}})["skipped"]
        skipped[reason] = skipped.get(reason, 0) + 1
    return out


def scan_once(home: Path, bus: Bus, inputs: Mapping[str, Sequence[str]], floors: Mapping[Tuple[str, str], float],
              *, transcripts: Optional[Path] = None, clock: Callable[[], float] = time.time) -> Counts:
    """One pass: publish the finished turns of ``inputs`` ({"explorer": [project], "lead": [project]}) that
    ended after ``floors[(input, project)]``. Returns ``load_counts``. With no inputs, reads nothing."""
    explorer, lead = set(inputs.get(EXPLORER) or ()), set(inputs.get(LEAD) or ())
    if not explorer and not lead:
        return {}
    state_dir = Path(home) / STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with env_secrets(Path(home)):  # the adapters mark and redact these before they clip
            _Scan(Path(home), bus, explorer, lead, floors, Path(transcripts or transcript_root(os.environ)),
                  clock()).run()
        return load_counts(home)


def _isolated(run: Mapping[str, Any]) -> bool:
    policy = run.get("sandbox_policy") or {}
    return policy.get("isolation") == "srt" or (policy.get("blast_home") or {}).get("mode") == "isolated"


def _codex(run: Mapping[str, Any]) -> bool:
    return str(run.get("model") or "").startswith("codex")


def _run_key(run: Mapping[str, Any]) -> str:
    return f"r:{run['project']}:{run['task']}:{run['id']}"


def _copy_record(run: Mapping[str, Any]) -> Dict[str, Any]:
    finished = run.get("finished") or {}
    return finished.get("transcript_copy") or (finished.get("data") or {}).get("transcript_copy") or {}


def _within(paths: Any, base: Path) -> List[Path]:
    """The files among ``paths`` that are really under ``base``: a link out of it is not read."""
    return [p for p in sorted(paths) if p.is_file() and p.resolve().is_relative_to(base)]


def _codex_run(runs: Sequence[Dict[str, Any]], began: float) -> Any:
    """The run of one task and role (they share a CODEX_HOME) a turn begun at ``began`` belongs to;
    a reason when that cannot be told. The board's session id is often not the thread id."""
    started = [r for r in runs if (r.get("timestamp") or 0) <= began]
    for slack in (0, RUN_GRACE):
        found = [r for r in started
                 if not r["finished"] or began <= (r["finished"].get("timestamp") or 0) + slack]
        if found:
            break
    else:
        return "codex_unattributed"
    if slack:  # none was running: the one that ended last
        found = sorted(found, key=lambda r: r["finished"].get("timestamp") or 0)[-1:]
    if len({(r.get("item"), r.get("capture")) for r in found}) > 1:
        return "codex_unattributed"
    run = found[-1]
    return "" if run.get("capture") == "off" else run


class _Scan:
    def __init__(self, home: Path, bus: Bus, explorer: set, lead: set, floors: Mapping[Tuple[str, str], float],
                 root: Path, now: float):
        self.home, self.bus, self.explorer, self.lead = home, bus, explorer, lead
        self.floors, self.root, self.now = floors, root, now
        self.dir = home / STATE_DIR
        counts = _load(self.dir / "counts.json")
        self.collected: Dict[str, int] = counts.get("collected") or {}
        self.skips: Dict[str, List[str]] = counts.get("skipped") or {}  # session, run or turn -> [project, reason]
        opened = [floors.get((kind, p), float("inf")) for kind, ps in ((EXPLORER, explorer), (LEAD, lead)) for p in ps]
        self.first_floor = min(opened, default=float("inf"))  # nothing written before this is read
        self.read: set = set(_load(self.dir / "read.json").get("runs") or ())  # runs a turn was found for
        self.projects: List[Project] = list_projects(home)
        self._paths: Dict[str, str] = {}

    def run(self) -> None:
        mains: Dict[str, List[Path]] = {}
        for path in self.root.glob("*/*.jsonl"):
            if _id(path.stem) and ":" not in path.stem:
                mains.setdefault(path.stem, []).append(path)
        rollouts = self._rollouts()
        all_runs = self._board_runs()  # after the listings: a listed file's run is already on its board
        explorer_runs = [r for r in all_runs if self._collects(r)]
        runs: Dict[str, List[Dict[str, Any]]] = {}
        for run in all_runs:
            sid = (run["finished"] or {}).get("session_id") or run.get("session_id")
            if sid:
                runs.setdefault(sid, []).append(run)
        for sid, paths in sorted(mains.items()):
            try:
                self._session(sid, paths, runs.get(sid))
            except Exception as e:  # noqa: BLE001 - one bad session must not stop the others; no text in the log
                log.warning("transcript scan: session %s skipped (%s)", sid, type(e).__name__)
        self._codex_sessions(rollouts, explorer_runs)
        copies = self._copies(explorer_runs)
        self._unreadable(explorer_runs, mains, rollouts, copies)
        self._save_counts()

    def _save_counts(self) -> None:
        _save(self.dir / "counts.json", {"collected": self.collected, "skipped": self.skips})

    # -- the boards ----------------------------------------------------------------------------

    def _collects(self, run: Mapping[str, Any]) -> bool:
        return run.get("role") == EXPLORER and run["project"] in self.explorer

    def _board_runs(self) -> List[Dict[str, Any]]:
        """The runs of the open projects, oldest first. All roles and lead's projects too: a session
        with a run is a board session, never a person's."""
        out: List[Dict[str, Any]] = []
        for project in self.projects:
            if project.id not in self.explorer | self.lead or not project.tasks_dir.is_dir():
                continue
            for task_dir in project.tasks_dir.iterdir():
                if not TASK_ID_RE.match(task_dir.name):
                    continue
                try:
                    entries = self._run_records(project.board_file(task_dir.name))
                except (OSError, ValueError) as e:
                    log.warning("transcript scan: board of %s/%s not read (%s)", project.id, task_dir.name,
                                type(e).__name__)
                    continue
                for pair in pair_runs(entries):
                    started, finished = pair["started"], pair["finished"]
                    if started.get("external"):  # a claim is made by a person's own session
                        continue
                    out.append({**started, "project": project.id, "task": task_dir.name, "finished": finished})
        out.sort(key=lambda r: r.get("timestamp") or 0)
        return out

    @staticmethod
    def _run_records(path: Path) -> List[Dict[str, Any]]:
        if not path.is_file():
            return []
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            return [r for r in iter_board_records(f, path)
                    if isinstance(r, dict) and r.get("action") in (AGENT_STARTED, AGENT_FINISHED)]

    # -- one session ---------------------------------------------------------------------------

    def _project_of(self, cwd: str) -> str:
        if cwd not in self._paths:
            found = project_for_path(self.home, cwd)
            self._paths[cwd] = found.id if found else ""
        return self._paths[cwd]

    def _skip(self, key: str, project: str, reason: str) -> None:
        self.skips[key] = [project, reason]

    def _session(self, sid: str, paths: List[Path], runs: Optional[List[Dict[str, Any]]]) -> None:
        if runs and not any(map(self._collects, runs)):
            return  # no state: nothing of a role that is off counts as read
        files = [f for main in sorted(paths) for f in session_files(str(main), sid, self.root)]
        if not files or max(f.stat().st_mtime for f in files) < self.first_floor:
            return
        state_path = self.dir / f"session-{sid}.json"
        state = _load(state_path)
        marks = state.setdefault("files", {})
        stats = {str(f): f.stat() for f in files}
        if all((m := marks.get(k)) is not None and not m.get("waiting")
               and (m.get("size"), m.get("mtime_ns")) == (s.st_size, s.st_mtime_ns) for k, s in stats.items()):
            return
        key = f"s:{sid}"
        if runs:
            if len({r["project"] for r in runs}) > 1:
                return self._skip(key, runs[0]["project"], "cross_project")
            if len({r["task"] for r in runs}) > 1:
                return self._skip(key, runs[0]["project"], "ambiguous_task")
            kind, project, cwd = EXPLORER, runs[0]["project"], str(runs[0].get("cwd") or "")
        else:
            found = self._unmatched(key, files[0], state, state_path)
            if found is None:
                return
            kind, (project, cwd) = LEAD, found
            marks = state.setdefault("files", {})  # anew when the file was replaced
            if self._moved(key, project, state.get("cwds") or ()):
                return self._set_aside(marks, stats, state, state_path)

        # read everything new before publishing any of it: a later line may move the session elsewhere
        read = []
        cwds = set(state.get("cwds") or ())
        for f in files:
            side = kind == LEAD and f.parent.name == "subagents"  # read for its directories only
            mark = marks.get(str(f)) or {}
            offset = _resume_at(f, mark) if mark else 0
            adapter = ClaudeTranscript(Identity(run_id=sid, project=project, cwd=cwd,
                                                task=runs[0]["task"] if runs else None), reports=kind == EXPLORER,
                                       scan=True)
            end = offset
            for start, end, line in _lines(f, offset):
                try:
                    record = json.loads(line) if line.strip() else None
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    if kind == LEAD:
                        if isinstance(record.get("cwd"), str):
                            cwds.add(record["cwd"])
                        if side or record.get("isSidechain"):
                            continue
                    adapter._accept(record, start)
            read.append((f, adapter, end))
        if kind == LEAD:
            state["cwds"] = sorted(cwds)
            if self._moved(key, project, cwds):
                return self._set_aside(marks, stats, state, state_path)
        self.skips.pop(key, None)

        def run_of(began: float) -> Any:
            run = next((r for r in reversed(runs) if (r.get("timestamp") or 0) <= began), runs[0])
            if not self._collects(run) or run.get("capture") == "off" or _isolated(run):
                return ""  # never collected from here
            return run

        for f, adapter, end in read:
            self._publish(f, stats[str(f)], adapter, end, kind, project, run_of if runs else None, state,
                          state_path)
        _save(state_path, state)

    # -- Codex rollouts and the copies of isolated runs -----------------------------------------

    def _rollouts(self) -> Dict[Tuple[str, str, str], List[Path]]:
        """(project, task, role) -> the rollouts in that CODEX_HOME, for the explorer projects."""
        out: Dict[Tuple[str, str, str], List[Path]] = {}
        home = self.home.resolve()
        for project in sorted(self.explorer):
            for sessions in (home / "runs" / project).glob(f"*/{EXPLORER}/codex_home/sessions"):
                role_dir = sessions.parent.parent
                if files := _within(sessions.rglob("rollout-*.jsonl"), role_dir / "codex_home" / "sessions"):
                    out[(project, role_dir.parent.name, role_dir.name)] = files
        return out

    def _codex_sessions(self, rollouts: Mapping[Tuple[str, str, str], List[Path]],
                        runs: Sequence[Dict[str, Any]]) -> None:
        for (project, task, role), files in sorted(rollouts.items()):
            own = [r for r in runs if (r["project"], r["task"], r.get("role")) == (project, task, role)
                   and _codex(r) and not _isolated(r)]
            for path in files:
                self._file(path, project, task, own, lambda began, own=own: _codex_run(own, began), codex=True,
                           resumable=True)

    def _copies(self, runs: Sequence[Dict[str, Any]]) -> Dict[str, List[Path]]:
        """Read the copy of each isolated run; run key -> the files of its copy."""
        out: Dict[str, List[Path]] = {}
        home = self.home.resolve()
        for run in runs:
            if not _isolated(run) or run.get("capture") == "off":
                continue
            base = home / COPIES_DIR / run["project"] / run["task"] / str(run["id"])
            if not base.is_dir():
                continue
            if _codex(run):
                files = _within((base / "sessions").rglob("rollout-*.jsonl"), base)
            else:
                files = [f for main in _within((base / "projects").glob("*/*.jsonl"), base)
                         for f in session_files(str(main), main.stem, base / "projects")]
            out[_run_key(run)] = files
            for path in files:
                self._file(path, run["project"], run["task"], [run], lambda began, run=run: run,
                           codex=_codex(run))
        return out

    def _file(self, path: Path, project: str, task: str, runs: Sequence[Dict[str, Any]], run_of: RunOf, *,
              codex: bool, resumable: bool = False) -> None:
        """Publish the finished turns of one file of these two sources; it has its own state.
        ``resumable``: a later run can add to the file, and which run a turn belongs to is decided here."""
        try:
            stat = path.stat()
            if stat.st_mtime < self.first_floor:
                return
            state_path = self.dir / f"file-{hashlib.sha1(str(path).encode()).hexdigest()[:16]}.json"
            state = _load(state_path)
            mark = state.setdefault("files", {}).get(str(path)) or {}
            if mark and not mark.get("waiting") and (mark.get("size"), mark.get("mtime_ns")) == (
                    stat.st_size, stat.st_mtime_ns):
                return
            offset = _resume_at(path, mark) if mark else 0
            cwd = str(runs[-1].get("cwd") or "") if runs else ""
            if codex:
                meta = next(_lines(path, 0), None)  # the thread id: the first record, needed at any offset
                record = json.loads(meta[2]) if meta else {}
                thread = _id((record.get("payload") or {}).get("id")) if record.get("type") == "session_meta" else ""
                if not thread:
                    return
                adapter: Any = CodexRollout(Identity(run_id=thread, agent="codex", project=project, cwd=cwd,
                                                     task=task), reports=True)
                if offset:
                    adapter._accept(record, 0)
            else:
                sid = path.parent.parent.name if path.parent.name == "subagents" else path.stem
                adapter = ClaudeTranscript(Identity(run_id=sid, project=project, cwd=cwd, task=task), reports=True,
                                           scan=True)
            end = offset
            for start, end, line in _lines(path, offset):
                adapter.feed_at(line.decode("utf-8", "replace"), start)
            # Written since this scan began (with a margin for coarse file times): the run that wrote it may
            # have started after the boards were read. Asked after reading; the next scan decides.
            if resumable and path.stat().st_mtime > self.now - 1:
                return
            self._publish(path, stat, adapter, end, EXPLORER, project, run_of, state, state_path)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the others; no text in the log
            log.warning("transcript scan: a file of %s/%s skipped (%s)", project, task, type(e).__name__)

    def _moved(self, key: str, project: str, cwds: Any) -> bool:
        """Whether a lead session also ran outside ``project``: if so none of it is collected; counted."""
        others = {self._project_of(c) for c in cwds} - {project}
        if others:
            self._skip(key, project, "unregistered" if others == {""} else "cross_project")
        return bool(others)

    @staticmethod
    def _set_aside(marks: Dict[str, Any], stats: Mapping[str, os.stat_result], state: Dict[str, Any],
                   state_path: Path) -> None:
        """Remember the files as they are, so that unchanged ones are not opened again."""
        for name, s in stats.items():
            marks.setdefault(name, {}).update(size=s.st_size, mtime_ns=s.st_mtime_ns, waiting=False)
        _save(state_path, state)

    def _unmatched(self, key: str, main: Path, state: Dict[str, Any],
                   state_path: Path) -> Optional[Tuple[str, str]]:
        """(project, cwd) of a lead session to collect; None, counted where it should be, otherwise.
        Reads no further than the first record that says where the session runs."""
        head = state.get("head")
        if not head or main.stat().st_size < head["size"] or main.stat().st_ino != head["inode"]:
            entrypoint, cwd = "", ""
            for _, end, line in _lines(main, 0):
                try:
                    record = json.loads(line) if line.strip() else None
                except (ValueError, RecursionError):
                    continue
                if not isinstance(record, dict):
                    continue
                entrypoint = _id(record.get("entrypoint")) or entrypoint
                if isinstance(record.get("cwd"), str) and record["cwd"]:
                    cwd = record["cwd"]
                    break
            if not cwd:
                return None  # cannot tell yet
            head = state["head"] = {"cwd": cwd, "entrypoint": entrypoint, "size": end, "inode": main.stat().st_ino}
            state["files"], state["cwds"] = {}, []
            _save(state_path, state)
        cwd, entrypoint = head["cwd"], head["entrypoint"]
        project = self._project_of(cwd)
        if entrypoint != "cli" and project in self.explorer:
            return self._skip(key, project, "unmatched_session")
        if not self.lead or (entrypoint and entrypoint != "cli"):
            return None
        if not project:
            return self._skip(key, "", "unregistered")
        if project not in self.lead:
            return self._skip(key, project, "project_not_allowed")
        if not entrypoint:
            return self._skip(key, project, "unknown_entrypoint")
        return project, cwd

    def _publish(self, path: Path, stat: os.stat_result, adapter: Any, end: int, kind: str,
                 project: str, run_of: Optional[RunOf], state: Dict[str, Any],
                 state_path: Path) -> None:
        mark = state["files"].setdefault(str(path), {})
        done = set(state.get("published") or ())
        pending: Dict[str, int] = state.get("pending") or {}  # turn id -> where the bus ended before its publish
        opened: Dict[str, List[int]] = state.setdefault("open", {})  # published as the last turn: its size then
        found: set = set()
        starts, times = adapter.starts(), adapter.times()
        floor = self.floors.get((kind, project), float("inf"))
        idle = self.now - stat.st_mtime
        keep, waiting = [], False
        for turn in adapter.turns():
            tid, run = turn["turn_id"], None
            if run_of:
                run = run_of(times[tid] or turn["ended"] or 0)
                if isinstance(run, str):
                    if run and tid not in done and turn["ended"] is not None and turn["ended"] > floor:
                        self._skip(f"t:{tid}", project, run)
                    continue
                found.add(_run_key(run))
            closed = adapter.closed(tid)
            size = [len(turn["transcript"]), sum(turn["tools"].values()), turn["tool_errors"]]
            if tid in pending and tid not in done and self._arrived(tid, pending[tid]):
                done.add(tid)
                self.collected[project] = self.collected.get(project, 0) + 1
                if not closed:
                    opened[tid] = size
            pending.pop(tid, None)
            if tid in done:
                if tid in opened:
                    if size != opened[tid]:
                        self._skip(f"t:{tid}", project, "late_replies")
                    if closed:
                        del opened[tid]
                    else:
                        keep.append(starts[tid])
                continue
            if not closed:
                if run is None:
                    quiet = LEAD_QUIET if not turn["incomplete"] else IDLE
                else:
                    quiet = RUN_QUIET if run["finished"] else IDLE
                if idle < quiet:
                    keep.append(starts[tid])
                    waiting = True
                    continue
            if turn["ended"] is None or turn["ended"] <= floor:
                continue
            if not (turn["user"] or turn["transcript"] or turn["tools"]):
                continue
            turn = {**turn, "user": _redact(turn["user"]), "transcript": _redact(turn["transcript"]),
                    "tools": {_redact(k): v for k, v in turn["tools"].items()}, "collector": COLLECTOR}
            if run is not None:
                turn["role"] = run["role"]
                if run.get("item"):
                    turn["item"] = run["item"]
            head = getattr(self.bus, "head", None)
            if head is not None:
                pending[tid] = head(CHANNEL)
                state["pending"] = pending
                _save(state_path, state)  # before publishing: what a scan that dies next checks
            try:
                self.bus.publish(CHANNEL, "turn.extracted", turn, source=EXTRACTOR)
            except Exception as e:  # noqa: BLE001 - read it again next time
                log.warning("transcript scan: cannot publish %s (%s)", tid, type(e).__name__)
                keep.append(starts[tid])
                waiting = True
                continue
            pending.pop(tid, None)
            done.add(tid)
            self.collected[project] = self.collected.get(project, 0) + 1
            if not closed:
                opened[tid] = size
                keep.append(starts[tid])
        offset = min([end, *keep])
        mark.update(offset=offset, inode=stat.st_ino, head=_head(path, offset), size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns, waiting=waiting)
        state.update(published=sorted(done), pending=pending)
        if found - self.read:
            self.read |= found
            _save(self.dir / "read.json", {"runs": sorted(self.read)})  # before the state: the file is not reread
        _save(state_path, state)
        self._save_counts()

    def _arrived(self, turn_id: str, since: int) -> bool:
        """Whether the turn is on the bus after ``since``: only what was written since is read."""
        try:
            events, _ = self.bus.read(CHANNEL, since, types=["turn.extracted"])
        except ValueError:
            return False  # the ledger drops a repeat
        return any(e.data.get("turn_id") == turn_id for e in events)

    # -- runs whose turns cannot be had -----------------------------------------------------------

    def _unreadable(self, runs: Sequence[Dict[str, Any]], mains: Mapping[str, List[Path]],
                    rollouts: Mapping[Tuple[str, str, str], List[Path]], copies: Mapping[str, List[Path]]) -> None:
        """Count, once each, the explorer runs that ended since the input opened and yielded nothing."""
        for run in runs:
            project, finished, key = run["project"], run["finished"], _run_key(run)
            if (not finished or run.get("capture") == "off" or run.get("pid") is None
                    or (finished.get("timestamp") or 0) <= self.floors.get((EXPLORER, project), float("inf"))):
                continue
            if key in self.read:
                self.skips.pop(key, None)
                continue
            missing = "codex_transcript_missing" if _codex(run) else "transcript_missing"
            if _isolated(run):
                record = _copy_record(run)
                if record.get("error"):
                    self._skip(key, project, "transcript_copy_failed")
                    continue
                if key not in copies and not record:
                    self._skip(key, project, "srt_isolated")
                    continue
                files = copies.get(key) or []
            elif _codex(run):
                files = rollouts.get((project, run["task"], str(run.get("role")))) or []
            else:
                sid = finished.get("session_id") or run.get("session_id")
                if not sid:
                    continue
                files = mains.get(sid) or []
            if not files:
                self._skip(key, project, missing)
            elif all(self.now - p.stat().st_mtime >= RUN_QUIET for p in files):
                self._skip(key, project, "no_turn")


__all__ = ["COLLECTOR", "EXPLORER", "LEAD", "STATE_DIR", "load_counts", "scan_once"]
