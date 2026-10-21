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
        do so; returns False otherwise (unknown task, other worker, already done).
        Phase 1 consolidates optional learnings into events.jsonl via deterministic_learning_id(task_id, idx)."""
        now = time.time()
        self._bound()
        # Verify task is currently assigned to this worker first under LOCK_SH
        if self.tasks_file.exists():
            with open(self.tasks_file, "r", encoding="utf-8", errors="replace") as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                try:
                    target = self._load_tasks(f).get(task_id)
                    if (
                        not target
                        or target["status"] != "RUNNING"
                        or target["assigned_to"] != worker_id
                    ):
                        return False
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)

        # Phase 1: Consolidate learnings
        items = learnings or output.get("learnings")
        learning_ids: List[str] = []
        written_ids: List[str] = []
        if items and isinstance(items, list):
            for idx, item in enumerate(items):
                if not isinstance(item, dict) or not item.get("summary"):
                    continue
                source_fn = getattr(self, "_learning_source", lambda x: f"{getattr(self, 'project_id', '')}/{x}" if getattr(self, "project_id", None) else x)
                det_fn = getattr(self, "deterministic_learning_id", deterministic_learning_id)
                lid = det_fn(source_fn(task_id), idx)
                repo_fn = getattr(self, "_repo_default", lambda x: x.get("repo") or (self.project.repo if self.project else None))
                rp = repo_fn(item)
                if "push_event" in getattr(self, "__dict__", {}) and "push_memory" not in getattr(self, "__dict__", {}):
                    push_fn = self.push_event
                else:
                    push_fn = getattr(self, "push_memory", getattr(self, "push_event", None))
                if push_fn:
                    res_id = push_fn(
                        summary=item["summary"],
                        category=item.get("category", "observation"),
                        author=worker_id,
                        repo=rp,
                        project_id=getattr(self, "project_id", None),
                        task_id=task_id,
                        payload=item.get("payload"),
                        event_id=lid,
                        exist_ok=True,
                        tags=item.get("tags"),
                    )
                    learning_ids.append(res_id)
                    if getattr(self, "_last_event_created", False):
                        written_ids.append(res_id)

        # Phase 2: Append COMPLETED record to tasks.jsonl under LOCK_EX
        with open(self.tasks_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                target = self._load_tasks(f).get(task_id)
                if (
                    not target
                    or target["status"] != "RUNNING"
                    or target["assigned_to"] != worker_id
                ):
                    # T1-T5 / R4: If completion is rejected, remove only this task's newly written Phase-1 learnings
                    # without truncating the log in place, deleting foreign records, or deleting winner's learnings
                    if written_ids:
                        target_ids = set(written_ids)
                        if self.events_file.exists():
                            with open(self.events_file, "r+", encoding="utf-8", errors="replace") as ef:
                                fcntl.flock(ef, fcntl.LOCK_EX)
                                try:
                                    ef.seek(0)
                                    kept_lines = []
                                    found = False
                                    for line in ef:
                                        stripped = line.strip()
                                        if not stripped:
                                            continue
                                        try:
                                            rec = json.loads(stripped)
                                            if rec.get("id") in target_ids and rec.get("author") == worker_id:
                                                found = True
                                                continue
                                        except Exception:
                                            pass
                                        kept_lines.append(line if line.endswith("\n") else line + "\n")
                                    if found:
                                        tmp_file = self.events_file.with_name(f".events.tmp.{uuid.uuid4().hex}")
                                        try:
                                            with open(tmp_file, "w", encoding="utf-8") as tf:
                                                for l in kept_lines:
                                                    tf.write(l)
                                                tf.flush()
                                                os.fsync(tf.fileno())
                                            os.replace(tmp_file, self.events_file)
                                        finally:
                                            if tmp_file.exists():
                                                try:
                                                    tmp_file.unlink()
                                                except OSError:
                                                    pass
                                        setattr(self, "_fold_cache", None)
                                finally:
                                    fcntl.flock(ef, fcntl.LOCK_UN)
                    return False

                entry = {
                    **target,
                    "status": "COMPLETED",
                    "output": output,
                    "timestamp": now,
                }
                if learning_ids:
                    entry["learning_ids"] = learning_ids
                write_locked(f, entry)
                return True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
