"""Dispatcher: TaskOpen across projects, per-role and per-cwd limits, rescan on finish, shutdown."""
import sys
import threading
import time

import pytest

from blast.agents.dispatch import Dispatcher
from blast.agents.policy import EXPLORER, REVIEWER, REVIEWER_AUTHOR
from blast.agents.runner import RoleSpec
from blast.dashboard import replay_blackboard
from blast.projects import add_root, init_project, load_project
from fakes import FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731


def _spec(name=EXPLORER, **kw):
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], **kw)


@pytest.fixture
def home(tmp_path):
    for pid in ("alpha", "beta"):
        root = tmp_path / f"repo-{pid}"
        root.mkdir()
        init_project(tmp_path, pid, roots=[str(root)])
    return tmp_path


def _eng(home, pid):
    return bound_engine(str(home), embedder=FakeEmbedder(), project=pid)


class FakeRunner:
    """Stands in for run_round: records calls, blocks until released."""

    def __init__(self):
        self.calls, self.release = [], threading.Event()
        self.lock = threading.Lock()

    def __call__(self, home, project, task, spec, **kw):
        with self.lock:
            self.calls.append((project, task, spec.name, kw["cwd"]))
        self.release.wait(5)
        return {"project": project, "task": task, "role": spec.name, "ran": True, "outcome": "ok"}


def _wait(cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_scan_starts_open_tasks_across_projects_within_limits(home):
    _eng(home, "alpha").declare_task("t_a1", "A1")
    _eng(home, "alpha").declare_task("t_a2", "A2")
    _eng(home, "beta").declare_task("t_b1", "B1")
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, alive=DEAD, auto_only=False).subscribe(_spec(max_running=2, max_per_cwd=1))
    started = d.scan()
    # One per project root (cwd), two in total: t_a2 waits for alpha's slot.
    assert started == [("alpha", "t_a1"), ("beta", "t_b1")]
    assert d.scan() == []  # at capacity
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_finished_run_frees_a_slot_and_triggers_rescan(home):
    _eng(home, "alpha").declare_task("t_a1", "A1")
    _eng(home, "alpha").declare_task("t_a2", "A2")
    runner = FakeRunner()
    d = Dispatcher(home, runner=runner, alive=DEAD, interval=0.05, auto_only=False).subscribe(_spec())
    d.start()
    assert _wait(lambda: len(runner.calls) == 1)
    runner.release.set()
    # FakeRunner writes nothing, so t_a1 stays open too; both get picked up again.
    assert _wait(lambda: {c[1] for c in runner.calls} == {"t_a1", "t_a2"})
    d.stop()


def test_reviewer_and_explore_split_the_work(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_new", "fresh")
    eng.declare_task("t_rev", "needs review")
    eng.record_turn("t_rev", "PROPOSE", "idea", author="architect")
    eng.decide_turn("t_rev", "CONTINUE", "review it", author="architect")
    runner = FakeRunner()
    d = (Dispatcher(home, runner=runner, alive=DEAD, auto_only=False)
         .subscribe(_spec(REVIEWER)).subscribe(_spec(EXPLORER)))
    d.scan()
    roles = {c[1]: c[2] for c in runner.calls}
    assert roles == {"t_new": EXPLORER, "t_rev": REVIEWER}
    runner.release.set()
    d.stop()


def test_project_without_root_is_skipped(tmp_path):
    init_project(tmp_path, "noroot", roots=[])
    _eng(tmp_path, "noroot").declare_task("t_x", "X")
    runner = FakeRunner()
    d = Dispatcher(tmp_path, runner=runner, auto_only=False).subscribe(_spec())
    assert d.scan() == []


HANG = "import time; time.sleep(60)"


def test_stop_kills_live_runs_and_records_abandoned(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=60,
                    command=lambda ctx: [sys.executable, "-c", HANG])
    d = Dispatcher(home, auto_only=False).subscribe(spec)
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop()
    assert time.time() - t0 < 10
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert [r["outcome"] for r in t["runs"]] == ["abandoned"] and t["active_run"] is None
    assert all(e["action"] == "DECLARE_TASK" for tn in t["turns"] for e in tn["entries"])


def test_dashboard_shows_active_run(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")
    import os
    eng.start_run("t_a1", REVIEWER, lambda t, tasks: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                  author=REVIEWER_AUTHOR)
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert t["active_run"]["role"] == REVIEWER and t["active_run"]["pid"] == os.getpid()
    assert t["total_entries"] == 1  # the run record is not a card
