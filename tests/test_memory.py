import json
import sys
from types import SimpleNamespace

import pytest

from blast import BlastEngine, EmbeddingUnavailable, LocalEmbedder, SupersedeError
from fakes import bound_engine, FakeEmbedder


def _records(engine):
    return [json.loads(l) for l in engine.events_file.read_text().splitlines() if l.strip()]


def test_push_memory_stores_metadata_and_model(engine):
    eid = engine.push_memory(
        "NPU needs 64 byte alignment",
        category="constraint",
        author="w1",
        repo="r",
        task_id="t",
        payload={"k": 1},
    )
    (rec,) = _records(engine)
    assert rec["id"] == eid
    assert rec["vec_dim"] == 64
    assert rec["vec_offset"] == 0
    assert engine.vecs_file.exists()
    assert engine.vecs_file.stat().st_size == 64 * 4
    vec = engine._resolve_vector(rec)
    assert vec is not None and len(vec) == 64
    assert (rec["category"], rec["author"], rec["repo"], rec["task_id"]) == (
        "constraint", "w1", "r", "t",
    )
    assert rec["payload"] == {"k": 1}


def test_query_ranks_by_similarity(engine):
    engine.push_memory("camera frame timeout raised")
    engine.push_memory("tensor alignment must be 64 bytes")
    engine.push_memory("grpc port is 8443")

    results = engine.query_memories("tensor alignment padding", top_k=3)

    assert results[0]["summary"] == "tensor alignment must be 64 bytes"
    sims = [r["similarity"] for r in results]
    assert sims == sorted(sims, reverse=True)


@pytest.mark.parametrize(
    "field,kwarg",
    [
        ("repo", "filter_repo"),
        ("task_id", "filter_task_id"),
        ("category", "filter_category"),
    ],
)
def test_metadata_filters(engine, field, kwarg):
    engine.push_memory("same text", **{field: "keep"})
    engine.push_memory("same text", **{field: "drop"})

    results = engine.query_memories("same text", **{kwarg: "keep"})

    assert len(results) == 1
    rec = {r["id"]: r for r in _records(engine)}[results[0]["id"]]
    assert rec[field] == "keep"


def test_top_k_limits_results(engine):
    for i in range(5):
        engine.push_memory(f"event {i}")
    assert len(engine.query_memories("event", top_k=2)) == 2


def test_query_empty_store(engine):
    assert engine.query_memories("anything") == []


# -- queries with Chinese text: the default model cannot read hanzi -------------------------------

DEFAULT_MODEL_ID = "all-MiniLM-L6-v2"


def _has_hanzi(text):
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


class SpyEmbedder(FakeEmbedder):
    """FakeEmbedder that remembers every text it was asked to encode, call by call."""

    def __init__(self, model_id):
        super().__init__(model_id)
        self.seen = []

    def encode(self, texts):
        self.seen.append(list(texts))
        return super().encode(texts)


@pytest.fixture
def default_model(monkeypatch):
    """The default embedding model, as a user without BLAST_EMBED_MODEL sees it."""
    monkeypatch.delenv("BLAST_EMBED_MODEL", raising=False)
    return SpyEmbedder(DEFAULT_MODEL_ID)


def _push_all(engine, *summaries):
    for s in summaries:
        engine.push_memory(s)


@pytest.mark.parametrize("query", [
    "汇报 tensor alignment padding 结果",
    "tensor 对齐 alignment padding",
    "tensor alignment padding 张量",
])
def test_mixed_chinese_query_is_matched_as_its_non_hanzi_part(default_model, tmp_path, query):
    eng = bound_engine(str(tmp_path), embedder=default_model)
    _push_all(eng, "tensor alignment must be 64 bytes", "grpc port is 8443")
    plain = " ".join(w for w in query.split() if not _has_hanzi(w))
    assert plain == "tensor alignment padding"  # the manual version of the same query
    default_model.seen.clear()

    mixed = eng.query_memories(query, top_k=3)
    sent = [t for call in default_model.seen for t in call]
    default_model.seen.clear()
    manual = eng.query_memories(plain, top_k=3)

    key = lambda rs: [(r["id"], r["similarity"], r["score"]) for r in rs]
    assert key(mixed) == key(manual) and mixed, "the Chinese characters changed the result"
    assert sent and not any(_has_hanzi(t) for t in sent), "a hanzi reached the default model"


