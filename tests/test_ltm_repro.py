import json
import multiprocessing as mp
import os
import signal
import time
import numpy as np
import pytest

from blast import BlastEngine, DuplicateMemoryError, SupersedeError
from fakes import FakeEmbedder, bound_engine


def eng(p):
    return bound_engine(str(p), embedder=FakeEmbedder())


def recs(e):
    return [json.loads(l) for l in open(e.events_file) if l.strip()]


def ids(e, q, **kw):
    return {r["id"] for r in e.query_events(q, top_k=50, gate=False, **kw)}


# =========================================================================
# R1-R4 Peer Review Repros (from b_e64508b0)
# =========================================================================

# R1: fresh engine on an existing log; first write is on_conflict='ignore' -> cache built from 1 entry, keyed as complete
def test_R1_cold_cache_seeded_by_single_push(tmp_path):
    a = eng(tmp_path)
    old = a.push_event("redis cache eviction policy is lru")
    b = eng(tmp_path)  # new process / restart
    b.push_event("postgres vacuum runs nightly", on_conflict="ignore")
    assert old in ids(b, "redis cache eviction"), "pre-existing memory invisible after restart"


# R1b: same via deterministic event_id path (resolve_task learnings)
def test_R1b_cold_cache_via_learning_id(tmp_path):
    a = eng(tmp_path)
    old = a.push_event("redis cache eviction policy is lru")
    b = eng(tmp_path)
    b.push_event("learned thing", event_id="e_0123456789ab", exist_ok=True)
    assert old in ids(b, "redis cache eviction"), "pre-existing memory invisible after learning push"


# R2: another process writes between two of our writes -> our incremental update stamps the cache as current
def test_R2_foreign_append_masked(tmp_path):
    a = eng(tmp_path)
    a.push_event("seed one")
    a.query_events("seed")  # warm cache
    b = eng(tmp_path)
    foreign = b.push_event("kafka partitions set to twelve")
    a.push_event("seed two", on_conflict="ignore")
    assert foreign in ids(a, "kafka partitions"), "foreign write hidden by incremental cache key"
    # and skip_exact misses it too -> duplicate written
    n = len(recs(a))
    a.push_event("kafka partitions set to twelve")
    assert len(recs(a)) == n, "exact duplicate written because cache missed foreign record"


# R3: duplicate id in supersedes -> MEMORY + first SUPERSEDE written, then raise (L2 not fully closed)
def test_R3_duplicate_supersedes(tmp_path):
    e = eng(tmp_path)
    old = e.push_event("old fact")
    n0 = len(recs(e))
    with pytest.raises(SupersedeError):
        e.push_event("new fact", supersedes=[old, old])
    assert len(recs(e)) == n0, f"wrote {len(recs(e))-n0} records before raising"

