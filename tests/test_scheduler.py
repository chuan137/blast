"""Scheduler: the reconciler scan on work items, task handlers, capacity, ad hoc runs, shutdown."""
import os
import subprocess
import sys
import threading
import time

import pytest

from blast.harness.scheduler import (
    BILLING_BACKOFF_INITIAL,
    BILLING_BACKOFF_MAX,
    HANDLER_STEP,
    WORKTREE_STEP,
    HandlerError,
    Scheduler,
    SchedulerAlreadyRunning,
    _is_billing_error,
    check_batch,
)
from blast.agents import EXPLORER, IMPLEMENTER, PLANNER, REVIEWER, REVIEWER_AUTHOR
from blast.agents.runner import RoleSpec
from blast.agents.runs import pid_alive
from blast.core.items import Item, RoleTraits, item_state
from blast.harness.handlers import Close
from blast.harness.scheduling import Throttle
from blast.dashboard import replay_blackboard
from blast.core import BlastEngine
from blast.core.projects import init_project, load_project
from fakes import FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731
ROLES = {EXPLORER: RoleTraits(), IMPLEMENTER: RoleTraits(writes=True), REVIEWER: RoleTraits(),
         PLANNER: RoleTraits(directs="planned"), "human": RoleTraits()}


def _spec(name=EXPLORER, **kw):
    kw.setdefault("writes", name == IMPLEMENTER)
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], **kw)


def test_scheduler_rejects_non_callable_alive_checker(tmp_path):
    with pytest.raises(TypeError, match="alive must be callable"):
        Scheduler(tmp_path, alive=False)


def test_scheduler_rejects_non_callable_runner(tmp_path):
    with pytest.raises(TypeError, match="runner must be callable"):
        Scheduler(tmp_path, runner=None)


@pytest.fixture
def home(tmp_path):
    for pid in ("alpha", "beta"):
        root = tmp_path / f"repo-{pid}"
        root.mkdir()
        init_project(tmp_path, pid, roots=[str(root)])
    return tmp_path


def _eng(home, pid):
    return bound_engine(str(home), embedder=FakeEmbedder(), project=pid)


def _item(key, role=EXPLORER, **kw):
    return Item(key=key, title=kw.pop("title", key), role=role, **kw)


def _item_task(eng, task, *items, title=None, **declare):
    """An auto task with ``items`` (keys or Items; default one explorer item ``a``)."""
    eng.declare_task(task, title=title or task or "Auto", auto=True, **declare)
    task = task or "t1"
    batch = [it if isinstance(it, Item) else _item(it) for it in (items or ("a",))]
    eng.add_items(task, batch, roles=ROLES, author="human")
    return task


def _actions(eng, task, action):
    return [e for e in eng.get_blackboard_state(task)["entries"] if e.get("action") == action]


class FakeRunner:
    """Stands in for the assignment runner: claims the run like the real one, records the call,
    blocks until released, then finishes the run (with a REPORT for its item if ``report``)."""

    def __init__(self, before_run=None, *, report=False, before_claim=None, outcome="ok"):
        self.calls, self.release = [], threading.Event()
        self.outcome = outcome
        self.lock = threading.Lock()
        self.before_run = before_run
        self.before_claim = before_claim
        self.report = report

    def __call__(self, home, project, assignment, spec, **kw):
        if self.before_claim:
            self.before_claim(home, project, assignment, spec)
        eng = BlastEngine(str(home), project=project)
        started = eng.claim_run(
            assignment.task, spec.name,
            lambda task_state, tasks: {"pid": os.getpid(), "session_id": f"fake-{assignment.task}",
                                       **_work_fields(assignment.work)},
            timeout=spec.timeout, author=spec.author, cwd=assignment.cwd,
            validate=kw["validate"], model=assignment.model, item=assignment.item,
        )
        if started is None:
            return {"project": project, "task": assignment.task, "role": spec.name,
                    "ran": False, "skipped": "stale assignment"}
        if self.before_run:
            self.before_run(home, project, assignment, spec)
        with self.lock:
            self.calls.append((project, assignment.task, spec.name, assignment.cwd, assignment))
        self.release.wait(5)
        comment = assignment.work.get("kind") == "comment"
        if self.report and assignment.item is not None and not comment:
            eng.report_item(assignment.task, assignment.item, "Done.", roles=ROLES, author=spec.author)
        eng.finish_run(assignment.task, started["id"], self.outcome, session_id=started["session_id"],
                       cost_usd=0.5 if comment else None)
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": self.outcome, "started": started["id"],
                **({"cost_usd": 0.5} if comment else {})}


def _work_fields(work):
    """AGENT_STARTED ``work`` as the runner writes it for a comment turn; nothing for other runs."""
    if work.get("kind") != "comment":
        return {}
    return {"work": {"kind": "comment", "reply": work["reply"]["reply"]}}


