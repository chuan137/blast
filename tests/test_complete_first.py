"""Complete-first ordering (t_3d98e3e4): commit under the owning file's lock, push learnings after."""
import json
import re
from pathlib import Path

import pytest

from blast.core import TopicClosedError
from fakes import FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _bytes(e):
    return (Path(e.events_file).read_bytes(), Path(e.vecs_file).read_bytes() if Path(e.vecs_file).exists() else b"")


def _events(e):
    return [json.loads(l) for l in open(e.events_file) if l.strip()] if Path(e.events_file).exists() else []


def test_concurrent_resolve_loser_leaves_no_learnings(engine):
    """A second resolver arriving after the first has committed (but before its pushes
    finish) is refused and writes nothing; the events match the committed record."""
    engine.declare_topic("tp", title="T", budget_max_turns=3)
    real_push = engine.push_event
    refused = []

    def push_then_race(*a, **kw):
        engine.push_event = real_push
        try:
            engine.resolve_topic("tp", "loser", learnings=[{"summary": "loser text"}])
        except TopicClosedError:
            refused.append(1)
        return real_push(*a, **kw)

    engine.push_event = push_then_race
    engine.resolve_topic("tp", "winner", learnings=[{"summary": "winner text"}])
    engine.push_event = real_push
    assert refused
    bb = [json.loads(l) for l in open(engine.blackboard_file)]
    resolves = [r for r in bb if r["action"] == "RESOLVE_TOPIC"]
    assert len(resolves) == 1
    ev = {r["id"]: r["summary"] for r in _events(engine)}
    assert [ev[i] for i in resolves[0]["learning_ids"]] == ["winner text"]
    assert list(ev.values()) == ["winner text"]


def test_crash_after_commit_recovers_each_id_once(engine):
    engine.declare_topic("tp", title="T", budget_max_turns=3)
    real_push = engine.push_event

    def boom(*a, **kw):
        raise KeyboardInterrupt("crash after RESOLVE_TOPIC")

    engine.push_event = boom
    with pytest.raises(KeyboardInterrupt):
        engine.resolve_topic("tp", "done", learnings=[{"summary": "one"}, {"summary": "two"}])
    engine.push_event = real_push
    assert _events(engine) == []
    engine.recover_learnings()
    engine.recover_learnings()
    assert sorted(r["summary"] for r in _events(engine)) == ["one", "two"]


def test_append_only_logs_have_no_runtime_truncate_or_replace():
    """events.jsonl, events.vecs.f32 and blackboard.jsonl are only ever appended to."""
    core = Path(__file__).resolve().parent.parent / "blast" / "core"
    bad = []
    for name in ("memory.py", "blackboard.py"):
        for n, line in enumerate((core / name).read_text().splitlines(), 1):
            if re.search(r"\.truncate\(|os\.replace\(", line) and "memory_md" not in line and "tmp_file, self.memory" not in line:
                bad.append(f"{name}:{n}: {line.strip()}")
    assert not bad, "\n".join(bad)


# --- spawn-process versions: these exercise the per-file flocks for real ---
import multiprocessing as mp
import time

ctx = mp.get_context("spawn")


def _foreign_push(root, started):
    e = bound_engine(root, embedder=FakeEmbedder())
    started.set()
    e.push_event("foreign memory during w1 pushes", on_conflict="ignore")


def _resolver(root, name, barrier, out):
    e = bound_engine(root, embedder=FakeEmbedder())
    barrier.wait(30)
    try:
        e.resolve_topic("tp", name, learnings=[{"summary": f"{name} text"}])
        out.put((name, "ok"))
    except TopicClosedError:
        out.put((name, "closed"))


def _recoverer(root, barrier, out):
    e = bound_engine(root, embedder=FakeEmbedder())
    barrier.wait(30)
    out.put(e.recover_learnings())


def _join(procs):
    for p in procs:
        p.join(60)
        assert p.exitcode == 0


def _mems(e):
    return [r["summary"] for r in _events(e) if r.get("type") == "MEMORY"]