@pytest.mark.parametrize("query", [
    "张量对齐要求是多少",
    "汇报结果时先写结论再写依据",
    "汇报结果？",
    "结论，依据。",
    "汇报结果！？",
])
def test_pure_chinese_query_returns_nothing_and_is_not_embedded(default_model, tmp_path, query):
    eng = bound_engine(str(tmp_path), embedder=default_model)
    _push_all(eng, "tensor alignment must be 64 bytes")
    default_model.seen.clear()

    assert eng.query_memories(query, top_k=5) == []
    assert default_model.seen == [], "a query with no English was sent to the model"


@pytest.mark.parametrize("query", [
    "tensor alignment padding",
    "café naïve résumé",
    "sys_gettid rk3588 v2 1 ABC_def",
])
def test_non_chinese_query_reaches_the_model_unchanged(default_model, tmp_path, query):
    eng = bound_engine(str(tmp_path), embedder=default_model)
    _push_all(eng, "tensor alignment must be 64 bytes", "café naïve résumé sys_gettid rk3588")
    default_model.seen.clear()

    eng.query_memories(query, top_k=5)

    assert default_model.seen == [[query]], "the query text the model sees was changed"


def test_accented_and_identifier_query_still_finds_its_memory(default_model, tmp_path):
    eng = bound_engine(str(tmp_path), embedder=default_model)
    _push_all(eng, "grpc port is 8443", "café naïve résumé sys_gettid rk3588 ok")

    results = eng.query_memories("sys_gettid rk3588 café", top_k=2)

    assert results and results[0]["summary"] == "café naïve résumé sys_gettid rk3588 ok"


def test_other_embedding_model_gets_the_chinese_query_as_it_is(monkeypatch, tmp_path):
    monkeypatch.setenv("BLAST_EMBED_MODEL", "bge-m3")
    eng = bound_engine(str(tmp_path), embedder=SpyEmbedder("bge-m3"))
    _push_all(eng, "tensor alignment must be 64 bytes")
    eng.embedder.seen.clear()

    eng.query_memories("张量 tensor alignment", top_k=5)
    eng.query_memories("汇报结果时先写结论", top_k=5)

    assert eng.embedder.seen == [["张量 tensor alignment"], ["汇报结果时先写结论"]]


def test_events_from_other_models_are_skipped(tmp_path):
    a = BlastEngine(str(tmp_path), embedder=FakeEmbedder("model-a"), project="")
    b = BlastEngine(str(tmp_path), embedder=FakeEmbedder("model-b"), project="")
    a.push_event("shared words here")
    b.push_event("shared words here")

    results = a.query_events("shared words")

    assert len(results) == 1
    assert _records(a)[0]["id"] == results[0]["id"]


def test_legacy_records_without_model_are_skipped(engine):
    # The pre-fix fallback wrote all-zero vectors with no model id.
    with open(engine.events_file, "a") as f:
        f.write(json.dumps({"id": "old", "summary": "s", "category": "c", "embedding": [0.0] * 384}) + "\n")
    engine.push_memory("s")
    assert [r["id"] for r in engine.query_memories("s")] != ["old"]
    assert len(engine.query_memories("s")) == 1


def test_truncated_line_is_skipped_and_next_append_survives(engine, caplog):
    engine.push_memory("first good event")
    with open(engine.events_file, "a") as f:
        f.write('{"id": "e_partial", "embed')  # writer died mid-line (no trailing \n)

    # M4: a subsequent append must repair the missing newline so the new record
    # is not concatenated onto the torn line and lost.
    engine.push_memory("second good event")

    results = engine.query_memories("good event", top_k=5)
    assert {r["summary"] for r in results} == {"first good event", "second good event"}
    assert "malformed line" in caplog.text


