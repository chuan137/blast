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


# -- task handlers ----------------------------------------------------------------------------

def test_a_handler_item_starts_in_the_same_scan_that_found_the_task_idle(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    handler = Stub([_item("a")])
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=handler.reconcile_idle).subscribe(_spec())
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
    d = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=handler.reconcile_idle).subscribe(_spec())
    try:
        assert d.scan() == [("alpha", "t1")]
        assert d.scan() == [] and d.scan() == []                 # a is running
        assert len(handler.calls) == 1
        eng.set_task_settings("t1", {"run": "paused"}, note="a person looks first")
        runner.release.set()
        assert _wait(lambda: not d.running())
        assert d.scan() == []                                     # drained, but held
        assert len(handler.calls) == 1
        eng.set_task_settings("t1", {"run": "running"})
        assert d.scan() == []
        assert [why.kind for why in handler.calls] == ["start", "drained"]
        state = eng.get_blackboard_state("t1")
        assert state["outcome"] == "RESOLVED"
        assert _actions(eng, "t1", "RESOLVE_TASK")[0]["author"] == "blast"
        assert d.scan() == [] and len(handler.calls) == 2         # closed tasks are not scanned
    finally:
        runner.release.set()
        d.stop()


def test_a_raising_handler_is_logged_and_the_task_waits_for_a_new_record(home, caplog):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    handler = Stub(RuntimeError("handler bug"), [_item("a")])
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=handler.reconcile_idle).subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []
        assert _actions(eng, "t1", "HARNESS_STEP") == [] and len(handler.calls) == 1
        assert caplog.text.count("task handler error") == 1 and "handler bug" in caplog.text
        eng.set_task_settings("t1", {"run": "paused"}, note="look")                               # a newer record
        eng.set_task_settings("t1", {"run": "running"})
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
def test_a_handler_result_that_breaks_the_rules_is_one_error(home, result, why, caplog):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Auto", auto=True)
    handler = Stub(result)
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD, reconcile_idle=handler.reconcile_idle).subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []
        assert _actions(eng, "t1", "HARNESS_STEP") == [] and len(handler.calls) == 1
        assert caplog.text.count("task handler error") == 1 and why in caplog.text
        assert _actions(eng, "t1", "ITEM") == []
    finally:
        d.stop()


def test_hand_added_items_run_to_completion_under_the_scanner(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", _item("b", after=("a",)), _item("w", IMPLEMENTER, after=("a",)))
    handler = Stub(Close("RESOLVED", "Every item reported."))
    runner = FakeRunner(report=True)
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD, interval=0.02, reconcile_idle=handler.reconcile_idle)
    d.subscribe(_spec(max_running=2, max_per_cwd=2)).subscribe(_spec(IMPLEMENTER))
    d.start()
    try:
        assert _wait(lambda: eng.get_blackboard_state("t1")["outcome"] == "RESOLVED")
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
    first = Scheduler(home, runner=FakeRunner(), alive=DEAD, reconcile_idle=Stub([_item("a")]).reconcile_idle)
    first.subscribe(_spec())
    first.throttle.observe(billing_error=True, outcome="error")  # added, but nothing may start
    assert first.scan() == []
    assert [i["key"] for i in _actions(eng, "t1", "ITEM")] == ["a"]
    first.stop()

    runner = FakeRunner()
    second = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=NO_IDLE).subscribe(_spec())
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
    d = Scheduler(home, reconcile_idle=Stub(Close("ABANDONED", "Dropped.")).reconcile_idle).subscribe(spec)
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
        d = Scheduler(home, reconcile_idle=Stub(Close("ABANDONED", "Dropped.")).reconcile_idle).subscribe(_spec())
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
    _item_task(_eng(home, "alpha"), "t14", title="A1")
    _item_task(_eng(home, "alpha"), "t15", "b", title="A2")
    calls = []

    def run(home, project, assignment, spec, **kwargs):
        calls.append((project, assignment.task, spec.name, assignment.cwd, assignment.item))
        return {"project": project, "task": assignment.task, "role": spec.name,
                "ran": True, "outcome": "ok"}

    result = Scheduler(home, runner=run, alive=DEAD).run_once("alpha", "t15", _spec())
    assert result["ran"] and result["outcome"] == "ok"
    assert calls == [("alpha", "t15", EXPLORER, str((home / "repo-alpha").resolve()), "b")]


