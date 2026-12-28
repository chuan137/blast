"""Long-Term Memory subsystem for blast.

Handles memory logging (events.jsonl), binary float32 vector sidecars (events.vecs.f32),
folding & supersession, BM25 IDF hybrid retrieval, deduplication, and generated MEMORY.md.
"""
import collections
import fcntl
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, IO, List, Optional, Sequence, Set, Tuple, Union

import numpy as np

from ..embeddings import Embedder, default_embedder
from ..core.common import (
    deterministic_learning_id,
    iter_board_records,
    iter_records,
    new_memory_id,
    write_locked,
)
from ..core.errors import DuplicateMemoryError, SupersedeError

log = logging.getLogger(__name__)

CATEGORIES = ("constraint", "decision", "postmortem", "observation")
MAX_SUMMARY_CHARS = 1000


@dataclass
class Memory:
    summary: str
    category: str = "observation"
    tags: List[str] = field(default_factory=list)
    supersedes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def format_memory_bullets(memories: Sequence[Dict[str, Any]]) -> str:
    """Format a list of memory dicts/objects as Markdown bullet points (- e_... [category] summary)."""
    if not memories:
        return "(none)"
    lines = []
    for m in memories:
        if isinstance(m, dict):
            mid = m.get("id", "")
            cat = m.get("category", "observation")
            summary = m.get("summary", "")
        else:
            mid = getattr(m, "id", "")
            cat = getattr(m, "category", "observation")
            summary = getattr(m, "summary", "")
        prefix = f"- {mid} " if mid else "- "
        lines.append(f"{prefix}[{cat}] {summary}")
    return "\n".join(lines)

# Provisional LTM thresholds calibrated in benchmarks/ltm_eval.py
DEFAULT_DEDUP_COS_THRESHOLD = 0.72
DEFAULT_DEDUP_LOW_COS_THRESHOLD = 0.55
DEFAULT_DEDUP_JACCARD_THRESHOLD = 0.30
DEFAULT_GATE_COS_THRESHOLD = 0.35
DEFAULT_GATE_IDF_COV_THRESHOLD = 0.40
DEFAULT_HYBRID_IDF_WEIGHT = 0.35

_LTM_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from", "if",
    "in", "into", "is", "it", "no", "not", "of", "on", "or", "so", "that", "the",
    "their", "then", "there", "these", "they", "this", "to", "use", "using",
    "was", "when", "with", "without", "must", "should", "can", "will", "via",
    "ensure", "avoid", "valid", "mode", "default", "issue", "issues", "error",
}
# Backward compatibility alias
_STOPWORDS = _LTM_STOPWORDS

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


# The default model tokenizes hanzi to [UNK], which makes a Chinese query match unrelated Chinese text.
_ENGLISH_ONLY_MODEL = "all-MiniLM-L6-v2"
_CJK_STOPS_RE = re.compile("[\u3002\uff1b]+")  # full stop and semicolon: they still end a clause
_CJK_RE = re.compile(
    "[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
    "\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65]+"
)


def readable_query(query: str, model_id: str) -> str:
    """The part of ``query`` that the embedding model can read; "" when no word is left.

    Only the default model is filtered. Cost: an all-Chinese question no longer finds the few old memories
    that hold Chinese (it used to return them whatever the topic was).
    """
    if model_id != _ENGLISH_ONLY_MODEL:
        return query
    text = _CJK_RE.sub(" ", _CJK_STOPS_RE.sub("\n", query))
    if text == query:
        return query
    # A line left with punctuation only is not a clause.
    return "\n".join(line.strip() for line in text.split("\n") if any(c.isalnum() for c in line))


