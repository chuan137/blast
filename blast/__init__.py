"""Blast: file-backed shared memory and task queue for multi-agent workflows."""
from .core import (
    BlastEngine,
    DuplicateMemoryError,
    SupersedeError,
    TaskExistsError,
    TopicClosedError,
    TopicExistsError,
    TurnOrderError,
)
from .embeddings import Embedder, EmbeddingUnavailable, LocalEmbedder, RemoteEmbedder

__all__ = [
    "BlastEngine",
    "DuplicateMemoryError",
    "SupersedeError",
    "TaskExistsError",
    "TopicClosedError",
    "TopicExistsError",
    "TurnOrderError",
    "Embedder",
    "EmbeddingUnavailable",
    "LocalEmbedder",
    "RemoteEmbedder",
]
__version__ = "0.1.0"
