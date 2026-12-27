"""When the Audit runs by itself: after a task closes, the wait for a candidate to settle, a merge, a late
candidate, restart, failure backoff, lead candidates, one project's error, and who starts the watcher
(feature, with a fake clock and the fake `claude` of tests/audit_fakes.py; no model runs, nothing waits).

Interface (the implementer's; this file is the spec; names are imported lazily, a missing one fails as an
assertion):

    blast.memory.audit_watch.AuditWatcher(home, *, clock=time.time, model="sonnet", max_budget_usd=0.5,
                                          timeout=600)
        .scan() -> [{"project", "task", "outcome", "trigger"}, ...]
                 one pass over every project, synchronous: runs each due audit through
                 blast.memory.staging_audit.run_audit, records it in the project's audit.jsonl (with a
                 "trigger" field), and returns what it ran. A BaseException from inside propagates.
        .start() -> AuditWatcher   a daemon thread named "blast-audit-watch", scanning about every 60 s
        .stop(timeout=5.0)          joins that thread
    Retry state is kept under the project's staging directory, so a new AuditWatcher on the same home
    resumes it (restart). Backoff: a failed audit waits 5 min, then 30 min; the third failure holds the
    candidates (status "held").

Time: a FakeClock is passed as ``clock``. Candidates are written with ``created`` = the fake clock's time,
so ages are exact.
"""
import importlib
import json
import threading
import time
from types import SimpleNamespace

import pytest

from audit_fakes import (PROJECT, audit_home, audit_log, fake_claude, make_repo,  # noqa: F401
                         staged_status)
from fakes import FakeEmbedder, bound_engine
from blast.cli import main
from blast.core.items import RoleTraits

pytestmark = pytest.mark.feature

MIN = 60
HOUR = 3600
DAY = 86400
TICK_NAME = "blast-audit-watch"


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module.rsplit('.', 1)[-1]}.{name} does not exist yet ({e})") from None


class FakeClock:
    def __init__(self, start):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Crash(BaseException):
    """A process death in the middle of an audit: nothing in the audit catches it."""


def watcher(home, clock):
    return need("blast.memory.audit_watch", "AuditWatcher")(home, clock=clock)


def store(home, project=PROJECT):
    return need("blast.memory.staging", "StagingStore")(home, project)


def stage(home, cid, *, created, task=None, repo=None, project=PROJECT, summary="Redis runs on port 6380 in this repo."):
    """One pending candidate, created at ``created`` (fake clock time), quoting its turn."""
    source = {"turn_id": f"turn-{cid}", "bus_ref": None, "session_id": f"s-{cid}", "agent": "claude",
              "role": "explorer" if task else None, "task": task, "item": None, "repo": str(repo) if repo else None,
              "commit": None}
    store(home, project).add({
        "id": cid, "project": project, "summary": summary, "category": "constraint", "tags": ["redis"],
        "proposed_supersedes": [], "ended": created, "created": created, "gate_reason": "",
        "source": source,
        "excerpt": {"user": "Remember: redis runs on port 6380 in this repo", "transcript": "USER: Remember ...\nASSISTANT: Noted."},
    })
    return cid


def promote(cid):
    return {"ids": [cid], "action": "promote", "category": "constraint", "summary": "Redis runs on port 6380 in this repo.",
            "index_line": "- Redis listens on 6380 in this repo", "scope": ["in this repo"],
            "supersedes": [], "reason_code": None,
            "changes": "Later tasks that touch the Redis port must read src/app.py before they change it.", 
            "evidence": [{"kind": "turn", "ref": f"turn-{cid}", "quote": "redis runs on port 6380"},
                         {"kind": "search", "ref": "redis 6380", "quote": ""}]}


def answer(fake, *ids):
    fake.answer(json.dumps({"decisions": [promote(i) for i in ids]}))


