"""Multi-process tests: these exercise the flock-based locking for real."""
import json
import multiprocessing as mp

from blast import BlastEngine
from fakes import FakeEmbedder, bound_engine

N_PROCS = 6

# "spawn" matches the macOS default and avoids fork-after-threads issues.
ctx = mp.get_context("spawn")


def _push_worker(root, worker, n):
    engine = BlastEngine(root, embedder=FakeEmbedder(), project="")
    for i in range(n):
        engine.push_event(f"event {i} from {worker}", author=worker)


def _run(target, args_list):
    procs = [ctx.Process(target=target, args=args) for args in args_list]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    return procs


def test_concurrent_pushes_produce_valid_lines(tmp_path):
    root, per_proc = str(tmp_path), 25
    _run(_push_worker, [(root, f"w{i}", per_proc) for i in range(N_PROCS)])

    lines = (tmp_path / "events.jsonl").read_text().splitlines()
    records = [json.loads(l) for l in lines]  # any interleaving would fail here
    assert len(records) == N_PROCS * per_proc
    assert len({r["id"] for r in records}) == len(records)


def _add_worker(root, worker):
    from blast.core.items import Item, RoleTraits

    engine = bound_engine(root, embedder=FakeEmbedder())
    engine.add_items("t1", [Item(key="shared", title="One item", role="explorer")],
                     roles={"explorer": RoleTraits()}, author=worker)


def test_concurrent_add_of_the_same_key_writes_one_item(tmp_path):
    root = str(tmp_path)
    bound_engine(root, embedder=FakeEmbedder()).declare_task(None, title="Items")
    _run(_add_worker, [(root, f"w{i}") for i in range(N_PROCS)])

    engine = bound_engine(root, embedder=FakeEmbedder())
    entries = engine.get_blackboard_state("t1")["entries"]
    assert [e.get("key") for e in entries if e["action"] == "ITEM"] == ["shared"]
