import json
import sys

import pytest

from blast import BlastEngine, EmbeddingUnavailable, LocalEmbedder
from fakes import FakeEmbedder


def _records(engine):
    return [json.loads(l) for l in engine.events_file.read_text().splitlines() if l.strip()]


def test_push_event_stores_metadata_and_model(engine):
    eid = engine.push_event(
        "NPU needs 64 byte alignment",
        category="constraint",
        author="w1",
        workspace="/ws",
        repo="r",
        task_id="t",
        payload={"k": 1},
    )
    (rec,) = _records(engine)
    assert rec["id"] == eid
    assert rec["embed_model"] == "fake-bow"
    assert len(rec["embedding"]) == 64
    assert (rec["category"], rec["author"], rec["workspace"], rec["repo"], rec["task_id"]) == (
        "constraint", "w1", "/ws", "r", "t",
    )
    assert rec["payload"] == {"k": 1}


def test_query_ranks_by_similarity(engine):
    engine.push_event("camera frame timeout raised")
    engine.push_event("tensor alignment must be 64 bytes")
    engine.push_event("grpc port is 8443")

    results = engine.query_events("tensor alignment padding", top_k=3)

    assert results[0]["summary"] == "tensor alignment must be 64 bytes"
    sims = [r["similarity"] for r in results]
    assert sims == sorted(sims, reverse=True)


@pytest.mark.parametrize(
    "field,kwarg",
    [
        ("workspace", "filter_workspace"),
        ("repo", "filter_repo"),
        ("task_id", "filter_task_id"),
        ("category", "filter_category"),
    ],
)
def test_metadata_filters(engine, field, kwarg):
    engine.push_event("same text", **{field: "keep"})
    engine.push_event("same text", **{field: "drop"})

    results = engine.query_events("same text", **{kwarg: "keep"})

    assert len(results) == 1
    rec = {r["id"]: r for r in _records(engine)}[results[0]["id"]]
    assert rec[field] == "keep"


def test_top_k_limits_results(engine):
    for i in range(5):
        engine.push_event(f"event {i}")
    assert len(engine.query_events("event", top_k=2)) == 2


def test_query_empty_store(engine):
    assert engine.query_events("anything") == []


def test_events_from_other_models_are_skipped(tmp_path):
    a = BlastEngine(str(tmp_path), embedder=FakeEmbedder("model-a"))
    b = BlastEngine(str(tmp_path), embedder=FakeEmbedder("model-b"))
    a.push_event("shared words here")
    b.push_event("shared words here")

    results = a.query_events("shared words")

    assert len(results) == 1
    assert _records(a)[0]["id"] == results[0]["id"]


def test_legacy_records_without_model_are_skipped(engine):
    # The pre-fix fallback wrote all-zero vectors with no model id.
    with open(engine.events_file, "a") as f:
        f.write(json.dumps({"id": "old", "summary": "s", "category": "c", "embedding": [0.0] * 384}) + "\n")
    engine.push_event("s")
    assert [r["id"] for r in engine.query_events("s")] != ["old"]
    assert len(engine.query_events("s")) == 1


def test_truncated_line_is_skipped_not_fatal(engine, caplog):
    engine.push_event("good event")
    with open(engine.events_file, "a") as f:
        f.write('{"id": "e_partial", "embed')  # writer died mid-line

    results = engine.query_events("good event")

    assert [r["summary"] for r in results] == ["good event"]
    assert "malformed line" in caplog.text


def test_missing_backend_raises_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # import fails
    engine = BlastEngine(str(tmp_path), embedder=LocalEmbedder())

    with pytest.raises(EmbeddingUnavailable):
        engine.push_event("x")
    with pytest.raises(EmbeddingUnavailable):
        engine.query_events("x")
    assert engine.events_file.read_text() == ""


def test_embedder_is_resolved_lazily(tmp_path, monkeypatch):
    import blast.core

    created = []
    monkeypatch.setattr(blast.core, "default_embedder", lambda: created.append(1) or FakeEmbedder())
    engine = BlastEngine(str(tmp_path))
    engine.register_task("t", "d")
    engine.claim_task("w")
    assert created == []

    engine.push_event("now we embed")
    assert created == [1]


class _FakeSTModule:
    """Stands in for the sentence_transformers module and records each load."""

    def __init__(self, cached: bool):
        self.cached = cached
        self.calls = []
        module = self

        class SentenceTransformer:
            def __init__(self, name, local_files_only=False):
                module.calls.append(local_files_only)
                if local_files_only and not module.cached:
                    raise OSError("not in cache")

            def encode(self, texts, **kw):
                return FakeEmbedder().encode(texts)

        self.SentenceTransformer = SentenceTransformer


@pytest.mark.parametrize("cached,expected_calls", [(True, [True]), (False, [True, False])])
def test_local_embedder_prefers_cache(monkeypatch, cached, expected_calls):
    fake = _FakeSTModule(cached)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)

    emb = LocalEmbedder("m")
    emb.encode(["a"])
    emb.encode(["b"])  # loaded once, no further lookups

    assert fake.calls == expected_calls


def test_local_embedder_offline_and_uncached(monkeypatch):
    fake = _FakeSTModule(cached=False)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")

    with pytest.raises(EmbeddingUnavailable, match="not in the local cache"):
        LocalEmbedder("m").encode(["a"])
    assert fake.calls == [True]


def test_progress_bar_hidden_during_cached_load_only(monkeypatch):
    hf_logging = pytest.importorskip("transformers.utils.logging")
    fake = _FakeSTModule(cached=True)
    seen = []
    real_init = fake.SentenceTransformer.__init__

    def recording_init(self, name, local_files_only=False):
        seen.append(hf_logging.is_progress_bar_enabled())
        real_init(self, name, local_files_only)

    monkeypatch.setattr(fake.SentenceTransformer, "__init__", recording_init)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    hf_logging.enable_progress_bar()

    LocalEmbedder("m").encode(["a"])

    assert seen == [False]  # hidden while loading
    assert hf_logging.is_progress_bar_enabled()  # restored afterwards