@pytest.fixture
def world(audit_home, fake_claude, tmp_path):  # noqa: F811
    repo, head = make_repo(tmp_path / "repo")
    eng = bound_engine(audit_home, FakeEmbedder())
    add = need("blast.setup.projects", "add_root")
    add(audit_home, PROJECT, str(repo))
    clock = FakeClock(time.time())
    return SimpleNamespace(home=audit_home, repo=repo, head=head, fake=fake_claude, engine=eng, clock=clock)


def close(world, task, outcome="RESOLVED"):
    world.engine.resolve_task(task, summary="Done.", outcome=outcome)


def open_task(world, task, worktree=False):
    world.engine.declare_task(task, title=task, goal="g", worktree=worktree)


def statuses(world, *ids):
    return [staged_status(world.home, i) for i in ids]


# -- an open task is not audited --------------------------------------------------------------------

def test_while_a_task_is_open_its_candidates_are_not_audited(world):
    open_task(world, "t9")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    world.clock.advance(HOUR)
    assert watcher(world.home, world.clock).scan() == []
    assert world.fake.call_count() == 0
    assert statuses(world, c1) == ["pending"]


# -- closing a task, by any path, leads to one audit ------------------------------------------------

def _close_by_cli(world, task):
    rc = main(["--home", str(world.home), "--project", PROJECT, "bb", "resolve", task, "--summary", "Done."])
    assert rc == 0


def _close_by_dashboard(world, task):
    need("blast.dashboard", "resolve_task")(world.engine.project, task, summary="Done.")


def _close_by_harness(world, task):
    Scheduler = need("blast.harness.scheduler", "Scheduler")
    Close = need("blast.harness.handlers", "Close")
    from blast.agents import EXPLORER
    from fakes import role_spec

    def no_run(*args, **kwargs):  # the harness only closes the idle task here: nothing is run
        raise AssertionError("no run is expected")

    world.engine.set_task_settings(task, {"run": "running"})  # the harness tends running tasks, not drafts
    handler = SimpleNamespace(reconcile_idle=lambda t, why: Close("RESOLVED", "Done."))
    d = Scheduler(world.home, runner=no_run, alive=lambda pid: False, reconcile_idle=handler.reconcile_idle)
    d.subscribe(role_spec(EXPLORER))
    try:
        d.scan()
    finally:
        d.stop()


def _close_by_director(world, task):
    ROLES = {"explorer": RoleTraits(), "planner": RoleTraits(directs="planned"), "human": RoleTraits()}
    world.engine.message_planner(task, "Wrap it up.", side="close")
    world.engine.report_item(task, "planner@1", "Closing.", roles=ROLES, author="claude-planner", close="RESOLVED",
                             form={"lang": "en", "output_lang": "en"})


@pytest.mark.parametrize("path", [_close_by_cli, _close_by_dashboard, _close_by_harness, _close_by_director],
                         ids=["cli", "dashboard", "harness", "director-close"])
def test_closing_by_any_path_audits_once_and_a_second_scan_does_not_repeat(world, path):
    open_task(world, "t9")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    path(world, "t9")
    world.clock.advance(11 * MIN)
    ran = watcher(world.home, world.clock).scan()
    assert [r["task"] for r in ran] == ["t9"]
    assert world.fake.call_count() == 1
    assert statuses(world, c1) == ["promoted"]
    assert watcher(world.home, world.clock).scan() == []
    assert world.fake.call_count() == 1, "a second scan does not audit the same batch again"


def test_no_candidates_means_no_model_call(world):
    open_task(world, "t9")
    close(world, "t9")
    world.clock.advance(DAY)
    assert watcher(world.home, world.clock).scan() == []
    assert world.fake.call_count() == 0


# -- the newest candidate must be ten minutes old ---------------------------------------------------

def test_a_candidate_younger_than_ten_minutes_waits(world):
    open_task(world, "t9")
    close(world, "t9")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    world.clock.advance(5 * MIN)
    assert watcher(world.home, world.clock).scan() == []
    assert world.fake.call_count() == 0
    world.clock.advance(6 * MIN)
    assert [r["task"] for r in watcher(world.home, world.clock).scan()] == ["t9"]
    assert statuses(world, c1) == ["promoted"]


