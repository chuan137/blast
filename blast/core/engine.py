"""Main engine class unifying the LTM and Blackboard subsystems."""
import fcntl
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union

from ..embeddings import Embedder, default_embedder
from ..setup.projects import (
    PROJECT_ID_RE,
    NoProjectError,
    Project,
    UnknownProjectError,
    default_home,
    resolve_task_ref,
    list_projects,
    load_project,
    no_project_hint,
)
from . import attachments
from .blackboard import BlackboardMixin
from .common import (
    REF_TYPES,
    TASK_ID_RE,
    TASK_PREFIX,
    parse_ref,
    summary_of,
    append_record,
    deterministic_learning_id,
    new_event_id,
    new_memory_id,
    new_task_id,
    write_locked,
)
from ..memory import MemoryMixin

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
        if not self.events_file.exists():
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


class BlastEngine(BaseEngine, MemoryMixin, BlackboardMixin):
    """One BLAST_HOME. Long-term memory lives at the home root and is shared; the
    boards and refs belong to a task (``projects/<id>/tasks/t<n>/``).

    ``project`` binds the engine to a registered project (default ``$BLAST_PROJECT``).
    An unbound engine still serves long-term memory; blackboard calls raise
    NoProjectError. ``for_project(id)`` gives a bound engine on the same home."""

    # Static and class method backward compatibility
    _write_locked = staticmethod(write_locked)
    _append = classmethod(lambda cls, path, entry: append_record(path, entry))
    _new_memory_id = staticmethod(new_memory_id)
    _new_event_id = staticmethod(new_event_id)
    _new_task_id = staticmethod(new_task_id)
    deterministic_learning_id = staticmethod(deterministic_learning_id)

    def get_task_turn_context(
        self,
        task: str,
        repo: Any = None,
        include_ltm: bool = False,
    ) -> Dict[str, Any]:
        """Return bounded context for the next turn: latest checkpoint + the messages after it (G4).
        Only messages count: events (task metadata, step and run bookkeeping) never reach a prompt.

        If include_ltm is True:
        - If active memories in repo scope < 50: injects the scope memories
          from MEMORY.md / events into 'ltm_memories' with 'ltm_source': 'memory_md_scope'.
        - If active memories in repo scope >= 50: runs query_events on task title
          and goal, returning results in 'ltm_memories' with 'ltm_source': 'hybrid_query'.
        """
        t = self.get_blackboard_state(task)
        messages = t["messages"]

        checkpoint: Dict[str, Any] = {}
        subsequent = messages
        for i, e in enumerate(messages):
            if e.get("action") == "CHECKPOINT":
                checkpoint, subsequent = e, messages[i + 1:]

        ctx = {
            "task": task,
            "title": t["title"],
            "goal": t["goal"],
            "constraints": t["constraints"],
            "refs": list(t.get("refs") or []),
            "summary": t.get("summary"),
            "tags": t["tags"],
            "run": t["run"],
            "outcome": t["outcome"],
            "checkpoint": checkpoint,
            "latest_summary": checkpoint.get("summary") or t.get("summary") or summary_of(t["goal"] or t["title"]),
            "subsequent_entries": subsequent,
        }

        if include_ltm:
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
                    q = f"{t.get('title', '')}. {t.get('goal', '')}".strip()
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

    def resolve_ref(self, ref: Union[str, Mapping[str, Any]], *,
                    _allow_project_prefix: bool = True) -> Optional[Dict[str, Any]]:
        """Resolve a ref (projects.md §4.8): a typed ``{"type", "value"}`` switches on its type, a string
        is parsed first (``parse_ref``, as the CLI's ``--ref``).

        - ``record`` ``t12.3`` / ``t12#3``: message / event on this project's board (``#12.3`` = t12.3)
        - ``record`` ``r1.2``: event in a project room
        - ``task`` ``t12``: the task's metadata (title, goal, constraints, refs, run, outcome)
        - ``memory`` ``e_...``: long-term memory event (shared by every project)
        - ``file`` ``refs/<task>/<file>``: file under that task's directory (``tasks/<task>/refs/``);
          ``MEMORY.md``: the shared long-term memory view
        - ``<project>:<value>``: a record, task or file in another project of this home
        ``pr`` / ``commit`` / ``url`` do not resolve on the board: None."""
        if isinstance(ref, str):
            text = ref.strip()
            if not text:
                return None
            pid, sep, rest = text.partition(":")
            if sep and rest and PROJECT_ID_RE.match(pid) and pid not in REF_TYPES and not rest.startswith("//"):
                return self._resolve_in_project(pid, rest, _allow_project_prefix)
            if text.startswith("#") and "." in text:
                text = TASK_PREFIX + text[1:]
            try:
                ref = parse_ref(text)
            except ValueError:
                return None
        if not isinstance(ref, Mapping):
            return None
        kind, value = ref.get("type"), str(ref.get("value") or "").strip()
        if not value:
            return None
        if kind in ("record", "task", "file"):
            pid, sep, rest = value.partition(":")
            if sep and rest and PROJECT_ID_RE.match(pid):
                return self._resolve_in_project(pid, rest, _allow_project_prefix, kind)
        if kind == "memory":
            with open(self.events_file, "r", encoding="utf-8", errors="replace") as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                try:
                    memories = self._load_memories(f)
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)
            mem = memories.get(value)
            return {"type": "memory_event", "id": value, "record": mem} if mem else None
        if kind == "record":
            if value.startswith("r"):
                from ..collab import rooms
                try:
                    event = rooms.ref(self._bound(), value)
                except (ValueError, FileNotFoundError):
                    return None
                return {"type": "room_event", "id": value, "project": self.project_id, "record": event}
            task = re.split(r"[.#]", value, maxsplit=1)[0]
            state = self._replay(task) if TASK_ID_RE.match(task) else None
            entry = state["entries"].get(value) if state else None
            if entry:
                return {"type": "blackboard_entry", "id": value, "record": entry, "project": self.project_id}
            return None
        if kind == "task":
            state = self._replay(value) if TASK_ID_RE.match(value) else None
            t = (state or {}).get("tasks", {}).get(value)
            if not t:
                return None
            return {"type": "task", "id": value, "project": self.project_id,
                    "record": {k: t.get(k) for k in ("title", "goal", "constraints", "refs", "summary", "run", "outcome")}}
        if kind == "file":
            if value == "MEMORY.md":
                try:
                    return {"type": "file", "path": "MEMORY.md", "content": self.render_memory_view()}
                except Exception:
                    return None
            target_path = self.resolve_ref_path(value)  # ValueError for a path that climbs out
            if target_path.is_file():
                kind, mime = attachments.classify(target_path)
                if kind != "text":  # never hand out bytes as text: say what it is and where
                    info = attachments.describe(target_path)
                    content = (f"{kind} file {value}\ntype: {mime}\nsize: {info['size']} bytes\n"
                               f"original name: {info['original_name']}\n"
                               f"description: {info['description'] or '(none)'}\nfile: {target_path}")
                    return {"type": "file", "path": value, "content": content, "project": self.project_id,
                            **info, "disk_path": str(target_path)}
                try:
                    content = target_path.read_text(encoding="utf-8", errors="replace")
                    return {"type": "file", "path": value, "content": content, "project": self.project_id}
                except OSError:
                    return None
        return None

    def _resolve_in_project(self, pid: str, rest: str, allowed: bool,
                            kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not allowed:
            return None
        try:
            other = self if pid == self.project_id else self.for_project(pid)
        except UnknownProjectError:
            return None
        res = other.resolve_ref(rest if kind is None else {"type": kind, "value": rest}, _allow_project_prefix=False)
        if res is not None and res.get("type") != "memory_event" and res.get("path") != "MEMORY.md":
            res["project"] = pid
        return res

    def resolve_ref_path(self, ref: str) -> Path:
        """The file ``refs/<task>/<rest>`` names: ``tasks/<task>/refs/<rest>`` of this project. ValueError
        for a path that climbs out of that directory and for any other relative path."""
        return resolve_task_ref(self._bound(), ref)