def test_post_commit_window_foreign_memory_kept(tmp_path):
    """w1 has committed RESOLVE_TOPIC; while its pushes run, another process writes."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.push_event("pre-existing fact")
    e.declare_topic("tp", title="T", budget_max_turns=3)
    real_push, state = e.push_event, {}

    def hooked(*a, **kw):
        if not state:
            started = ctx.Event()
            p = ctx.Process(target=_foreign_push, args=(str(tmp_path), started))
            p.start()
            state["p"] = p
            assert started.wait(30)
            time.sleep(0.5)
        return real_push(*a, **kw)

    e.push_event = hooked
    e.resolve_topic("tp", "done", learnings=[{"summary": "w1 lesson"}])
    e.push_event = real_push
    _join([state["p"]])
    assert {"pre-existing fact", "w1 lesson", "foreign memory during w1 pushes"} <= set(_mems(e))


def test_spawn_concurrent_resolve_exactly_one_winner(tmp_path):
    root = str(tmp_path)
    bound_engine(root, embedder=FakeEmbedder()).declare_topic("tp", title="T", budget_max_turns=3)
    barrier, out = ctx.Barrier(2), ctx.Queue()
    procs = [ctx.Process(target=_resolver, args=(root, n, barrier, out)) for n in ("a", "b")]
    for p in procs:
        p.start()
    _join(procs)
    res = dict(out.get(timeout=5) for _ in range(2))
    assert sorted(res.values()) == ["closed", "ok"]
    winner = next(n for n, v in res.items() if v == "ok")
    e = bound_engine(root, embedder=FakeEmbedder())
    assert _mems(e) == [f"{winner} text"]


def test_spawn_recovery_racing_recovery_and_live_pushes(tmp_path):
    root = str(tmp_path)
    e = bound_engine(root, embedder=FakeEmbedder())
    e.declare_topic("tp", title="T", budget_max_turns=3)
    real_push = e.push_event

    def boom(*a, **kw):
        raise KeyboardInterrupt("crash after RESOLVE_TOPIC")

    e.push_event = boom
    with pytest.raises(KeyboardInterrupt):
        e.resolve_topic("tp", "done", learnings=[{"summary": "one"}, {"summary": "two"}])
    e.push_event = real_push
    barrier, out = ctx.Barrier(4), ctx.Queue()
    procs = [ctx.Process(target=_recoverer, args=(root, barrier, out)) for _ in range(3)]
    for p in procs:
        p.start()
    barrier.wait(30)
    live = real_push("live fact", on_conflict="ignore")
    _join(procs)
    assert sorted(_mems(e)) == ["live fact", "one", "two"]
    assert sum(out.get(timeout=5) for _ in range(3)) == 2
    assert live


def _blocked_writer(root, opened, out):
    e = bound_engine(root, embedder=FakeEmbedder())
    opened.set()
    e.push_event("foreign memory written while w1 holds events lock", on_conflict="ignore")
    out.put("ok")


def test_T6_blocked_writer_survives_complete_first(tmp_path):
    """b_cf43fe10 T6 rewritten: a writer blocked in flock on events.jsonl while w1 pushes after
    its commit must neither be orphaned nor lose its record, and the inode must not change."""
    import fcntl
    import os

    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.push_event("pre-existing fact")
    e.declare_topic("tp", title="T", budget_max_turns=3)
    real_push, state = e.push_event, {}
    ino = os.stat(e.events_file).st_ino

    def hooked(*a, **kw):
        if not state:
            opened, out = ctx.Event(), ctx.Queue()
            with open(e.events_file, "a+") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                p = ctx.Process(target=_blocked_writer, args=(str(tmp_path), opened, out))
                p.start()
                state["p"], state["q"] = p, out
                assert opened.wait(30)
                time.sleep(2.5)  # child is now blocked on our lock
                fcntl.flock(f, fcntl.LOCK_UN)
        return real_push(*a, **kw)

    e.push_event = hooked
    e.resolve_topic("tp", "done", learnings=[{"summary": "w1 lesson"}])
    e.push_event = real_push
    _join([state["p"]])
    assert state["q"].get(timeout=5) == "ok"
    assert os.stat(e.events_file).st_ino == ino
    assert {"pre-existing fact", "w1 lesson", "foreign memory written while w1 holds events lock"} <= set(_mems(e))
