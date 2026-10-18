import json
import math
import os
import time
from pathlib import Path

import numpy as np
import pytest

from blast import BlastEngine, DuplicateMemoryError, SupersedeError
from blast.core import (
    code_dual_tokenize,
    jaccard_sim,
    normalize_exact_text,
    split_clauses,
)
from fakes import FakeEmbedder, bound_engine


def _records(engine):
    if not engine.events_file.exists():
        return []
    return [json.loads(l) for l in engine.events_file.read_text().splitlines() if l.strip()]


def test_tokenization_and_helpers():
    # Intact identifier + subsplit tokens
    tokens = code_dual_tokenize("RK3588 NPU DMA sys_gettid camelCaseToken")
    assert "rk3588" in tokens
    assert "npu" in tokens
    assert "dma" in tokens
    assert "sys_gettid" in tokens
    assert "sys" in tokens
    assert "gettid" in tokens
    assert "camelcase" in tokens or "camel" in tokens
    assert "token" in tokens

    # Normalization
    assert normalize_exact_text("  Default  gRPC \t port   is 8443 \n") == "default grpc port is 8443"

    # Clause splitting
    clauses = split_clauses("RK3588 DMA crashes. Verify gRPC port 9443;\nAvoid SQLite WAL on NFS")
    assert len(clauses) == 3
    assert clauses[0] == "RK3588 DMA crashes"
    assert clauses[1] == "Verify gRPC port 9443"
    assert clauses[2] == "Avoid SQLite WAL on NFS"

    # Jaccard similarity
    assert jaccard_sim({"a", "b"}, {"b", "c"}) == 1.0 / 3.0
    assert jaccard_sim(set(), {"a"}) == 0.0


def test_sidecar_binary_layout_and_slicing(engine):
    eid1 = engine.push_event("First event summary", category="constraint")
    eid2 = engine.push_event("Second event summary", category="gotcha")

    records = _records(engine)
    assert len(records) == 2

    # Sidecar file exists and contains exactly 2 * 64 float32 floats = 128 * 4 bytes
    assert engine.vecs_file.exists()
    assert engine.vecs_file.stat().st_size == 2 * 64 * 4

    assert records[0]["id"] == eid1
    assert records[0]["vec_offset"] == 0
    assert records[0]["vec_dim"] == 64
    assert "embedding" not in records[0]

    assert records[1]["id"] == eid2
    assert records[1]["vec_offset"] == 64
    assert records[1]["vec_dim"] == 64

    # Direct binary verification
    all_floats = np.fromfile(engine.vecs_file, dtype=np.float32)
    assert len(all_floats) == 128

    v1 = engine._resolve_vector(records[0])
    v2 = engine._resolve_vector(records[1])
    assert v1 is not None and len(v1) == 64
    assert v2 is not None and len(v2) == 64
    assert np.allclose(all_floats[:64], v1)
    assert np.allclose(all_floats[64:], v2)


def test_sidecar_crash_tail_bypass(engine):
    # Step 1: push normal event
    eid1 = engine.push_event("Normal first event")
    rec1 = _records(engine)[0]
    assert rec1["vec_offset"] == 0
    assert rec1["vec_dim"] == 64

    # Step 2: simulate crash after Step 1 of a write: unreferenced bytes appended to vecs_file
    crash_floats = np.ones(10, dtype=np.float32)
    with open(engine.vecs_file, "ab") as vf:
        vf.write(crash_floats.tobytes())

    current_size = engine.vecs_file.stat().st_size
    assert current_size == (64 + 10) * 4

    # Step 3: next push_event must start its vec_offset at current EOF (74), bypassing crash tail
    eid2 = engine.push_event("Normal second event")
    rec2 = _records(engine)[1]
    assert rec2["id"] == eid2
    assert rec2["vec_offset"] == 74
    assert rec2["vec_dim"] == 64

    v2 = engine._resolve_vector(rec2)
    assert v2 is not None and len(v2) == 64


