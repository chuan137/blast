import fcntl
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import IO, Any, Dict, Iterator, List, Optional

import numpy as np

from .embeddings import Embedder, default_embedder

log = logging.getLogger(__name__)


class TaskExistsError(ValueError):
    """register_task() was called with a task_id that is already registered."""


def _iter_records(f: IO[str], path: Path) -> Iterator[Dict[str, Any]]:
    """Parse JSONL from an open file, skipping (and logging) malformed lines,
    e.g. a line truncated by a crash mid-write."""
    for lineno, line in enumerate(f, 1):
        if not line.strip():
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            log.warning("skipping malformed line %d in %s", lineno, path)


class BlastEngine:
    def __init__(
        self,
        root_dir: Optional[str] = None,
        embedder: Optional[Embedder] = None,
    ):
        default_home = os.environ.get("BLAST_HOME", str(Path.home() / ".blast"))
        self.root = Path(root_dir or default_home)
        self.root.mkdir(parents=True, exist_ok=True)

        self.events_file = self.root / "events.jsonl"
        self.tasks_file = self.root / "tasks.jsonl"
        self.blackboard_file = self.root / "blackboard.jsonl"

        for f in (self.events_file, self.tasks_file, self.blackboard_file):
            f.touch(exist_ok=True)

        self._embedder = embedder

    @property
    def embedder(self) -> Embedder:
        # Resolved lazily: task-queue-only users never load a model.
        if self._embedder is None:
            self._embedder = default_embedder()
        return self._embedder

    def _get_embedding(self, text: str) -> np.ndarray:
        # Raises EmbeddingUnavailable instead of silently returning zeros.
        return self.embedder.encode([text])[0]

    @staticmethod
    def _append(path: Path, entry: Dict[str, Any]) -> None:
        with open(path, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(json.dumps(entry) + "\n")
                f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # =========================================================================
    # EVENT LOGGING WITH METADATA & EMBEDDING
    # =========================================================================

    def push_event(
        self,
        summary: str,
        category: str = "observation",
        author: str = "agent",
        workspace: Optional[str] = None,
        repo: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        task_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Record a memory event with explicit metadata and automatic dense embedding.
        """
        eid = f"e_{uuid.uuid4().hex[:8]}"
        embedding = self._get_embedding(summary)

        entry = {
            "id": eid,
            "timestamp": time.time(),
            "author": author,
            "workspace": workspace,
            "repo": repo,
            "project_id": project_id,
            "session_id": session_id,
            "task_id": task_id,
            "category": category,
            "summary": summary,
            "payload": payload or {},
            "embed_model": self.embedder.model_id,
            "embedding": embedding.tolist(),
        }
        self._append(self.events_file, entry)
        return eid

    def query_events(
        self,
        query_text: str,
        top_k: int = 5,
        filter_workspace: Optional[str] = None,
        filter_repo: Optional[str] = None,
        filter_task_id: Optional[str] = None,
        filter_category: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Filter by metadata first, then rank by embedding cosine similarity.
        Events embedded by a different model than the current one are skipped.
        """
        query_vec = self._get_embedding(query_text)
        model_id = self.embedder.model_id
        candidates = []
        skipped_model = 0

        with open(self.events_file, "r", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                records = list(_iter_records(f, self.events_file))
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

        for record in records:
            # 1. Metadata Filters
            if filter_workspace and record.get("workspace") != filter_workspace:
                continue
            if filter_repo and record.get("repo") != filter_repo:
                continue
            if filter_task_id and record.get("task_id") != filter_task_id:
                continue
            if filter_category and record.get("category") != filter_category:
                continue

            # Vectors from another model (or legacy records without a model
            # id, e.g. the old all-zeros fallback) are not comparable.
            doc_vec = np.asarray(record.get("embedding") or [], dtype=np.float32)
            if record.get("embed_model") != model_id or doc_vec.shape != query_vec.shape:
                skipped_model += 1
                continue

            # 2. Cosine similarity (vectors are normalized, so dot == cosine)
            similarity = float(np.dot(query_vec, doc_vec))

            candidates.append({
                "similarity": round(similarity, 4),
                "id": record["id"],
                "summary": record["summary"],
                "category": record["category"],
                "metadata": {
                    "workspace": record.get("workspace"),
                    "repo": record.get("repo"),
                    "task_id": record.get("task_id"),
                    "author": record.get("author"),
                },
                "payload": record.get("payload"),
            })

        if skipped_model:
            log.warning(
                "skipped %d event(s) not embedded with %s", skipped_model, model_id
            )

        # Rank by highest similarity
        candidates.sort(key=lambda x: x["similarity"], reverse=True)
        return candidates[:top_k]

    # =========================================================================
    # TASK SYSTEM (State Machine & Atomic Claims)
    # =========================================================================

    def _load_tasks(self, f: IO[str]) -> Dict[str, Dict[str, Any]]:
        """Replay the task log (last entry per task_id wins). Caller holds the lock."""
        f.seek(0)
        tasks: Dict[str, Dict[str, Any]] = {}
        for t in _iter_records(f, self.tasks_file):
            tasks[t["task_id"]] = t
        return tasks

    @staticmethod
    def _write_locked(f: IO[str], entry: Dict[str, Any]) -> None:
        f.seek(0, 2)
        f.write(json.dumps(entry) + "\n")
        f.flush()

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
        with open(self.tasks_file, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                if task_id in self._load_tasks(f):
                    if exist_ok:
                        return False
                    raise TaskExistsError(f"task {task_id!r} is already registered")
                self._write_locked(f, entry)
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
        with open(self.tasks_file, "a+", encoding="utf-8") as f:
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
                self._write_locked(f, claimed)
                return claimed
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def complete_task(self, task_id: str, worker_id: str, output: Dict[str, Any]) -> bool:
        """Mark a RUNNING task COMPLETED. Only the worker currently holding it may
        do so; returns False otherwise (unknown task, other worker, already done)."""
        now = time.time()
        with open(self.tasks_file, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                target = self._load_tasks(f).get(task_id)
                if (
                    not target
                    or target["status"] != "RUNNING"
                    or target["assigned_to"] != worker_id
                ):
                    return False

                done = {
                    **target,
                    "status": "COMPLETED",
                    "output": output,
                    "timestamp": now,
                }
                self._write_locked(f, done)
                return True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