def test_a_late_candidate_after_closing_is_audited_in_the_next_batch(world):
    open_task(world, "t9")
    close(world, "t9")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    world.clock.advance(11 * MIN)
    watcher(world.home, world.clock).scan()
    assert statuses(world, c1) == ["promoted"]

    c2 = stage(world.home, "x_c2", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c2)
    world.clock.advance(5 * MIN)
    assert watcher(world.home, world.clock).scan() == [], "the late candidate waits its ten minutes too"
    world.clock.advance(6 * MIN)
    watcher(world.home, world.clock).scan()
    assert statuses(world, c2) == ["promoted"]
    assert world.fake.call_count() == 2


# -- worktree tasks wait for the merge, with a seven-day limit --------------------------------------

def _merge(world, task):
    rc = main(["--home", str(world.home), "--project", PROJECT, "bb", "merged", task, "--commit", world.head])
    assert rc == 0


@pytest.mark.parametrize("outcome", ["ABANDONED", "BUDGET_LIMITED"])
def test_an_abandoned_or_budget_limited_worktree_task_is_audited_without_a_merge(world, outcome):
    open_task(world, "t9", worktree=True)
    close(world, "t9", outcome=outcome)
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    world.clock.advance(11 * MIN)
    assert [r["task"] for r in watcher(world.home, world.clock).scan()] == ["t9"]
    assert statuses(world, c1) == ["promoted"]


def test_a_resolved_worktree_task_waits_for_its_merge_then_is_audited(world):
    open_task(world, "t9", worktree=True)
    close(world, "t9", outcome="RESOLVED")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    world.clock.advance(HOUR)
    assert watcher(world.home, world.clock).scan() == []
    assert world.fake.call_count() == 0 and statuses(world, c1) == ["pending"]

    _merge(world, "t9")
    assert [r["task"] for r in watcher(world.home, world.clock).scan()] == ["t9"]
    assert statuses(world, c1) == ["promoted"]


def test_a_resolved_worktree_task_unmerged_for_seven_days_is_audited_at_the_current_head(world):
    open_task(world, "t9", worktree=True)
    close(world, "t9", outcome="RESOLVED")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    world.clock.advance(7 * DAY - MIN)
    assert watcher(world.home, world.clock).scan() == []
    world.clock.advance(2 * MIN)
    assert [r["task"] for r in watcher(world.home, world.clock).scan()] == ["t9"]
    logged = [r for r in audit_log(world.home) if r.get("task") == "t9"]
    assert logged and all(r.get("repo_commit") == world.head for r in logged)
    assert all(r.get("trigger") for r in logged), "every audit names what started it"


# -- restart: the batch finishes after a new watcher starts ------------------------------------------

def test_a_new_watcher_after_a_crash_finishes_the_unfinished_batch(world, monkeypatch):
    open_task(world, "t9")
    close(world, "t9")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    answer(world.fake, c1)
    world.clock.advance(11 * MIN)

    engine_cls = need("blast.memory.audit_engine", "AuditEngine")
    real = engine_cls.review

    def dies(self, repo, prompt):
        raise Crash()

    monkeypatch.setattr(engine_cls, "review", dies)
    with pytest.raises(Crash):
        watcher(world.home, world.clock).scan()
    assert statuses(world, c1) == ["pending"]

    monkeypatch.setattr(engine_cls, "review", real)
    fresh = watcher(world.home, world.clock)  # a restarted server: a new watcher on the same home
    assert [r["task"] for r in fresh.scan()] == ["t9"]
    assert statuses(world, c1) == ["promoted"]


# -- failures: back off five minutes, then thirty, then hold ----------------------------------------