def test_run_once_on_an_auto_task_with_no_ready_item_of_the_role_does_nothing(home):
    _item_task(_eng(home, "alpha"), "t14", _item("r", REVIEWER))
    calls = []
    result = Scheduler(home, runner=lambda *a, **k: calls.append(a) or {}, alive=DEAD).run_once(
        "alpha", "t14", _spec())
    assert result["skipped"] == "nothing to do" and calls == []


@pytest.mark.parametrize("fails", [False, True])
def test_run_once_releases_scheduler_after_result_or_runner_error(home, fails):
    _item_task(_eng(home, "alpha"), "t14")

    def run(*args, **kwargs):
        if fails:
            raise RuntimeError("runner failed")
        return {"ran": True, "outcome": "ok"}

    scheduler = Scheduler(home, runner=run, alive=DEAD)
    result = scheduler.run_once("alpha", "t14", _spec())
    assert result["outcome"] == ("error" if fails else "ok")
    assert scheduler.running() == {}
    assert not scheduler._scheduler_lock.held
    replacement = Scheduler(home, alive=DEAD)
    try:
        assert replacement.scan() == []
    finally:
        replacement.stop()


def test_run_once_on_a_hand_driven_task_has_nothing_to_run(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t31", "Manual")
    runner = FakeRunner()
    runner.release.set()

    result = Scheduler(home, runner=runner, alive=DEAD).run_once("alpha", "t31", _spec(REVIEWER))
    assert not result["ran"] and result["outcome"] == "skipped"
    assert runner.calls == [] and not _actions(eng, "t31", "AGENT_STARTED")


def test_a_submit_without_an_item_is_skipped(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None)
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    try:
        effect = d.submit("alpha", "t1", EXPLORER).result(1)
        assert effect.outcome == "skipped" and "no item" in effect.reason
        assert not _actions(eng, "t1", "AGENT_STARTED")
    finally:
        d.stop()


def test_run_once_rejects_an_existing_scheduler(home):
    _item_task(_eng(home, "alpha"), "t14", title="A1")
    runner = FakeRunner()
    scheduler = Scheduler(home, runner=runner).subscribe(_spec())
    scheduler.scan()
    try:
        with pytest.raises(SchedulerAlreadyRunning):
            Scheduler(home, runner=lambda *args, **kwargs: {}).run_once("alpha", "t14", _spec())
    finally:
        runner.release.set()
        assert _wait(lambda: not scheduler.running())
        scheduler.stop()


# -- shutdown, dashboard, billing -------------------------------------------------------------

def test_stop_kills_live_runs_and_records_abandoned(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t14", title="A1")
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=60,
                    command=lambda ctx: [sys.executable, "-c", HANG])
    d = Scheduler(home).subscribe(spec)
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop()
    assert time.time() - t0 < 10
    t = replay_blackboard(load_project(home, "alpha"))["tasks"][0]
    assert [r["outcome"] for r in t["runs"]] == ["abandoned"] and t["active_run"] is None
    assert [s["item"] for s in _actions(eng, "t14", "AGENT_STARTED")] == ["a"]


def test_dashboard_shows_active_run(home):
    eng = _eng(home, "alpha")
    eng.declare_task("t14", "A1")
    eng.start_run("t14", REVIEWER, lambda t, tasks: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                  author=REVIEWER_AUTHOR)
    t = replay_blackboard(load_project(home, "alpha"))["tasks"][0]
    assert t["active_run"]["role"] == REVIEWER and t["active_run"]["pid"] == os.getpid()
    assert t["total_entries"] == 0  # events (the creation, the run) are not cards
    assert [e["action"] for e in t["events"]] == ["TASK_CREATED", "AGENT_STARTED"]


def test_billing_error_detection():
    assert _is_billing_error({"outcome": "error", "billing_error": True})
    assert not _is_billing_error({"outcome": "error", "billing_error": False})
    assert not _is_billing_error({"outcome": "error", "result": "Your account has run out of credits."})


def test_billing_backoff_pauses_scan(home):
    _item_task(_eng(home, "alpha"), "t14", title="A1")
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
    _item_task(_eng(home, "alpha"), "t14", title="A1")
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


def test_billing_backoff_falls_back_to_capped_delay_on_unparseable_reset(home):
    _item_task(_eng(home, "alpha"), "t14")

    def run(*args, **kwargs):
        return {"outcome": "error", "billing_error": True,
                "result": "Insufficient credits; resets 99:99pm (Unknown/Timezone)"}

    d = Scheduler(home, runner=run, alive=DEAD,
                  throttle=Throttle(initial=BILLING_BACKOFF_MAX)).subscribe(_spec())
    before = time.monotonic()
    try:
        assert d.scan() == [("alpha", "t14")]
        assert _wait(lambda: not d.running())
        until = d.throttle.snapshot()[1]
        assert before + BILLING_BACKOFF_MAX <= until <= time.monotonic() + BILLING_BACKOFF_MAX
        assert d.throttle.snapshot()[0] == BILLING_BACKOFF_MAX
    finally:
        d.stop()


def test_billing_backoff_pauses_until_the_reset_hint(home, caplog):
    _item_task(_eng(home, "alpha"), "t14")

    def run(*args, **kwargs):
        return {"outcome": "error", "billing_error": True,
                "result": "You've hit your 5-hour limit; try again in 3 hours"}

    d = Scheduler(home, runner=run, alive=DEAD).subscribe(_spec())
    before = time.monotonic()
    try:
        assert d.scan() == [("alpha", "t14")]
        assert _wait(lambda: not d.running())
        delay = 3 * 3600 + 60
        assert before + delay <= d.throttle.snapshot()[1] <= time.monotonic() + delay
        assert d.throttle.snapshot()[0] == BILLING_BACKOFF_INITIAL
        assert "pausing dispatch for 10860s (reset at " in caplog.text
    finally:
        d.stop()


def test_resume_clears_billing_backoff(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t14")
    throttle = Throttle(initial=600)
    d = Scheduler(home, runner=lambda *a, **k: {"outcome": "ok"}, alive=DEAD, throttle=throttle).subscribe(_spec())
    eng.set_task_settings("t14", {"run": "paused"}, note="hold")
    d.scan()
    throttle.observe(billing_error=True, outcome="error")
    assert not throttle.is_open()
    d.scan()  # still paused: the backoff stands
    assert not throttle.is_open()
    eng.set_task_settings("t14", {"run": "running"}, note="resume")
    try:
        assert d.scan() == [("alpha", "t14")]  # cleared by the resume, dispatched in the same scan
        assert throttle.snapshot()[0] == throttle.initial
    finally:
        d.stop()


def test_stop_waits_for_completion_handler_and_then_releases_lock(home):
    _item_task(_eng(home, "alpha"), "t14")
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


def test_a_task_that_is_not_auto_is_left_alone_with_its_threads(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="By hand")
    eng.add_items("t1", [_item("impl", IMPLEMENTER), _item("deck", "human", title="Which deck?")],
                  roles=ROLES, author="human")
    eng.reply_task("t1", "Use the short one?", item="deck")
    runner = FakeRunner()
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(PLANNER, directs="planned")).subscribe(
        _spec(IMPLEMENTER))
    try:
        assert d.scan() == [] and d.scan() == []
        assert not _actions(eng, "t1", "AGENT_STARTED") and runner.calls == []
        assert item_state(eng.get_blackboard_state("t1"), "impl") == "ready"
    finally:
        d.stop()


def test_a_task_whose_routes_all_reach_done_waits_open_for_a_person_to_close(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Route", auto=True)
    runner = FakeRunner(report=True)
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        eng.add_items("t1", [Item("a", "A", EXPLORER, next="b"), Item("b", "B", EXPLORER, after=("a",), next="done")],
                      roles=ROLES, author="human")
        assert _wait(lambda: (d.scan() or True) and item_state(eng.get_blackboard_state("t1"), "b") == "done")
        d.scan()
        d.scan()
        assert [c[4].item for c in runner.calls] == ["a", "b"]
        state = eng.get_blackboard_state("t1")
        assert state["run"] == "running" and state["outcome"] is None  # never closed behind a person's back
        assert not [e for e in state["entries"] if e.get("role") == PLANNER or e.get("action") == "WAKE"]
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


def test_a_worktree_task_on_a_non_git_root_logs_one_error_and_waits(home, caplog):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", worktree=True)
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec())
    try:
        assert d.scan() == [] and d.scan() == []
        assert _actions(eng, "t1", "HARNESS_STEP") == []
        assert caplog.text.count("not a git work tree") == 1
        assert runner.calls == []
    finally:
        runner.release.set()
        d.stop()


# -- comment turns on questions (docs/design/question-thread-plan.md) ------------------------

def _question_task(eng, *more):
    """An auto task: explorer item ``a`` (done) asked question ``q``, which has one reply; ``more``
    items are added after it."""
    task = _item_task(eng, None, "a")
    eng.report_item(task, "a", "Need a port.", roles=ROLES, author="human", form={"findings": "Need a port."})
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
        eng.set_task_settings(task, {"run": "paused"}, note="Wait.")
        assert d.scan() == []
        eng.set_task_settings(task, {"run": "running"})
        assert d.scan() == [("alpha", task)]
    finally:
        d.stop()


def _director():
    return _spec(PLANNER, directs="planned")


# -- roots: items that wait for a person -----------------------------------------------------------

# -- containers, yield returns, single flight (docs/design/work-item-forms.md §3.3) --------------------

ANSWER = {"fields": [{"name": "answer", "type": "text", "fill": "agent", "required": True}]}


def _fold(eng, task, key):
    from blast.core.items import folded
    return folded(eng.get_blackboard_state(task))[key]


def _scan_wait(d, cond, timeout=5.0):
    return _wait(lambda: (d.scan() or True) and cond(), timeout)


def test_a_container_whose_branch_is_complete_is_closed_by_the_harness_with_the_returned_forms(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Group", auto=True)
    eng.add_items("t1", [
        Item("grp", "A group", None, next="done"),
        Item("c1", "C1", EXPLORER, parent="grp", next="done", form=ANSWER),
        Item("c2", "C2", EXPLORER, parent="grp", next="done", form=ANSWER),
        Item("spare", "Spare", EXPLORER, parent="grp", staged=True)], roles=ROLES, author="human")

    def work(home, project, assignment, spec):
        BlastEngine(str(home), project=project).report_item(
            "t1", assignment.item, "ok.", roles=ROLES, author=spec.author, form={"answer": f"from {assignment.item}"})

    runner = FakeRunner(before_run=work)
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    try:
        assert _scan_wait(d, lambda: item_state(eng.get_blackboard_state("t1"), "grp") == "done")
    finally:
        d.stop()
    state = eng.get_blackboard_state("t1")
    assert state["run"] == "running"                                        # every route done: it waits for a person
    assert sorted(c[4].item for c in runner.calls) == ["c1", "c2"]          # no agent ran the container
    grp = _fold(eng, "t1", "grp")
    ok = {"title": "ok.", "points": []}
    assert grp["form_values"] == {"c1": {"summary": ok, "refs": [], "form": {"answer": "from c1"}},
                                  "c2": {"summary": ok, "refs": [], "form": {"answer": "from c2"}}}
    assert grp["next_chosen"] == ["done"]
    [rep] = [e for e in _actions(eng, "t1", "REPORT") if e["item"] == "grp"]
    assert rep["author"] == "blast" and rep["returns"] == grp["form_values"]
    assert rep["summary"] == ok                                             # the terminal child's takeaway
    assert item_state(state, "spare") == "dropped"                          # the staged leftover goes with the container


def test_a_director_role_container_is_closed_by_the_harness_with_the_returned_forms(home):
    """Container with a director role (new model: role=planner, flow_id set) is closed by _close_containers."""
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Group", auto=True)
    # Add container with director role and flow_id (new model)
    eng.add_items("t1", [
        Item("grp", "A group", "planner", next="done", flow_id="f1"),
        Item("c1", "C1", EXPLORER, parent="grp", next="done", form=ANSWER, flow_id="f1"),
        Item("c2", "C2", EXPLORER, parent="grp", next="done", form=ANSWER, flow_id="f1"),
    ], roles=ROLES, author="human", from_handler=True)

    def work(home, project, assignment, spec):
        BlastEngine(str(home), project=project).report_item(
            "t1", assignment.item, "ok.", roles=ROLES, author=spec.author, form={"answer": f"from {assignment.item}"})

    runner = FakeRunner(before_run=work)
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2))
    try:
        assert _scan_wait(d, lambda: item_state(eng.get_blackboard_state("t1"), "grp") == "done")
    finally:
        d.stop()
    state = eng.get_blackboard_state("t1")
    assert sorted(c[4].item for c in runner.calls) == ["c1", "c2"]          # no agent ran the container
    grp = _fold(eng, "t1", "grp")
    ok = {"title": "ok.", "points": []}
    assert grp["form_values"] == {"c1": {"summary": ok, "refs": [], "form": {"answer": "from c1"}},
                                  "c2": {"summary": ok, "refs": [], "form": {"answer": "from c2"}}}
    assert grp["next_chosen"] == ["done"]
    [rep] = [e for e in _actions(eng, "t1", "REPORT") if e["item"] == "grp"]
    assert rep["author"] == "blast" and rep["returns"] == grp["form_values"]
    assert rep["summary"] == ok                                             # the terminal child's takeaway


