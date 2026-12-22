"""Collect finished turns from Claude Code's session transcripts, without hooks or the proxy
(docs/design/pipeline-skills.md §6.1). ``scan_once`` is one incremental pass; only the inputs and
projects its caller names are collected.

    agent   a session a board run of the project started: its task from the session, its item from
            the last run that began no later than the turn
    lead    a person's session (entrypoint ``cli``) whose working directories all belong to the project

A turn is published when the next prompt follows it; the last one once it has been quiet long enough.
State lives in ``<home>/transcript-scan`` (offsets, turn ids and counts, never text), apart from the
hook's ``capture/``. A turn is published before the state says so, and the bus position noted before
the publish tells a restarted scan whether it arrived; the LTM ledger drops any repeat by ``turn_id``.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..bus import Bus
from ..core.common import AGENT_FINISHED, AGENT_STARTED, TASK_ID_RE, iter_board_records
from ..core.projects import Project, list_projects, project_for_path
from ..core.runs import pair_runs
from .extractor import CHANNEL
from .interactive import _head, _lines, _load, _resume_at, _save, session_files, transcript_root
from .native import EXTRACTOR, ClaudeTranscript, Identity, _id
from .textstream import _redact

log = logging.getLogger("blast.extract.scan")

AGENT, LEAD = "agent", "lead"
COLLECTOR = "transcript"  # marks the turns this scanner published
STATE_DIR = "transcript-scan"  # in the blast home
RUN_QUIET = 30            # an ended run's last turn: its file must be this old
LEAD_QUIET = 30 * 60      # a person's last turn, after its reply ended
IDLE = 2 * 60 * 60        # any last turn with no sign that it ended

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
    """One pass: publish the finished turns of ``inputs`` ({"agent": [project], "lead": [project]}) that
    ended after ``floors[(input, project)]``. Returns ``load_counts``. With no inputs, reads nothing."""
    agent, lead = set(inputs.get(AGENT) or ()), set(inputs.get(LEAD) or ())
    if not agent and not lead:
        return {}
    state_dir = Path(home) / STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _Scan(Path(home), bus, agent, lead, floors, Path(transcripts or transcript_root(os.environ)), clock()).run()
        return load_counts(home)


def _isolated(run: Mapping[str, Any]) -> bool:
    policy = run.get("sandbox_policy") or {}
    return policy.get("isolation") == "srt" or (policy.get("blast_home") or {}).get("mode") == "isolated"


class _Scan:
    def __init__(self, home: Path, bus: Bus, agent: set, lead: set, floors: Mapping[Tuple[str, str], float],
                 root: Path, now: float):
        self.home, self.bus, self.agent, self.lead = home, bus, agent, lead
        self.floors, self.root, self.now = floors, root, now
        self.dir = home / STATE_DIR
        counts = _load(self.dir / "counts.json")
        self.collected: Dict[str, int] = counts.get("collected") or {}
        self.skips: Dict[str, List[str]] = counts.get("skipped") or {}  # session, run or turn -> [project, reason]
        opened = [floors.get((kind, p), float("inf")) for kind, ps in ((AGENT, agent), (LEAD, lead)) for p in ps]
        self.first_floor = min(opened, default=float("inf"))  # nothing written before this is read
        self.projects: List[Project] = list_projects(home)
        self._paths: Dict[str, str] = {}

    def run(self) -> None:
        mains: Dict[str, List[Path]] = {}
        for path in self.root.glob("*/*.jsonl"):
            if _id(path.stem) and ":" not in path.stem:
                mains.setdefault(path.stem, []).append(path)
        runs = self._board_runs()  # after the listing: a listed file's run is already on its board
        for sid, paths in sorted(mains.items()):
            try:
                self._session(sid, paths, runs.get(sid))
            except Exception as e:  # noqa: BLE001 - one bad session must not stop the others; no text in the log
                log.warning("transcript scan: session %s skipped (%s)", sid, type(e).__name__)
        self._unreadable(runs, mains)
        self._save_counts()

    def _save_counts(self) -> None:
        _save(self.dir / "counts.json", {"collected": self.collected, "skipped": self.skips})

    # -- the boards ----------------------------------------------------------------------------

    def _board_runs(self) -> Dict[str, List[Dict[str, Any]]]:
        """session id -> the runs of the agent projects that started it, oldest first."""
        out: Dict[str, List[Dict[str, Any]]] = {}
        for project in self.projects:
            if project.id not in self.agent or not project.tasks_dir.is_dir():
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
                    sid = (finished or {}).get("session_id") or started.get("session_id")
                    if started.get("external") or not sid:  # a claim is made by a person's own session
                        continue
                    out.setdefault(sid, []).append({**started, "project": project.id, "task": task_dir.name,
                                                    "finished": finished})
        for runs in out.values():
            runs.sort(key=lambda r: r.get("timestamp") or 0)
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
            kind, project, cwd = AGENT, runs[0]["project"], str(runs[0].get("cwd") or "")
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
            mark = marks.get(str(f)) or {}
            offset = _resume_at(f, mark) if mark else 0
            adapter = ClaudeTranscript(Identity(run_id=sid, project=project, cwd=cwd,
                                                task=runs[0]["task"] if runs else None))
            end = offset
            for start, end, line in _lines(f, offset):
                try:
                    record = json.loads(line) if line.strip() else None
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    if kind == LEAD and isinstance(record.get("cwd"), str):
                        cwds.add(record["cwd"])
                    adapter._accept(record, start)
            read.append((f, adapter, end))
        if kind == LEAD:
            state["cwds"] = sorted(cwds)
            if self._moved(key, project, cwds):
                return self._set_aside(marks, stats, state, state_path)
        self.skips.pop(key, None)
        for f, adapter, end in read:
            self._publish(f, stats[str(f)], adapter, end, kind, project, runs, state, state_path)
        _save(state_path, state)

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
        if entrypoint != "cli" and project in self.agent:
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

    def _publish(self, path: Path, stat: os.stat_result, adapter: ClaudeTranscript, end: int, kind: str,
                 project: str, runs: Optional[List[Dict[str, Any]]], state: Dict[str, Any],
                 state_path: Path) -> None:
        mark = state["files"].setdefault(str(path), {})
        done = set(state.get("published") or ())
        pending: Dict[str, int] = state.get("pending") or {}  # turn id -> where the bus ended before its publish
        opened: Dict[str, List[int]] = state.setdefault("open", {})  # published as the last turn: its size then
        with_turns = set(state.get("runs") or ())
        starts, times = adapter.starts(), adapter.times()
        floor = self.floors.get((kind, project), float("inf"))
        idle = self.now - stat.st_mtime
        keep, waiting = [], False
        for turn in adapter.turns():
            tid, run = turn["turn_id"], None
            if runs:
                began = times[tid] or turn["ended"] or 0
                run = next((r for r in reversed(runs) if (r.get("timestamp") or 0) <= began), runs[0])
                with_turns.add(run["id"])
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
            if run is not None and (run.get("capture") == "off" or _isolated(run)):  # never collected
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
            if run is not None and run.get("item"):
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
        state.update(published=sorted(done), pending=pending, runs=sorted(with_turns))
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

    def _unreadable(self, runs: Dict[str, List[Dict[str, Any]]], mains: Mapping[str, List[Path]]) -> None:
        """Count, once each, the agent runs that ended since the input opened and yielded nothing."""
        for sid, of_session in runs.items():
            read: Optional[set] = None
            for run in of_session:
                project, finished = run["project"], run["finished"]
                key = f"r:{project}:{run['task']}:{run['id']}"
                if (not finished or run.get("capture") == "off" or run.get("pid") is None
                        or (finished.get("timestamp") or 0) <= self.floors.get((AGENT, project), float("inf"))):
                    continue
                if _isolated(run):
                    self._skip(key, project, "srt_isolated")
                elif str(run.get("model") or "").startswith("codex"):
                    self._skip(key, project, "codex_unsupported")
                elif sid not in mains:
                    self._skip(key, project, "transcript_missing")
                else:
                    if read is None:
                        read = set(_load(self.dir / f"session-{sid}.json").get("runs") or ())
                    if run["id"] in read:
                        self.skips.pop(key, None)
                    elif all(self.now - p.stat().st_mtime >= RUN_QUIET for p in mains[sid]):
                        self._skip(key, project, "no_turn")


__all__ = ["AGENT", "COLLECTOR", "LEAD", "STATE_DIR", "load_counts", "scan_once"]
