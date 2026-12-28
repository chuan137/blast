"""The board audit: its sink, the reader of its results, and the loop that runs it.

    $BLAST_HOME/pipelines-state/audit/results/<project>/<task>.jsonl    one line per reviewed unit

The pipeline is silent: a result is a line of that file and nothing else (no inbox, dashboard, board or
Buddy record). This is not ``blast mem audit`` (blast/memory/audit_*.py), which reviews staged memories.

    BoardAudit(home).once()      # what is on the boards now
    BoardAudit(home).start()     # follow them in a thread (blast-server --board-audit)
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

from ..core.common import write_locked
from ..setup.projects import PROJECT_ID_RE, TASK_DIR_RE
from .engines import LLMEngine
from .executor import StagedPipeline
from .ledger import Unit
from .sinks import register_sink
from .sources import build_source

log = logging.getLogger("blast.pipeline")

NAME = "audit"
CONSUMER = "pipeline"
POLL_SECS = 1.0
RESTART_SECS = 30.0       # after the loop failed, e.g. a skill edited into a broken one
MAX_OPEN_ISSUES = 30      # the newest open issues the model is shown


def results_dir(home: Union[str, Path]) -> Path:
    return Path(home) / "pipelines-state" / NAME / "results"


def read_results(path: Union[str, Path]) -> List[Dict[str, Any]]:
    """The lines of one results file; [] if there is none, and unreadable lines are left out."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    out = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and "id" in record:
            out.append(record)
    return out


def fold_issues(results: List[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """issue_key -> the issue as last reported, in the order last reported. ``status: resolved`` closes it;
    ``records`` gathers what was cited while it stayed open."""
    out: Dict[str, Dict[str, Any]] = {}
    for result in results:
        for issue in result.get("issues") or []:
            key = issue["issue_key"]
            before = out.pop(key, None)
            if before is not None and before["status"] != "open":
                before = None  # reported again after it was closed: a new occurrence
            cited = [*(before["records"] if before else []), *issue.get("records", [])]
            out[key] = {**issue, "records": list(dict.fromkeys(cited)),
                        "first_seen": before["first_seen"] if before else result.get("time"),
                        "last_seen": result.get("time")}
    return out


class AuditSink:
    """One line per unit, appended under a lock, once per unit id. ``file`` (a dry run): every result
    goes to that file instead of the task's own."""

    name = NAME

    def __init__(self, home: Union[str, Path], file: Optional[Union[str, Path]] = None,
                 clock: Callable[[], float] = time.time):
        self.home, self.clock = Path(home), clock
        self.file = Path(file) if file is not None else None

    def path(self, project: str, task: str) -> Path:
        if self.file is not None:
            return self.file
        if not (PROJECT_ID_RE.match(project) and TASK_DIR_RE.match(task)):
            raise ValueError(f"not a task stream: {project}/{task}")
        return results_dir(self.home) / project / f"{task}.jsonl"

    def deliver(self, record: Mapping[str, Any]) -> List[str]:
        project, _, task = record["stream"].partition("/")
        output = record.get("output") or {}
        missing = (record.get("source") or {}).get("missing")
        line = {"v": 1, "id": record["id"], "time": self.clock(), "project": project, "task": task,
                **{k: record[k] for k in ("window", "trigger_key") if k in record},
                **({"missing": missing} if missing else {}),
                "decisions": output.get("decisions") or [], "issues": output.get("issues") or []}
        path = self.path(project, task)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                if not any(r["id"] == line["id"] for r in read_results(path)):
                    write_locked(f, line)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return []

    def open_issues(self, project: str, task: str) -> List[Dict[str, Any]]:
        results = [r for r in read_results(self.path(project, task))
                   if (r.get("project"), r.get("task")) == (project, task)]
        found = [{k: i.get(k) for k in ("issue_key", "severity", "title", "detail")}
                 for i in fold_issues(results).values() if i["status"] == "open"]
        return found[-MAX_OPEN_ISSUES:]


register_sink(NAME, lambda *, home, path, embedder: AuditSink(home))


class BoardAudit:
    """The audit skill over the boards. ``dry_run`` names a file that takes the results; such a run has
    its own ledger, one per file, and leaves the real one alone. SkillError if the skill cannot be used.
    ``project`` and ``task`` narrow what is read and run."""

    def __init__(self, home: Union[str, Path], *, project: Optional[str] = None, task: Optional[str] = None,
                 from_start: bool = False, dry_run: Optional[Union[str, Path]] = None,
                 engines: Optional[Mapping[str, LLMEngine]] = None, clock: Callable[[], float] = time.time):
        self.project, self.task = project, task
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self._running: List[subprocess.Popen] = []
        consumer = CONSUMER
        if dry_run is not None:
            dry_run = Path(dry_run).expanduser().resolve()
            consumer = "dry-run-" + hashlib.sha256(str(dry_run).encode()).hexdigest()[:12]
        self.pipeline = StagedPipeline(NAME, home=home, engines=engines, consumer=consumer, clock=clock,
                                       sink=AuditSink(home, file=dry_run, clock=clock), popen=self._popen)
        self.source = build_source("board", pipeline=self.pipeline, from_start=from_start, project=project,
                                   task=task)

    def _popen(self, *args: Any, **kwargs: Any) -> subprocess.Popen:
        if self.stop_event.is_set():
            raise OSError("the board audit is stopping")
        proc = subprocess.Popen(*args, **kwargs)
        self._running = [p for p in self._running if p.poll() is None] + [proc]
        return proc

    def kill(self) -> None:
        """End the model runs in flight: they lead their own process groups, so nothing else does."""
        from ..agents.runner import kill_group  # late: blast.agents imports this package

        for proc in self._running:
            if proc.poll() is None:
                kill_group(proc)

    def _selected(self, unit: Unit) -> bool:
        project, _, task = unit.stream.partition("/")
        return self.project in (None, project) and self.task in (None, task)

    def _run(self) -> int:
        return self.pipeline.run(stop=self.stop_event, only=self._selected)

    def once(self) -> int:
        """Seal what is on the boards now, without waiting for the trigger, and run what is ready; how
        many attempts were made. Units waiting out a backoff are left."""
        self.source.flush = True
        self.source.tick()
        done = self._run()
        self.source.poll()  # records that had piled up behind a unit left unfinished before
        return done + self._run()

    def follow(self) -> None:
        """Run by the skill's trigger until ``stop_event`` is set."""
        while not self.stop_event.is_set():
            try:
                self.source.tick()
                self._run()
                wait = POLL_SECS
            except Exception:  # noqa: BLE001 - a broken skill or an unreadable home: try again
                log.exception("board audit failed; trying again in %.0fs", RESTART_SECS)
                wait = RESTART_SECS
            self.stop_event.wait(wait)

    def start(self) -> "BoardAudit":
        self.thread = threading.Thread(target=self.follow, name="blast-board-audit", daemon=True)
        self.thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        self.kill()
        if self.thread is not None:
            self.thread.join(timeout)


__all__ = ["AuditSink", "BoardAudit", "fold_issues", "read_results", "results_dir"]
