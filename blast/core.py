import fcntl
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
import numpy as np

# Lightweight embedding model (~80MB, fast CPU inference)
try:
    from sentence_transformers import SentenceTransformer
    _MODEL = SentenceTransformer("all-MiniLM-L6-v2")
except ImportError:
    _MODEL = None


class BlastEngine:
    def __init__(self, root_dir: Optional[str] = None):
        default_home = os.environ.get("BLAST_HOME", str(Path.home() / ".blast"))
        self.root = Path(root_dir or default_home)
        self.root.mkdir(parents=True, exist_ok=True)

        self.events_file = self.root / "events.jsonl"
        self.tasks_file = self.root / "tasks.jsonl"
        self.blackboard_file = self.root / "blackboard.jsonl"

        for f in (self.events_file, self.tasks_file, self.blackboard_file):
            f.touch(exist_ok=True)

    def _get_embedding(self, text: str) -> List[float]:
        if _MODEL is None:
            # Fallback if sentence-transformers is not yet installed in env
            return [0.0] * 384
        emb = _MODEL.encode(text, normalize_embeddings=True)
        return emb.tolist()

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
            "embedding": embedding,
        }

        with open(self.events_file, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(json.dumps(entry) + "\n")
                f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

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
        """
        query_vec = np.array(self._get_embedding(query_text), dtype=np.float32)
        candidates = []

        with open(self.events_file, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                record = json.loads(line)

                # 1. Metadata Filters
                if filter_workspace and record.get("workspace") != filter_workspace:
                    continue
                if filter_repo and record.get("repo") != filter_repo:
                    continue
                if filter_task_id and record.get("task_id") != filter_task_id:
                    continue
                if filter_category and record.get("category") != filter_category:
                    continue

                # 2. Cosine Distance
                doc_vec = np.array(record["embedding"], dtype=np.float32)
                # Since vectors are normalized, dot product == cosine similarity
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

        # Rank by highest similarity
        candidates.sort(key=lambda x: x["similarity"], reverse=True)
        return candidates[:top_k]

    # =========================================================================
    # TASK SYSTEM (State Machine & Atomic Claims)
    # =========================================================================

    def register_task(
        self,
        task_id: str,
        description: str,
        dependencies: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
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
        with open(self.tasks_file, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(json.dumps(entry) + "\n")
                f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def claim_task(
        self,
        worker_id: str,
        lease_secs: int = 120,
        filter_metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        with open(self.tasks_file, "r+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                tasks: Dict[str, Dict[str, Any]] = {}
                for line in f:
                    if line.strip():
                        t = json.loads(line)
                        tasks[t["task_id"]] = t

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
                f.seek(0, 2)
                f.write(json.dumps(claimed) + "\n")
                f.flush()
                return claimed
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def complete_task(self, task_id: str, worker_id: str, output: Dict[str, Any]) -> bool:
        now = time.time()
        with open(self.tasks_file, "r+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                tasks: Dict[str, Dict[str, Any]] = {}
                for line in f:
                    if line.strip():
                        t = json.loads(line)
                        tasks[t["task_id"]] = t

                target = tasks.get(task_id)
                if not target or target["assigned_to"] != worker_id:
                    return False

                done = {
                    **target,
                    "status": "COMPLETED",
                    "output": output,
                    "timestamp": now,
                }
                f.seek(0, 2)
                f.write(json.dumps(done) + "\n")
                f.flush()
                return True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