def test_backward_compatibility_inline_embeddings(engine):
    # Legacy record with inline embedding and no vec_offset/vec_dim
    fake_vec = [0.0] * 64
    fake_vec[5] = 1.0
    legacy_rec = {
        "id": "e_legacy0001",
        "type": "MEMORY",
        "category": "architecture",
        "summary": "Legacy memory with inline vector",
        "author": "old-agent",
        "embed_model": "fake-bow",
        "embedding": fake_vec,
        "timestamp": 1000.0,
    }
    with open(engine.events_file, "a") as f:
        f.write(json.dumps(legacy_rec) + "\n")

    # Push a modern event with sidecar
    eid = engine.push_event("Modern memory with sidecar vector")

    results = engine.query_events("Legacy memory", top_k=5, gate=False)
    ids = [r["id"] for r in results]
    assert "e_legacy0001" in ids
    assert eid in ids

    # Superseding a legacy record works seamlessly
    sid = engine.supersede_event("e_legacy0001", eid, reason="modernized")
    assert sid.startswith("e_")

    active_ids = [r["id"] for r in engine.query_events("Legacy memory", top_k=5, gate=False)]
    assert "e_legacy0001" not in active_ids
    assert eid in active_ids


def test_find_similar_memories(engine):
    eid1 = engine.push_event(
        "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
        workspace="/ws/prod",
        repo="vision-driver",
        tags=["rockchip", "dma"],
    )
    # Different repo in same workspace
    eid2 = engine.push_event(
        "gRPC HTTP2 streams max concurrency set to 100.",
        workspace="/ws/prod",
        repo="rpc-gateway",
    )
    # Different workspace
    eid3 = engine.push_event(
        "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
        workspace="/ws/other",
        repo="vision-driver",
    )

    # Paraphrase with sufficient overlap for bag-of-words FakeEmbedder
    sims = engine.find_similar_memories(
        "RK3588 NPU DMA driver fails when tensor dims not 64 bytes.",
        workspace="/ws/prod",
        repo="vision-driver",
        tags=["dma"],
    )
    assert len(sims) == 1
    assert sims[0]["id"] == eid1
    assert sims[0]["workspace"] == "/ws/prod"
    assert sims[0]["repo"] == "vision-driver"
    assert sims[0]["similarity"] >= 0.55
    assert sims[0]["jaccard"] >= 0.30

    # Query in rpc-gateway should find eid2, not eid1
    sims_rpc = engine.find_similar_memories(
        "gRPC HTTP2 streams max concurrency set to 100.",
        workspace="/ws/prod",
        repo="rpc-gateway",
    )
    assert len(sims_rpc) == 1
    assert sims_rpc[0]["id"] == eid2


def test_on_conflict_skip_exact(engine):
    eid1 = engine.push_event(
        "Default gRPC port is 8443",
        workspace="/ws/prod",
        repo="rpc-gateway",
        on_conflict="skip_exact",
    )

    # Identical normalized text in same scope: skipped and returns eid1
    eid1_retry = engine.push_event(
        "  default   grpc  port is  8443 \n",
        workspace="/ws/prod",
        repo="rpc-gateway",
        on_conflict="skip_exact",
    )
    assert eid1_retry == eid1
    assert len(_records(engine)) == 1
    assert engine.vecs_file.stat().st_size == 64 * 4  # no duplicate vector appended

    # Parameter update: text is not identical -> NOT skipped, new event created
    eid2 = engine.push_event(
        "Default gRPC port is 9443",
        workspace="/ws/prod",
        repo="rpc-gateway",
        on_conflict="skip_exact",
    )
    assert eid2 != eid1
    assert len(_records(engine)) == 2
    assert engine.vecs_file.stat().st_size == 128 * 4

    # Same text but different repo scope -> NOT skipped
    eid3 = engine.push_event(
        "Default gRPC port is 8443",
        workspace="/ws/prod",
        repo="auth-service",
        on_conflict="skip_exact",
    )
    assert eid3 != eid1
    assert len(_records(engine)) == 3


def test_on_conflict_ignore(engine):
    eid1 = engine.push_event(
        "Repeatable observation statement",
        workspace="/ws",
        repo="r",
        on_conflict="ignore",
    )
    eid2 = engine.push_event(
        "Repeatable observation statement",
        workspace="/ws",
        repo="r",
        on_conflict="ignore",
    )
    assert eid1 != eid2
    assert len(_records(engine)) == 2


def test_on_conflict_raise(engine):
    engine.push_event(
        "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
        workspace="/ws/ind",
        repo="vision-driver",
        tags=["rockchip", "dma"],
    )

    with pytest.raises(DuplicateMemoryError) as exc_info:
        engine.push_event(
            "RK3588 NPU DMA driver fails when tensor dims not 64 bytes.",
            workspace="/ws/ind",
            repo="vision-driver",
            tags=["dma"],
            on_conflict="raise",
        )
    assert len(exc_info.value.candidates) >= 1
    assert exc_info.value.candidates[0]["workspace"] == "/ws/ind"

    # Invalid policy raises ValueError
    with pytest.raises(ValueError, match="invalid on_conflict policy"):
        engine.push_event("text", on_conflict="invalid_mode")


