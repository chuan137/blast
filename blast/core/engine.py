"""Main engine class unifying LTM, Blackboard, and Task queue subsystems."""
import fcntl
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..embeddings import Embedder, default_embedder
from ..projects import (
    PROJECT_ID_RE,
    NoProjectError,
    Project,
    UnknownProjectError,
    default_home,
    list_projects,
    load_project,
    no_project_hint,
)
from ..runs import RUN_ACTIONS
from .blackboard import BlackboardMixin
from .common import (
    ENTRY_SEP,
    TOPIC_PREFIX,
    topic_number,
    append_record,
    deterministic_learning_id,
    iter_records,
    new_entry_id,
    new_event_id,
    new_memory_id,
    new_topic_id,
    write_locked,
)
from .memory import MemoryMixin
from .tasks import TasksMixin

log = logging.getLogger(__name__)


class BaseEngine:
    """Base class for engine initialization and project resolution."""

    def __init__(
        self,
        root_dir: Optional[str] = None,
        embedder: Optional[Embedder] = None,
        project: Optional[str] = None,
    ):
        self.root = default_home(root_dir)
        self.root.mkdir(parents=True, exist_ok=True)

        self.events_file = self.root / "events.jsonl"
        self.memories_file = self.events_file
        self.vecs_file = self.root / "events.vecs.f32"
        self.memory_md_file = self.root / "MEMORY.md"
        self.events_file.touch(exist_ok=True)

        # project=None -> $BLAST_PROJECT; project="" -> explicitly unbound.
        pid = (os.environ.get("BLAST_PROJECT") if project is None else project) or None
        self.project: Optional[Project] = load_project(self.root, pid) if pid else None
        if self.project is not None:
            self.project.ensure_files()

        self._embedder = embedder
        self._fold_cache: Optional[Dict[str, Any]] = None
        self._last_event_created: bool = False

    @property
    def project_id(self) -> Optional[str]:
        return self.project.id if self.project else None

    def _bound(self) -> Project:
        if self.project is None:
            raise NoProjectError(no_project_hint(self.root, os.getcwd()))
        return self.project

    @property
    def project_dir(self) -> Path:
        return self._bound().dir

    def for_project(self, project: str) -> "BlastEngine":
        """A sibling engine bound to another project of this home (same embedder)."""
        return BlastEngine(str(self.root), embedder=self._embedder, project=project)

    def projects(self) -> List[Project]:
        return list_projects(self.root)


