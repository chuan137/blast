"""Integration test against the real model. Skipped unless sentence-transformers
is installed and all-MiniLM-L6-v2 is already in the local Hugging Face cache."""
import numpy as np
import pytest

from blast import BlastEngine, EmbeddingUnavailable, LocalEmbedder

pytestmark = [pytest.mark.integration, pytest.mark.model]


@pytest.fixture(scope="module")
def local_embedder():
    pytest.importorskip("sentence_transformers")
    emb = LocalEmbedder("all-MiniLM-L6-v2")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HF_HUB_OFFLINE", "1")
        try:
            emb.encode(["warmup"])
        except EmbeddingUnavailable as e:
            pytest.skip(f"model not available locally: {e}")
    return emb


def test_vectors_are_normalized(local_embedder):
    v = local_embedder.encode(["hello", "world"])
    assert v.shape == (2, 384) and v.dtype == np.float32
    assert np.allclose(np.linalg.norm(v, axis=1), 1.0, atol=1e-5)


def test_semantic_ranking(tmp_path, local_embedder):
    engine = BlastEngine(str(tmp_path), embedder=local_embedder, project="")
    engine.push_event("NPU driver crashes if tensor dimension is not a multiple of 64 bytes.")
    engine.push_event("Camera frame acquisition timeout increased to 15000us.")

    top = engine.query_events("tensor memory alignment issues and buffer padding", top_k=1)[0]

    assert "tensor" in top["summary"]
    assert top["similarity"] > 0.3


def test_real_model_find_similar_and_query(tmp_path, local_embedder):
    engine = BlastEngine(root_dir=str(tmp_path), embedder=local_embedder, project="")

    eid1 = engine.push_event(
        "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
        repo="vision-driver",
        tags=["rockchip", "dma"],
    )

    paraphrase = "NPU DMA driver faults if tensor dimension is not a multiple of 64 bytes."
    sims = engine.find_similar_memories(
        paraphrase,
        repo="vision-driver",
        tags=["dma"],
    )
    assert len(sims) == 1
    assert sims[0]["id"] == eid1
    assert sims[0]["similarity"] > 0.80

    results = engine.query_events("RK3588 NPU DMA tensor alignment", top_k=3)
    assert len(results) == 1
    assert results[0]["id"] == eid1
