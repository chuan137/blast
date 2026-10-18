"""Multi-process tests: these exercise the flock-based locking for real."""
import json
import multiprocessing as mp

from blast import BlastEngine
from fakes import FakeEmbedder, bound_engine

N_PROCS = 6

# "spawn" matches the macOS default and avoids fork-after-threads issues.
ctx = mp.get_context("spawn")


def _push_worker(root, worker, n):
    engine = BlastEngine(root, embedder=FakeEmbedder())
    for i in range(n):
        engine.push_event(f"event {i} from {worker}", author=worker)


def _claim_worker(root, worker, out):
    engine = bound_engine(root, embedder=FakeEmbedder())
    claimed = []
    while (task := engine.claim_task(worker, lease_secs=60)) is not None:
        claimed.append(task["task_id"])
        assert engine.complete_task(task["task_id"], worker, {"by": worker})
    out.put(claimed)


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


def test_each_task_claimed_exactly_once(tmp_path):
    root, n_tasks = str(tmp_path), 60
    engine = bound_engine(root, embedder=FakeEmbedder())
    for i in range(n_tasks):
        engine.register_task(f"t{i}", "work")

    out = ctx.Queue()
    _run(_claim_worker, [(root, f"w{i}", out) for i in range(N_PROCS)])
    claimed = [tid for _ in range(N_PROCS) for tid in out.get(timeout=10)]

    assert sorted(claimed) == sorted(f"t{i}" for i in range(n_tasks))
    assert engine.claim_task("late") is None
