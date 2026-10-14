"""Blast: file-backed shared memory and task queue for multi-agent workflows."""
from .core import BlastEngine, TaskExistsError
from .embeddings import Embedder, EmbeddingUnavailable, LocalEmbedder

__all__ = [
    "BlastEngine",
    "TaskExistsError",
    "Embedder",
    "EmbeddingUnavailable",
    "LocalEmbedder",
]
__version__ = "0.1.0"
