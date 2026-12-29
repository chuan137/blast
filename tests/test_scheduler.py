"""Scheduler: the reconciler scan on work items, task handlers, capacity, ad hoc runs, shutdown."""
from blast.core.common import summary_text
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
    _item_model,
    check_batch,
)
from blast.agents import EXPLORER, IMPLEMENTER, PLANNER, REVIEWER, REVIEWER_AUTHOR
from blast.agents.runner import RoleSpec
from blast.agents.runs import pid_alive
from blast.core.items import Item, RoleTraits, item_state
from blast.harness.handlers import Close, Wait
from coding_roles import reconcile_idle as default_reconcile_idle
from blast.harness.scheduling import Throttle
from blast.dashboard import replay_blackboard
from blast.core import BlastEngine
from blast.setup.projects import init_project, load_project
from fakes import FakeEmbedder, bound_engine

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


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
                                       "model": assignment.model or spec.model,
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
            form = {"findings": "Done."} if spec.name == EXPLORER else (
                {"verdict": "pass"} if spec.name == REVIEWER else (
                    {"tests": "pytest: 1 passed"} if spec.name == IMPLEMENTER else None))
            eng.report_item(assignment.task, assignment.item, "Done.", roles=ROLES, author=spec.author, form=form)
        eng.finish_run(assignment.task, started["id"], self.outcome, session_id=started["session_id"],
                       cost_usd=0.5 if comment else None)
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": self.outcome, "started": started["id"],
                **({"cost_usd": 0.5} if comment else {})}


def _work_fields(work):
    """AGENT_STARTED ``work`` as the runner writes it for a comment turn; nothing for other runs."""
    if work.get("yielded") is not None:    # the resume of an item that yielded: no attempt
        return {"work": {"kind": "item", "yielded": sorted(work["yielded"])}}
    if work.get("kind") != "comment":
        return {}
    return {"work": {"kind": "comment", "reply": work["reply"]["reply"]}}


def NO_IDLE(task, why):
    """The idle step of a scheduler that must not touch the board: it waits."""
    return Wait("test: nothing to do")


class Stub:
    """A task handler that returns ``results`` in turn (the last one repeats); an exception is
    raised, a callable is called with (task, why)."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def reconcile_idle(self, task, why):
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
    _item_task(_eng(home, "alpha"), "t14", title="A1")
    _item_task(_eng(home, "alpha"), "t15", "b", title="A2")
    _item_task(_eng(home, "beta"), "t19", title="B1")
    runner = FakeRunner()
    from blast.setup.projects import update_project_settings
    update_project_settings(home, "alpha", max_running=1)
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    started = d.scan()
    # Alpha has filled its project limit; beta still gets a slot.
    assert started == [("alpha", "t14"), ("beta", "t19")]
    assert d.scan() == []  # at capacity
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_project_models_apply_to_every_item(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "plain", _item("named"))
    from blast.setup.projects import update_project_settings
    update_project_settings(home, "alpha", models={EXPLORER: "opus"}, efforts={EXPLORER: "high"})
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    d.scan()
    assert _wait(lambda: len(runner.calls) == 2)
    assert {call[4].work["input_form"]["values"]["lang"] for call in runner.calls} == {"en"}
    assert {call[4].effort for call in runner.calls} == {"high"}
    assert {call[4].item: call[4].model for call in runner.calls} == {"plain": "opus", "named": "opus"}
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


def test_legacy_isolated_start_without_model_requires_an_isolated_retry():
    item = _item("review", REVIEWER)
    state = {"entries": [{"action": "AGENT_STARTED", "item": item.key,
                          "sandbox_policy": {"blast_home": {"mode": "isolated"}}}]}
    assert _item_model(state, item, "codex") == "codex-srt"
    assert _item_model(state, item, "codex-srt:gpt-6.2-sol") == "codex-srt:gpt-6.2-sol"
    assert _item_model(state, _item("other", REVIEWER), "codex") == "codex"


@pytest.mark.parametrize("manual", [False, True])
def test_reviewer_retry_preserves_srt_after_project_model_change(home, manual):
    from blast.setup.projects import update_project_settings

    eng = _eng(home, "alpha")
    task = _item_task(eng, None, _item("review", REVIEWER, isolation="srt"))
    update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
    runner = FakeRunner(outcome="error")
    runner.release.set()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(REVIEWER))
    try:
        assert scheduler.scan() == [("alpha", task)]
        assert _wait(lambda: not scheduler.running())
        update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
        if manual:
            eng.block_item(task, "review", "blocked")
            eng.retry_item(task, "review")
        assert scheduler.scan() == [("alpha", task)]
        assert _wait(lambda: not scheduler.running())
        # The project now runs plain codex: the retry takes that model and keeps the isolation.
        assert [call[4].model for call in runner.calls] == ["codex:gpt-6.2-sol", "codex:gpt-6.2-sol"]
        assert [call[4].isolation for call in runner.calls] == ["srt", "srt"]
    finally:
        scheduler.stop()


def test_isolation_on_the_item_holds_without_any_srt_history(home):
    """No earlier run exists: the item's own isolation, not a ``codex-srt`` model name, starts it isolated."""
    from blast.setup.projects import update_project_settings

    eng = _eng(home, "alpha")
    task = _item_task(eng, None, _item("review", REVIEWER, isolation="srt"))
    update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
    runner = FakeRunner()
    runner.release.set()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(REVIEWER))
    try:
        assert scheduler.scan() == [("alpha", task)]
        assert _wait(lambda: not scheduler.running())
        assert [(call[4].model, call[4].isolation) for call in runner.calls] == [("codex:gpt-6.2-sol", "srt")]
    finally:
        scheduler.stop()