def test_failures_back_off_five_then_thirty_minutes_then_hold(world):
    open_task(world, "t9")
    close(world, "t9")
    c1 = stage(world.home, "x_c1", created=world.clock(), task="t9", repo=world.repo)
    world.fake.answer("this is not json")  # every run fails in the check
    w = watcher(world.home, world.clock)

    world.clock.advance(11 * MIN)
    w.scan()
    assert world.fake.call_count() == 1

    world.clock.advance(4 * MIN)
    w.scan()
    assert world.fake.call_count() == 1, "no retry within five minutes of a failure"
    world.clock.advance(2 * MIN)
    w.scan()
    assert world.fake.call_count() == 2

    world.clock.advance(29 * MIN)
    w.scan()
    assert world.fake.call_count() == 2, "no retry within thirty minutes of the second failure"
    world.clock.advance(2 * MIN)
    w.scan()
    assert world.fake.call_count() == 3

    assert staged_status(world.home, c1) == "held", "the third failure holds the candidate"
    world.clock.advance(DAY)
    w.scan()
    assert world.fake.call_count() == 3, "a held candidate is not retried by the watcher"


# -- lead candidates: five at once, or the oldest a day old -----------------------------------------

def test_four_lead_candidates_wait_until_the_oldest_is_a_day_old(world):
    ids = [stage(world.home, f"x_l{i}", created=world.clock(), repo=world.repo) for i in range(4)]
    answer(world.fake, *ids)
    world.clock.advance(23 * HOUR)
    assert watcher(world.home, world.clock).scan() == []
    assert world.fake.call_count() == 0
    world.clock.advance(HOUR + MIN)
    ran = watcher(world.home, world.clock).scan()
    assert len(ran) == 1 and ran[0]["task"] is None
    assert statuses(world, *ids) == ["promoted"] * 4


def test_five_lead_candidates_are_audited_at_once(world):
    ids = [stage(world.home, f"x_l{i}", created=world.clock(), repo=world.repo) for i in range(5)]
    answer(world.fake, *ids)
    world.clock.advance(11 * MIN)
    assert len(watcher(world.home, world.clock).scan()) == 1
    assert statuses(world, *ids) == ["promoted"] * 5


# -- one project's failure stays inside that project ------------------------------------------------

def test_an_audit_error_in_one_project_leaves_the_others_and_closing_tasks_alone(world, monkeypatch, tmp_path):
    init = need("blast.setup.projects", "init_project")
    other_repo, other_head = make_repo(tmp_path / "other-repo")
    init(world.home, "other", roots=[str(other_repo)])

    open_task(world, "t9")
    close(world, "t9")
    bad = stage(world.home, "x_bad", created=world.clock(), task="t9", repo=world.repo)
    good = stage(world.home, "x_ok", created=world.clock(), project="other", repo=other_repo)
    answer(world.fake, good)
    world.clock.advance(DAY + MIN)  # a single lead candidate is due only when a day old

    engine_cls = need("blast.memory.audit_engine", "AuditEngine")
    real = engine_cls.review

    def fails_for_one(self, repo, prompt):
        if "x_bad" in prompt:
            raise RuntimeError("the model call broke for this project")
        return real(self, repo, prompt)

    monkeypatch.setattr(engine_cls, "review", fails_for_one)
    watcher(world.home, world.clock).scan()  # must not raise

    assert store(world.home, "other").get(good)["status"] == "promoted", "the other project is audited"
    assert staged_status(world.home, bad) == "pending", "the failing project keeps its candidate"

    open_task(world, "t10")
    close(world, "t10")  # closing a task is not affected by the failed audit: must not raise


# -- the watcher thread ----------------------------------------------------------------------------

def _watch_threads():
    return [t for t in threading.enumerate() if t.name == TICK_NAME and t.is_alive()]


def test_the_watcher_thread_exits_when_stopped(world):
    w = watcher(world.home, world.clock).start()
    try:
        assert len(_watch_threads()) == 1
    finally:
        w.stop(timeout=5.0)
    assert _watch_threads() == [], "stopping the server stops the watcher thread"


def test_a_watcher_that_never_started_has_no_thread(world):
    watcher(world.home, world.clock)
    assert _watch_threads() == []
