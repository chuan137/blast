"""Embedding backends for Blast.

An embedder turns texts into L2-normalized float32 vectors and names the model
that produced them (``model_id``). Blast stores that id with every event so
vectors from different models are never compared with each other.
"""
from __future__ import annotations

import os
import threading
from typing import Protocol, Sequence, runtime_checkable

import numpy as np

DEFAULT_MODEL = os.environ.get("BLAST_EMBED_MODEL", "all-MiniLM-L6-v2")


class EmbeddingUnavailable(RuntimeError):
    """No working embedding backend (model not installed, server down, ...)."""


@runtime_checkable
class Embedder(Protocol):
    model_id: str

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        """Return an (n, dim) float32 array of L2-normalized vectors."""
        ...


class LocalEmbedder:
    """Runs sentence-transformers in this process. The model loads on first use,
    so code paths that never embed (e.g. the task queue) never pay for it."""

    def __init__(self, model_name: str = DEFAULT_MODEL):
        self.model_id = model_name
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    try:
                        from sentence_transformers import SentenceTransformer
                    except ImportError as e:
                        raise EmbeddingUnavailable(
                            "sentence-transformers is not installed (run ./setup.sh)"
                        ) from e
                    self._model = SentenceTransformer(self.model_id)
        return self._model

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        model = self._load()
        vecs = model.encode(
            list(texts), normalize_embeddings=True, show_progress_bar=False
        )
        return np.asarray(vecs, dtype=np.float32)


def default_embedder() -> Embedder:
    return LocalEmbedder()