def test_a_parent_resumes_once_with_the_forms_of_parallel_children_and_it_costs_no_attempt(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Yield", auto=True)
    eng.add_items("t1", [Item("p", "Parent", EXPLORER, next="done", max_attempts=1)], roles=ROLES, author="human")
    seen = []

    def work(home, project, assignment, spec):
        e = BlastEngine(str(home), project=project)
        key = assignment.item
        if key == "p" and assignment.work.get("yielded") is None:
            e.yield_items("t1", "p", [Item("c1", "C1", EXPLORER, form=ANSWER), Item("c2", "C2", EXPLORER, form=ANSWER)],
                          roles=ROLES, author=spec.author)
        elif key == "p":
            seen.append(dict(assignment.work["yielded"]))
            e.report_item("t1", "p", "Decided.", roles=ROLES, author=spec.author, form={"findings": "Decided."})
        else:
            e.report_item("t1", key, "ok.", roles=ROLES, author=spec.author, form={"answer": f"from {key}"})

    runner = FakeRunner(before_run=work)
    runner.release.set()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=3, max_per_cwd=3))
    try:
        assert _scan_wait(d, lambda: _fold(eng, "t1", "p").get("result") is not None)
        for _ in range(5):                                                   # more scans: nothing runs twice
            d.scan()
            time.sleep(0.02)
    finally:
        d.stop()
    assert [c[4].item for c in runner.calls].count("p") == 2 and len(runner.calls) == 4
    ok = {"title": "ok.", "points": ()}
    assert seen == [{"c1": {"summary": ok, "refs": (), "form": {"answer": "from c1"}},
                     "c2": {"summary": ok, "refs": (), "form": {"answer": "from c2"}}}]
    p = _fold(eng, "t1", "p")
    assert p["attempts"] == 1 and p["yields"] == 1                           # max_attempts is 1: the resume is no attempt
    starts = [s for s in _actions(eng, "t1", "AGENT_STARTED") if s["item"] == "p"]
    assert [(s.get("work") or {}).get("yielded") for s in starts] == [None, ["c1", "c2"]]
    assert not _actions(eng, "t1", "BLOCKED")


