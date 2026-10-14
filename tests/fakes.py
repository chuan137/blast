"""Test doubles. Kept in a plain module (not conftest) so spawned worker
processes in the concurrency tests can import them too."""
import re
import zlib

import numpy as np

DIM = 64


class FakeEmbedder:
    """Deterministic bag-of-words embedder: texts sharing words are similar.
    Uses crc32 rather than hash() so vectors match across processes."""

    def __init__(self, model_id: str = "fake-bow"):
        self.model_id = model_id
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        out = np.zeros((len(texts), DIM), dtype=np.float32)
        for i, text in enumerate(texts):
            for word in re.findall(r"[a-z0-9]+", text.lower()):
                out[i, zlib.crc32(word.encode()) % DIM] += 1.0
            norm = np.linalg.norm(out[i])
            if norm:
                out[i] /= norm
        return out


class ExplodingEmbedder:
    """Fails on use: proves a code path never embeds."""

    model_id = "exploding"

    def encode(self, texts):
        raise AssertionError("embedder should not have been used")