def test_push_event_with_supersedes(engine):
    old1 = engine.push_event("Initial flag --enable-fast-path is default")
    old2 = engine.push_event("Secondary flag --experimental is default")

    new_id = engine.push_event(
        "Consolidated flag --fast-mode replaces fast-path and experimental",
        supersedes=[old1, old2],
    )
    assert new_id.startswith("e_")

    # active_only query returns only new_id
    active = engine.query_events("flag default", top_k=5, active_only=True)
    assert [r["id"] for r in active] == [new_id]

    # active_only=False confirms old memories have status SUPERSEDED
    all_res = {r["id"]: r for r in engine.query_events("flag default", top_k=5, active_only=False)}
    assert all_res[old1]["status"] == "SUPERSEDED"
    assert all_res[old2]["status"] == "SUPERSEDED"


def test_multi_clause_query_decomposition(engine):
    eid1 = engine.push_event("RK3588 NPU tensor DMA requires 64-byte alignment")
    eid2 = engine.push_event("Internal gRPC server default port migrated to 9443")
    eid3 = engine.push_event("SQLite WAL mode fails on NFS shared mounts")

    # Multi-goal query with 3 clauses
    query = "RK3588 DMA alignment; check gRPC port 9443; avoid SQLite WAL on NFS"
    results = engine.query_events(query, top_k=3)
    assert len(results) == 3
    result_ids = {r["id"] for r in results}
    assert result_ids == {eid1, eid2, eid3}

    # Verify score fields
    for r in results:
        assert "score" in r
        assert "cos_sim" in r
        assert "idf_cov" in r
        assert r["similarity"] == r["cos_sim"]
        assert r["score"] >= r["cos_sim"]


def test_code_aware_bm25_idf_ranking(engine):
    eid_exact = engine.push_event(
        "glibc 2.28 lacks gettid wrapper; call syscall(SYS_gettid) directly.",
        tags=["glibc", "sys_gettid"],
    )
    eid_generic = engine.push_event(
        "Direct syscall invocation is required on older Linux kernels.",
        tags=["syscall"],
    )

    # Query with specific code identifier
    results = engine.query_events("sys_gettid syscall libc", top_k=2)
    assert len(results) >= 1
    assert results[0]["id"] == eid_exact
    assert results[0]["idf_cov"] > 0.0


def test_provisional_gate_rejects_noise(engine):
    engine.push_event("RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.")
    engine.push_event("Internal gRPC server default port migrated to 9443")

    # Noise query sharing 0 words or semantics
    noise_q = "completely unrelated biological photosynthesis chlorophyl"
    results_gated = engine.query_events(noise_q, top_k=5, gate=True)
    assert results_gated == []

    # With gate=False, returns top results even with low scores
    results_ungated = engine.query_events(noise_q, top_k=2, gate=False)
    assert len(results_ungated) == 2


def test_fold_cache_hit_and_invalidation(engine):
    engine.push_event("Initial event for cache test")
    assert engine._fold_cache is not None
    key1 = engine._fold_cache["key"]

    # Query reuses cache
    engine.query_events("Initial event")
    assert engine._fold_cache["key"] == key1

    # Writing new event updates cache with new key (L4 O(1) incremental update)
    engine.push_event("Second event modifying size")
    assert engine._fold_cache is not None
    key2 = engine._fold_cache["key"]
    assert key2 != key1

    # Next query reuses updated cache
    engine.query_events("Second event")
    assert engine._fold_cache["key"] == key2

    # External append (foreign process) triggers cache reload on size mismatch
    with open(engine.events_file, "a") as f:
        f.write("\n")
    engine.query_events("Second event")
    assert engine._fold_cache["key"] != key2