def test_the_resume_waits_while_a_comment_turn_on_a_child_uses_the_parents_session(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Single flight", auto=True)
    eng.add_items("t1", [Item("p", "Parent", EXPLORER, next="done")], roles=ROLES, author="human")
    s = eng.claim_run("t1", EXPLORER, lambda t, ts: {"pid": os.getpid(), "session_id": "sp"}, timeout=60,
                      validate=lambda t: True, item="p")
    eng.yield_items("t1", "p", [Item("q", "Which deck?", "human")], roles=ROLES, author="claude-explorer")
    eng.finish_run("t1", s["id"], "ok", session_id="sp")
    eng.reply_task("t1", "Why that one?", item="q")                           # a comment: q stays open
    runner = FakeRunner()                                                    # holds its runs until released
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=3, max_per_cwd=3))
    try:
        assert d.scan() == [("alpha", "t1")]
        assert _wait(lambda: len(runner.calls) == 1)
        assert runner.calls[0][4].item == "q" and runner.calls[0][4].work["kind"] == "comment"
        eng.report_item("t1", "q", "The short one.", roles=ROLES, author="human")   # the person fills q's card
        assert item_state(eng.get_blackboard_state("t1"), "p") == "ready"
        assert d.scan() == [] and len(runner.calls) == 1                     # p must wait for the live turn
        runner.release.set()
        assert _wait(lambda: not d.running())
        assert _scan_wait(d, lambda: any(c[4].item == "p" for c in runner.calls))
        assert runner.calls[-1][4].work["yielded"] is not None
    finally:
        runner.release.set()
        d.stop()