class BlastEngine(BaseEngine, MemoryMixin, BlackboardMixin, TasksMixin):
    """One BLAST_HOME. Long-term memory lives at the home root and is shared; the
    blackboard, task queue and refs/ belong to a project (``projects/<id>/``).

    ``project`` binds the engine to a registered project (default ``$BLAST_PROJECT``).
    An unbound engine still serves long-term memory; blackboard and task calls raise
    NoProjectError. ``for_project(id)`` gives a bound engine on the same home."""

    # Static and class method backward compatibility
    _write_locked = staticmethod(write_locked)
    _append = classmethod(lambda cls, path, entry: append_record(path, entry))
    _new_memory_id = staticmethod(new_memory_id)
    _new_event_id = staticmethod(new_event_id)
    _new_entry_id = staticmethod(new_entry_id)
    _new_topic_id = staticmethod(new_topic_id)
    deterministic_learning_id = staticmethod(deterministic_learning_id)

    def get_topic_turn_context(
        self,
        topic: str,
        repo: Any = None,
        include_ltm: bool = False,
    ) -> Dict[str, Any]:
        """Return bounded context for the next turn: latest summary checkpoint + subsequent entries (G4).

        If include_ltm is True and next_turn == 1:
        - If active memories in repo scope < 50: injects the scope memories
          from MEMORY.md / events into 'ltm_memories' with 'ltm_source': 'memory_md_scope'.
        - If active memories in repo scope >= 50: runs query_events on topic title
          and target, returning results in 'ltm_memories' with 'ltm_source': 'hybrid_query'.
        """
        t = self.get_blackboard_state(topic)
        entries = t["entries"]

        latest_checkpoint = None
        checkpoint_idx = -1
        for i, e in enumerate(entries):
            if e.get("action") in ("CHECKPOINT", "COMPACT_SUMMARY"):
                latest_checkpoint = e
                checkpoint_idx = i

        if latest_checkpoint is not None:
            checkpoint = latest_checkpoint
            subsequent = entries[checkpoint_idx + 1:]
        else:
            declare_rec = next((e for e in entries if e.get("action") == "DECLARE_TOPIC"), None)
            checkpoint = declare_rec or {}
            d_idx = entries.index(declare_rec) if declare_rec else -1
            subsequent = entries[d_idx + 1:] if d_idx >= 0 else entries
        # Run bookkeeping (AGENT_STARTED/FINISHED) is for runners, not for the next turn's prompt.
        subsequent = [e for e in subsequent if e.get("action") not in RUN_ACTIONS]

        next_t = t["current_turn"] if t["awaiting_decider"] else (t["current_turn"] + 1)

        ctx = {
            "topic": topic,
            "title": t["title"],
            "target": t["target"],
            "constraints": t["constraints"],
            "tags": t["tags"],
            "status": t["status"],
            "budget_max_turns": t["budget_max_turns"],
            "current_turn": t["current_turn"],
            "next_turn": next_t,
            "turns_used": t["turns_used"],
            "turns_remaining": t["budget_remaining"],
            "awaiting_decider": t["awaiting_decider"],
            "checkpoint": checkpoint,
            "latest_summary": checkpoint.get("summary") or t["target"],
            "subsequent_entries": subsequent,
            "last_decider_check": t["last_decider_check"],
        }

        if include_ltm and next_t == 1:
            try:
                cache = self._get_fold_cache()
                all_active = cache.get("active_memories", [])
                scoped_active = [
                    m for m in all_active
                    if self._repo_matches(m.get("repo"), repo)
                ]
                if len(scoped_active) < 50:
                    ctx["ltm_source"] = "memory_md_scope"
                    ctx["ltm_memories"] = scoped_active
                    ctx["ltm_refs"] = [m["id"] for m in scoped_active]
                else:
                    q = f"{t.get('title', '')}. {t.get('target', '')}".strip()
                    results = self.query_memories(
                        q,
                        filter_repo=repo,
                        top_k=10,
                    )
                    ctx["ltm_source"] = "hybrid_query"
                    ctx["ltm_memories"] = results
                    ctx["ltm_refs"] = [m["id"] for m in results]
            except Exception:
                ctx["ltm_source"] = "unavailable"
                ctx["ltm_memories"] = []
                ctx["ltm_refs"] = []

        return ctx

    def resolve_ref(self, ref: str, *, _allow_project_prefix: bool = True) -> Optional[Dict[str, Any]]:
        """Resolve a ref (G3):

        - ``t12.3`` / ``b_...``  entry on this project's board (new or old id; ``#12.3`` = t12.3)
        - ``e_...``            long-term memory event (shared by every project)
        - ``refs/<file>`` etc. file under this project's directory
        - ``MEMORY.md``        the shared long-term memory view
        - ``<project>:<ref>``  any of the above, in another project of this home
        """
        if not isinstance(ref, str) or not ref.strip():
            return None
        ref = ref.strip()
        pid, sep, rest = ref.partition(":")
        if sep and rest and PROJECT_ID_RE.match(pid):
            if not _allow_project_prefix:
                return None
            try:
                other = self if pid == self.project_id else self.for_project(pid)
            except UnknownProjectError:
                return None
            res = other.resolve_ref(rest, _allow_project_prefix=False)
            if res is not None and res.get("type") != "memory_event" and res.get("path") != "MEMORY.md":
                res["project"] = pid
            return res
        if ref.startswith("e_"):
            with open(self.events_file, "r", encoding="utf-8", errors="replace") as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                try:
                    memories = self._load_memories(f)
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)
            mem = memories.get(ref)
            if mem:
                return {"type": "memory_event", "id": ref, "record": mem}
            return None

        if ref == "MEMORY.md":
            try:
                content = self.render_memory_view()
                return {"type": "file", "path": "MEMORY.md", "content": content}
            except Exception:
                return None

        if "/" not in ref:
            # Board entries by their stored id: old b_<8hex>, t12.3, t_<8hex>.3, or #12.3 for t12.3.
            eid = TOPIC_PREFIX + ref[1:] if ref.startswith("#") else ref
            state = self.get_blackboard_state()
            entry = state["entries"].get(eid)
            head, sep, tail = eid.rpartition(ENTRY_SEP)
            if entry is None and sep and tail.isdigit():
                # tN.k is the k-th entry of topic N, also when N is an old topic's number
                # and that entry is stored under a b_ id.
                tid = state["numbers"].get(topic_number(head))
                entries = state["topics"][tid]["entries"] if tid else []
                if int(tail) < len(entries):
                    entry = entries[int(tail)]
                    eid = entry.get("entry_id") or eid
            if entry:
                return {"type": "blackboard_entry", "id": eid, "record": entry, "project": self.project_id}
            if ref.startswith(("b_", "#")) or (sep and head and tail.isdigit()):
                return None

        base = self.project_dir
        target_path = (base / ref).resolve()
        try:
            target_path.relative_to(base.resolve())
        except ValueError:
            raise ValueError(f"path traversal outside the project directory is forbidden: {ref!r}")
        if target_path.is_file():
            try:
                content = target_path.read_text(encoding="utf-8", errors="replace")
                return {"type": "file", "path": ref, "content": content, "project": self.project_id}
            except OSError:
                return None
        return None