def test_render_memory_view(engine):
    eid1 = engine.push_event(
        "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
        category="constraint",
        workspace="/ws/prod",
        repo="vision-driver",
        tags=["rockchip", "dma"],
    )
    eid2 = engine.push_event(
        "Default gRPC port changed to 9443.",
        category="config",
        workspace="/ws/prod",
        repo="rpc-gateway",
    )
    eid_old = engine.push_event(
        "Obsolete configuration parameter",
        category="config",
        workspace="/ws/prod",
        repo="rpc-gateway",
    )
    engine.supersede_event(eid_old, None, reason="deprecated")

    # Render memory view
    md_content = engine.render_memory_view()
    assert engine.memory_md_file.exists()
    assert f"[{eid1}]" in md_content
    assert f"[{eid2}]" in md_content
    # Deprecated memory should be omitted
    assert f"[{eid_old}]" not in md_content

    # Scope and category headings
    assert "## Scope: `/ws/prod` | `vision-driver`" in md_content
    assert "## Scope: `/ws/prod` | `rpc-gateway`" in md_content
    assert "### `constraint`" in md_content
    assert "### `config`" in md_content
    assert "(tags: dma, rockchip)" in md_content

    # Lazy check: file mtime not changed on repeated read
    mtime_before = engine.memory_md_file.stat().st_mtime_ns
    time.sleep(0.01)
    md_lazy = engine.render_memory_view()
    mtime_after = engine.memory_md_file.stat().st_mtime_ns
    assert md_lazy == md_content
    assert mtime_before == mtime_after

    # Force check: force=True rewrites file
    md_force = engine.render_memory_view(force=True)
    assert md_force == md_content

    # Dual-target resolver works for MEMORY.md
    res = engine.resolve_ref("MEMORY.md")
    assert res is not None
    assert res["type"] == "file"
    assert "BLAST Active Long-Term Memory" in res["content"]


@pytest.mark.model
def test_real_model_find_similar_and_query(tmp_path):
    pytest.importorskip("sentence_transformers")
    from blast.embeddings import LocalEmbedder

    embedder = LocalEmbedder()
    engine = BlastEngine(root_dir=str(tmp_path), embedder=embedder)

    eid1 = engine.push_event(
        "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
        workspace="/ws/prod",
        repo="vision-driver",
        tags=["rockchip", "dma"],
    )

    # Real semantic paraphrase: no exact token match on multiple/dims/crashes
    paraphrase = "NPU DMA driver faults if tensor dimension is not a multiple of 64 bytes."
    sims = engine.find_similar_memories(
        paraphrase,
        workspace="/ws/prod",
        repo="vision-driver",
        tags=["dma"],
    )
    assert len(sims) == 1
    assert sims[0]["id"] == eid1
    # Real model semantic cosine similarity > 0.80
    assert sims[0]["similarity"] > 0.80

    # Query with hybrid retrieval
    results = engine.query_events("RK3588 NPU DMA tensor alignment", top_k=3)
    assert len(results) == 1
    assert results[0]["id"] == eid1


def test_turn_1_ltm_injection_and_dashboard_memory_md(engine):
    from blast.dashboard import replay_blackboard

    # 1. Push an event in scope
    eid = engine.push_event(
        "Always use O_DIRECT with 4096-byte aligned buffers",
        workspace="/ws/alpha",
        repo="storage-engine",
        tags=["io", "alignment"],
    )

    # 2. Declare a topic
    engine.declare_topic(
        topic="t_storage_fix",
        title="Fix Direct I/O",
        target="Ensure disk write speed reaches target throughput",
    )

    # 3. get_topic_turn_context without include_ltm
    ctx_plain = engine.get_topic_turn_context("t_storage_fix")
    assert "ltm_source" not in ctx_plain

    # 4. get_topic_turn_context with include_ltm=True for Turn 1
    ctx_ltm = engine.get_topic_turn_context(
        "t_storage_fix",
        workspace="/ws/alpha",
        repo="storage-engine",
        include_ltm=True,
    )
    assert ctx_ltm["ltm_source"] == "memory_md_scope"
    assert len(ctx_ltm["ltm_memories"]) == 1
    assert ctx_ltm["ltm_refs"] == [eid]

    # 5. Dashboard replay picks up MEMORY.md if rendered
    engine.render_memory_view()
    state = replay_blackboard(engine.blackboard_file, engine.refs_dir, memory_md=engine.memory_md_file)
    assert "MEMORY.md" in state["files"]
    assert state["files"]["MEMORY.md"]["path"] == "MEMORY.md"
    assert "Always use O_DIRECT" in state["files"]["MEMORY.md"]["content"]


# =========================================================================
# PEER REVIEW REGRESSION TESTS (L1-L6 & L9)
# =========================================================================

def _recs(e):
    if not e.events_file.exists():
        return []
    return [json.loads(l) for l in open(e.events_file) if l.strip()]