def test_supersede_memory_folds_and_validates(engine):
    old_id = engine.push_memory("grpc port is 8443", category="config")
    new_id = engine.push_memory("grpc port is 9443", category="config")
    dep_id = engine.push_memory("obsolete flag --legacy", category="config")

    # Supersede old_id -> new_id and deprecate dep_id -> None
    engine.supersede_memory(old_id, new_id, reason="migrated port to 9443")
    engine.supersede_memory(dep_id, None, reason="flag removed")

    # Default active_only=True excludes SUPERSEDED and DEPRECATED memories
    active = engine.query_memories("grpc port flag", top_k=10)
    assert [r["id"] for r in active] == [new_id]

    # active_only=False returns all with derived status
    all_res = {r["id"]: r["status"] for r in engine.query_memories("grpc port flag", top_k=10, active_only=False)}
    assert all_res == {old_id: "SUPERSEDED", new_id: "ACTIVE", dep_id: "DEPRECATED"}

    # M6 validation checks:
    with pytest.raises(SupersedeError, match="unknown memory"):
        engine.supersede_memory("e_does_not_exist", new_id)
    with pytest.raises(SupersedeError, match="already SUPERSEDED"):
        engine.supersede_memory(old_id, new_id)  # double-supersede rejected
    with pytest.raises(SupersedeError, match="already DEPRECATED"):
        engine.supersede_memory(dep_id, new_id)
    with pytest.raises(SupersedeError, match="with itself"):
        engine.supersede_memory(new_id, new_id)
    with pytest.raises(SupersedeError, match="unknown replacement"):
        engine.supersede_memory(new_id, "e_missing_new")
    with pytest.raises(SupersedeError, match="not ACTIVE"):
        engine.supersede_memory(new_id, old_id)  # cycle new_id -> old_id rejected


def test_push_memory_does_not_fold_log_on_normal_write(engine, monkeypatch):
    # N5: normal push_event must be an O(1) append and never fold events.jsonl
    monkeypatch.setattr(
        engine,
        "_load_events",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_load_events called on push_event")),
    )
    eid = engine.push_memory("fast O(1) write")
    assert eid.startswith("e_") and len(eid) == 14


def test_deterministic_learning_id_idempotent_retry(engine):
    # N6: deterministic learning IDs allow Phase-1 retry after a two-file crash
    # without duplicating records or relying on fuzzy cosine matching.
    lid = engine.deterministic_learning_id("b_resolve_01", 0)
    first = engine.push_memory("port changed from 8443 to 9443", event_id=lid, exist_ok=True)
    second = engine.push_memory("port changed from 8443 to 9443 (retry)", event_id=lid, exist_ok=True)
    assert first == lid == second
    assert len(_records(engine)) == 1
    with pytest.raises(ValueError, match="already exists"):
        engine.push_memory("duplicate without exist_ok", event_id=lid, exist_ok=False)


def test_missing_backend_raises_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # import fails
    engine = BlastEngine(str(tmp_path), embedder=LocalEmbedder(), project="")

    with pytest.raises(EmbeddingUnavailable):
        engine.push_memory("x")
    with pytest.raises(EmbeddingUnavailable):
        engine.query_memories("x")
    assert engine.events_file.read_text() == ""


def test_embedder_is_resolved_lazily(tmp_path, monkeypatch):
    import blast.core

    created = []
    monkeypatch.setattr(blast.core, "default_embedder", lambda: created.append(1) or FakeEmbedder())
    engine = bound_engine(str(tmp_path))
    engine.declare_task("t11", title="d")
    engine.get_blackboard_state("t11")
    assert created == []

    engine.push_memory("now we embed")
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


