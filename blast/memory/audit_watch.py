"""Runs the audit by itself, under ``blast-server --learn``.

Nothing hooks into closing a task: the watcher scans the boards, so every way of closing one counts
and a restarted server catches up. A batch is audited when

- its task is closed, its newest candidate is ten minutes old (the pipeline is done writing), and a
  RESOLVED worktree task is merged or has waited seven days;
- or, for candidates of no task, five are pending or the oldest is a day old.

The audit itself, and its per-project lock, are :func:`blast.memory.staging_audit.run_audit`. A run
that leaves a candidate pending is retried after 5 and then 30 minutes; the third one holds it. The
retry times are in ``staging/watch.json``.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from ..core import BlastEngine
from ..extract.textstream import _redact, env_secrets
from ..setup.projects import Project, list_projects
from .audit_engine import AuditEngine
from .staging import PENDING, StagingStore
from .staging_audit import LEAD, Busy, run_audit, unwritten_ids

log = logging.getLogger("blast.audit")

INTERVAL = 60
SETTLE = 10 * 60
MERGE_WAIT = 7 * 86400
LEAD_BATCH = 5
LEAD_AGE = 86400
BACKOFF = (5 * 60, 30 * 60)
LEAD_KEY = "lead"
STATE_FILE = "watch.json"


class _Stopping(BaseException):
    """The server is stopping: the audit in flight ends without counting as a failure."""


def _task_of(row: Dict[str, Any]) -> Optional[str]:
    return (row.get("source") or {}).get("task")


class AuditWatcher:
    def __init__(self, home: Union[str, Path], *, clock: Callable[[], float] = time.time,
                 model: str = "sonnet", max_budget_usd: float = 0.5, timeout: float = 600,
                 embedder: Any = None, interval: float = INTERVAL):
        self.home = Path(home)
        self.clock = clock
        self.model = model
        self.max_budget_usd = max_budget_usd
        self.timeout = timeout
        self.embedder = embedder
        self.interval = interval
        self._stopping = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._child: Optional[subprocess.Popen] = None

    # -- the thread ----------------------------------------------------------------------------

    def start(self) -> "AuditWatcher":
        self._stopping.clear()
        self._thread = threading.Thread(target=self._loop, name="blast-audit-watch", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping.set()
        self._kill(self._child)
        if self._thread is not None:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                self.scan()
            except _Stopping:
                return
            except Exception as e:
                self._warn("scan", e)
            self._stopping.wait(self.interval)

    @staticmethod
    def _kill(child: Optional[subprocess.Popen]) -> None:
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)  # the audit starts it in its own session
            except OSError:
                child.kill()

    def _popen(self, *args: Any, **kwargs: Any) -> subprocess.Popen:
        """The model process, kept so that ``stop`` can end it."""
        if self._stopping.is_set() and self._thread is not None:
            raise _Stopping()
        child = self._child = subprocess.Popen(*args, **kwargs)
        communicate = child.communicate

        def checked(*a: Any, **k: Any) -> Any:
            out = communicate(*a, **k)
            if self._stopping.is_set():
                raise _Stopping()
            return out

        child.communicate = checked  # type: ignore[method-assign]
        return child

    # -- a pass --------------------------------------------------------------------------------

    def scan(self) -> List[Dict[str, Any]]:
        """Audit what is due, in every project; returns what ran."""
        ran: List[Dict[str, Any]] = []
        for project in list_projects(self.home):
            if self._stopping.is_set():
                break
            try:
                self._scan_project(project, ran)
            except Exception as e:  # one project's trouble stays in it
                self._warn(project.id, e)
        return ran

    def _warn(self, where: str, error: Any) -> None:
        with env_secrets(self.home):
            text = _redact(str(error))[:500]
        kind = type(error).__name__ if isinstance(error, BaseException) else "error"
        log.warning("audit watch: %s: %s: %s", where, kind, text)

    def _scan_project(self, project: Project, ran: List[Dict[str, Any]]) -> None:
        store = StagingStore(self.home, project.id)
        groups: Dict[Optional[str], List[Dict[str, Any]]] = {}
        for row in store.records(status=PENDING):
            groups.setdefault(_task_of(row), []).append(row)
        if not groups:
            return
        eng = BlastEngine(str(self.home), embedder=self.embedder, project=project.id)
        for task, rows in groups.items():
            if self._stopping.is_set():
                return
            try:
                self._scan_group(eng, store, task, rows, ran)
            except Exception as e:
                self._warn(f"{project.id} {task or LEAD_KEY}", e)

    def _due(self, eng: BlastEngine, task: Optional[str], rows: Sequence[Dict[str, Any]],
             now: float) -> Optional[Dict[str, str]]:
        """{"outcome", "trigger"} if this group is to be audited now."""
        created = [r.get("created") or 0 for r in rows]
        if task is None:
            if len(rows) >= LEAD_BATCH:
                return {"outcome": LEAD, "trigger": "lead_count"}
            return {"outcome": LEAD, "trigger": "lead_age"} if now - min(created) >= LEAD_AGE else None
        try:
            state = eng.get_blackboard_state(task)
        except (KeyError, ValueError):
            return None
        if state.get("run") != "closed" or now - max(created) < SETTLE:
            return None
        outcome = state.get("outcome") or ""
        if outcome == "RESOLVED" and state.get("worktree"):
            if state.get("merge"):
                return {"outcome": outcome, "trigger": "task_merged"}
            closed = [m.get("timestamp") for m in state.get("messages") or [] if m.get("action") == "RESOLVE_TASK"]
            if now - (closed[-1] if closed else max(created)) < MERGE_WAIT:
                return None
            return {"outcome": outcome, "trigger": "merge_wait_expired"}
        return {"outcome": outcome, "trigger": "task_closed"}

    def _scan_group(self, eng: BlastEngine, store: StagingStore, task: Optional[str],
                    rows: Sequence[Dict[str, Any]], ran: List[Dict[str, Any]]) -> None:
        key = task or LEAD_KEY
        retry = self._retries(store).get(key) or {}
        now = self.clock()
        if now < retry.get("next", 0):
            return
        due = self._due(eng, task, rows, now)
        if due is None:
            return
        attempts = {r["id"]: r["attempts"] for r in rows}
        engine = AuditEngine(model=self.model, max_budget_usd=self.max_budget_usd, timeout=self.timeout,
                             popen=self._popen, project_env=eng.project.env)
        failed: Optional[Exception] = None
        try:
            res = run_audit(eng, task=task, lead=task is None, model=self.model, engine=engine,
                            trigger=due["trigger"])
        except Busy:
            return  # a manual audit has the project; look again next pass
        except Exception as e:
            failed = e
        finally:
            self._child = None

        left = [r for r in store.records(status=PENDING) if r["id"] in attempts]
        unwritten = unwritten_ids(store)  # run_audit counts failed writes itself
        for r in left:  # it counts the reviews it finished too; count the ones that broke off
            if failed is not None and r["attempts"] == attempts[r["id"]] and r["id"] not in unwritten:
                store.record_attempt(r["id"])
        self._record(store, key, bool(left), int(retry.get("failures", 0)))

        if failed is not None:
            raise failed
        for error in res["errors"]:
            self._warn(f"{eng.project_id} {key}", error)
        ran.append({"project": eng.project_id, "task": task, **due})

    # -- retry times ---------------------------------------------------------------------------

    def _retries(self, store: StagingStore) -> Dict[str, Any]:
        try:
            found = json.loads((store.dir / STATE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def _record(self, store: StagingStore, key: str, failed: bool, failures: int) -> None:
        state = self._retries(store)
        if failed:
            failures += 1
            state[key] = {"failures": failures, "next": self.clock() + BACKOFF[min(failures, len(BACKOFF)) - 1]}
        elif state.pop(key, None) is None:
            return
        tmp = store.dir / (STATE_FILE + ".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, store.dir / STATE_FILE)
