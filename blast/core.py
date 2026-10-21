import collections
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path
from typing import IO, Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import numpy as np

from .embeddings import Embedder, default_embedder
from .projects import (
    PROJECT_ID_RE,
    NoProjectError,
    Project,
    UnknownProjectError,
    default_home,
    list_projects,
    load_project,
    no_project_hint,
)
from .runs import (
    AGENT_FINISHED,
    AGENT_STARTED,
    HOST,
    OUTCOMES,
    RUN_ACTIONS,
    Alive,
    active_runs,
    pair_runs,
    pid_alive,
)

log = logging.getLogger(__name__)

# Provisional LTM thresholds calibrated in benchmarks/ltm_eval.py
DEFAULT_DEDUP_COS_THRESHOLD = 0.72
DEFAULT_DEDUP_LOW_COS_THRESHOLD = 0.55
DEFAULT_DEDUP_JACCARD_THRESHOLD = 0.30
DEFAULT_GATE_COS_THRESHOLD = 0.35
DEFAULT_GATE_IDF_COV_THRESHOLD = 0.40
DEFAULT_HYBRID_IDF_WEIGHT = 0.35


class TaskExistsError(ValueError):
    """register_task() was called with a task_id that is already registered."""


class SupersedeError(ValueError):
    """supersede_event() was called with an invalid or already-retired memory ID."""


class DuplicateMemoryError(ValueError):
    """push_event() found conflicting/duplicate active memories under on_conflict='raise'."""

    def __init__(self, message: str, candidates: Optional[List[Dict[str, Any]]] = None):
        super().__init__(message)
        self.candidates = candidates or []


class TopicExistsError(ValueError):
    """declare_topic() was called with a topic ID that is already declared."""


class TopicClosedError(ValueError):
    """An operation was attempted on a topic that is resolved, abandoned, budget-limited, or halted."""


class TurnOrderError(ValueError):
    """Turn lifecycle invariant was violated (e.g. action when awaiting decision or invalid turn order)."""


class RunConflictError(ValueError):
    """start_run() refused: another agent run is active on the topic, or the role's per-directory limit is reached."""


# A blackboard entry carries one text field, `summary` (Markdown): its first line
# (or first sentence) is the headline shown in bounded reads, the rest elaborates.
# Anything longer than the cap belongs in an attached refs/ file.
SUMMARY_MAX_CHARS = 1500
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")


def _require_summary(summary: Optional[str]) -> str:
    text = (summary or "").strip()
    if not text:
        raise ValueError("summary is required: its first line is the headline, the rest elaborates")
    if len(text) > SUMMARY_MAX_CHARS:
        raise ValueError(
            f"summary is {len(text)} chars (max {SUMMARY_MAX_CHARS}); "
            f"keep the gist here and put the details in an attached refs/ file"
        )
    return text


def entry_text(rec: Dict[str, Any]) -> str:
    """The entry's full text. Records written before `summary` became the only text
    field also carry title/content/finding/reason/conclusion; fold those in so old
    and new records read the same."""
    summary = (rec.get("summary") or "").strip()
    act = rec.get("action")
    if act == "DECIDER_CHECK":  # legacy summary was "Turn N Decider: X. <reason>"
        return (rec.get("reason") or summary).strip()
    if act == "RESOLVE_TOPIC":  # legacy summary was "Topic t_ STATUS: <conclusion>"
        return (rec.get("conclusion") or summary).strip()
    if act == "EXTEND_BUDGET":
        return (rec.get("reason") or summary).strip()
    head = summary or (rec.get("title") or "").strip()
    parts = [head] if head else []
    for key in ("finding", "content"):
        body = (rec.get(key) or "").strip()
        if not body or any(body in p for p in parts):
            continue
        if head and body.startswith(head):
            body = body[len(head):].strip()
        if body:
            parts.append(body)
    return "\n\n".join(parts)


def headline(text: str) -> str:
    """First line of a summary, or its first sentence when it is a single line."""
    text = (text or "").strip()
    first = text.split("\n", 1)[0].strip().lstrip("#").strip()
    m = _SENTENCE_END.search(first)
    return first[: m.end()] if m and "\n" not in text else first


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


_LTM_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from", "if",
    "in", "into", "is", "it", "no", "not", "of", "on", "or", "so", "that", "the",
    "their", "then", "there", "these", "they", "this", "to", "use", "using",
    "was", "when", "with", "without", "must", "should", "can", "will", "via",
    "ensure", "avoid", "valid", "mode", "default", "issue", "issues", "error",
}

_IDENT_RE = re.compile(r"[A-Za-z0-9_]+")
_SUBSPLIT_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")


def code_dual_tokenize(text: str) -> Set[str]:
    """Extract both intact lowercased symbols (e.g. 'sys_gettid', 'rk3588')
    and camelCase/snake_case/alphanumeric sub-tokens ('sys', 'gettid', 'rk', '3588')."""
    tokens: Set[str] = set()
    for match in _IDENT_RE.finditer(text):
        raw = match.group(0)
        low = raw.lower()
        if len(low) >= 2 and low not in _LTM_STOPWORDS:
            tokens.add(low)
        for part in raw.split("_"):
            if not part:
                continue
            for sub in _SUBSPLIT_RE.findall(part):
                s_low = sub.lower()
                if len(s_low) >= 2 and s_low not in _LTM_STOPWORDS:
                    tokens.add(s_low)
    return tokens


def normalize_exact_text(text: str) -> str:
    """Normalize whitespace and lower-case text for exact-duplicate detection."""
    return " ".join(text.strip().lower().split())


def split_clauses(query: str) -> List[str]:
    """Split multi-clause query on [.;\n]+ into trimmed non-empty clauses."""
    clauses = [c.strip() for c in re.split(r"[.;\n]+", query) if c.strip()]
    return clauses or [query.strip()]