class Stub:
    """A task handler that returns ``results`` in turn (the last one repeats); an exception is
    raised, a callable is called with (task, why)."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def on_idle(self, task, why):
        self.calls.append(why)
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, Exception):
            raise result
        return result(task, why) if callable(result) else result


def _wait(cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


# -- the scan: capacity, fairness, items ---------------------------------------------------

def test_scan_starts_open_tasks_across_projects_within_limits(home):
    _item_task(_eng(home, "alpha"), "t_a1", title="A1")
    _item_task(_eng(home, "alpha"), "t_a2", "b", title="A2")
    _item_task(_eng(home, "beta"), "t_b1", title="B1")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=1))
    started = d.scan()
    # One per project root (cwd), two in total, alternating projects: t_a2 waits for alpha's slot.
    assert started == [("alpha", "t_a1"), ("beta", "t_b1")]
    assert d.scan() == []  # at capacity
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_the_tasks_models_run_an_item_that_names_none(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "plain", _item("named", model="haiku"))
    eng.set_task_settings("t1", {"models": {EXPLORER: "opus"}})
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    d.scan()
    assert _wait(lambda: len(runner.calls) == 2)
    assert {call[4].item: call[4].model for call in runner.calls} == {"plain": "opus", "named": "haiku"}
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_spawn_failures_are_recorded_and_retry_budget_stops_hot_loop(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    spec = RoleSpec(name=EXPLORER, author="claude-explorer",
                    command=lambda ctx: ["/nonexistent/claude"], max_attempts=2)
    scheduler = Scheduler(home, interval=0.02, alive=DEAD, handlers={}).subscribe(spec).start()
    try:
        assert _wait(lambda: len(_actions(eng, "t1", "BLOCKED")) == 1)
        time.sleep(0.1)
        starts = _actions(eng, "t1", "AGENT_STARTED")
        finishes = _actions(eng, "t1", "AGENT_FINISHED")
        assert len(starts) == len(finishes) == 2
        assert all(start["item"] == "a" for start in starts)
        assert all(finish.get("data", {}).get("subtype") == "spawn_failed" for finish in finishes)
        # The task went idle (stuck) with no handler for its kind: one error, then left alone.
        assert len([e for e in _actions(eng, "t1", "HARNESS_STEP") if e["name"] == HANDLER_STEP]) == 1
    finally:
        scheduler.stop()


def test_two_ready_items_that_do_not_write_start_in_the_same_scan(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", "b")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))

    assert d.scan() == [("alpha", "t1"), ("alpha", "t1")]
    assert set(d.running()) == {("alpha", "t1", "a"), ("alpha", "t1", "b")}
    assert _wait(lambda: len(runner.calls) == 2)
    assignments = [call[4] for call in runner.calls]
    assert {assignment.item for assignment in assignments} == {"a", "b"}
    assert all(assignment.work["kind"] == "item" for assignment in assignments)
    with pytest.raises(TypeError):
        assignments[0].work["kind"] = "mutated"
    assert {s["item"] for s in _actions(eng, "t1", "AGENT_STARTED")} == {"a", "b"}
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_two_ready_writers_start_one_at_a_time(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, _item("w1", IMPLEMENTER), _item("w2", IMPLEMENTER))
    runner = FakeRunner(report=True)
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(IMPLEMENTER, max_running=2, max_per_cwd=2))
    try:
        # w2 sees w1 as running (reserved, no AGENT_STARTED yet) and the writer gate defers it.
        assert d.scan() == [("alpha", "t1")]
        assert set(d.running()) == {("alpha", "t1", "w1")}
        assert d.scan() == []
        effect = d.submit("alpha", "t1", IMPLEMENTER, item="w2").result(1)
        assert effect.outcome == "deferred" and "writer w1 is running" in effect.reason
        runner.release.set()
        assert _wait(lambda: not d.running())
        assert d.scan() == [("alpha", "t1")]
        assert _wait(lambda: [c[4].item for c in runner.calls] == ["w1", "w2"])
    finally:
        runner.release.set()
        d.stop()


def test_the_same_item_never_starts_twice_while_its_first_run_is_unclaimed(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    claimed = threading.Event()
    runner = FakeRunner(before_claim=lambda *a: claimed.wait(5))
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=4, max_per_cwd=4))
    try:
        assert d.scan() == [("alpha", "t1")]
        assert d.scan() == [] and d.scan() == []          # no AGENT_STARTED yet: the reservation counts
        again = d.submit("alpha", "t1", EXPLORER, item="a").result(1)
        assert again.outcome == "skipped" and "not ready" in again.reason
        claimed.set()
        runner.release.set()
        assert _wait(lambda: not d.running())
        assert len(_actions(eng, "t1", "AGENT_STARTED")) == 1
    finally:
        claimed.set()
        runner.release.set()
        d.stop()


def test_second_dispatcher_cannot_manage_same_home(home):
    _item_task(_eng(home, "alpha"), "t_a1", title="A1")
    runner = FakeRunner()
    first = Scheduler(home, runner=runner).subscribe(_spec())
    second = Scheduler(home, runner=FakeRunner()).subscribe(_spec())

    assert first.scan() == [("alpha", "t_a1")]
    with pytest.raises(SchedulerAlreadyRunning):
        second.scan()

    runner.release.set()
    assert _wait(lambda: not first.running())
    first.stop()
    second.stop()


def test_ready_items_are_found_without_board_writes(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a1", title="A1")
    scheduler = Scheduler(home, alive=DEAD).subscribe(_spec())
    before = eng.blackboard_file.read_bytes()

    candidates = scheduler._reconcile(project_id="alpha", task_id="t_a1", cwd_override=None)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.project == "alpha" and candidate.task == "t_a1" and candidate.item.key == "a"
    assert candidate.running == set()
    assert eng.blackboard_file.read_bytes() == before
    scheduler.stop()


def test_stale_item_is_rejected_when_the_run_is_claimed(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)

    def done_elsewhere(home_, project, assignment, spec):
        eng.report_item(assignment.task, assignment.item, "Done by hand.", roles=ROLES, author="human")

    runner = FakeRunner(before_claim=done_elsewhere)
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    call = d.submit("alpha", "t1", EXPLORER, item="a")
    effect = call.result(5)
    assert effect.outcome == "skipped" and effect.reason == "stale assignment"
    assert runner.calls == [] and _actions(eng, "t1", "AGENT_STARTED") == []
    d.stop()


def test_unsubscribed_role_is_skipped_without_a_block(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_block", _item("a", IMPLEMENTER))
    scheduler = Scheduler(home, alive=DEAD, agent_roles={EXPLORER, IMPLEMENTER}).subscribe(_spec())
    before = eng.blackboard_file.read_bytes()
    try:
        assert scheduler.scan() == []
        assert scheduler.running() == {}
        assert eng.blackboard_file.read_bytes() == before
    finally:
        scheduler.stop()


def test_item_with_no_agent_is_blocked_once(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_block", _item("a", IMPLEMENTER), "b")
    runner = FakeRunner()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert scheduler.scan() == [("alpha", "t_block")]      # b runs; a is denied
        assert scheduler.scan() == []
        assert scheduler.scan() == []
        blocks = _actions(eng, "t_block", "BLOCKED")
        assert len(blocks) == 1
        assert blocks[0]["item"] == "a" and blocks[0]["author"] == "blast"
        assert blocks[0]["summary"] == "no agent for implementer"
    finally:
        runner.release.set()
        scheduler.stop()


def test_stale_deny_writes_nothing(home, monkeypatch):
    eng = _eng(home, "alpha")
    _item_task(eng, None, _item("a", IMPLEMENTER))
    real_block = BlastEngine.block_item

    def report_first(self, task, key, reason, **kw):
        # The item is reported between the gate's deny and the locked write.
        eng.report_item(task, key, "Done by hand.", roles=ROLES, author="human")
        return real_block(self, task, key, reason, **kw)

    monkeypatch.setattr(BlastEngine, "block_item", report_first)
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, handlers={"planned": Stub(Close("RESOLVED", "Done."))})
    d.subscribe(_spec())
    try:
        assert d.scan() == []
        assert _actions(eng, "t1", "BLOCKED") == []
    finally:
        d.stop()


def test_reservations_are_per_item_and_ad_hoc_keys_never_collide(home):
    scheduler = Scheduler(home)
    spec = _spec(max_running=4, max_per_cwd=4)
    try:
        assert scheduler._reserve(("alpha", "t1", "a"), spec, "/repo")
        assert not scheduler._reserve(("alpha", "t1", "a"), spec, "/repo")
        assert scheduler._reserve(("alpha", "t1", "b"), spec, "/repo")
        assert scheduler._reserve(("alpha", "t1", "adhoc:explorer"), spec, "/repo")
        assert scheduler._reserved("alpha", "t1") == {"a", "b"}    # ad hoc runs are not item keys
        assert scheduler._reserved("alpha", "t1", but="a") == {"b"}
    finally:
        for key in ("a", "b", "adhoc:explorer"):
            scheduler._release_reservation(("alpha", "t1", key))
        scheduler.stop()


def test_runner_failure_releases_reservation_and_allows_retry(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    attempts = []

    def fail_then_run(home, project, assignment, spec, **kwargs):
        attempts.append(assignment)
        if len(attempts) == 1:
            return {"project": project, "task": assignment.task, "role": spec.name,
                    "ran": False, "outcome": "error", "subtype": "spawn_failed",
                    "result": "could not spawn"}
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok"}

    d = Scheduler(home, runner=fail_then_run, alive=DEAD).subscribe(_spec())
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: not d.running())
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: len(attempts) == 2 and not d.running())
    assert [a.item for a in attempts] == ["a", "a"]
    d.stop()


def test_atomic_claim_failure_releases_reservation(home, monkeypatch):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    real_claim = BlastEngine.claim_run

    def reject_claim(*args, **kwargs):
        raise ValueError("the board changed during reservation")

    monkeypatch.setattr(BlastEngine, "claim_run", reject_claim)
    d = Scheduler(home, alive=DEAD).subscribe(_spec())

    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: not d.running())
    assert d.running() == {}
    assert _actions(eng, "t1", "AGENT_STARTED") == []

    monkeypatch.setattr(BlastEngine, "claim_run", real_claim)
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: not d.running())
    assert [s["item"] for s in _actions(eng, "t1", "AGENT_STARTED")] == ["a"]
    d.stop()


def test_periodic_rescan_recovers_without_notification(home):
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, interval=0.01)
    d.subscribe(_spec())
    d.start()
    time.sleep(0.08)
    _item_task(_eng(home, "alpha"), "t_late", title="created without a scheduler notification")

    assert _wait(lambda: any(call[1] == "t_late" for call in runner.calls))
    runner.release.set()
    d.stop()


def test_scan_queues_ready_items_when_role_has_one_slot(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", "b")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=1, max_per_cwd=1))

    assert d.scan() == [("alpha", "t1")]
    assert len(d.running()) == 1
    assert d.scan() == []
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_finished_run_frees_a_slot_and_triggers_rescan(home):
    _item_task(_eng(home, "alpha"), "t_a1", title="A1")
    _item_task(_eng(home, "alpha"), "t_a2", "b", title="A2")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, interval=0.05, handlers={}).subscribe(_spec())
    d.start()
    assert _wait(lambda: len(runner.calls) == 1)
    runner.release.set()
    # FakeRunner writes no REPORT; after a's retries run out (BLOCKED), the scheduler starts t_a2.
    assert _wait(lambda: {c[1] for c in runner.calls} == {"t_a1", "t_a2"})
    d.stop()


def test_reviewer_and_explorer_split_the_work(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_new", title="fresh")
    _item_task(eng, "t_rev", _item("review", REVIEWER), title="needs review")
    runner = FakeRunner()
    d = (Scheduler(home, runner=runner, alive=DEAD)
         .subscribe(_spec(REVIEWER)).subscribe(_spec(EXPLORER)))
    d.scan()
    assert _wait(lambda: len(runner.calls) == 2)
    roles = {c[1]: c[2] for c in runner.calls}
    assert roles == {"t_new": EXPLORER, "t_rev": REVIEWER}
    runner.release.set()
    d.stop()


def test_project_without_root_is_skipped(tmp_path):
    init_project(tmp_path, "noroot", roots=[])
    _item_task(_eng(tmp_path, "noroot"), "t_x", title="X")
    runner = FakeRunner()
    d = Scheduler(tmp_path, runner=runner).subscribe(_spec())
    assert d.scan() == []


def test_only_a_blocks_link_holds_a_task_back_until_the_blocker_is_resolved(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a", title="A")
    _item_task(eng, "t_b", title="B")
    _item_task(eng, "t_c", title="C")
    eng.link_task("t_a", add=[{"type": "blocks", "task": "t_b"}, {"type": "relates", "task": "t_c"}])
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec(max_running=3, max_per_cwd=3))
    try:
        assert sorted(t for _, t in d.scan()) == ["t_a", "t_c"]  # t_b waits; relates holds nothing
    finally:
        d.stop()


def test_hand_driven_tasks_are_not_scanned(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_manual", "Manual")
    eng.add_items("t_manual", [_item("a")], roles=ROLES, author="human")
    handler = Stub(Close("RESOLVED", "Done."))
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, handlers={"planned": handler}).subscribe(_spec())
    try:
        assert d.scan() == [] and handler.calls == []
    finally:
        d.stop()


# -- retries ----------------------------------------------------------------------------------

def test_exhausted_retries_write_blocked_once_with_last_output(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    for attempt in range(2):
        started = eng.start_run("t1", EXPLORER, lambda t, ts: {"pid": 999999, "session_id": "s"},
                                timeout=60, author="claude-explorer", item="a")
        eng.finish_run("t1", started["id"], "error", data={"result": f"failure output {attempt}"})

    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, handlers={}).subscribe(_spec())
    assert d.scan() == []
    assert d.scan() == []

    blocked = _actions(eng, "t1", "BLOCKED")
    assert len(blocked) == 1
    assert blocked[0]["author"] == "blast" and blocked[0]["item"] == "a"
    assert "failure output 1" in blocked[0]["summary"]
    d.stop()


def test_failed_run_is_retried_then_blocked_with_its_last_output(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    runs = []

    def failing(home_, project, assignment, spec, **kw):
        started = eng.claim_run(assignment.task, spec.name, lambda t, ts: {"pid": 999999, "session_id": "s"},
                                timeout=spec.timeout, author=spec.author, validate=kw["validate"],
                                item=assignment.item)
        if started is None:
            return {"ran": False, "skipped": "stale assignment", "role": spec.name}
        runs.append(assignment.item)
        eng.finish_run(assignment.task, started["id"], "error", data={"result": f"failure {len(runs)}"})
        return {"ran": True, "outcome": "error", "role": spec.name, "started": started["id"]}

    d = Scheduler(home, runner=failing, alive=DEAD, interval=0.02, handlers={}).subscribe(_spec(max_attempts=2))
    d.start()
    try:
        assert _wait(lambda: _actions(eng, "t1", "BLOCKED"))
        time.sleep(0.1)
        assert runs == ["a", "a"]                                  # retried once, then denied
        blocked = _actions(eng, "t1", "BLOCKED")
        assert len(blocked) == 1 and blocked[0]["item"] == "a"
        assert "last run output:\nfailure 2" in blocked[0]["reason"]
    finally:
        d.stop()


# -- task handlers ----------------------------------------------------------------------------

def test_a_handler_item_starts_in_the_same_scan_that_found_the_task_idle(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    handler = Stub([_item("a")])
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, handlers={"planned": handler}).subscribe(_spec())
    try:
        assert d.scan() == [("alpha", "t1")]
        assert [why.kind for why in handler.calls] == ["start"]
        items = _actions(eng, "t1", "ITEM")
        assert [(i["key"], i["author"]) for i in items] == [("a", "blast")]
        assert _wait(lambda: [c[4].item for c in runner.calls] == ["a"])
    finally:
        runner.release.set()
        d.stop()


def test_the_handler_fires_once_per_idle_period_and_never_while_running_or_held(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    handler = Stub([_item("a")], Close("RESOLVED", "All done."))
    runner = FakeRunner(report=True)
    d = Scheduler(home, runner=runner, alive=DEAD, handlers={"planned": handler}).subscribe(_spec())
    try:
        assert d.scan() == [("alpha", "t1")]
        assert d.scan() == [] and d.scan() == []                 # a is running
        assert len(handler.calls) == 1
        eng.hold_task("t1", "a person looks first")
        runner.release.set()
        assert _wait(lambda: not d.running())
        assert d.scan() == []                                     # drained, but held
        assert len(handler.calls) == 1
        eng.release_task("t1")
        assert d.scan() == []
        assert [why.kind for why in handler.calls] == ["start", "drained"]
        state = eng.get_blackboard_state("t1")
        assert state["status"] == "RESOLVED"
        assert _actions(eng, "t1", "RESOLVE_TASK")[0]["author"] == "blast"
        assert d.scan() == [] and len(handler.calls) == 2         # closed tasks are not scanned
    finally:
        runner.release.set()
        d.stop()


def test_a_raising_handler_writes_one_error_and_the_task_waits_for_a_new_record(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    handler = Stub(RuntimeError("handler bug"), [_item("a")])
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, handlers={"planned": handler}).subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []
        errors = _actions(eng, "t1", "HARNESS_STEP")
        assert len(errors) == 1 and len(handler.calls) == 1
        assert errors[0]["name"] == HANDLER_STEP and errors[0]["outcome"] == "error"
        assert "handler bug" in errors[0]["detail"]
        eng.hold_task("t1", "look")                               # a newer record
        eng.release_task("t1")
        assert d.scan() == [("alpha", "t1")]
        assert len(handler.calls) == 2
    finally:
        runner.release.set()
        d.stop()


@pytest.mark.parametrize("result,why", [
    ([], "no items"),
    ([_item("b", after=("elsewhere",))], "not in the batch"),
    ([_item("a", after=("b",)), _item("b", after=("a",))], "no root"),
    ([_item("a", role="nobody")], "unknown role"),
    ("a", "not str"),
])
def test_a_handler_result_that_breaks_the_rules_is_one_error(home, result, why):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    handler = Stub(result)
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, handlers={"planned": handler}).subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []
        errors = _actions(eng, "t1", "HARNESS_STEP")
        assert len(errors) == 1 and errors[0]["name"] == HANDLER_STEP and len(handler.calls) == 1
        assert why in errors[0]["detail"]
        assert _actions(eng, "t1", "ITEM") == []
    finally:
        d.stop()


def test_a_task_kind_without_a_handler_is_one_error(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True, kind="custom")
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, handlers={"planned": Stub([_item("a")])})
    d.subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []
        errors = _actions(eng, "t1", "HARNESS_STEP")
        assert len(errors) == 1 and "no task handler for kind 'custom'" in errors[0]["detail"]
    finally:
        d.stop()


def test_hand_added_items_run_to_completion_under_the_scanner(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", _item("b", after=("a",)), _item("w", IMPLEMENTER, after=("a",)))
    handler = Stub(Close("RESOLVED", "Every item reported."))
    runner = FakeRunner(report=True)
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD, interval=0.02, handlers={"planned": handler})
    d.subscribe(_spec(max_running=2, max_per_cwd=2)).subscribe(_spec(IMPLEMENTER))
    d.start()
    try:
        assert _wait(lambda: eng.get_blackboard_state("t1")["status"] == "RESOLVED")
        order = [c[4].item for c in runner.calls]
        assert order[0] == "a" and sorted(order) == ["a", "b", "w"]
        assert [why.kind for why in handler.calls] == ["drained"]
    finally:
        d.stop()


def test_check_batch_rules():
    assert check_batch(Close("ABANDONED", "No.")) == Close("ABANDONED", "No.")
    batch = check_batch((_item("a"), _item("b", after=("a",))))
    assert [it.key for it in batch] == ["a", "b"]
    with pytest.raises(HandlerError, match="not in the batch"):
        check_batch([_item("a"), _item("b", after=("z",))])
    with pytest.raises(HandlerError, match="Item values"):
        check_batch([{"key": "a"}])


def test_crash_recovery_starts_what_a_previous_scheduler_added(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    first = Scheduler(home, runner=FakeRunner(), alive=DEAD, handlers={"planned": Stub([_item("a")])})
    first.subscribe(_spec())
    first.throttle.observe(billing_error=True, outcome="error")  # added, but nothing may start
    assert first.scan() == []
    assert [i["key"] for i in _actions(eng, "t1", "ITEM")] == ["a"]
    first.stop()

    runner = FakeRunner()
    second = Scheduler(home, runner=runner, alive=DEAD, handlers={}).subscribe(_spec())
    try:
        assert second.scan() == [("alpha", "t1")]
        assert _wait(lambda: [c[4].item for c in runner.calls] == ["a"])
    finally:
        runner.release.set()
        second.stop()


# -- dropped items ----------------------------------------------------------------------------

HANG = "import time; time.sleep(60)"


def test_a_dropped_running_item_is_stopped_and_its_run_finished(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", "b")
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=60, max_running=2, max_per_cwd=2,
                    command=lambda ctx: [sys.executable, "-c", HANG])
    d = Scheduler(home, handlers={"planned": Stub(Close("ABANDONED", "Dropped."))}).subscribe(spec)
    try:
        assert len(d.scan()) == 2
        assert _wait(lambda: len(d.live) == 2)
        pids = {s["item"]: s["pid"] for s in _actions(eng, "t1", "AGENT_STARTED")}
        eng.drop_items("t1", ["a"], "not needed")
        d.scan()
        assert _wait(lambda: ("alpha", "t1", "a") not in d.running())
        assert _wait(lambda: not pid_alive(pids["a"]))
        finished = {f["started"]: f for f in _actions(eng, "t1", "AGENT_FINISHED")}
        run_a = next(s for s in _actions(eng, "t1", "AGENT_STARTED") if s["item"] == "a")
        assert finished[run_a["id"]]["outcome"] == "dropped"
        assert pid_alive(pids["b"]) and ("alpha", "t1", "b") in d.running()   # b keeps running
    finally:
        d.stop()


def test_a_dropped_run_started_elsewhere_is_killed_and_finished(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    proc = subprocess.Popen([sys.executable, "-c", HANG], start_new_session=True)
    try:
        eng.start_run("t1", EXPLORER, lambda t, ts: {"pid": proc.pid, "session_id": "s"}, timeout=60,
                      author="claude-explorer", item="a")
        eng.drop_items("t1", ["a"], "not needed")
        d = Scheduler(home, handlers={"planned": Stub(Close("ABANDONED", "Dropped."))}).subscribe(_spec())
        try:
            d.scan()
            assert proc.wait(5) is not None
            [finished] = _actions(eng, "t1", "AGENT_FINISHED")
            assert finished["outcome"] == "dropped" and finished["data"]["subtype"] == "dropped"
        finally:
            d.stop()
    finally:
        proc.kill()
        proc.wait()


# -- explicit runs: run_once and ad hoc ------------------------------------------------------

def test_run_once_uses_scheduler_for_only_the_requested_task(home):
    _item_task(_eng(home, "alpha"), "t_a1", title="A1")
    _item_task(_eng(home, "alpha"), "t_a2", "b", title="A2")
    calls = []

    def run(home, project, assignment, spec, **kwargs):
        calls.append((project, assignment.task, spec.name, assignment.cwd, assignment.item))
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok"}

    result = Scheduler(home, runner=run, alive=DEAD).run_once("alpha", "t_a2", _spec())
    assert result["ran"] and result["outcome"] == "ok"
    assert calls == [("alpha", "t_a2", EXPLORER, str((home / "repo-alpha").resolve()), "b")]


def test_run_once_on_an_auto_task_with_no_ready_item_of_the_role_does_nothing(home):
    _item_task(_eng(home, "alpha"), "t_a1", _item("r", REVIEWER))
    calls = []
    result = Scheduler(home, runner=lambda *a, **k: calls.append(a) or {}, alive=DEAD).run_once(
        "alpha", "t_a1", _spec())
    assert result["skipped"] == "nothing to do" and calls == []


@pytest.mark.parametrize("fails", [False, True])
def test_run_once_releases_scheduler_after_result_or_runner_error(home, fails):
    _item_task(_eng(home, "alpha"), "t_a1")

    def run(*args, **kwargs):
        if fails:
            raise RuntimeError("runner failed")
        return {"ran": True, "outcome": "ok"}

    scheduler = Scheduler(home, runner=run, alive=DEAD)
    result = scheduler.run_once("alpha", "t_a1", _spec())
    assert result["outcome"] == ("error" if fails else "ok")
    assert scheduler.running() == {}
    assert not scheduler._scheduler_lock.held
    replacement = Scheduler(home, alive=DEAD)
    try:
        assert replacement.scan() == []
    finally:
        replacement.stop()


def test_run_once_on_a_hand_driven_task_is_an_ad_hoc_turn(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_manual", "Manual")
    runner = FakeRunner()
    runner.release.set()

    result = Scheduler(home, runner=runner, alive=DEAD).run_once("alpha", "t_manual", _spec(REVIEWER))
    assert result["ran"] and result["outcome"] == "ok"
    [(_, task, role, _, assignment)] = runner.calls
    assert (task, role, assignment.item) == ("t_manual", REVIEWER, None)
    assert assignment.work["kind"] == "turn"
    [started] = _actions(eng, "t_manual", "AGENT_STARTED")
    assert "item" not in started and started["role"] == REVIEWER


def test_an_ad_hoc_run_does_not_collide_with_item_runs(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    try:
        item_call = d.submit("alpha", "t1", EXPLORER, item="a")
        adhoc_call = d.submit("alpha", "t1", EXPLORER)
        assert item_call.key == ("alpha", "t1", "a")
        assert adhoc_call.key == ("alpha", "t1", "adhoc:explorer")
        again = d.submit("alpha", "t1", EXPLORER).result(1)
        assert again.outcome == "deferred" and "already running" in again.reason
        assert d.scan() == []                                    # the ad hoc run does not make a ready
        runner.release.set()
        assert item_call.result(5).ok and adhoc_call.result(5).ok
        assert (item_call.result().item, adhoc_call.result().item) == ("a", None)
        assert sorted(str(s.get("item")) for s in _actions(eng, "t1", "AGENT_STARTED")) == ["None", "a"]
    finally:
        runner.release.set()
        d.stop()


def test_run_once_rejects_an_existing_scheduler(home):
    _item_task(_eng(home, "alpha"), "t_a1", title="A1")
    runner = FakeRunner()
    scheduler = Scheduler(home, runner=runner).subscribe(_spec())
    scheduler.scan()
    try:
        with pytest.raises(SchedulerAlreadyRunning):
            Scheduler(home, runner=lambda *args, **kwargs: {}).run_once("alpha", "t_a1", _spec())
    finally:
        runner.release.set()
        assert _wait(lambda: not scheduler.running())
        scheduler.stop()


# -- shutdown, dashboard, billing -------------------------------------------------------------

def test_stop_kills_live_runs_and_records_abandoned(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t_a1", title="A1")
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=60,
                    command=lambda ctx: [sys.executable, "-c", HANG])
    d = Scheduler(home).subscribe(spec)
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop()
    assert time.time() - t0 < 10
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert [r["outcome"] for r in t["runs"]] == ["abandoned"] and t["active_run"] is None
    assert [s["item"] for s in _actions(eng, "t_a1", "AGENT_STARTED")] == ["a"]


def test_dashboard_shows_active_run(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t_a1", "A1")
    eng.start_run("t_a1", REVIEWER, lambda t, tasks: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                  author=REVIEWER_AUTHOR)
    t = replay_blackboard(load_project(home, "alpha").blackboard_file)["tasks"][0]
    assert t["active_run"]["role"] == REVIEWER and t["active_run"]["pid"] == os.getpid()
    assert t["total_entries"] == 0  # events (the creation, the run) are not cards
    assert [e["action"] for e in t["events"]] == ["TASK_CREATED", "AGENT_STARTED"]


def test_billing_error_detection():
    assert _is_billing_error({"outcome": "error", "billing_error": True})
    assert not _is_billing_error({"outcome": "error", "billing_error": False})
    assert not _is_billing_error({"outcome": "error", "result": "Your account has run out of credits."})


def test_billing_backoff_pauses_scan(home):
    _item_task(_eng(home, "alpha"), "t_a1", title="A1")
    calls = []

    def runner(home, project, assignment, spec, **kw):
        calls.append((project, assignment.task))
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                "outcome": "error", "billing_error": True,
                "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}

    d = Scheduler(home, interval=0.05, runner=runner, alive=DEAD)
    d.subscribe(_spec())
    d.start()
    assert _wait(lambda: len(calls) >= 1)
    d.stop()

    # After a billing error the backoff is set; a second scan must not start another run.
    assert not d.throttle.is_open()
    assert len(calls) == 1  # only one attempt, not retried immediately
    assert d.throttle.snapshot()[0] == BILLING_BACKOFF_INITIAL * 2


def test_billing_backoff_retries_after_expiry(home):
    _item_task(_eng(home, "alpha"), "t_a1", title="A1")
    attempt = 0
    first_done = threading.Event()

    def runner(home, project, assignment, spec, **kw):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            out = {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                   "outcome": "error", "billing_error": True,
                   "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}
            first_done.set()
            return out
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True,
                "outcome": "ok", "cost_usd": 0.01, "seconds": 1.0, "wrote": [], "work": {}}

    throttle = Throttle(initial=0.02, maximum=0.04)
    d = Scheduler(home, interval=0.01, runner=runner, alive=DEAD, throttle=throttle)
    d.subscribe(_spec())
    d.start()
    assert first_done.wait(5)
    assert _wait(lambda: attempt >= 2)
    d.stop()
    assert d.throttle.snapshot()[0] == throttle.initial  # reset after ok run


def test_billing_backoff_caps_delay_and_does_not_parse_reset_text(home):
    _item_task(_eng(home, "alpha"), "t_a1")

    def run(*args, **kwargs):
        return {"outcome": "error", "billing_error": True,
                "result": "Insufficient credits; resets 99:99pm (Unknown/Timezone)"}

    d = Scheduler(home, runner=run, alive=DEAD,
                  throttle=Throttle(initial=BILLING_BACKOFF_MAX)).subscribe(_spec())
    before = time.monotonic()
    try:
        assert d.scan() == [("alpha", "t_a1")]
        assert _wait(lambda: not d.running())
        until = d.throttle.snapshot()[1]
        assert before + BILLING_BACKOFF_MAX <= until <= time.monotonic() + BILLING_BACKOFF_MAX
        assert d.throttle.snapshot()[0] == BILLING_BACKOFF_MAX
    finally:
        d.stop()


def test_stop_waits_for_completion_handler_and_then_releases_lock(home):
    _item_task(_eng(home, "alpha"), "t_a1")
    entered, release = threading.Event(), threading.Event()

    def handler(out):
        entered.set()
        release.wait(5)

    d = Scheduler(home, runner=lambda *args, **kw: {"outcome": "ok"}, alive=DEAD)
    d.subscribe(_spec(), handler)
    replacement = Scheduler(home)
    try:
        d.scan()
        assert entered.wait(5)
        d.stop(timeout=0)
        assert d.running()
        with pytest.raises(SchedulerAlreadyRunning):
            replacement.scan()
        release.set()
        d.stop()
        assert not d.running()
        assert replacement.scan() == []
    finally:
        release.set()
        d.stop()
        replacement.stop()


def test_a_manual_task_waits_quietly_then_runs_its_items_and_resolves(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Manual", auto=True, kind="manual")
    runner = FakeRunner(report=True)
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []                 # no items yet: waits, writes nothing
        assert _actions(eng, "t1", "HARNESS_STEP") == [] and _actions(eng, "t1", "ITEM") == []
        eng.add_items("t1", [_item("a"), _item("b", after=("a",))], roles=ROLES, author="human")
        assert d.scan() == [("alpha", "t1")]                       # a starts; b waits for it
        _wait(lambda: (d.scan() or True) and eng.get_blackboard_state("t1")["status"] != "EXPLORING")
        assert [c[4].item for c in runner.calls] == ["a", "b"]
        state = eng.get_blackboard_state("t1")
        assert state["status"] == "RESOLVED"
        assert not [e for e in state["entries"] if e.get("role") == PLANNER]
    finally:
        d.stop()


def _git_repo(root):
    import subprocess
    run = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    (root / "f.txt").write_text("x\n")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")


def test_a_worktree_task_runs_in_its_worktree_and_a_plain_task_in_the_root(home):
    root = home / "repo-alpha"
    _git_repo(root)
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", worktree=True)
    eng.declare_task(None, title="Plain", auto=True)
    eng.add_items("t2", [_item("b")], roles=ROLES, author="human")
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_per_cwd=2, max_running=2))
    try:
        d.scan()
        _wait(lambda: len(runner.calls) == 2)
        cwds = {c[1]: c[3] for c in runner.calls}
        assert cwds["t1"] == str(root.resolve() / ".worktrees" / "t1")
        assert cwds["t2"] == str(root.resolve())
    finally:
        d.stop()


def test_a_worktree_task_on_a_non_git_root_writes_one_error_and_waits(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", worktree=True)
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []
        errors = _actions(eng, "t1", "HARNESS_STEP")
        assert len(errors) == 1 and errors[0]["name"] == WORKTREE_STEP and "not a git work tree" in errors[0]["detail"]
        assert runner.calls == []
    finally:
        runner.release.set()
        d.stop()


# -- comment turns on questions (docs/design/question-thread-plan.md) ------------------------

def _question_task(eng, *more):
    """An auto task: explorer item ``a`` (done) asked question ``q``, which has one reply; ``more``
    items are added after it."""
    task = _item_task(eng, None, "a")
    eng.report_item(task, "a", "Need a port.", roles=ROLES, author="human")
    eng.add_items(task, [_item("q", "human", title="Which port?", by="a"), *more], roles=ROLES, author="human")
    eng.reply_task(task, "9443.", item="q")
    return task


def test_a_reply_on_a_question_starts_one_comment_turn_in_the_asking_items_role(home):
    eng = _eng(home, "alpha")
    task = _question_task(eng)
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert d.scan() == [("alpha", task)]
        assert set(d.running()) == {("alpha", task, "q")}
        assert d.scan() == []
        assert _wait(lambda: runner.calls)
        _, _, role, _, assignment = runner.calls[0]
        assert role == EXPLORER and assignment.item == "q"
        work = assignment.work
        assert (work["kind"], work["item"], work["question"], work["by"]) == ("comment", "q", "Which port?", "a")
        assert work["reply"]["text"] == "9443."
        started = _actions(eng, task, "AGENT_STARTED")[-1]
        assert (started["item"], started["role"], started["work"]["kind"]) == ("q", EXPLORER, "comment")
        runner.release.set()
        assert _wait(lambda: not d.running())
        assert d.scan() == []                                   # answered: nothing more until a new reply
        eng.reply_task(task, "Or 9444?", item="q")
        assert d.scan() == [("alpha", task)]
        assert _wait(lambda: len(_actions(eng, task, "AGENT_FINISHED")) == 2)
        assert d.spent_usd == 1.0                               # comment turns spend the budget
    finally:
        runner.release.set()
        d.stop()


def test_a_failed_comment_turn_waits_for_a_manual_retry(home):
    eng = _eng(home, "alpha")
    task = _question_task(eng)
    runner = FakeRunner(outcome="error")
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert d.scan() == [("alpha", task)]
        assert _wait(lambda: not d.running())
        assert d.scan() == [] and len(runner.calls) == 1        # not run again on its own
        eng.retry_comment_turn(task, "q")
        assert d.scan() == [("alpha", task)]
        assert _wait(lambda: len(runner.calls) == 2)
    finally:
        d.stop()


def test_a_comment_turn_and_a_run_of_its_role_never_run_at_once(home):
    eng = _eng(home, "alpha")
    task = _question_task(eng, _item("b"))
    runner = FakeRunner(report=True)
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=3, max_per_cwd=3))
    try:
        assert d.scan() == [("alpha", task)]                    # b first; q waits for the explorer session
        assert set(d.running()) == {("alpha", task, "b")}
        assert d.scan() == []
        runner.release.set()
        assert _wait(lambda: not d.running())
        runner.release.clear()
        assert d.scan() == [("alpha", task)]
        assert set(d.running()) == {("alpha", task, "q")}
        eng.add_items(task, [_item("c")], roles=ROLES, author="human")
        assert d.scan() == []
        effect = d.submit("alpha", task, EXPLORER, item="c").result(1)
        assert effect.outcome == "deferred" and "comment turn on q" in effect.reason
        runner.release.set()
        assert _wait(lambda: [c[4].item for c in runner.calls] == ["b", "q"] and not d.running())
        assert d.scan() == [("alpha", task)]
        assert _wait(lambda: [c[4].item for c in runner.calls] == ["b", "q", "c"])
    finally:
        runner.release.set()
        d.stop()


def test_comment_turns_wait_for_the_budget_and_the_hold(home):
    eng = _eng(home, "alpha")
    task = _question_task(eng)
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD, budget_usd=0.0).subscribe(_spec())
    try:
        assert d.scan() == []                                   # budget spent
        d.budget_usd = None
        eng.hold_task(task, "Wait.")
        assert d.scan() == []
        eng.release_task(task)
        assert d.scan() == [("alpha", task)]
    finally:
        d.stop()


def test_a_question_resolved_during_its_comment_turn_stays_done(home):
    eng = _eng(home, "alpha")
    task = _question_task(eng)
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert d.scan() == [("alpha", task)]
        assert _wait(lambda: runner.calls)
        eng.resolve_item(task, "q")
        runner.release.set()
        assert _wait(lambda: not d.running())
        state = eng.get_blackboard_state(task)
        assert state["entries"][-1]["action"] == "AGENT_FINISHED" and item_state(state, "q") == "done"
    finally:
        runner.release.set()
        d.stop()


# -- questions a person added, on a task driven by hand ------------------------------------------

def _manual_question_task(eng):
    """A task not run by the planner (no ``auto``): implementer item ``impl`` is ready, and question
    ``deck``, which a person added (no ``by``), has one reply."""
    eng.declare_task(None, title="By hand", kind="manual", max_cost_usd=5.0)
    eng.add_items("t1", [_item("impl", IMPLEMENTER), _item("deck", "human", title="Which deck?")],
                  roles=ROLES, author="human")
    eng.reply_task("t1", "Use the short one?", item="deck")
    return "t1"


def _director():
    return _spec(PLANNER, directs="planned")


def test_a_persons_question_on_a_manual_task_gets_a_comment_turn_in_the_directing_role(home):
    eng = _eng(home, "alpha")
    task = _manual_question_task(eng)
    runner = FakeRunner()
    stub = Stub(Close("RESOLVED", "no"))
    d = Scheduler(home, runner=runner, alive=DEAD, handlers={"manual": stub, "planned": stub})
    d.subscribe(_director()).subscribe(_spec(IMPLEMENTER))
    try:
        assert d.scan() == [("alpha", task)]
        assert set(d.running()) == {("alpha", task, "deck")}       # the question only, never impl
        assert _wait(lambda: runner.calls)
        _, _, role, _, assignment = runner.calls[0]
        assert role == PLANNER and assignment.item == "deck"
        assert assignment.work["by"] is None and assignment.work["question"] == "Which deck?"
        runner.release.set()
        assert _wait(lambda: not d.running())
        assert d.scan() == []
        eng.reply_task(task, "Or the long one?", item="deck")
        assert d.scan() == [("alpha", task)]
        assert _wait(lambda: len(_actions(eng, task, "AGENT_FINISHED")) == 2 and not d.running())
        assert d.scan() == []
        state = eng.get_blackboard_state(task)
        assert [s["item"] for s in _actions(eng, task, "AGENT_STARTED")] == ["deck", "deck"]
        assert [e["key"] for e in _actions(eng, task, "ITEM")] == ["impl", "deck"]   # no planner item
        assert stub.calls == [] and state["status"] == "EXPLORING"                  # no handler, no replanning
        assert item_state(state, "impl") == "ready"
    finally:
        runner.release.set()
        d.stop()


def test_without_a_directing_role_a_persons_question_is_never_due(home):
    eng = _eng(home, "alpha")
    task = _manual_question_task(eng)
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(IMPLEMENTER)).subscribe(_spec(EXPLORER))
    try:
        assert d.scan() == [] and d.scan() == []
        assert not _actions(eng, task, "AGENT_STARTED") and not _actions(eng, task, "HARNESS_STEP")
    finally:
        d.stop()


def test_a_persons_question_waits_for_the_hold_and_the_task_budget(home):
    eng = _eng(home, "alpha")
    task = _manual_question_task(eng)
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_director())
    try:
        eng.hold_task(task, "Wait.")
        assert d.scan() == []
        eng.release_task(task)
        s = eng.claim_run(task, EXPLORER, lambda t, ts: {"pid": None, "session_id": "x"}, timeout=60,
                          validate=lambda t: True)
        eng.finish_run(task, s["id"], "ok", cost_usd=6.0)                         # over its $5 cap
        assert d.scan() == []
        assert not [r for r in _actions(eng, task, "AGENT_STARTED") if r.get("item") == "deck"]
    finally:
        d.stop()


def test_a_dead_comment_turn_on_a_manual_task_is_finished_and_not_rerun(home):
    eng = _eng(home, "alpha")
    task = _manual_question_task(eng)
    s = eng.claim_run(task, PLANNER, lambda t, ts: {"pid": 999999, "session_id": "s",
                                                    "work": {"kind": "comment", "reply": "x"}},
                      timeout=60, validate=lambda t: True, item="deck")
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_director())
    try:
        assert d.scan() == []                                                      # the attempt was made
        finished = _actions(eng, task, "AGENT_FINISHED")
        assert [f["started"] for f in finished] == [s["id"]] and finished[0]["outcome"] == "abandoned"
    finally:
        d.stop()


# -- roots: items that wait for a person -----------------------------------------------------------

def test_a_planner_item_that_asks_gets_comment_turns_and_runs_again_after_resolve(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    eng.add_items("t1", [_item("planner@1", PLANNER)], roles=ROLES, author="blast", from_handler=True)
    eng.ask_item("t1", "planner@1", "Split by module?", author="claude-planner")
    eng.reply_task("t1", "Which modules?", item="planner@1", roles=ROLES)
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD, handlers={}).subscribe(_director())
    try:
        assert d.scan() == [("alpha", "t1")]
        assert _wait(lambda: runner.calls and not d.running())
        _, _, role, _, assignment = runner.calls[0]
        assert role == PLANNER and assignment.item == "planner@1"
        assert (assignment.work["kind"], assignment.work["root"], assignment.work["question"]) == (
            "comment", "asked", "Split by module?")
        assert d.scan() == []                                           # answered; the item still waits
        assert item_state(eng.get_blackboard_state("t1"), "planner@1") == "waiting"
        eng.resolve_item("t1", "planner@1", note="Yes, by module.")
        assert d.scan() == [("alpha", "t1")]
        assert _wait(lambda: len(runner.calls) == 2)
        work = runner.calls[1][4].work
        assert work["kind"] == "item" and work["reply"]["resolve"] and work["reply"]["text"] == "Yes, by module."
        assert [c["text"] for c in work["reply"]["comments"]] == ["Which modules?"]
    finally:
        d.stop()


def test_a_comment_turn_on_a_root_and_its_roles_runs_never_overlap(home):
    eng = _eng(home, "alpha")
    task = _item_task(eng, None, "a", "b")
    eng.ask_item(task, "a", "A or B?", author="claude-explorer")
    eng.reply_task(task, "Why?", item="a")
    runner = FakeRunner(report=True)
    d = Scheduler(home, runner=runner, alive=DEAD, handlers={}).subscribe(_spec(max_running=3, max_per_cwd=3))
    try:
        assert d.scan() == [("alpha", task)]                            # b; the comment on a waits
        assert set(d.running()) == {("alpha", task, "b")}
        runner.release.set()
        assert _wait(lambda: not d.running())
        runner.release.clear()
        assert d.scan() == [("alpha", task)]
        assert set(d.running()) == {("alpha", task, "a")}
        eng.add_items(task, [_item("c")], roles=ROLES, author="human")
        assert d.scan() == []
        effect = d.submit("alpha", task, EXPLORER, item="c").result(1)
        assert effect.outcome == "deferred" and "comment turn on a" in effect.reason
        runner.release.set()
        assert _wait(lambda: not d.running())
        state = eng.get_blackboard_state(task)
        assert item_state(state, "a") == "waiting" and not [r for r in _actions(eng, task, "REPORT") if r["item"] == "a"]
    finally:
        runner.release.set()
        d.stop()


def test_a_root_on_a_manual_task_gets_comment_turns_and_is_left_ready_after_resolve(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="By hand", kind="manual")
    eng.add_items("t1", [_item("a"), _item("impl", IMPLEMENTER)], roles=ROLES, author="human")
    eng.ask_item("t1", "a", "Which host?", author="claude-explorer")
    eng.reply_task("t1", "Why not staging?", item="a")
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(PLANNER, directs="planned"))  # no explorer spec
    d.subscribe(_spec(IMPLEMENTER))
    try:
        assert d.scan() == [("alpha", "t1")]
        assert _wait(lambda: runner.calls and not d.running())
        assert runner.calls[0][2] == PLANNER and runner.calls[0][4].item == "a"   # the directing role answers
        eng.resolve_item("t1", "a", note="Staging.")
        assert d.scan() == [] and len(runner.calls) == 1
        state = eng.get_blackboard_state("t1")
        assert item_state(state, "a") == "ready" and item_state(state, "impl") == "ready"
    finally:
        d.stop()