# -- respec: new specs for the next run -----------------------------------------------------

def test_respec_swaps_the_spec_for_the_next_run_and_a_run_in_flight_keeps_its_own(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", _item("b", after=("a",)), title="two")
    seen = []
    runner = FakeRunner(before_run=lambda h, p, assignment, spec: seen.append((assignment.item, spec.timeout)),
                        report=True)
    d = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=NO_IDLE).subscribe(_spec(timeout=100.0))
    d.scan()
    assert _wait(lambda: seen == [("a", 100.0)])
    d.respec([_spec(timeout=250.0), _spec(PLANNER, timeout=1.0)])   # an unknown role (planner) is not added
    assert d.specs[EXPLORER].timeout == 250.0 and PLANNER not in d.specs
    assert seen == [("a", 100.0)]                                    # the run in flight keeps the old timeout
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.scan()
    assert _wait(lambda: len(seen) == 2)
    assert seen[1] == ("b", 250.0)
    assert _wait(lambda: not d.running())
    d.stop()


def test_respec_max_running_follows_and_sets_the_default_attempts(home):
    eng = _eng(home, "alpha")
    _item_task(eng, None, "a", "b", title="two")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=NO_IDLE).subscribe(_spec(max_running=1, max_per_cwd=2))
    assert d.scan() == [("alpha", "t1")]
    assert _wait(lambda: len(runner.calls) == 1)
    d.scan()
    assert len(runner.calls) == 1                                    # one slot
    d.respec([_spec(max_running=2, max_per_cwd=2)], max_attempts=4)
    assert d.max_attempts == 4
    d.scan()
    assert _wait(lambda: len(runner.calls) == 2)
    runner.release.set()
    assert _wait(lambda: not d.running())
    d.stop()