def test_an_explicit_project_downgrade_is_not_masked_by_srt_history(home):
    """History says srt; the project now declares its reviewer isolation none. Never start it unisolated."""
    from blast.setup.projects import update_project_settings

    eng = _eng(home, "alpha")
    task = _item_task(eng, None, _item("review", REVIEWER))
    update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
    root = home / "repo-alpha" / ".blast" / "roles" / "reviewer"
    root.mkdir(parents=True)
    (root / "role.yaml").write_text("schema: role.blast/v1\nname: reviewer\nisolation: srt\n")
    runner = FakeRunner(outcome="error")
    runner.release.set()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(REVIEWER))
    try:
        assert scheduler.scan() == [("alpha", task)]
        assert _wait(lambda: not scheduler.running())
        (root / "role.yaml").write_text("schema: role.blast/v1\nname: reviewer\nisolation: none\n")
        try:
            started = scheduler.scan()
        except ValueError:
            started = []  # an explicit refusal is acceptable; a silent unisolated start is not
        assert _wait(lambda: not scheduler.running())
        assert started == []  # no new run under a silently changed isolation
        assert [call[4].isolation for call in runner.calls] == ["srt"]
    finally:
        scheduler.stop()


def test_comment_turn_on_an_isolated_item_preserves_srt_after_project_model_change(home):
    """A comment turn runs on the question an item asked, in that item's role and isolation."""
    from blast.setup.projects import update_project_settings

    eng = _eng(home, "alpha")
    task = _item_task(eng, None, _item("review", REVIEWER, isolation="srt"))
    update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
    runner = FakeRunner(report=True)
    runner.release.set()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(REVIEWER))
    try:
        assert scheduler.scan() == [("alpha", task)]
        assert _wait(lambda: not scheduler.running())
        eng.add_items(task, [_item("q", "human", title="Which port?", by="review")], roles=ROLES, author="human")
        update_project_settings(home, "alpha", models={REVIEWER: "codex:gpt-6.2-sol"})
        eng.reply_task(task, "9443.", item="q")
        assert scheduler.scan() == [("alpha", task)]
        assert _wait(lambda: not scheduler.running())
        assert [(call[4].item, call[4].model, call[4].isolation) for call in runner.calls] == [
            ("review", "codex:gpt-6.2-sol", "srt"), ("q", "codex:gpt-6.2-sol", "srt")]
    finally:
        scheduler.stop()