def jaccard_sim(a: Set[str], b: Set[str]) -> float:
    """Compute Jaccard similarity between two token sets."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class BlastEngine:
    """One BLAST_HOME. Long-term memory lives at the home root and is shared; the
    blackboard, task queue and refs/ belong to a project (``projects/<id>/``).

    ``project`` binds the engine to a registered project (default ``$BLAST_PROJECT``).
    An unbound engine still serves long-term memory; blackboard and task calls raise
    NoProjectError. ``for_project(id)`` gives a bound engine on the same home."""

    def __init__(
        self,
        root_dir: Optional[str] = None,
        embedder: Optional[Embedder] = None,
        project: Optional[str] = None,
    ):
        self.root = default_home(root_dir)
        self.root.mkdir(parents=True, exist_ok=True)

        self.events_file = self.root / "events.jsonl"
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

    # -- project binding ---------------------------------------------------------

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

    @property
    def blackboard_file(self) -> Path:
        return self._bound().blackboard_file

    @property
    def tasks_file(self) -> Path:
        return self._bound().tasks_file

    @property
    def refs_dir(self) -> Path:
        return self._bound().refs_dir

    def for_project(self, project: str) -> "BlastEngine":
        """A sibling engine bound to another project of this home (same embedder)."""
        return BlastEngine(str(self.root), embedder=self._embedder, project=project)

    def projects(self) -> List[Project]:
        return list_projects(self.root)

    def _learning_source(self, source_id: str) -> str:
        """Topic and task ids are only unique within a project, so the deterministic
        learning id is seeded with the project too. Otherwise two projects resolving a
        topic of the same name would derive the same ids, and the second project's
        learnings would be skipped as already written."""
        return f"{self.project_id}/{source_id}" if self.project_id else source_id

    def _repo_default(self, item: Dict[str, Any]) -> Optional[str]:
        """repo for a learning: its own, else the bound project's primary repo."""
        p = self.project
        return item["repo"] if item.get("repo") is not None else (p.repo if p else None)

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

    def _resolve_vector(
        self,
        record: Dict[str, Any],
        all_floats: Optional[np.ndarray] = None,
    ) -> Optional[np.ndarray]:
        """Resolve float32 vector from sidecar (events.vecs.f32) or inline embedding."""
        vec_offset = record.get("vec_offset")
        vec_dim = record.get("vec_dim")
        if vec_offset is not None and vec_dim is not None:
            if all_floats is not None and len(all_floats) >= vec_offset + vec_dim:
                return all_floats[vec_offset : vec_offset + vec_dim]
            elif self.vecs_file.exists():
                try:
                    with open(self.vecs_file, "rb") as vf:
                        vf.seek(vec_offset * 4)
                        raw = vf.read(vec_dim * 4)
                        if len(raw) == vec_dim * 4:
                            return np.frombuffer(raw, dtype=np.float32)
                except OSError:
                    pass
        inline = record.get("embedding")
        if inline is not None and len(inline) > 0:
            return np.asarray(inline, dtype=np.float32)
        return None

    def _get_fold_cache(self, f: Optional[IO[str]] = None) -> Dict[str, Any]:
        """Return cached folded memories, active vectors, and dual-token sets.
        Keyed on (events_file_size, vecs_file_size)."""
        events_size = self.events_file.stat().st_size if self.events_file.exists() else 0
        vecs_size = self.vecs_file.stat().st_size if self.vecs_file.exists() else 0
        key = (events_size, vecs_size)

        if self._fold_cache is not None and self._fold_cache.get("key") == key:
            return self._fold_cache

        if events_size == 0 and vecs_size == 0:
            cache = {
                "key": (0, 0),
                "memories": {},
                "active_memories": [],
                "active_vectors": {},
                "active_tokens": {},
                "scope_exact_index": {},
                "all_floats": np.empty((0,), dtype=np.float32),
                "token_df": collections.Counter(),
                "corpus_idf": {},
                "max_idf": 1.0,
            }
            self._fold_cache = cache
            return cache

        if f is not None:
            memories = self._load_events(f)
        elif self.events_file.exists():
            with open(self.events_file, "r", encoding="utf-8", errors="replace") as ef:
                fcntl.flock(ef, fcntl.LOCK_SH)
                try:
                    memories = self._load_events(ef)
                finally:
                    fcntl.flock(ef, fcntl.LOCK_UN)
        else:
            memories = {}

        if self.vecs_file.exists() and vecs_size > 0:
            try:
                all_floats = np.fromfile(self.vecs_file, dtype=np.float32)
            except OSError:
                all_floats = np.empty((0,), dtype=np.float32)
        else:
            all_floats = np.empty((0,), dtype=np.float32)

        active_memories: List[Dict[str, Any]] = []
        active_vectors: Dict[str, np.ndarray] = {}
        active_tokens: Dict[str, Set[str]] = {}
        scope_exact_index: Dict[Optional[str], Dict[str, str]] = {}

        for eid, m in memories.items():
            if m.get("status") == "ACTIVE":
                active_memories.append(m)
                vec = self._resolve_vector(m, all_floats)
                if vec is not None:
                    active_vectors[eid] = vec
                full_text = m.get("summary", "")
                if m.get("tags"):
                    full_text += " " + " ".join(m["tags"])
                active_tokens[eid] = code_dual_tokenize(full_text)

                scope = m.get("repo")
                exact_norm = normalize_exact_text(m.get("summary", ""))
                if m.get("embed_model") == self.embedder.model_id:
                    if scope not in scope_exact_index:
                        scope_exact_index[scope] = {}
                    scope_exact_index[scope][exact_norm] = eid

        token_df: collections.Counter[str] = collections.Counter()
        for toks in active_tokens.values():
            for t in toks:
                token_df[t] += 1
        N = len(active_memories)
        corpus_idf: Dict[str, float] = {}
        for t, df in token_df.items():
            corpus_idf[t] = math.log(1.0 + (N - df + 0.5) / (df + 0.5))
        max_idf = max(corpus_idf.values()) if corpus_idf else 1.0

        cache = {
            "key": key,
            "memories": memories,
            "active_memories": active_memories,
            "active_vectors": active_vectors,
            "active_tokens": active_tokens,
            "scope_exact_index": scope_exact_index,
            "all_floats": all_floats,
            "token_df": token_df,
            "corpus_idf": corpus_idf,
            "max_idf": max_idf,
        }
        self._fold_cache = cache
        return cache

    def _update_fold_cache_on_push(
        self,
        entry: Dict[str, Any],
        embedding: np.ndarray,
        pre_events_size: int,
        pre_vecs_size: int,
        post_events_size: int,
        post_vecs_size: int,
    ) -> None:
        """Incrementally update _fold_cache after an in-process push_event.
        R1 & R2: Only update if cache was already loaded AND matches pre-write file sizes.
        Otherwise invalidate so the next read cleanly folds the full log."""
        if self._fold_cache is None and (pre_events_size, pre_vecs_size) == (0, 0):
            self._fold_cache = {
                "key": (0, 0),
                "memories": {},
                "active_memories": [],
                "active_vectors": {},
                "active_tokens": {},
                "scope_exact_index": {},
                "all_floats": np.empty((0,), dtype=np.float32),
                "token_df": collections.Counter(),
                "corpus_idf": {},
                "max_idf": 1.0,
            }

        if self._fold_cache is None or self._fold_cache.get("key") != (pre_events_size, pre_vecs_size):
            self._fold_cache = None
            return

        cache = self._fold_cache
        eid = entry["id"]
        cache["key"] = (post_events_size, post_vecs_size)
        cache["memories"][eid] = entry
        cache["active_memories"].append(entry)
        cache["active_vectors"][eid] = np.asarray(embedding, dtype=np.float32)
        full_text = entry.get("summary", "")
        if entry.get("tags"):
            full_text += " " + " ".join(entry["tags"])
        toks = code_dual_tokenize(full_text)
        cache["active_tokens"][eid] = toks
        for t in toks:
            cache["token_df"][t] += 1
        N = len(cache["active_memories"])
        for t in toks:
            df = cache["token_df"][t]
            cache["corpus_idf"][t] = math.log(1.0 + (N - df + 0.5) / (df + 0.5))
        cache["max_idf"] = max(cache["corpus_idf"].values()) if cache["corpus_idf"] else 1.0

        scope = entry.get("repo")
        norm = normalize_exact_text(entry.get("summary", ""))
        if entry.get("embed_model") == self.embedder.model_id:
            cache["scope_exact_index"].setdefault(scope, {})[norm] = eid

    def _update_fold_cache_on_supersede(
        self,
        old_id: str,
        new_id: Optional[str],
        pre_events_size: int,
        post_events_size: int,
    ) -> None:
        """Incrementally update _fold_cache after an in-process supersede.
        R1 & R2: Only update if cache was already loaded AND matches pre-write events file size.
        Otherwise invalidate."""
        if self._fold_cache is None or self._fold_cache.get("key", (None, None))[0] != pre_events_size:
            self._fold_cache = None
            return
        cache = self._fold_cache
        cache["key"] = (post_events_size, cache["key"][1])
        if old_id in cache["memories"]:
            cache["memories"][old_id]["status"] = "SUPERSEDED" if new_id is not None else "DEPRECATED"
            cache["memories"][old_id]["superseded_by"] = new_id
        cache["active_memories"] = [m for m in cache["active_memories"] if m["id"] != old_id]
        cache["active_vectors"].pop(old_id, None)
        old_toks = cache["active_tokens"].pop(old_id, None)
        if old_toks:
            for t in old_toks:
                cache["token_df"][t] = max(0, cache["token_df"][t] - 1)
        for scope_dict in cache["scope_exact_index"].values():
            keys_to_remove = [k for k, v in scope_dict.items() if v == old_id]
            for k in keys_to_remove:
                del scope_dict[k]

    @staticmethod
    def _new_event_id(existing: Optional[Dict[str, Any]] = None) -> str:
        """Generate a 48-bit random event ID (collision p ~ 1.8e-7 at 10k events)."""
        while True:
            eid = f"e_{uuid.uuid4().hex[:12]}"
            if existing is None or eid not in existing:
                return eid

    @staticmethod
    def _new_entry_id(existing: Optional[Dict[str, Any]] = None) -> str:
        """Generate a 32-bit random blackboard entry ID (b_<8hex>)."""
        while True:
            eid = f"b_{uuid.uuid4().hex[:8]}"
            if existing is None or eid not in existing:
                return eid

    @staticmethod
    def _new_topic_id() -> str:
        """Generate a 32-bit random topic ID (t_<8hex>)."""
        return f"t_{uuid.uuid4().hex[:8]}"

    @staticmethod
    def deterministic_learning_id(
        source_id: str, index: int, resolve_seq: Optional[int] = None
    ) -> str:
        """Deterministic 48-bit ID derived from (source_id, index, [resolve_seq]) for idempotent
        two-file crash recovery (N6)."""
        key = f"{source_id}:r{resolve_seq}:{index}" if resolve_seq is not None else f"{source_id}:{index}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        return f"e_{digest}"

    def push_event(
        self,
        summary: str,
        category: str = "observation",
        author: str = "agent",
        repo: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        task_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        event_id: Optional[str] = None,
        exist_ok: bool = False,
        tags: Optional[List[str]] = None,
        supersedes: Optional[List[str]] = None,
        on_conflict: str = "skip_exact",  # 'skip_exact' (exact text only) | 'ignore' | 'raise'
    ) -> str:
        """
        Record a memory event with explicit metadata and automatic dense embedding.
        Writes float32 bytes to events.vecs.f32 sidecar and JSON record to events.jsonl.
        Normal writes (event_id=None) are O(1) appends under LOCK_EX without folding
        the log unless on_conflict requires checking.
        """
        if on_conflict not in ("skip_exact", "ignore", "raise"):
            raise ValueError(
                f"invalid on_conflict policy: {on_conflict!r} (expected 'skip_exact', 'ignore', or 'raise')"
            )

        # R3: Validate supersedes duplicates immediately before doing any work
        if supersedes:
            if len(set(supersedes)) != len(supersedes):
                raise SupersedeError("duplicate memory IDs in supersedes list")
            if event_id is not None and event_id in supersedes:
                raise SupersedeError("cannot supersede a memory with itself")

        # 1. Compute embedding outside the lock (avoid holding LOCK_EX during neural net inference)
        embedding = self._get_embedding(summary)
        query_vec = np.asarray(embedding, dtype=np.float32)
        vec_bytes = query_vec.tobytes()
        vec_dim = len(query_vec)

        with open(self.events_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0, 2)
                pre_events_size = f.tell()

                # 2. L5: If on_conflict == 'raise', check similar memories under LOCK_EX
                if on_conflict == "raise":
                    candidates = self.find_similar_memories(
                        summary,
                        repo=repo,
                        tags=tags,
                        query_vec=query_vec,
                        f=f,
                    )
                    if candidates:
                        raise DuplicateMemoryError(
                            f"Found {len(candidates)} conflicting active memory/memories in repo {repo!r}",
                            candidates=candidates,
                        )

                # 3. Deterministic event_id check or skip_exact check
                if event_id is not None:
                    memories = self._load_events(f)
                    if event_id in memories:
                        if exist_ok:
                            self._last_event_created = False
                            return event_id
                        raise ValueError(f"event {event_id!r} already exists")
                    eid = event_id
                else:
                    if pre_events_size > 0 and on_conflict == "skip_exact":
                        cache = self._get_fold_cache(f)
                        scope_idx = cache["scope_exact_index"].get(repo, {})
                        norm = normalize_exact_text(summary)
                        if norm in scope_idx:
                            existing_id = scope_idx[norm]
                            # L3: Apply supersedes against existing_id if specified
                            if supersedes:
                                memories = self._load_events(f)
                                for old_id in supersedes:
                                    if old_id == existing_id:
                                        raise SupersedeError("cannot supersede a memory with itself")
                                    old_rec = memories.get(old_id)
                                    if old_rec is None:
                                        raise SupersedeError(f"unknown memory {old_id!r}")
                                    if old_rec.get("type") != "MEMORY":
                                        raise SupersedeError(f"cannot supersede non-MEMORY event {old_id!r}")
                                    if old_rec.get("status") != "ACTIVE":
                                        raise SupersedeError(f"memory {old_id!r} is already {old_rec.get('status')}")
                                for old_id in supersedes:
                                    self._supersede_locked(
                                        f, old_id, new_id=existing_id, reason=f"Superseded by existing {existing_id}", author=author
                                    )
                            self._last_event_created = False
                            return existing_id
                    eid = self._new_event_id()

                # 4. L2 / R3: Validate all supersedes targets BEFORE writing anything
                if supersedes:
                    memories = self._load_events(f)
                    for old_id in supersedes:
                        if old_id == eid:
                            raise SupersedeError("cannot supersede a memory with itself")
                        old_rec = memories.get(old_id)
                        if old_rec is None:
                            raise SupersedeError(f"unknown memory {old_id!r}")
                        if old_rec.get("type") != "MEMORY":
                            raise SupersedeError(f"cannot supersede non-MEMORY event {old_id!r}")
                        if old_rec.get("status") != "ACTIVE":
                            raise SupersedeError(f"memory {old_id!r} is already {old_rec.get('status')}")

                # 5. L1: Sidecar write with 4-byte float boundary truncation/alignment
                with open(self.vecs_file, "a+b") as vf:
                    vf.seek(0, 2)
                    pre_vecs_size = vf.tell()
                    misaligned = pre_vecs_size % 4
                    if misaligned:
                        vf.truncate(pre_vecs_size - misaligned)
                        pre_vecs_size -= misaligned
                    vec_offset = pre_vecs_size // 4
                    vf.write(vec_bytes)
                    vf.flush()
                    post_vecs_size = vf.tell()

                # 6. Append JSON record to events.jsonl
                entry = {
                    "id": eid,
                    "type": "MEMORY",
                    "timestamp": time.time(),
                    "author": author,
                    "repo": repo,
                    "project_id": project_id,
                    "session_id": session_id,
                    "task_id": task_id,
                    "category": category,
                    "summary": summary,
                    "tags": tags or [],
                    "payload": payload or {},
                    "embed_model": self.embedder.model_id,
                    "vec_offset": vec_offset,
                    "vec_dim": vec_dim,
                }
                self._write_locked(f, entry)
                post_events_size = f.tell()

                # 7. Apply supersedes
                if supersedes:
                    for old_id in supersedes:
                        self._supersede_locked(
                            f, old_id, new_id=eid, reason=f"Superseded by {eid}", author=author
                        )
                    # Cache invalidation on supersedes
                    self._fold_cache = None
                else:
                    # 8. L4 / R1 / R2: Incremental cache update (validating pre-write sizes)
                    self._update_fold_cache_on_push(
                        entry,
                        query_vec,
                        pre_events_size,
                        pre_vecs_size,
                        post_events_size,
                        post_vecs_size,
                    )
                self._last_event_created = True
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def _supersede_locked(
        self,
        f: IO[str],
        old_id: str,
        new_id: Optional[str] = None,
        reason: str = "",
        author: str = "agent",
    ) -> str:
        """Append a validated SUPERSEDE record while holding LOCK_EX on f."""
        f.seek(0, 2)
        pre_events_size = f.tell()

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
        post_events_size = f.tell()
        self._update_fold_cache_on_supersede(old_id, new_id, pre_events_size, post_events_size)
        return sid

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
                return self._supersede_locked(
                    f, old_id, new_id=new_id, reason=reason, author=author
                )
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def find_similar_memories(
        self,
        text: str,
        repo: Optional[str] = None,
        tags: Optional[List[str]] = None,
        query_vec: Optional[np.ndarray] = None,
        f: Optional[IO[str]] = None,
        cos_threshold: float = DEFAULT_DEDUP_COS_THRESHOLD,
        low_cos_threshold: float = DEFAULT_DEDUP_LOW_COS_THRESHOLD,
        jaccard_threshold: float = DEFAULT_DEDUP_JACCARD_THRESHOLD,
    ) -> List[Dict[str, Any]]:
        """
        Write-time dedup check: return active memories in repo scope
        meeting provisional rule cos >= cos_threshold or (cos >= low_cos_threshold and jaccard >= jaccard_threshold).
        """
        if not self.events_file.exists() or self.events_file.stat().st_size == 0:
            return []

        cache = self._get_fold_cache(f)
        scope_mems = [
            m for m in cache["active_memories"]
            if m.get("repo") == repo
        ]
        if not scope_mems:
            return []

        if query_vec is None:
            query_vec = np.asarray(self._get_embedding(text), dtype=np.float32)
        model_id = self.embedder.model_id
        q_text = text + (" " + " ".join(tags) if tags else "")
        q_toks = code_dual_tokenize(q_text)

        candidates = []
        for m in scope_mems:
            mid = m["id"]
            m_vec = cache["active_vectors"].get(mid)
            if m_vec is None or m.get("embed_model") != model_id or m_vec.shape != query_vec.shape:
                continue

            cos = float(np.dot(query_vec, m_vec))
            m_toks = cache["active_tokens"].get(mid) or set()
            jacc = jaccard_sim(q_toks, m_toks)

            if cos >= cos_threshold or (cos >= low_cos_threshold and jacc >= jaccard_threshold):
                candidates.append({
                    "id": mid,
                    "summary": m["summary"],
                    "category": m.get("category", "observation"),
                    "repo": m.get("repo"),
                    "tags": m.get("tags", []),
                    "similarity": round(cos, 4),
                    "cos": round(cos, 4),
                    "jaccard": round(jacc, 4),
                    "author": m.get("author"),
                    "status": m.get("status", "ACTIVE"),
                    "payload": m.get("payload", {}),
                })

        candidates.sort(key=lambda x: x["similarity"], reverse=True)
        return candidates

    @staticmethod
    def _repo_matches(rec_repo: Optional[str], filter_repo: Any) -> bool:
        if filter_repo is None:
            return True
        if isinstance(filter_repo, str):
            return rec_repo == filter_repo if filter_repo else True
        repos = [r for r in filter_repo if r]
        return True if not repos else (rec_repo in repos)

    def query_events(
        self,
        query_text: str,
        top_k: int = 5,
        filter_repo: Any = None,
        filter_task_id: Optional[str] = None,
        filter_category: Optional[str] = None,
        active_only: bool = True,
        gate: bool = True,
        gate_cos_threshold: float = DEFAULT_GATE_COS_THRESHOLD,
        gate_idf_cov_threshold: float = DEFAULT_GATE_IDF_COV_THRESHOLD,
        hybrid_idf_weight: float = DEFAULT_HYBRID_IDF_WEIGHT,
    ) -> List[Dict[str, Any]]:
        """
        Multi-clause, code-aware IDF hybrid retrieval:
        1. Metadata and lifecycle status filtering.
        2. Clause decomposition on [.;\n]+ with batch embedding and cosine max-pooling.
        3. Code-aware dual tokenization (intact symbols + sub-tokens) and BM25 IDF coverage.
        4. Provisional disjunctive gate (cos_max >= gate_cos_threshold or idf_cov_max >= gate_idf_cov_threshold).
        5. Score ranking: score = cos_max + hybrid_idf_weight * idf_cov_max.
        """
        # Multi-clause decomposition and embedder validation
        clauses = split_clauses(query_text)
        q_vecs = self.embedder.encode(clauses)
        if isinstance(q_vecs, list):
            q_vecs = np.asarray(q_vecs, dtype=np.float32)
        norms = np.linalg.norm(q_vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        q_vecs = q_vecs / norms

        if not self.events_file.exists() or self.events_file.stat().st_size == 0:
            return []

        cache = self._get_fold_cache()
        pool = cache["active_memories"] if active_only else list(cache["memories"].values())

        model_id = self.embedder.model_id
        candidates: List[Dict[str, Any]] = []
        cand_vecs: List[np.ndarray] = []
        cand_tokens: List[Set[str]] = []
        skipped_model = 0

        for record in pool:
            if active_only and record.get("status", "ACTIVE") != "ACTIVE":
                continue

            # Metadata filters
            if not self._repo_matches(record.get("repo"), filter_repo):
                continue
            if filter_task_id and record.get("task_id") != filter_task_id:
                continue
            if filter_category and record.get("category") != filter_category:
                continue

            rid = record["id"]
            doc_vec = cache["active_vectors"].get(rid) if active_only else self._resolve_vector(record, cache["all_floats"])
            if doc_vec is None or record.get("embed_model") != model_id:
                skipped_model += 1
                continue

            dtoks = cache["active_tokens"].get(rid)
            if dtoks is None:
                dtext = record.get("summary", "")
                if record.get("tags"):
                    dtext += " " + " ".join(record["tags"])
                dtoks = code_dual_tokenize(dtext)

            candidates.append(record)
            cand_vecs.append(doc_vec)
            cand_tokens.append(dtoks)

        if skipped_model:
            log.warning(
                "skipped %d event(s) not embedded with %s", skipped_model, model_id
            )

        if not candidates:
            return []

        cand_mat = np.stack(cand_vecs, axis=0)  # shape: (N_cand, dim)
        if q_vecs.shape[1] != cand_mat.shape[1]:
            log.warning("query dimension mismatch with candidates")
            return []

        # Cosine max-pooling across clauses: shape (len(clauses), N_cand) -> max across axis 0
        cos_matrix = q_vecs @ cand_mat.T
        cos_max = np.max(cos_matrix, axis=0)  # shape: (N_cand,)

        # Corpus-level BM25 IDF coverage (L6 fix: IDF is computed over the entire active corpus, not filtered pool)
        idf_map = cache.get("corpus_idf") or {}
        max_idf = cache.get("max_idf", 1.0)

        # Max IDF coverage across clauses for each candidate
        n_act = len(candidates)
        idf_cov_max = np.zeros(n_act, dtype=np.float32)
        for cl in clauses:
            ct = code_dual_tokenize(cl)
            dn = sum(idf_map.get(t, max_idf) for t in ct) or 1.0
            for idx, dt in enumerate(cand_tokens):
                ov = ct & dt
                if ov:
                    v = sum(idf_map.get(t, max_idf) for t in ov) / dn
                    if v > idf_cov_max[idx]:
                        idf_cov_max[idx] = v

        results = []
        for idx, rec in enumerate(candidates):
            c_max = float(cos_max[idx])
            i_max = float(idf_cov_max[idx])

            # Provisional disjunctive gate
            if gate and not (c_max >= gate_cos_threshold or i_max >= gate_idf_cov_threshold):
                continue

            score = c_max + hybrid_idf_weight * i_max

            results.append({
                "similarity": round(c_max, 4),  # cosine similarity in [-1, 1] (N-a fix)
                "score": round(score, 4),        # hybrid score
                "cos_sim": round(c_max, 4),
                "idf_cov": round(i_max, 4),
                "id": rec["id"],
                "summary": rec["summary"],
                "category": rec.get("category", "observation"),
                "status": rec.get("status", "ACTIVE"),
                "tags": rec.get("tags", []),
                "metadata": {
                    "repo": rec.get("repo"),
                    "task_id": rec.get("task_id"),
                    "author": rec.get("author"),
                },
                "payload": rec.get("payload", {}),
            })

        results.sort(key=lambda x: x["score"], reverse=True)
        return results[:top_k]

    def render_memory_view(self, force: bool = False) -> str:
        """
        Lazily fold active memories from events.jsonl and atomically write MEMORY.md
        when events.jsonl is newer than MEMORY.md (or when force=True).
        Deterministically rendered, grouped by repo scope and category.
        """
        if not force and self.memory_md_file.exists():
            if not self.events_file.exists():
                return self.memory_md_file.read_text(encoding="utf-8")
            if self.memory_md_file.stat().st_mtime_ns >= self.events_file.stat().st_mtime_ns:
                return self.memory_md_file.read_text(encoding="utf-8")

        cache = self._get_fold_cache()
        active = cache["active_memories"]

        lines = [
            "# BLAST Active Long-Term Memory (MEMORY.md)",
            "",
            "Auto-generated deterministic view of active memories from `events.jsonl`.",
            f"Total active memories: {len(active)}",
            "",
        ]

        if not active:
            lines.extend([
                "*(No active memories recorded)*",
                "",
            ])
        else:
            grouped: Dict[Optional[str], Dict[str, List[Dict[str, Any]]]] = {}
            for m in active:
                repo = m.get("repo")
                cat = m.get("category") or "general"
                grouped.setdefault(repo, {}).setdefault(cat, []).append(m)

            sorted_repos = sorted(
                grouped.keys(),
                key=lambda r: r or "",
            )

            for repo in sorted_repos:
                repo_str = repo if repo is not None else "(none)"
                lines.append(f"## Scope: `{repo_str}`")
                lines.append("")

                cats = grouped[repo]
                for cat in sorted(cats.keys()):
                    lines.append(f"### `{cat}`")
                    mems = sorted(cats[cat], key=lambda x: x["id"])
                    for m in mems:
                        tags_str = f" (tags: {', '.join(sorted(m['tags']))})" if m.get("tags") else ""
                        lines.append(f"- `[{m['id']}]` {m['summary']}{tags_str}")
                    lines.append("")

        content = "\n".join(lines).rstrip() + "\n"

        tmp_file = self.root / f".MEMORY.md.tmp.{uuid.uuid4().hex}"
        try:
            tmp_file.write_text(content, encoding="utf-8")
            os.replace(tmp_file, self.memory_md_file)
        finally:
            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass

        return content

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
                lid = self.deterministic_learning_id(self._learning_source(task_id), idx)
                rp = self._repo_default(item)
                res_id = self.push_event(
                    summary=item["summary"],
                    category=item.get("category", "observation"),
                    author=worker_id,
                    repo=rp,
                    project_id=self.project_id,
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
                                finally:
                                    fcntl.flock(ef, fcntl.LOCK_UN)
                        self._fold_cache = None
                    return False

                out = dict(output)
                if learning_ids:
                    out["learning_ids"] = learning_ids

                done = {
                    **target,
                    "status": "COMPLETED",
                    "output": out,
                    "timestamp": now,
                }
                self._write_locked(f, done)
                return True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # =========================================================================
    # BLACKBOARD SUBSYSTEM (Working Memory, Turn Loop & Bounded Deliberation)
    # =========================================================================

    def _load_blackboard(self, f: IO[str]) -> Dict[str, Any]:
        """Replay blackboard.jsonl into derived topic, idea, and entry states.
        Caller holds the lock on f."""
        f.seek(0)
        topics: Dict[str, Dict[str, Any]] = {}
        entries_by_id: Dict[str, Dict[str, Any]] = {}
        ideas: Dict[str, Dict[str, Any]] = {}

        for rec in _iter_records(f, self.blackboard_file):
            eid = rec.get("entry_id")
            if eid:
                entries_by_id[eid] = rec

            tid = rec.get("topic")
            if not tid:
                continue

            action = rec.get("action")
            if action == "DECLARE_TOPIC":
                if tid not in topics:
                    budget = rec.get("budget_max_turns", 3)
                    topics[tid] = {
                        "topic": tid,
                        "declare_entry_id": eid,
                        "title": rec.get("title", tid),
                        "target": rec.get("target", ""),
                        "constraints": list(rec.get("constraints") or []),
                        "status": rec.get("status", "EXPLORING"),
                        "budget_max_turns": budget,
                        "current_turn": 0,
                        "turns_used": 0,
                        "turns_map": {},
                        "awaiting_decider": False,
                        "halted_by_decider": False,
                        "last_decider_check": None,
                        "latest_compact": None,
                        "chosen_idea_id": None,
                        "conclusion": None,
                        "learning_ids": [],
                        "entries": [],
                        "resolve_count": 0,
                    }
                else:
                    if "budget_max_turns" in rec:
                        topics[tid]["budget_max_turns"] = rec["budget_max_turns"]
                    topics[tid]["status"] = "EXPLORING"
                    topics[tid]["halted_by_decider"] = False

            t = topics.get(tid)
            if t is None:
                continue

            t["entries"].append(rec)
            raw_turn = rec.get("turn")
            if isinstance(raw_turn, int) and raw_turn > 0:
                t["turns_map"].setdefault(raw_turn, []).append(rec)

            if action == "PROPOSE":
                act_turn = raw_turn if isinstance(raw_turn, int) and raw_turn > 0 else (t["current_turn"] + 1)
                t["current_turn"] = max(t["current_turn"], act_turn)
                t["awaiting_decider"] = True
                if eid:
                    ideas[eid] = {
                        **rec,
                        "status": rec.get("status", "PROPOSED"),
                        "topic": tid,
                    }
            elif action == "SPIKE_RESULT":
                act_turn = raw_turn if isinstance(raw_turn, int) and raw_turn > 0 else (t["current_turn"] + 1)
                t["current_turn"] = max(t["current_turn"], act_turn)
                t["awaiting_decider"] = True
            elif action == "CRITIQUE":
                act_turn = raw_turn if isinstance(raw_turn, int) and raw_turn > 0 else (t["current_turn"] + 1)
                t["current_turn"] = max(t["current_turn"], act_turn)
                t["awaiting_decider"] = True
            elif action == "DECIDER_CHECK":
                t["last_decider_check"] = rec
                t["awaiting_decider"] = False
                verdict = str(rec.get("verdict", "CONTINUE")).upper()
                if verdict == "STOP":
                    t["halted_by_decider"] = True
                else:
                    t["halted_by_decider"] = False
            elif action == "COMPACT_SUMMARY":
                t["latest_compact"] = rec
            elif action == "EXTEND_BUDGET":
                add = rec.get("additional_turns", 1)
                t["budget_max_turns"] += add
                t["status"] = "EXPLORING"
                t["halted_by_decider"] = False
                t["conclusion"] = None
                t["chosen_idea_id"] = None
                t["learning_ids"] = []
            elif action == "RESOLVE_TOPIC":
                t["status"] = str(rec.get("status", "RESOLVED")).upper()
                t["conclusion"] = entry_text(rec)
                t["chosen_idea_id"] = rec.get("chosen_idea_id")
                t["learning_ids"] = list(rec.get("learning_ids") or [])
                t["awaiting_decider"] = False
                t["halted_by_decider"] = True
                t["resolve_count"] = t.get("resolve_count", 0) + 1

        for t in topics.values():
            action_turns = set()
            for rec in t["entries"]:
                rn = rec.get("turn")
                if isinstance(rn, int) and rn > 0 and rec.get("action") in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
                    action_turns.add(rn)
            t["turns_used"] = len(action_turns)
            t["budget_remaining"] = max(0, t["budget_max_turns"] - t["turns_used"])

        return {
            "topics": topics,
            "entries": entries_by_id,
            "ideas": ideas,
        }

    @staticmethod
    def _compute_stagnant_turns(entries: List[Dict[str, Any]]) -> int:
        """Count trailing consecutive turns that produced neither fresh spike findings/data
        nor distinct proposals (G1 stagnation rule)."""
        turn_actions: Dict[int, List[Dict[str, Any]]] = {}
        for r in entries:
            t_num = r.get("turn")
            act = r.get("action")
            if t_num and isinstance(t_num, int) and act in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
                turn_actions.setdefault(t_num, []).append(r)

        if not turn_actions:
            return 0

        sorted_turns = sorted(turn_actions.keys())
        seen_proposals: Set[str] = set()
        seen_spikes: Set[str] = set()
        turn_productive: Dict[int, bool] = {}

        for tn in sorted_turns:
            is_prod = False
            for r in turn_actions[tn]:
                act = r.get("action")
                if act == "PROPOSE":
                    txt = " ".join(entry_text(r).lower().split())
                    if txt and txt not in seen_proposals:
                        seen_proposals.add(txt)
                        is_prod = True
                elif act == "SPIKE_RESULT":
                    txt = " ".join(entry_text(r).lower().split())
                    data_str = json.dumps(r.get("data") or {}, sort_keys=True)
                    key = f"{txt}|{data_str}"
                    if key != "|{}" and key not in seen_spikes:
                        seen_spikes.add(key)
                        is_prod = True
            turn_productive[tn] = is_prod

        stagnant_count = 0
        for tn in reversed(sorted_turns):
            if not turn_productive[tn]:
                stagnant_count += 1
            else:
                break
        return stagnant_count

    def declare_topic(
        self,
        topic: str,
        title: str,
        target: str = "",
        constraints: Optional[List[str]] = None,
        budget_max_turns: int = 3,
        author: str = "agent",
        summary: Optional[str] = None,
        refs: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        exist_ok: bool = False,
    ) -> str:
        """Initialize an exploration topic. Topic declaration is a bookend and does
        not consume a numbered turn. Rejects duplicates unless exist_ok=True (R4)."""
        if not topic or not isinstance(topic, str):
            raise ValueError("topic must be a non-empty string")
        if isinstance(budget_max_turns, bool) or not isinstance(budget_max_turns, int) or budget_max_turns < 1:
            raise ValueError("budget_max_turns must be an integer >= 1")

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                if topic in state["topics"]:
                    if exist_ok:
                        return state["topics"][topic]["declare_entry_id"] or ""
                    raise TopicExistsError(f"topic {topic!r} is already declared")

                eid = self._new_entry_id(state["entries"])
                entry = {
                    "entry_id": eid,
                    "topic": topic,
                    "action": "DECLARE_TOPIC",
                    "author": author,
                    "title": title,
                    "target": target,
                    "constraints": list(constraints or []),
                    "status": "EXPLORING",
                    "budget_max_turns": budget_max_turns,
                    "summary": summary or f"Declare topic: {title}",
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                if metadata:
                    entry["metadata"] = metadata
                self._write_locked(f, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def record_turn(
        self,
        topic: str,
        action: str,  # 'PROPOSE' | 'SPIKE_RESULT' | 'CRITIQUE'
        summary: str = "",
        *,
        idea_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        critique_type: Optional[str] = None,
        confidence: Optional[float] = None,
        confidence_delta: Optional[float] = None,
        turn: Optional[int] = None,
        refs: Optional[List[str]] = None,
        data: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        author: str = "agent",
        entry_id: Optional[str] = None,
    ) -> str:
        """Append exactly one agent contribution for the current turn (PROPOSE,
        SPIKE_RESULT, or CRITIQUE). Enforces 1-action per turn gating (TurnOrderError)."""
        act = action.upper()
        if act not in ("PROPOSE", "SPIKE_RESULT", "CRITIQUE"):
            raise ValueError(f"action must be one of ('PROPOSE', 'SPIKE_RESULT', 'CRITIQUE'), got {action!r}")
        summary = _require_summary(summary)

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                if topic not in state["topics"]:
                    raise ValueError(f"unknown topic {topic!r}")
                t = state["topics"][topic]

                if t["status"] != "EXPLORING" or t["halted_by_decider"]:
                    raise TopicClosedError(f"topic {topic!r} is closed ({t['status']})")

                if t["awaiting_decider"]:
                    raise TurnOrderError(
                        f"turn {t['current_turn']} on topic {topic!r} has already recorded an action "
                        f"and is awaiting decide_turn()"
                    )

                next_turn = t["current_turn"] + 1
                if next_turn > t["budget_max_turns"]:
                    raise TopicClosedError(
                        f"turn budget exhausted for topic {topic!r} ({t['turns_used']}/{t['budget_max_turns']} turns used)"
                    )
                if turn is not None and turn != next_turn:
                    raise TurnOrderError(f"expected turn {next_turn}, got {turn}")

                eid = entry_id or self._new_entry_id(state["entries"])
                entry: Dict[str, Any] = {
                    "entry_id": eid,
                    "topic": topic,
                    "action": act,
                    "author": author,
                    "turn": next_turn,
                    "summary": summary,
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }

                if act == "PROPOSE":
                    entry["parent_id"] = parent_id
                    entry["status"] = "PROPOSED"
                    if confidence is not None:
                        entry["confidence"] = confidence
                    if metadata:
                        entry["metadata"] = metadata
                elif act == "SPIKE_RESULT":
                    if idea_id:
                        entry["idea_id"] = idea_id
                    if data:
                        entry["data"] = data
                    if confidence is not None:
                        entry["confidence"] = confidence
                    if confidence_delta is not None:
                        entry["confidence_delta"] = confidence_delta
                elif act == "CRITIQUE":
                    if idea_id:
                        entry["idea_id"] = idea_id
                    entry["critique_type"] = critique_type or "CRITIQUE"
                    if confidence_delta is not None:
                        entry["confidence_delta"] = confidence_delta
                    if data:
                        entry["data"] = data

                self._write_locked(f, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @classmethod
    def _evaluate_stop_rules(
        cls,
        topic_state: Dict[str, Any],
        max_stagnant_turns: Optional[int] = 2,
        target_answered: bool = False,
    ) -> Dict[str, Any]:
        """Evaluate the mechanical hard stops shared by preview and decision paths."""
        current_turn = topic_state["current_turn"]
        turns_used = topic_state["turns_used"]
        budget_max = topic_state["budget_max_turns"]
        rem = topic_state["budget_remaining"]
        if target_answered:
            return {
                "should_stop": True,
                "verdict": "STOP",
                "rule": "TARGET_ANSWERED",
                "reason": "Target problem answered and all constraints satisfied.",
                "recommended_status": "RESOLVED",
                "turn": current_turn,
                "turns_used": turns_used,
                "budget_remaining": rem,
            }
        if turns_used >= budget_max:
            return {
                "should_stop": True,
                "verdict": "STOP",
                "rule": "BUDGET_EXHAUSTED",
                "reason": f"Turn budget exhausted ({turns_used}/{budget_max} turns used).",
                "recommended_status": "BUDGET_LIMITED",
                "turn": current_turn,
                "turns_used": turns_used,
                "budget_remaining": 0,
            }
        stagnant_turns = cls._compute_stagnant_turns(topic_state["entries"])
        if (
            max_stagnant_turns is not None
            and max_stagnant_turns > 0
            and stagnant_turns >= max_stagnant_turns
        ):
            return {
                "should_stop": True,
                "verdict": "STOP",
                "rule": "STAGNATION",
                "reason": f"Stagnation guard: no new findings or distinct proposals in the last {stagnant_turns} turns.",
                "recommended_status": "BUDGET_LIMITED",
                "turn": current_turn,
                "turns_used": turns_used,
                "stagnant_turns": stagnant_turns,
                "budget_remaining": rem,
            }

        return {
            "should_stop": False,
            "verdict": "CONTINUE",
            "rule": None,
            "reason": f"Budget allows exploration ({rem} turn(s) remaining).",
            "recommended_status": "EXPLORING",
            "turn": current_turn,
            "turns_used": turns_used,
            "stagnant_turns": stagnant_turns,
            "budget_remaining": rem,
            "decider_prompt_hint": (
                f"Default to STOP unless there is a specific, high-uncertainty empirical "
                f"unknown that can be resolved within the remaining {rem} turns."
            ),
        }

    def check_turn_stop_rules(
        self,
        topic: str,
        max_stagnant_turns: int = 2,
        target_answered: bool = False,
    ) -> Dict[str, Any]:
        """Preview the mechanical hard stops used when deciding a turn."""
        with open(self.blackboard_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                state = self._load_blackboard(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

        if topic not in state["topics"]:
            raise ValueError(f"unknown topic {topic!r}")
        return self._evaluate_stop_rules(
            state["topics"][topic],
            max_stagnant_turns=max_stagnant_turns,
            target_answered=target_answered,
        )

    def decide_turn(
        self,
        topic: str,
        verdict: str,  # 'CONTINUE' | 'STOP'
        summary: str,
        turn: Optional[int] = None,
        budget_remaining: Optional[int] = None,
        refs: Optional[List[str]] = None,
        author: str = "decider",
        target_answered: bool = False,
        max_stagnant_turns: int = 2,
        entry_id: Optional[str] = None,
    ) -> str:
        """Append DECIDER_CHECK entry concluding turn t. Mechanical hard stops run
        before judgment; forces STOP if budget is exhausted, stagnation triggered, or
        target answered (G1)."""
        ver = verdict.upper()
        if ver not in ("CONTINUE", "STOP"):
            raise ValueError(f"verdict must be 'CONTINUE' or 'STOP', got {verdict!r}")
        summary = _require_summary(summary)

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                if topic not in state["topics"]:
                    raise ValueError(f"unknown topic {topic!r}")
                t = state["topics"][topic]

                if t["status"] != "EXPLORING" or t["halted_by_decider"]:
                    raise TopicClosedError(f"topic {topic!r} is closed ({t['status']})")

                if not t["awaiting_decider"]:
                    raise TurnOrderError(
                        f"no pending action awaiting decision on turn {t['current_turn']} for topic {topic!r}"
                    )
                if turn is not None and turn != t["current_turn"]:
                    raise TurnOrderError(f"expected decision for turn {t['current_turn']}, got {turn}")

                cur_turn = t["current_turn"]
                effective_verdict = ver
                effective_summary = summary

                stop_rules = self._evaluate_stop_rules(
                    t,
                    max_stagnant_turns=max_stagnant_turns,
                    target_answered=target_answered,
                )
                if stop_rules["should_stop"]:
                    effective_verdict = "STOP"
                    effective_summary = f"[Mechanical Stop: {stop_rules['rule']}] {summary}"

                rem = (
                    budget_remaining
                    if budget_remaining is not None
                    else max(0, t["budget_max_turns"] - t["turns_used"])
                )
                rem = max(0, min(rem, t["budget_max_turns"] - t["turns_used"]))
                if effective_verdict == "STOP":
                    rem = min(rem, t["budget_max_turns"] - t["turns_used"])

                eid = entry_id or self._new_entry_id(state["entries"])
                entry = {
                    "entry_id": eid,
                    "topic": topic,
                    "action": "DECIDER_CHECK",
                    "author": author,
                    "verdict": effective_verdict,
                    "turn": cur_turn,
                    "budget_remaining": rem,
                    "summary": effective_summary,
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                self._write_locked(f, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def extend_topic_budget(
        self,
        topic: str,
        additional_turns: int = 1,
        summary: str = "",
        author: str = "decider",
        refs: Optional[List[str]] = None,
    ) -> str:
        """Append EXTEND_BUDGET record reopening deliberation or adding turns (R4 governance).
        Only 'decider' or 'human' can extend budget."""
        if author not in ("decider", "human"):
            raise PermissionError(f"only 'decider' or 'human' may extend topic budget, got {author!r}")
        if isinstance(additional_turns, bool) or not isinstance(additional_turns, int) or additional_turns < 1:
            raise ValueError("additional_turns must be an integer >= 1")

        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                if topic not in state["topics"]:
                    raise ValueError(f"unknown topic {topic!r}")

                eid = self._new_entry_id(state["entries"])
                entry = {
                    "entry_id": eid,
                    "topic": topic,
                    "action": "EXTEND_BUDGET",
                    "author": author,
                    "additional_turns": additional_turns,
                    "summary": (summary or "").strip() or f"Budget extended by {additional_turns} turn(s)",
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                self._write_locked(f, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def compact_topic(
        self,
        topic: str,
        summary: str,
        supersedes_refs: List[str],
        turn: Optional[int] = None,
        author: str = "agent",
        refs: Optional[List[str]] = None,
    ) -> str:
        """Append COMPACT_SUMMARY entry collapsing earlier turns into a bounded checkpoint (G4)."""
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                if topic not in state["topics"]:
                    raise ValueError(f"unknown topic {topic!r}")
                t = state["topics"][topic]

                c_turn = turn if turn is not None else max(1, t["current_turn"])
                eid = self._new_entry_id(state["entries"])
                entry = {
                    "entry_id": eid,
                    "topic": topic,
                    "action": "COMPACT_SUMMARY",
                    "author": author,
                    "summary": summary,
                    "supersedes_refs": list(supersedes_refs),
                    "turn": c_turn,
                    "refs": list(refs or []),
                    "timestamp": time.time(),
                }
                self._write_locked(f, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def resolve_topic(
        self,
        topic: str,
        summary: str,
        chosen_idea_id: Optional[str] = None,
        status: str = "RESOLVED",  # 'RESOLVED' | 'ABANDONED' | 'BUDGET_LIMITED'
        turn: Optional[int] = None,
        learnings: Optional[List[Dict[str, Any]]] = None,
        refs: Optional[List[str]] = None,
        author: str = "decider",
        entry_id: Optional[str] = None,
    ) -> str:
        """Resolve topic deliberation with 2-phase consolidation: Phase 1 pushes
        distilled learnings into events.jsonl using deterministic learning IDs for
        idempotent crash recovery; Phase 2 appends RESOLVE_TOPIC referencing learning IDs."""
        st = status.upper()
        if st not in ("RESOLVED", "ABANDONED", "BUDGET_LIMITED"):
            raise ValueError(f"status must be one of ('RESOLVED', 'ABANDONED', 'BUDGET_LIMITED'), got {status!r}")
        summary = _require_summary(summary)

        # Pre-validate topic existence and status under LOCK_SH before Phase 1 to prevent orphan memories (BB1)
        with open(self.blackboard_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                pre_state = self._load_blackboard(f)
                if topic not in pre_state["topics"]:
                    raise ValueError(f"unknown topic {topic!r}")
                pre_t = pre_state["topics"][topic]
                if pre_t["status"] in ("RESOLVED", "ABANDONED", "BUDGET_LIMITED"):
                    raise TopicClosedError(f"topic {topic!r} is already {pre_t['status']}")
                resolve_seq = pre_t.get("resolve_count", 0)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

        # Phase 1: Distilled learnings consolidation into events.jsonl
        learning_ids: List[str] = []
        if learnings:
            for idx, item in enumerate(learnings):
                lid = self.deterministic_learning_id(self._learning_source(topic), idx, resolve_seq=resolve_seq)
                s = item.get("summary") or item.get("text") or str(item)
                cat = item.get("category", "observation")
                auth = item.get("author", author)
                rp = self._repo_default(item)
                pl = item.get("payload")
                self.push_event(
                    summary=s,
                    category=cat,
                    author=auth,
                    repo=rp,
                    project_id=self.project_id,
                    task_id=topic,
                    payload=pl,
                    event_id=lid,
                    exist_ok=True,
                    tags=item.get("tags"),
                )
                learning_ids.append(lid)

        # Phase 2: Append RESOLVE_TOPIC to blackboard.jsonl
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                if topic not in state["topics"]:
                    raise ValueError(f"unknown topic {topic!r}")
                t = state["topics"][topic]
                if t["status"] in ("RESOLVED", "ABANDONED", "BUDGET_LIMITED"):
                    raise TopicClosedError(f"topic {topic!r} is already {t['status']}")

                all_refs = list(refs or [])
                for lid in learning_ids:
                    if lid not in all_refs:
                        all_refs.append(lid)

                eid = entry_id or self._new_entry_id(state["entries"])
                entry = {
                    "entry_id": eid,
                    "topic": topic,
                    "action": "RESOLVE_TOPIC",
                    "author": author,
                    "status": st,
                    "chosen_idea_id": chosen_idea_id,
                    "summary": summary,
                    "refs": all_refs,
                    "learning_ids": learning_ids,
                    "timestamp": time.time(),
                }
                if turn is not None:
                    entry["turn"] = turn
                self._write_locked(f, entry)
                return eid
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # -- agent runs (AGENT_STARTED / AGENT_FINISHED, see blast/runs.py) ----------

    def start_run(
        self,
        topic: str,
        role: str,
        launch: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
        *,
        timeout: float,
        author: str = "agent",
        cwd: Optional[str] = None,
        max_per_cwd: Optional[int] = None,
        now: Optional[float] = None,
        alive: Alive = pid_alive,
    ) -> Optional[Dict[str, Any]]:
        """Claim ``topic`` for one agent run and record it as AGENT_STARTED.

        Everything happens under the board's LOCK_EX, which is what makes check-and-start
        atomic across runners (blast-server, a manual round, another server on the home):

        1. Refuse with RunConflictError while any run is active on the topic, or while
           ``max_per_cwd`` runs of ``role`` are active in ``cwd`` on this board.
        2. Call ``launch(topic_state)``. It re-checks that the role is due, spawns the
           process (``Popen`` returns in about a millisecond) and returns the fields to
           record, at least ``{"pid": ..., "session_id": ...}``; or None to skip, in
           which case nothing is written.
        3. Append AGENT_STARTED and return it.

        The spawned agent's own ``blast bb`` writes block on the same lock until step 3
        is on disk, so they always land after AGENT_STARTED.
        """
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                t = state["topics"].get(topic)
                if t is None:
                    raise ValueError(f"unknown topic {topic!r}")
                now = time.time() if now is None else now

                busy = active_runs(t["entries"], now, alive)
                if busy:
                    s = busy[-1]["started"]
                    raise RunConflictError(
                        f"{s.get('role')} run {s.get('entry_id')} (pid {s.get('pid')}) is already "
                        f"active on topic {topic!r}")
                if max_per_cwd is not None and cwd is not None:
                    in_cwd = sum(
                        1 for other in state["topics"].values()
                        for r in active_runs(other["entries"], now, alive)
                        if r["started"].get("role") == role and r["started"].get("cwd") == cwd)
                    if in_cwd >= max_per_cwd:
                        raise RunConflictError(f"{in_cwd} {role} run(s) already active in {cwd}")

                fields = launch(t)
                if fields is None:
                    return None
                entry: Dict[str, Any] = {
                    "entry_id": self._new_entry_id(state["entries"]),
                    "topic": topic,
                    "action": AGENT_STARTED,
                    "role": role,
                    "author": author,
                    "cwd": cwd,
                    "timeout": float(timeout),
                    "host": HOST,
                    **fields,
                }
                entry.setdefault("summary", f"{role} run started (pid {entry.get('pid')})")
                entry["timestamp"] = now
                self._write_locked(f, entry)
                return entry
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def finish_run(
        self,
        topic: str,
        started_id: str,
        outcome: str,
        *,
        session_id: Optional[str] = None,
        cost_usd: Optional[float] = None,
        data: Optional[Dict[str, Any]] = None,
        author: Optional[str] = None,
    ) -> str:
        """Append AGENT_FINISHED for the run started by entry ``started_id``.

        Idempotent: if the run already has a finish, its entry id is returned and nothing
        is written. Works on closed topics too, since a run may resolve its own topic.
        """
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}, got {outcome!r}")
        with open(self.blackboard_file, "a+", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                state = self._load_blackboard(f)
                t = state["topics"].get(topic)
                if t is None:
                    raise ValueError(f"unknown topic {topic!r}")
                run = next((r for r in pair_runs(t["entries"]) if r["started"].get("entry_id") == started_id), None)
                if run is None:
                    raise ValueError(f"no {AGENT_STARTED} {started_id!r} on topic {topic!r}")
                if run["finished"] is not None:
                    return run["finished"]["entry_id"]
                s = run["started"]
                entry: Dict[str, Any] = {
                    "entry_id": self._new_entry_id(state["entries"]),
                    "topic": topic,
                    "action": AGENT_FINISHED,
                    "started_id": started_id,
                    "role": s.get("role"),
                    "author": author or s.get("author"),
                    "session_id": session_id or s.get("session_id"),
                    "outcome": outcome,
                    "summary": f"{s.get('role')} run finished: {outcome}",
                }
                if cost_usd is not None:
                    entry["cost_usd"] = cost_usd
                if data:
                    entry["data"] = data
                entry["timestamp"] = time.time()
                self._write_locked(f, entry)
                return entry["entry_id"]
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def get_blackboard_state(self, topic: Optional[str] = None) -> Dict[str, Any]:
        """Replay blackboard.jsonl and return full state or a specific topic's state."""
        with open(self.blackboard_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                state = self._load_blackboard(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

        if topic is not None:
            if topic not in state["topics"]:
                raise KeyError(f"unknown topic {topic!r}")
            return state["topics"][topic]
        return state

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

        latest_compact = None
        compact_idx = -1
        for i, e in enumerate(entries):
            if e.get("action") == "COMPACT_SUMMARY":
                latest_compact = e
                compact_idx = i

        if latest_compact is not None:
            checkpoint = latest_compact
            superseded = set(latest_compact.get("supersedes_refs") or [])
            subsequent = [e for e in entries[compact_idx + 1:] if e.get("entry_id") not in superseded]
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
                    results = self.query_events(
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

        - ``b_...``            entry on this project's board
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
        if ref.startswith("b_"):
            state = self.get_blackboard_state()
            entry = state["entries"].get(ref)
            if entry:
                return {"type": "blackboard_entry", "id": ref, "record": entry, "project": self.project_id}
            return None
        if ref.startswith("e_"):
            with open(self.events_file, "r", encoding="utf-8", errors="replace") as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                try:
                    memories = self._load_events(f)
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
