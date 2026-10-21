"""Blast: file-backed shared memory and task queue for multi-agent workflows."""
from .core import (
    CATEGORIES,
    BlastEngine,
    DuplicateMemoryError,
    Memory,
    RunConflictError,
    SupersedeError,
    TaskExistsError,
    TopicClosedError,
    TopicExistsError,
    TurnOrderError,
    DEFAULT_DEDUP_COS_THRESHOLD,
    DEFAULT_DEDUP_LOW_COS_THRESHOLD,
    DEFAULT_DEDUP_JACCARD_THRESHOLD,
    DEFAULT_GATE_COS_THRESHOLD,
    DEFAULT_GATE_IDF_COV_THRESHOLD,
    DEFAULT_HYBRID_IDF_WEIGHT,
)
from .embeddings import Embedder, EmbeddingUnavailable, LocalEmbedder, RemoteEmbedder

__all__ = [
    "BlastEngine",
    "Memory",
    "CATEGORIES",
    "DuplicateMemoryError",
    "RunConflictError",
    "SupersedeError",
    "TaskExistsError",
    "TopicClosedError",
    "TopicExistsError",
    "TurnOrderError",
    "DEFAULT_DEDUP_COS_THRESHOLD",
    "DEFAULT_DEDUP_LOW_COS_THRESHOLD",
    "DEFAULT_DEDUP_JACCARD_THRESHOLD",
    "DEFAULT_GATE_COS_THRESHOLD",
    "DEFAULT_GATE_IDF_COV_THRESHOLD",
    "DEFAULT_HYBRID_IDF_WEIGHT",
    "Embedder",
    "EmbeddingUnavailable",
    "LocalEmbedder",
    "RemoteEmbedder",
]
__version__ = "0.1.0"