def test_spawn_failures_are_recorded_and_retry_budget_stops_hot_loop(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    spec = RoleSpec(name=EXPLORER, author="claude-explorer",
                    command=lambda ctx: ["/nonexistent/claude"])
    scheduler = Scheduler(home, interval=0.02, alive=DEAD, reconcile_idle=NO_IDLE).subscribe(spec)
    scheduler.max_attempts = 2  # the server's default (the item's own is 3)
    scheduler.start()
    try:
        assert _wait(lambda: len(_actions(eng, "t1", "BLOCKED")) == 1)
        time.sleep(0.1)
        starts = _actions(eng, "t1", "AGENT_STARTED")
        finishes = _actions(eng, "t1", "AGENT_FINISHED")
        assert len(starts) == len(finishes) == 2
        assert all(start["item"] == "a" for start in starts)
        assert all(finish.get("data", {}).get("subtype") == "spawn_failed" for finish in finishes)
        # The task went idle (stuck) with no handler for its kind: logged, nothing written, then left alone.
        assert _actions(eng, "t1", "HARNESS_STEP") == []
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
    _item_task(_eng(home, "alpha"), "t14", title="A1")
    runner = FakeRunner()
    first = Scheduler(home, runner=runner).subscribe(_spec())
    second = Scheduler(home, runner=FakeRunner()).subscribe(_spec())

    assert first.scan() == [("alpha", "t14")]
    with pytest.raises(SchedulerAlreadyRunning):
        second.scan()

    runner.release.set()
    assert _wait(lambda: not first.running())
    first.stop()
    second.stop()


def test_ready_items_are_found_without_board_writes(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t14", title="A1")
    scheduler = Scheduler(home, alive=DEAD).subscribe(_spec())
    before = eng.board_file("t14").read_bytes()

    candidates = scheduler._reconcile(project_id="alpha", task_id="t14", cwd_override=None)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.project == "alpha" and candidate.task == "t14" and candidate.item.key == "a"
    assert candidate.running == set()
    assert eng.board_file("t14").read_bytes() == before
    scheduler.stop()


def test_stale_item_is_rejected_when_the_run_is_claimed(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)

    def done_elsewhere(home_, project, assignment, spec):
        eng.report_item(assignment.task, assignment.item, "Done by hand.", roles=ROLES, author="human",
                        form={"findings": "Done by hand."})

    runner = FakeRunner(before_claim=done_elsewhere)
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    call = d.submit("alpha", "t1", EXPLORER, item="a")
    effect = call.result(5)
    assert effect.outcome == "skipped" and effect.reason == "stale assignment"
    assert runner.calls == [] and _actions(eng, "t1", "AGENT_STARTED") == []
    d.stop()


def test_unsubscribed_role_is_skipped_without_a_block(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t21", _item("a", IMPLEMENTER))
    scheduler = Scheduler(home, alive=DEAD, agent_roles={EXPLORER, IMPLEMENTER}).subscribe(_spec())
    before = eng.board_file("t21").read_bytes()
    try:
        assert scheduler.scan() == []
        assert scheduler.running() == {}
        assert eng.board_file("t21").read_bytes() == before
    finally:
        scheduler.stop()


def test_item_with_no_agent_is_blocked_once(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t21", _item("a", IMPLEMENTER), "b")
    runner = FakeRunner()
    scheduler = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert scheduler.scan() == [("alpha", "t21")]      # b runs; a is denied
        assert scheduler.scan() == []
        assert scheduler.scan() == []
        blocks = _actions(eng, "t21", "BLOCKED")
        assert len(blocks) == 1
        assert blocks[0]["item"] == "a" and blocks[0]["author"] == "blast"
        assert blocks[0]["summary"] == {"title": "no agent for implementer", "points": []}
    finally:
        runner.release.set()
        scheduler.stop()


def test_stale_deny_writes_nothing(home, monkeypatch):
    eng = _eng(home, "alpha")
    _item_task(eng, None, _item("a", IMPLEMENTER))
    real_block = BlastEngine.block_item

    def report_first(self, task, key, reason, **kw):
        # The item is reported between the gate's deny and the locked write.
        eng.report_item(task, key, "Done by hand.", roles=ROLES, author="human",
                        form={"findings": "Done by hand."})
        return real_block(self, task, key, reason, **kw)

    monkeypatch.setattr(BlastEngine, "block_item", report_first)
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, reconcile_idle=Stub(Close("RESOLVED", "Done.")).reconcile_idle)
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
    _item_task(_eng(home, "alpha"), "t30", title="created without a scheduler notification")

    assert _wait(lambda: any(call[1] == "t30" for call in runner.calls))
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
    _item_task(_eng(home, "alpha"), "t14", title="A1")
    _item_task(_eng(home, "alpha"), "t15", "b", title="A2")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, interval=0.05, reconcile_idle=NO_IDLE).subscribe(_spec())
    d.start()
    assert _wait(lambda: len(runner.calls) == 1)
    runner.release.set()
    # FakeRunner writes no REPORT; after a's retries run out (BLOCKED), the scheduler starts t15.
    assert _wait(lambda: {c[1] for c in runner.calls} == {"t14", "t15"})
    d.stop()


def test_reviewer_and_explorer_split_the_work(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t32", title="fresh")
    _item_task(eng, "t43", _item("review", REVIEWER), title="needs review")
    runner = FakeRunner()
    d = (Scheduler(home, runner=runner, alive=DEAD)
         .subscribe(_spec(REVIEWER)).subscribe(_spec(EXPLORER)))
    d.scan()
    assert _wait(lambda: len(runner.calls) == 2)
    roles = {c[1]: c[2] for c in runner.calls}
    assert roles == {"t32": EXPLORER, "t43": REVIEWER}
    runner.release.set()
    d.stop()


def test_project_without_root_is_skipped(tmp_path):
    init_project(tmp_path, "noroot", roots=[])
    _item_task(_eng(tmp_path, "noroot"), "t52", title="X")
    runner = FakeRunner()
    d = Scheduler(tmp_path, runner=runner).subscribe(_spec())
    assert d.scan() == []


def test_only_a_blocks_link_holds_a_task_back_until_the_blocker_is_resolved(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t13", title="A")
    _item_task(eng, "t18", title="B")
    _item_task(eng, "t22", title="C")
    eng.link_task("t13", add=[{"type": "blocks", "task": "t18"}, {"type": "relates", "task": "t22"}])
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=3, max_per_cwd=3))
    try:
        assert sorted(t for _, t in d.scan()) == ["t13", "t22"]  # t18 waits; relates holds nothing
    finally:
        runner.release.set()
        d.stop()


def test_hand_driven_tasks_are_not_scanned(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t31", "Manual")
    eng.add_items("t31", [_item("a")], roles=ROLES, author="human")
    handler = Stub(Close("RESOLVED", "Done."))
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, reconcile_idle=handler.reconcile_idle).subscribe(_spec())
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

    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, reconcile_idle=NO_IDLE).subscribe(_spec())
    d.max_attempts = 2  # the server's default (the item's own is 3)
    assert d.scan() == []
    assert d.scan() == []

    blocked = _actions(eng, "t1", "BLOCKED")
    assert len(blocked) == 1
    assert blocked[0]["author"] == "blast" and blocked[0]["item"] == "a"
    assert "failure output 1" in summary_text(blocked[0]["summary"])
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

    d = Scheduler(home, runner=failing, alive=DEAD, interval=0.02, reconcile_idle=NO_IDLE).subscribe(_spec())
    d.max_attempts = 2  # the server's default (the item's own is 3)
    d.start()
    try:
        assert _wait(lambda: _actions(eng, "t1", "BLOCKED"))
        time.sleep(0.1)
        assert runs == ["a", "a"]                                  # retried once, then denied
        blocked = _actions(eng, "t1", "BLOCKED")
        assert len(blocked) == 1 and blocked[0]["item"] == "a"
        assert "last run output:\n- failure 2" in summary_text(blocked[0]["summary"])
    finally:
        d.stop()


HANG = "import time; time.sleep(60)"