def jaccard_sim(a: Set[str], b: Set[str]) -> float:
    """Compute Jaccard similarity between two token sets."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class MemoryMixin:
    """Mixin implementing Long-Term Memory methods on BlastEngine."""

    root: Path
    events_file: Path
    vecs_file: Path
    memory_md_file: Path
    _embedder: Optional[Embedder]
    _fold_cache: Optional[Dict[str, Any]]
    _last_event_created: bool
    project: Any

    @property
    def project_id(self) -> Optional[str]:
        return self.project.id if self.project else None

    def _learning_source(self, source_id: str) -> str:
        """Task ids are only unique within a project, so the deterministic
        learning id is seeded with the project too. Otherwise two projects resolving a
        task of the same name would derive the same ids, and the second project's
        learnings would be skipped as already written."""
        return f"{self.project_id}/{source_id}" if self.project_id else source_id

    def _repo_default(self, item: Dict[str, Any]) -> Optional[str]:
        """repo for a learning: its own, else the bound project's primary repo."""
        p = self.project
        return item["repo"] if item.get("repo") is not None else (p.repo if p else None)

    @property
    def embedder(self) -> Embedder:
        # Resolved lazily: board-only users never load a model.
        if self._embedder is None:
            core_mod = sys.modules.get("blast.core")
            fn = getattr(core_mod, "default_embedder", default_embedder)
            self._embedder = fn() if callable(fn) else default_embedder() # type: ignore
        return self._embedder # type: ignore

    def _get_embedding(self, text: str) -> np.ndarray:
        # Raises EmbeddingUnavailable instead of silently returning zeros.
        return self.embedder.encode([text])[0]

    def _load_memories(self, f: IO[str]) -> Dict[str, Dict[str, Any]]:
        """Fold events.jsonl into derived memory states (ACTIVE, SUPERSEDED, DEPRECATED).
        Caller holds the lock on f."""
        f.seek(0)
        memories: Dict[str, Dict[str, Any]] = {}
        for rec in iter_records(f, self.events_file):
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

    def active_memory_records(self) -> List[Dict[str, Any]]:
        """Read active records without loading the embedder or building retrieval indexes."""
        if not self.events_file.exists():
            return []
        with open(self.events_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                memories = self._load_memories(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return [memory for memory in memories.values() if memory.get("status") == "ACTIVE"]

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
            memories = self._load_memories(f)
        elif self.events_file.exists():
            with open(self.events_file, "r", encoding="utf-8", errors="replace") as ef:
                fcntl.flock(ef, fcntl.LOCK_SH)
                try:
                    memories = self._load_memories(ef)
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
        """Incrementally update _fold_cache after an in-process push_memory.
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
    def _new_memory_id(existing: Optional[Dict[str, Any]] = None) -> str:
        return new_memory_id(existing)

    @staticmethod
    def deterministic_learning_id(
        source_id: str, index: int, resolve_seq: Optional[int] = None
    ) -> str:
        return deterministic_learning_id(source_id, index, resolve_seq)

    def _plan_learnings(
        self, key: str, items: Any, *, author: str, resolve_seq: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Normalise learnings into self-contained records with ids derived from ``key``
        (a claim or a RESOLVE_TASK entry). The plan is stored in the committing record, so
        recovery needs nothing but that record."""
        plan: List[Dict[str, Any]] = []
        if not isinstance(items, list):
            return plan
        source = self._learning_source(key)
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            summary = item.get("summary") or item.get("text")
            if not summary:
                continue
            plan.append(
                {
                    "id": self.deterministic_learning_id(source, idx, resolve_seq),
                    "summary": summary,
                    "category": item.get("category", "observation"),
                    "author": item.get("author", author),
                    "repo": self._repo_default(item),
                    "payload": item.get("payload"),
                    "tags": item.get("tags"),
                }
            )
        return plan

    def _push_planned_learnings(self, plan: List[Dict[str, Any]], *, task_id: str) -> None:
        """Idempotent: the exist_ok check runs under the events.jsonl lock, so racing
        pushers and recovery write each planned id exactly once."""
        for p in plan or []:
            self.push_event(
                summary=p["summary"],
                category=p.get("category", "observation"),
                author=p.get("author", "agent"),
                repo=p.get("repo"),
                project_id=self.project_id,
                task_id=task_id,
                payload=p.get("payload"),
                event_id=p["id"],
                exist_ok=True,
                tags=p.get("tags"),
            )

    def _recover_once(self) -> None:
        """Run recovery the first time this engine commits, so a crashed predecessor's
        unpushed learnings surface without a separate startup step."""
        if not getattr(self, "_recovered", False):
            self._recovered = True
            self.recover_learnings()

    def _present_event_ids(self) -> set:
        """Fold events.jsonl once under LOCK_SH. A stale answer is safe: the per-id
        exist_ok check under LOCK_EX in push_event stays the authority."""
        if not Path(self.events_file).exists():
            return set()
        with open(self.events_file, "r", encoding="utf-8", errors="replace") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                return set(self._load_memories(f))
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def recover_learnings(self) -> int:
        """Re-push learnings of RESOLVE_TASK records whose pushes were lost to a crash
        after the commit. Returns how many ids were missing. Safe to run while other
        workers are pushing."""
        recovered = 0
        present = self._present_event_ids()
        recs: List[Dict[str, Any]] = []
        for tid in self.task_ids():  # each task's board, one at a time
            path = self.board_file(tid)
            if not path.exists():
                continue
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                try:
                    recs += [r for r in iter_board_records(f, path)
                             if r.get("learnings") and r.get("action") == "RESOLVE_TASK"]
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)
        for r in recs:
            for p in r["learnings"]:
                if p["id"] in present:
                    continue
                self.push_event(
                    summary=p["summary"], category=p.get("category", "observation"),
                    author=p.get("author", "agent"), repo=p.get("repo"),
                    project_id=self.project_id, task_id=r.get("task"), payload=p.get("payload"),
                    event_id=p["id"], exist_ok=True, tags=p.get("tags"),
                )
                if getattr(self, "_last_event_created", False):
                    recovered += 1
        return recovered

    def push_memory(
        self,
        memory: Union[str, Memory, None] = None,
        category: Optional[str] = None,
        author: str = "agent",
        repo: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        task_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        memory_id: Optional[str] = None,
        exist_ok: bool = False,
        tags: Optional[List[str]] = None,
        supersedes: Optional[List[str]] = None,
        on_conflict: str = "skip_exact",  # 'skip_exact' (exact text only) | 'ignore' | 'raise'
        event_id: Optional[str] = None,   # alias for memory_id
        on_supersede_conflict: str = "raise",  # 'raise' | 'ignore'
        *,
        summary: Optional[str] = None,
    ) -> str:
        """
        Record a memory with explicit metadata and automatic dense embedding.
        Writes float32 bytes to events.vecs.f32 sidecar and JSON record to events.jsonl.
        Normal writes (memory_id=None) are O(1) appends under LOCK_EX without folding
        the log unless on_conflict requires checking.
        """
        if isinstance(memory, Memory):
            summary = memory.summary
            category = category or memory.category
            tags = tags if tags is not None else list(memory.tags)
            supersedes = supersedes if supersedes is not None else list(memory.supersedes)
        elif memory is not None:
            summary = str(memory)
            category = category or "observation"
        elif summary is not None:
            summary = str(summary)
            category = category or "observation"
        else:
            raise ValueError("memory or summary is required")

        target_id = memory_id if memory_id is not None else event_id

        if on_conflict not in ("skip_exact", "ignore", "raise"):
            raise ValueError(
                f"invalid on_conflict policy: {on_conflict!r} (expected 'skip_exact', 'ignore', or 'raise')"
            )

        # R3: Validate supersedes duplicates immediately before doing any work
        if supersedes:
            if len(set(supersedes)) != len(supersedes):
                raise SupersedeError("duplicate memory IDs in supersedes list")
            if target_id is not None and target_id in supersedes:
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

                # 3. Deterministic target_id check or skip_exact check
                if target_id is not None:
                    memories = self._load_memories(f)
                    if target_id in memories:
                        if exist_ok:
                            self._last_event_created = False
                            return target_id
                        raise ValueError(f"event {target_id!r} already exists")
                    eid = target_id
                else:
                    if pre_events_size > 0 and on_conflict == "skip_exact":
                        cache = self._get_fold_cache(f)
                        scope_idx = cache["scope_exact_index"].get(repo, {})
                        norm = normalize_exact_text(summary)
                        if norm in scope_idx:
                            existing_id = scope_idx[norm]
                            # L3: Apply supersedes against existing_id if specified
                            if supersedes:
                                memories = self._load_memories(f)
                                valid_supersedes = []
                                for old_id in supersedes:
                                    if old_id == existing_id:
                                        if on_supersede_conflict == "ignore":
                                            continue
                                        raise SupersedeError("cannot supersede a memory with itself")
                                    old_rec = memories.get(old_id)
                                    if old_rec is None:
                                        if on_supersede_conflict == "ignore":
                                            continue
                                        raise SupersedeError(f"unknown memory {old_id!r}")
                                    if old_rec.get("type") != "MEMORY":
                                        if on_supersede_conflict == "ignore":
                                            continue
                                        raise SupersedeError(f"cannot supersede non-MEMORY event {old_id!r}")
                                    if old_rec.get("status") != "ACTIVE":
                                        if on_supersede_conflict == "ignore":
                                            continue
                                        raise SupersedeError(f"memory {old_id!r} is already {old_rec.get('status')}")
                                    valid_supersedes.append(old_id)
                                for old_id in valid_supersedes:
                                    self._supersede_locked(
                                        f, old_id, new_id=existing_id, reason=f"Superseded by existing {existing_id}", author=author
                                    )
                            self._last_event_created = False
                            return existing_id
                    eid = self._new_memory_id()

                # 4. L2 / R3: Validate all supersedes targets BEFORE writing anything
                if supersedes:
                    memories = self._load_memories(f)
                    valid_supersedes = []
                    for old_id in supersedes:
                        if old_id == eid:
                            if on_supersede_conflict == "ignore":
                                continue
                            raise SupersedeError("cannot supersede a memory with itself")
                        old_rec = memories.get(old_id)
                        if old_rec is None:
                            if on_supersede_conflict == "ignore":
                                continue
                            raise SupersedeError(f"unknown memory {old_id!r}")
                        if old_rec.get("type") != "MEMORY":
                            if on_supersede_conflict == "ignore":
                                continue
                            raise SupersedeError(f"cannot supersede non-MEMORY event {old_id!r}")
                        if old_rec.get("status") != "ACTIVE":
                            if on_supersede_conflict == "ignore":
                                continue
                            raise SupersedeError(f"memory {old_id!r} is already {old_rec.get('status')}")
                        valid_supersedes.append(old_id)
                    supersedes = valid_supersedes

                # 5. L1: Sidecar write with 4-byte float boundary truncation/alignment
                with open(self.vecs_file, "a+b") as vf:
                    vf.seek(0, 2)
                    pre_vecs_size = vf.tell()
                    misaligned = pre_vecs_size % 4
                    if misaligned:
                        # Append-only: pad a torn tail to the float boundary instead of
                        # truncating it. Vectors are addressed by vec_offset, so the
                        # padding bytes are never read.
                        vf.write(b"\x00" * (4 - misaligned))
                        pre_vecs_size += 4 - misaligned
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
                write_locked(f, entry)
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

        memories = self._load_memories(f)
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

        sid = self._new_memory_id(memories)
        entry = {
            "id": sid,
            "type": "SUPERSEDE",
            "old": old_id,
            "new": new_id,
            "reason": reason,
            "author": author,
            "timestamp": time.time(),
        }
        write_locked(f, entry)
        post_events_size = f.tell()
        self._update_fold_cache_on_supersede(old_id, new_id, pre_events_size, post_events_size)
        return sid

    def supersede_memory(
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

    def replace_memory(self, old_id: str, summary: str, *, author: str = "human",
                       source: Optional[Dict[str, Any]] = None, typed_by: Optional[str] = None) -> str:
        """Write ``summary`` as a new memory superseding ``old_id``; it keeps the old category, scope and tags."""
        if not summary.strip():
            raise ValueError("replacement text is empty")
        old = self._get_fold_cache()["memories"].get(old_id)
        if old is None:
            raise ValueError(f"memory {old_id!r} not found")
        payload: Dict[str, Any] = {"origin": "manual-replace", "replaces": old_id}
        if source:
            payload["source"] = source
        if typed_by:  # who typed it for ``author``
            payload["typed_by"] = typed_by
        return self.push_memory(
            summary,
            category=old.get("category", "observation"),
            author=author,
            repo=old.get("repo"),
            project_id=old.get("project_id"),
            task_id=old.get("task_id"),
            tags=old.get("tags"),
            payload=payload,
            supersedes=[old_id],
        )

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

    def query_memories(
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
        where: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Multi-clause, code-aware IDF hybrid retrieval (``where`` drops records before the top k are taken):
        1. Metadata and lifecycle status filtering.
        2. Clause decomposition on [.;\n]+ with batch embedding and cosine max-pooling.
        3. Code-aware dual tokenization (intact symbols + sub-tokens) and BM25 IDF coverage.
        4. Provisional disjunctive gate (cos_max >= gate_cos_threshold or idf_cov_max >= gate_idf_cov_threshold).
        5. Score ranking: score = cos_max + hybrid_idf_weight * idf_cov_max.

        With the default model, Chinese text is dropped from the query first (``readable_query``).
        """
        query_text, asked = readable_query(query_text, self.embedder.model_id), query_text
        if asked and not query_text:
            return []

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
            if where is not None and not where(record):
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

    # Method aliases for backward compatibility
    push_event = push_memory
    supersede_event = supersede_memory
    query_events = query_memories
    _load_events = _load_memories
    _new_event_id = _new_memory_id


# Backward compatibility alias
LTMMixin = MemoryMixin