# -- run vs director (docs/design/interactive-planner.md §3.1, §3.3) -----------------------------------

def test_a_declared_task_runs_its_explorer_then_waits_without_closing_or_waking_a_planner(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Interactive", run="running", director="none")
    state = eng.get_blackboard_state("t1")
    assert (state["run"], state["director"]) == ("running", "none")
    eng.add_items("t1", [_item("explore")], roles=ROLES, author="human")
    runner = FakeRunner(report=True)
    runner.release.set()
    seen = []

    def handler(task, why):
        res = default_reconcile_idle(task, why)
        seen.append(res)
        return res

    d = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=handler).subscribe(_spec()).subscribe(
        _spec(PLANNER, directs="planned"))
    try:
        assert _wait(lambda: (d.scan() or True) and item_state(eng.get_blackboard_state("t1"), "explore") == "done")
        for _ in range(3):
            d.scan()
    finally:
        d.stop()
    state = eng.get_blackboard_state("t1")
    assert [c[4].item for c in runner.calls] == ["explore"]
    assert seen and all(isinstance(r, Wait) for r in seen) and "All items done" in seen[-1].reason
    assert state["run"] == "running" and state["outcome"] is None
    assert not [e for e in state["entries"] if e.get("action") == "WAKE" or e.get("role") == PLANNER]


