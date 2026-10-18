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


def mems(e):
    return {
        json.loads(l)["summary"]
        for l in open(e.events_file)
        if l.strip() and json.loads(l).get("type") == "MEMORY"
    }


def ids(e, q, **kw):
    return {r["id"] for r in e.query_events(q, top_k=50, gate=False, **kw)}


# =========================================================================
# L1-L6 Peer Review Repros (from b_7963d19e)
# =========================================================================

# L1: torn (non-multiple-of-4) sidecar tail misaligns every later vector
def test_L1_torn_sidecar_tail_misaligns(tmp_path):
    e = eng(tmp_path)
    e.push_event("alpha beta gamma")
    with open(e.vecs_file, "ab") as vf:
        vf.write(b"\x00\x00\x80")  # crash mid-float
    eid = e.push_event("delta epsilon zeta")
    rec = [r for r in recs(e) if r["id"] == eid][0]
    got = e._resolve_vector(rec)
    want = FakeEmbedder().encode(["delta epsilon zeta"])[0]
    assert np.allclose(got, want), "stored vector != vector written"


# L2: push_event(supersedes=[bad]) appends MEMORY then raises -> orphan active memory
def test_L2_supersedes_validate_after_write(tmp_path):
    e = eng(tmp_path)
    good = e.push_event("old fact one")
    n0 = len(recs(e))
    with pytest.raises(SupersedeError):
        e.push_event("new fact", supersedes=[good, "e_000000000000"])
    assert len(recs(e)) == n0, "records written despite SupersedeError"


# L3: skip_exact hit silently drops tags/supersedes
def test_L3_skip_exact_drops_supersedes(tmp_path):
    e = eng(tmp_path)
    old = e.push_event("use flag --x")
    keep = e.push_event("prefer flag --y")
    r = e.push_event("prefer flag --y", supersedes=[old])
    assert r == keep
    st = {m["id"]: m["status"] for m in e.query_events("flag", active_only=False)}
    assert st[old] == "SUPERSEDED", "caller asked to supersede old; silently ignored"


# L4: default push_event refolds the whole log on every write (N5 regression)
def test_L4_default_push_is_O_n(tmp_path):
    e = eng(tmp_path)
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
    e = eng(p)
    try:
        q.put(e.push_event("shared identical lesson text", on_conflict="raise"))
    except DuplicateMemoryError:
        q.put("DUP")


# L5: on_conflict='raise' check runs outside LOCK_EX -> concurrent duplicates
def test_L5_raise_toctou(tmp_path):
    import fakes

    orig = fakes.FakeEmbedder.encode
    ctx = mp.get_context("fork")

    def slow(self, t):
        time.sleep(0.3)
        return orig(self, t)

    fakes.FakeEmbedder.encode = slow
    e = eng(tmp_path)
    e.push_event("unrelated seed")
    q = ctx.Queue()
    ps = [ctx.Process(target=_raiser, args=(tmp_path, q)) for _ in range(2)]
    [p.start() for p in ps]
    [p.join() for p in ps]
    fakes.FakeEmbedder.encode = orig
    out = [q.get() for _ in ps]
    assert out.count("DUP") >= 1, f"both writers succeeded: {out}"


# L6: IDF over filtered pool -> exact-symbol match can't clear gate in small scope
def test_L6_idf_on_filtered_pool(tmp_path):
    e = eng(tmp_path)
    tid = e.push_event("sys_gettid returns ENOSYS on rk3588", repo="k")
    for i in range(30):
        e.push_event(f"unrelated note {i} about build caching", repo="other")
    q = "why does sys_gettid fail on rk3588 boards"
    full = {r["id"]: r for r in e.query_events(q, gate=False)}
    scoped = {r["id"]: r for r in e.query_events(q, filter_repo="k", gate=False)}
    assert abs(full[tid]["idf_cov"] - scoped[tid]["idf_cov"]) < 0.05, "same doc, same query, different lexical score by filter"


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


# R1b: same via deterministic event_id path (resolve_topic / complete_task learnings)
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


# R4: lease expires while w1 is writing learnings; w2 claims -> w1 rejected but its learnings persist,
# and w2's learnings collide on deterministic_learning_id(task_id, idx) and are dropped
def test_R4_complete_task_race(tmp_path):
    e = eng(tmp_path)
    e.register_task("t1", {"x": 1})
    e.claim_task("w1", lease_secs=0)
    time.sleep(0.01)
    orig = e.push_event

    def racing(*a, **k):
        r = orig(*a, **k)
        if k.get("author") == "w1":
            assert e.claim_task("w2") is not None
        return r

    e.push_event = racing
    ok1 = e.complete_task("t1", "w1", {}, learnings=[{"summary": "w1 stale lesson"}])
    e.push_event = orig
    ok2 = e.complete_task("t1", "w2", {}, learnings=[{"summary": "w2 real lesson"}])
    mem = {r["summary"] for r in recs(e) if r.get("type") == "MEMORY"}
    assert (ok1, ok2) == (False, True)
    assert "w1 stale lesson" not in mem and "w2 real lesson" in mem, f"memories={mem}"


