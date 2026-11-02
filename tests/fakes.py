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


class SlowEmbedder(FakeEmbedder):
    """Blocks its first encode (the server's warmup load) until release() is called."""

    def __init__(self, model_id: str = "slow-model"):
        super().__init__(model_id)
        self.gate = __import__("threading").Event()

    def release(self):
        self.gate.set()

    def encode(self, texts):
        if not self.gate.wait(10):
            raise AssertionError("SlowEmbedder never released")
        return super().encode(texts)


class BrokenEmbedder:
    """Fails to load, like a model missing from the cache."""

    model_id = "broken-model"

    def encode(self, texts):
        from blast import EmbeddingUnavailable
        raise EmbeddingUnavailable("broken-model is not in the local cache")


TEST_PROJECT = "test"


def bound_engine(root, embedder=None, project=TEST_PROJECT):
    """A BlastEngine bound to `project` in home `root`, registering it on first use."""
    from pathlib import Path

    from blast import BlastEngine
    from blast.core.projects import ProjectExistsError, UnknownProjectError, init_project, load_project

    try:
        load_project(Path(root), project)
    except UnknownProjectError:
        try:
            init_project(Path(root), project)
        except ProjectExistsError:
            pass
    return BlastEngine(str(root), embedder=embedder, project=project)
