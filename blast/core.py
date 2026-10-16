import fcntl
import hashlib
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


class SupersedeError(ValueError):
    """supersede_event() was called with an invalid or already-retired memory ID."""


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
    def _write_locked(f: IO[str], entry: Dict[str, Any]) -> None:
        """Append one JSONL record while repairing any missing trailing newline left
        by a prior process crash mid-line (M4), so the new record is never concatenated
        onto a torn line."""
        fd = f.fileno()
        size = os.fstat(fd).st_size
        f.seek(0, os.SEEK_END)
        if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
            f.write("\n")
        f.write(json.dumps(entry) + "\n")
        f.flush()

    @classmethod
    def _append(cls, path: Path, entry: Dict[str, Any]) -> None:
        with open(path, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                cls._write_locked(f, entry)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # =========================================================================
    # EVENT LOGGING, FOLDING & SUPERSESSION
    # =========================================================================

    def _load_events(self, f: IO[str]) -> Dict[str, Dict[str, Any]]:
        """Fold events.jsonl into derived memory states (ACTIVE, SUPERSEDED, DEPRECATED).
        Caller holds the lock on f."""
        f.seek(0)
        memories: Dict[str, Dict[str, Any]] = {}
        for rec in _iter_records(f, self.events_file):
            rec_type = rec.get("type", "MEMORY")
            if rec_type == "MEMORY":
                eid = rec.get("id")
                if eid:
                    memories[eid] = {
                        **rec,
                        "status": "ACTIVE",
                        "superseded_by": None,
                    }
            elif rec_type == "SUPERSEDE":
                old_id = rec.get("old")
                new_id = rec.get("new")
                if old_id in memories and memories[old_id]["status"] == "ACTIVE":
                    memories[old_id]["status"] = (
                        "SUPERSEDED" if new_id is not None else "DEPRECATED"
                    )
                    memories[old_id]["superseded_by"] = new_id
        return memories

    @staticmethod
    def _new_event_id(existing: Optional[Dict[str, Any]] = None) -> str:
        """Generate a 48-bit random event ID (collision p ~ 1.8e-7 at 10k events)."""
        while True:
            eid = f"e_{uuid.uuid4().hex[:12]}"
            if existing is None or eid not in existing:
                return eid

    @staticmethod
    def deterministic_learning_id(source_id: str, index: int) -> str:
        """Deterministic 48-bit ID derived from (source_id, index) for idempotent
        two-file crash recovery (N6)."""
        digest = hashlib.sha256(f"{source_id}:{index}".encode("utf-8")).hexdigest()[:12]
        return f"e_{digest}"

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
        event_id: Optional[str] = None,
        exist_ok: bool = False,
    ) -> str:
        """
        Record a memory event with explicit metadata and automatic dense embedding.
        Normal writes (event_id=None) are O(1) appends under LOCK_EX without folding
        the log (N5). When a deterministic event_id is provided (N6), checks under
        LOCK_EX whether event_id already exists (returning it if exist_ok=True).
        """
        if event_id is None:
            embedding = self._get_embedding(summary)
            eid = self._new_event_id()
            entry = {
                "id": eid,
                "type": "MEMORY",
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

        embedding = self._get_embedding(summary)
        with open(self.events_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                if event_id in self._load_events(f):
                    if exist_ok:
                        return event_id
                    raise ValueError(f"event {event_id!r} already exists")
                entry = {
                    "id": event_id,
                    "type": "MEMORY",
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
                self._write_locked(f, entry)
                return event_id
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def supersede_event(
        self,
        old_id: str,
        new_id: Optional[str] = None,
        reason: str = "",
        author: str = "agent",
    ) -> str:
        """Append a validated SUPERSEDE record retiring old_id (or deprecating it if
        new_id is None). Rejects dangling IDs, already-superseded/deprecated targets,
        self-supersession, and non-ACTIVE replacement IDs (which also prevents cycles)."""
        with open(self.events_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                memories = self._load_events(f)
                old_rec = memories.get(old_id)
                if old_rec is None:
                    raise SupersedeError(f"unknown memory {old_id!r}")
                if old_rec["status"] != "ACTIVE":
                    raise SupersedeError(
                        f"memory {old_id!r} is already {old_rec['status']}"
                    )
                if new_id is not None:
                    if new_id == old_id:
                        raise SupersedeError("cannot supersede a memory with itself")
                    new_rec = memories.get(new_id)
                    if new_rec is None:
                        raise SupersedeError(f"unknown replacement memory {new_id!r}")
                    if new_rec["status"] != "ACTIVE":
                        raise SupersedeError(
                            f"replacement memory {new_id!r} is not ACTIVE ({new_rec['status']})"
                        )

                sid = self._new_event_id(memories)
                entry = {
                    "id": sid,
                    "type": "SUPERSEDE",
                    "old": old_id,
                    "new": new_id,
                    "reason": reason,
                    "author": author,
                    "timestamp": time.time(),
                }
                self._write_locked(f, entry)
                return sid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def query_events(
        self,
        query_text: str,
        top_k: int = 5,
        filter_workspace: Optional[str] = None,
        filter_repo: Optional[str] = None,
        filter_task_id: Optional[str] = None,
        filter_category: Optional[str] = None,
        active_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Filter by metadata and lifecycle status first, then rank by embedding cosine similarity.
        Events embedded by a different model than the current one are skipped.
        """
        query_vec = self._get_embedding(query_text)
        model_id = self.embedder.model_id
        candidates = []
        skipped_model = 0

        with open(self.events_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                memories = self._load_events(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

        for record in memories.values():
            if active_only and record.get("status", "ACTIVE") != "ACTIVE":
                continue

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
                "status": record.get("status", "ACTIVE"),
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
                self._write_locked(f, claimed)
                return claimed
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def complete_task(self, task_id: str, worker_id: str, output: Dict[str, Any]) -> bool:
        """Mark a RUNNING task COMPLETED. Only the worker currently holding it may
        do so; returns False otherwise (unknown task, other worker, already done)."""
        now = time.time()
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