def test_a_started_draft_wakes_its_planner_once_then_waits(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Draft")
    assert eng.get_blackboard_state("t1")["run"] == "draft"

    def plan(home_, project, assignment, spec):  # the planner's one step: ask a person, nothing to run
        BlastEngine(str(home_), project=project).report_item(
            assignment.task, assignment.item, "Asked.", roles=ROLES, author=spec.author,
            items=[Item(key="ask", title="Pick a cache", role="human")])

    runner = FakeRunner(before_run=plan)
    runner.release.set()
    seen = []

    def handler(task, why):
        res = default_reconcile_idle(task, why)
        seen.append(res)
        return res

    d = Scheduler(home, runner=runner, alive=DEAD, reconcile_idle=handler).subscribe(_spec()).subscribe(
        _spec(PLANNER, directs="planned"))
    try:
        d.scan()
        assert runner.calls == []  # a draft runs nothing
        eng.set_task_settings("t1", {"run": "running"})  # Start: the planner is on duty (director default)
        assert _wait(lambda: (d.scan() or True) and item_state(eng.get_blackboard_state("t1"), "planner@1") == "done")
        for _ in range(3):
            d.scan()
    finally:
        d.stop()
    state = eng.get_blackboard_state("t1")
    assert [c[4].item for c in runner.calls] == ["planner@1"]  # one step
    assert len([e for e in state["entries"] if e.get("action") == "ITEM" and e.get("why")]) == 1
    assert state["run"] == "running"  # never back to draft


# -- branch-level wake and thread takeaways (docs/design/branch-routing-and-waterfall.md §3.3) -------

def test_a_closed_thread_root_reports_its_terminal_childs_takeaway(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Thread", run="running", director="none")
    eng.add_items("t1", [Item("th", "Thread", None, next="done"),
                         Item("ex", "Explore", EXPLORER, parent="th", next="fix", form=ANSWER),
                         Item("fix", "Fix", EXPLORER, parent="th", staged=True, next="done", form=ANSWER)],
                  roles=ROLES, author="human")
    eng.report_item("t1", "ex", "Cause found.", roles=ROLES, form={"answer": "a"})
    eng.report_item("t1", "fix", {"title": "Fixed the race.", "points": ["lock added"]}, roles=ROLES,
                    form={"answer": "b"})
    d = Scheduler(home, runner=FakeRunner(), alive=DEAD).subscribe(_spec())
    try:
        d.scan()
    finally:
        d.stop()
    [rep] = [e for e in _actions(eng, "t1", "REPORT") if e["item"] == "th"]
    assert rep["summary"] == {"title": "Fixed the race.", "points": ["lock added"]}
    assert sorted(rep["returns"]) == ["fix"]


def test_a_thread_root_stays_open_when_its_step_stops_and_the_planner_is_woken_while_others_run(home):
    eng = _eng(home, "alpha")
    eng.declare_task(None, title="Threads", auto=True)
    eng.add_items("t1", [Item("th", "Thread A", None, next="done"),
                         Item("ex", "Explore A", EXPLORER, parent="th", form=ANSWER),
                         Item("slow", "Thread B", EXPLORER, form=ANSWER)], roles=ROLES, author="human")
    eng.report_item("t1", "ex", "Found the cause; next step unclear.", roles=ROLES, form={"answer": "a"})
    stop = _actions(eng, "t1", "REPORT")[-1]["id"]
    runner = FakeRunner()                                                   # slow stays running
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(max_running=2, max_per_cwd=2)) \
        .subscribe(_director())
    try:
        d.scan()
        d.scan()
        state = eng.get_blackboard_state("t1")
        assert item_state(state, "th") != "done"                            # next: null keeps the root open
        [wake] = [e for e in _actions(eng, "t1", "ITEM") if e.get("why")]
        assert wake["why"]["kind"] == "route_stop" and wake["why"]["basis_id"] == stop
        assert wake["why"]["stops"] == [{"key": "ex", "kind": "stopped"}]
    finally:
        runner.release.set()
        d.stop()