def test_L1_torn_sidecar_tail_misaligns(tmp_path):
    """L1: Torn sidecar tail (non-multiple-of-4) must be truncated/aligned so subsequent vectors match."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.push_event("alpha beta gamma")
    with open(e.vecs_file, "ab") as vf:
        vf.write(b"\x00\x00\x80")  # crash mid-float (3 bytes)
    eid = e.push_event("delta epsilon zeta")
    rec = [r for r in _recs(e) if r["id"] == eid][0]
    got = e._resolve_vector(rec)
    want = FakeEmbedder().encode(["delta epsilon zeta"])[0]
    assert np.allclose(got, want), "stored vector != vector written"


def test_L2_supersedes_validate_before_write(tmp_path):
    """L2: push_event(supersedes=[bad]) must validate all targets before writing anything."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    good = e.push_event("old fact one")
    n0 = len(_recs(e))
    with pytest.raises(SupersedeError):
        e.push_event("new fact", supersedes=[good, "e_000000000000"])
    assert len(_recs(e)) == n0, "records written despite SupersedeError"


def test_L3_skip_exact_applies_supersedes(tmp_path):
    """L3: skip_exact hit must still apply supersedes against the existing ID."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    old = e.push_event("use flag --x")
    keep = e.push_event("prefer flag --y")
    r = e.push_event("prefer flag --y", supersedes=[old])
    assert r == keep
    st = {m["id"]: m["status"] for m in e.query_events("flag", active_only=False)}
    assert st[old] == "SUPERSEDED", "caller asked to supersede old; silently ignored"


def test_L4_default_push_is_O_1(tmp_path):
    """L4: default push_event must not refold the log on every write."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    calls = {"n": 0}
    orig = e._load_events

    def counted(f):
        calls["n"] += 1
        return orig(f)

    e._load_events = counted
    for i in range(20):
        e.push_event(f"fact number {i}")
    assert calls["n"] == 0, f"default push folded log {calls['n']} times in 20 writes"


def _raiser(p, q):
    e = bound_engine(str(p), embedder=FakeEmbedder())
    try:
        q.put(e.push_event("shared identical lesson text", on_conflict="raise"))
    except DuplicateMemoryError:
        q.put("DUP")


def test_L5_raise_toctou(tmp_path):
    """L5: on_conflict='raise' check runs under LOCK_EX preventing concurrent duplicates."""
    import multiprocessing as mp
    from tests import fakes
    orig = fakes.FakeEmbedder.encode
    ctx = mp.get_context("fork")

    def slow(self, t):
        time.sleep(0.3)
        return orig(self, t)

    fakes.FakeEmbedder.encode = slow
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.push_event("unrelated seed")
    q = ctx.Queue()
    ps = [ctx.Process(target=_raiser, args=(tmp_path, q)) for _ in range(2)]
    for p in ps:
        p.start()
    for p in ps:
        p.join()
    fakes.FakeEmbedder.encode = orig
    out = [q.get() for _ in ps]
    assert out.count("DUP") >= 1, f"both writers succeeded: {out}"


def test_L6_idf_on_corpus_not_filtered_pool(tmp_path):
    """L6: IDF coverage must be computed over corpus, invariant to scope filter."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    tid = e.push_event("sys_gettid returns ENOSYS on rk3588", repo="k")
    for i in range(30):
        e.push_event(f"unrelated note {i} about build caching", repo="other")
    q = "why does sys_gettid fail on rk3588 boards"
    full = {r["id"]: r for r in e.query_events(q, gate=False)}
    scoped = {r["id"]: r for r in e.query_events(q, filter_repo="k", gate=False)}
    assert abs(full[tid]["idf_cov"] - scoped[tid]["idf_cov"]) < 0.05, "same doc, same query, different lexical score by filter"


def test_L9_complete_task_learnings_hook(tmp_path):
    """L9: complete_task must consolidate learnings into events.jsonl with deterministic IDs."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.register_task("task_deploy", "Deploy application")
    e.claim_task("worker_1")
    learnings = [
        {"summary": "Never mount NFS with async on SQLite databases", "tags": ["nfs", "sqlite"]},
        {"summary": "Always run health check after migration", "tags": ["migration"]},
    ]
    ok = e.complete_task(
        "task_deploy",
        "worker_1",
        output={"status": "ok"},
        learnings=learnings,
    )
    assert ok is True
    # Verify events written
    mems = list(e.get_active_memories().values()) if hasattr(e, "get_active_memories") else e.query_events("NFS SQLite")
    assert len(mems) >= 1
    # Check deterministic learning IDs
    id0 = e.deterministic_learning_id(e._learning_source("task_deploy"), 0)
    id1 = e.deterministic_learning_id(e._learning_source("task_deploy"), 1)
    res0 = e.resolve_ref(id0)
    res1 = e.resolve_ref(id1)
    assert res0 is not None and res0["record"]["summary"] == "Never mount NFS with async on SQLite databases"
    assert res1 is not None and res1["record"]["summary"] == "Always run health check after migration"


