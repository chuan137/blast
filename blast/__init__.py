"""Blast: file-backed shared memory and task queue for multi-agent workflows."""
from .core import BlastEngine, SupersedeError, TaskExistsError
from .embeddings import Embedder, EmbeddingUnavailable, LocalEmbedder, RemoteEmbedder

__all__ = [
    "BlastEngine",
    "SupersedeError",
    "TaskExistsError",
    "Embedder",
    "EmbeddingUnavailable",
    "LocalEmbedder",
    "RemoteEmbedder",
]
__version__ = "0.1.0"
