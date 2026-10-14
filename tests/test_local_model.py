"""Integration test against the real model. Skipped unless sentence-transformers
is installed and all-MiniLM-L6-v2 is already in the local Hugging Face cache."""
import numpy as np
import pytest

from blast import BlastEngine, LocalEmbedder

pytestmark = pytest.mark.model


@pytest.fixture(scope="module")
def local_embedder():
    pytest.importorskip("sentence_transformers")
    emb = LocalEmbedder()
    try:
        import os
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        emb.encode(["warmup"])
    except Exception as e:  # not downloaded yet
        pytest.skip(f"model not available locally: {e}")
    return emb


def test_vectors_are_normalized(local_embedder):
    v = local_embedder.encode(["hello", "world"])
    assert v.shape == (2, 384) and v.dtype == np.float32
    assert np.allclose(np.linalg.norm(v, axis=1), 1.0, atol=1e-5)


def test_semantic_ranking(tmp_path, local_embedder):
    engine = BlastEngine(str(tmp_path), embedder=local_embedder)
    engine.push_event("NPU driver crashes if tensor dimension is not a multiple of 64 bytes.")
    engine.push_event("Camera frame acquisition timeout increased to 15000us.")

    top = engine.query_events("tensor memory alignment issues and buffer padding", top_k=1)[0]

    assert "tensor" in top["summary"]
    assert top["similarity"] > 0.3