# =========================================================================
# T1-T3 Peer Review Repros (from b_4eeb8e96)
# =========================================================================

def _setup_t(tmp_path):
    e = eng(tmp_path)
    e.push_event("pre-existing fact")
    e.register_task("t1", {"x": 1})
    e.claim_task("w1", lease_secs=0)
    time.sleep(0.01)
    return e


# T1: rollback truncates events.jsonl -> destroys another agent's memory written during Phase 1
def test_T1_rollback_destroys_foreign_memory(tmp_path):
    e = _setup_t(tmp_path)
    other = eng(tmp_path)
    orig = e.push_event

    def racing(*a, **k):
        r = orig(*a, **k)
        if k.get("author") == "w1":
            other.push_event("foreign agent memory written concurrently")
            e.claim_task("w2")
        return r

    e.push_event = racing
    assert e.complete_task("t1", "w1", {}, learnings=[{"summary": "w1 lesson"}]) is False
    assert "foreign agent memory written concurrently" in mems(e), f"foreign memory deleted: {mems(e)}"


# T2: foreign write between the unlocked size snapshot and Phase 1 is also deleted
def test_T2_unlocked_snapshot(tmp_path):
    e = _setup_t(tmp_path)
    other = eng(tmp_path)
    orig_stat_push = e.push_event
    first = {"done": False}

    def racing(*a, **k):
        if not first["done"]:
            first["done"] = True
            other.push_event("foreign memory before our first learning")
        r = orig_stat_push(*a, **k)
        e.claim_task("w2")
        return r

    e.push_event = racing
    e.complete_task("t1", "w1", {}, learnings=[{"summary": "w1 lesson"}])
    assert "foreign memory before our first learning" in mems(e), f"deleted: {mems(e)}"


# T3: a SUPERSEDE by another agent in the window is erased -> retired memory silently resurrected
def test_T3_rollback_resurrects_superseded(tmp_path):
    e = _setup_t(tmp_path)
    other = eng(tmp_path)
    victim = other.push_event("old wrong config value")
    orig = e.push_event

    def racing(*a, **k):
        r = orig(*a, **k)
        if k.get("author") == "w1":
            other.supersede_event(victim, reason="was wrong")
            e.claim_task("w2")
        return r

    e.push_event = racing
    e.complete_task("t1", "w1", {}, learnings=[{"summary": "w1 lesson"}])
    st = {r["id"]: r["status"] for r in eng(tmp_path).query_events("config value", active_only=False, gate=False)}
    assert st.get(victim) == "DEPRECATED", f"supersede erased, victim is {st.get(victim)}"


# =========================================================================
# T4-T5 Peer Review Repros (from b_4db19c15)
# =========================================================================

# T4: winner completes first with its learnings; loser's Phase-1 push hits exist_ok on the same
#     deterministic ID, then loser's rollback deletes the WINNER's learning by ID
def test_T4_rollback_deletes_winner_learning(tmp_path):
    e = eng(tmp_path)
    w2 = eng(tmp_path)
    e.register_task("t1", {})
    e.claim_task("w1", lease_secs=0)
    time.sleep(0.01)
    orig = e.push_event
    fired = {"x": False}

    def racing(*a, **k):
        if not fired["x"]:
            fired["x"] = True
            assert w2.claim_task("w2") is not None
            assert w2.complete_task("t1", "w2", {}, learnings=[{"summary": "winner lesson"}])
        return orig(*a, **k)

    e.push_event = racing
    assert e.complete_task("t1", "w1", {}, learnings=[{"summary": "loser lesson"}]) is False
    assert "winner lesson" in mems(e), f"winner's committed learning deleted: {mems(e)}"


def _rollback_child(p):
    e = eng(p)
    e.register_task("t1", {})
    e.claim_task("w1", lease_secs=0)
    time.sleep(0.01)
    orig = e.push_event

    def racing(*a, **k):
        r = orig(*a, **k)
        e.claim_task("w2")
        return r

    e.push_event = racing
    e.complete_task("t1", "w1", {}, learnings=[{"summary": "doomed lesson"}])


# T5: rollback rewrites events.jsonl in place (truncate(0) + rewrite); a crash mid-rewrite loses the log
def test_T5_crash_during_rewrite_loses_log(tmp_path):
    e = eng(tmp_path)
    with open(e.events_file, "a") as f:  # 200k pre-existing records, written directly for speed
        for i in range(200_000):
            f.write(json.dumps({"id": f"e_{i:012x}", "type": "MEMORY", "summary": f"fact {i}", "embed_model": "fake-bow"}) + "\n")
    n0 = sum(1 for _ in open(e.events_file))
    ctx = mp.get_context("fork")
    p = ctx.Process(target=_rollback_child, args=(tmp_path,))
    p.start()
    t0 = time.time()
    while time.time() - t0 < 20:
        if os.path.getsize(e.events_file) < 1000:  # truncate(0) happened, rewrite in progress
            os.kill(p.pid, signal.SIGKILL)
            break
        time.sleep(0.0005)
    p.join()
    n1 = sum(1 for _ in open(e.events_file))
    assert n1 >= n0, f"log lost {n0 - n1} of {n0} records after crash during rollback rewrite"