@pytest.fixture
def progress_logging(monkeypatch, request):
    """Keep the fake model tests independent of the Transformers import graph."""
    if getattr(request, "param", "fake") == "real":
        return pytest.importorskip("transformers.utils.logging")

    class Progress:
        enabled = True

        def is_progress_bar_enabled(self):
            return self.enabled

        def enable_progress_bar(self):
            self.enabled = True

        def disable_progress_bar(self):
            self.enabled = False

    logging = Progress()
    monkeypatch.setitem(sys.modules, "transformers.utils", SimpleNamespace(logging=logging))
    return logging


@pytest.mark.parametrize("cached,expected_calls", [(True, [True]), (False, [True, False])])
def test_local_embedder_prefers_cache(monkeypatch, progress_logging, cached, expected_calls):
    fake = _FakeSTModule(cached)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)

    emb = LocalEmbedder("m")
    emb.encode(["a"])
    emb.encode(["b"])  # loaded once, no further lookups

    assert fake.calls == expected_calls


def test_local_embedder_offline_and_uncached(monkeypatch, progress_logging):
    fake = _FakeSTModule(cached=False)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")

    with pytest.raises(EmbeddingUnavailable, match="not in the local cache"):
        LocalEmbedder("m").encode(["a"])
    assert fake.calls == [True]


@pytest.mark.parametrize("progress_logging", ["fake", pytest.param("real", marks=pytest.mark.integration)],
                         indirect=True)
def test_progress_bar_hidden_during_cached_load_only(monkeypatch, request, progress_logging):
    hf_logging = progress_logging
    fake = _FakeSTModule(cached=True)
    seen = []
    real_init = fake.SentenceTransformer.__init__

    def recording_init(self, name, local_files_only=False):
        seen.append(hf_logging.is_progress_bar_enabled())
        real_init(self, name, local_files_only)

    monkeypatch.setattr(fake.SentenceTransformer, "__init__", recording_init)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)
    if not hf_logging.is_progress_bar_enabled():
        request.addfinalizer(hf_logging.disable_progress_bar)
        hf_logging.enable_progress_bar()

    LocalEmbedder("m").encode(["a"])

    assert seen == [False]  # hidden while loading
    assert hf_logging.is_progress_bar_enabled()  # restored afterwards


def test_memory_method_aliases(tmp_path):
    eng = bound_engine(str(tmp_path))
    assert eng.push_event == eng.push_memory
    assert eng.query_events == eng.query_memories
    assert eng.supersede_event == eng.supersede_memory
    assert eng.memories_file == eng.events_file


def test_push_memory_with_memory_dataclass_and_bullet_format(engine):
    from blast import Memory
    from blast.memory import format_memory_bullets

    mem = Memory(
        summary="Always use 64-byte alignment for DMA transfers",
        category="constraint",
        tags=["dma", "npu"],
    )
    mid = engine.push_memory(mem)
    assert mid.startswith("e_")

    res = engine.query_memories("DMA alignment")
    assert len(res) == 1
    assert res[0]["summary"] == mem.summary
    assert res[0]["category"] == "constraint"
    assert res[0]["tags"] == ["dma", "npu"]

    bullets = format_memory_bullets(res)
    assert f"- {mid} [constraint] {mem.summary}" in bullets


def test_push_memory_on_supersede_conflict_ignore(engine):
    # Should not raise SupersedeError when target doesn't exist under on_supersede_conflict="ignore"
    mid = engine.push_memory(
        "New fact superseding stale id",
        supersedes=["e_000000000000"],
        on_supersede_conflict="ignore",
    )
    assert mid.startswith("e_")
    res = engine.query_memories("superseding stale id")
    assert len(res) == 1


def test_push_memory_with_keyword_summary(engine):
    mid = engine.push_memory(summary="Keyword summary test", category="decision")
    assert mid.startswith("e_")
    res = engine.query_memories("Keyword summary test")
    assert len(res) == 1
    assert res[0]["summary"] == "Keyword summary test"
    assert res[0]["category"] == "decision"

