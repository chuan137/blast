"""Task Queue subsystem for blast.

Handles tasks.jsonl, task registration with dependency DAGs, atomic worker claims with leases,
and task completion with optional 2-phase learning consolidation.
"""
import fcntl
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import IO, Any, Dict, List, Optional

from ..projects import Project
from .common import (
    deterministic_learning_id,
    iter_records,
    write_locked,
)
from .errors import TaskExistsError

log = logging.getLogger(__name__)


class TasksMixin:
    """Mixin implementing Task Queue methods on BlastEngine."""

    project: Any
    events_file: Path
    _bound: Any

    @property
    def tasks_file(self) -> Path:
        return self._bound().tasks_file

    def _load_tasks(self, f: IO[str]) -> Dict[str, Dict[str, Any]]:
        """Replay the task log (last entry per task_id wins). Caller holds the lock."""
        f.seek(0)
        tasks: Dict[str, Dict[str, Any]] = {}
        for t in iter_records(f, self.tasks_file):
            tasks[t["task_id"]] = t
        return tasks

    def register_task(
        self,
        task_id: str,
        description: str,
        dependencies: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        exist_ok: bool = False,
    ) -> bool:
        """Register a new PENDING task.

        Returns True if registered. If task_id already exists, raises
        TaskExistsError, or returns False without changing anything when
        exist_ok=True (it never resets an existing task's state).
        """
        entry = {
            "task_id": task_id,
            "description": description,
            "dependencies": dependencies or [],
            "status": "PENDING",
            "assigned_to": None,
            "lease_until": 0.0,
            "output": None,
            "metadata": metadata or {},
            "timestamp": time.time(),
        }
        with open(self.tasks_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                if task_id in self._load_tasks(f):
                    if exist_ok:
                        return False
                    raise TaskExistsError(f"task {task_id!r} is already registered")
                write_locked(f, entry)
                return True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def claim_task(
        self,
        worker_id: str,
        lease_secs: int = 120,
        filter_metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        with open(self.tasks_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                tasks = self._load_tasks(f)

                target_id = None
                for tid, task in tasks.items():
                    # Check metadata match if requested
                    if filter_metadata:
                        match = all(
                            task.get("metadata", {}).get(k) == v
                            for k, v in filter_metadata.items()
                        )
                        if not match:
                            continue

                    is_ready = task["status"] == "PENDING" or (
                        task["status"] == "RUNNING" and task["lease_until"] < now
                    )
                    if not is_ready:
                        continue

                    # Verify parent dependencies
                    deps_satisfied = all(
                        tasks.get(dep, {}).get("status") == "COMPLETED"
                        for dep in task["dependencies"]
                    )
                    if deps_satisfied:
                        target_id = tid
                        break

                if not target_id:
                    return None

                claimed = {
                    **tasks[target_id],
                    "status": "RUNNING",
                    "assigned_to": worker_id,
                    "lease_until": now + lease_secs,
                    "timestamp": now,
                }
                write_locked(f, claimed)
                return claimed
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def complete_task(
        self,
        task_id: str,
        worker_id: str,
        output: Dict[str, Any],
        learnings: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """Mark a RUNNING task COMPLETED. Only the worker currently holding it may
        do so; returns False otherwise (unknown task, other worker, already done) having
        written nothing anywhere.

        Complete-first: the COMPLETED record is committed under the tasks LOCK_EX with the
        learnings embedded and their ids planned from the claim (task_id + the RUNNING
        record's timestamp), so no two claims share an id. The pushes into events.jsonl
        follow the commit and are idempotent; a crash in between is repaired by
        recover_learnings()."""
        now = time.time()
        self._bound()
        self._recover_once()
        items = learnings or output.get("learnings")
        with open(self.tasks_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                target = self._load_tasks(f).get(task_id)
                if (
                    not target
                    or target["status"] != "RUNNING"
                    or target["assigned_to"] != worker_id
                ):
                    return False
                plan = self._plan_learnings(
                    f"{task_id}:{target['timestamp']}", items, author=worker_id
                )
                entry = {**target, "status": "COMPLETED", "output": output, "timestamp": now}
                if plan:
                    entry["learning_ids"] = [p["id"] for p in plan]
                    entry["learnings"] = plan
                write_locked(f, entry)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        self._push_planned_learnings(plan, task_id=task_id)
        return True
