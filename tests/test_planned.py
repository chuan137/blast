"""The ``planned`` task handler under the scheduler: a fake planner and fake workers write to the
board through the engine (``report_item``, ``block_item``), as real agents will through the CLI."""
import os
import threading
import time

import pytest

from blast.agents import EXPLORER, IMPLEMENTER, PLANNER, REVIEWER
from blast.agents.runner import RoleSpec
from blast.core import BlastEngine
from blast.core.items import Item, folded, item_state
from blast.setup.projects import init_project
from blast.harness.handlers import Wake
from coding_roles import reconcile_idle
from blast.harness.scheduler import HANDLER_STEP, Scheduler
from fakes import FakeEmbedder, bound_engine

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


DEAD = lambda pid: False  # noqa: E731
# The fake runs record this test process's pid, which is alive: a scan must not finish a run as
# dead (without its cost) between the run's REPORT and its own AGENT_FINISHED.
ALIVE = lambda pid: True  # noqa: E731


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    return tmp_path


def _eng(home):
    return bound_engine(str(home), embedder=FakeEmbedder(), project="alpha")


def _spec(name, **kw):
    kw.setdefault("writes", name == IMPLEMENTER)
    return RoleSpec(name=name, author=f"claude-{name}", command=lambda ctx: ["true"], **kw)


def _actions(eng, task, action):
    return [e for e in eng.get_blackboard_state(task)["entries"] if e.get("action") == action]


def _wait(cond, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


class Agents:
    """The runner: claims the run like the real one, then lets ``act(eng, run)`` write to the
    board as the agent would, and finishes the run with the cost ``act`` returns (default 0).
    ``run`` has the item, its role, its ``why`` and how many runs of that item came before."""

    def __init__(self, act, roles):
        self.act, self.roles = act, roles
        self.log, self.lock = [], threading.Lock()

    def __call__(self, home, project, assignment, spec, **kw):
        eng = BlastEngine(str(home), project=project)
        started = eng.claim_run(
            assignment.task, spec.name,
            lambda task_state, tasks: {"pid": os.getpid(), "session_id": f"fake-{assignment.item}"},
            timeout=spec.timeout, author=spec.author, cwd=assignment.cwd,
            validate=kw["validate"], model=assignment.model, item=assignment.item)
        if started is None:
            return {"project": project, "task": assignment.task, "role": spec.name, "ran": False,
                    "skipped": "stale assignment"}
        with self.lock:
            n = sum(1 for k in self.log if k == assignment.item)
            self.log.append(assignment.item)
        run = Run(eng, assignment.task, assignment.item, spec.name, assignment.work.get("why"), n,
                  spec.author, self.roles)
        cost = self.act(run)
        cost = float(cost) if isinstance(cost, (int, float)) else 0.0
        eng.finish_run(assignment.task, started["id"], "ok", session_id=started["session_id"], cost_usd=cost)
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True, "outcome": "ok",
                "started": started["id"], "cost_usd": cost}


class Run:
    def __init__(self, eng, task, item, role, why, n, author, roles):
        self.eng, self.task, self.item, self.role, self.why_, self.n = eng, task, item, role, why, n
        self.author, self.roles = author, roles

    @property
    def why(self):
        return dict(self.why_ or {})

    def report(self, summary="Done.", **kw):
        if "form" not in kw:
            if self.role == EXPLORER:
                kw["form"] = {"findings": summary}
            elif self.role == REVIEWER:
                kw["form"] = {"verdict": "pass"}
            elif self.role == IMPLEMENTER:
                kw["form"] = {"tests": "pytest: 1 passed"}
        return self.eng.report_item(self.task, self.item, summary, roles=self.roles, author=self.author, **kw)

    def close_confirmed(self, summary="Done."):
        """Close the task RESOLVED from a woken turn the way the rule allows (interactive-planner.md §3.2):
        first yield a ``human`` ask card, which a person answers at once; the resumed turn closes."""
        if self.eng._asked_since_wake(self.eng.get_blackboard_state(self.task), self.item):
            return self.report(summary, close="RESOLVED")
        n = len(_actions(self.eng, self.task, "YIELD")) + 1
        [ask] = self.eng.yield_items(self.task, self.item, [{"key": f"confirm-{n}", "title": "Close the task?",
                                                             "role": "human"}],
                                     roles=self.roles, author=self.author)
        self.eng.report_item(self.task, ask, "Yes, close it.", roles=self.roles, author="human")

    def block(self, reason):
        return self.eng.block_item(self.task, self.item, reason, author=self.author)


def _scheduler(home, act, *, roles=(EXPLORER,), handler=None, **kw):
    """A started scheduler with the planner and ``roles`` subscribed and the runner ``Agents(act)``."""
    d = Scheduler(home, interval=0.02, alive=ALIVE, reconcile_idle=handler, **kw)
    agents = Agents(act, d.roles())
    d._runner = agents
    d.subscribe(_spec(PLANNER))
    for name in roles:
        d.subscribe(_spec(name, max_running=2, max_per_cwd=2))
    return d, agents


def _items(*specs):
    return [{"key": k, "title": f"do {k}", "role": EXPLORER, "after": list(after)} for k, *after in specs]


def _status(eng, task="t1"):
    t = eng.get_blackboard_state(task)
    return t["outcome"] if t["run"] == "closed" else "OPEN"


def _planner_items(eng, task="t1"):
    return [i for i in _actions(eng, task, "ITEM") if i["role"] == PLANNER]


def _wakes(eng, task="t1"):
    """Autonomous planner turns in board order."""
    return [r for r in _planner_items(eng, task) if r["why"]["kind"] != "message"]


def _no_handler_errors(eng, task="t1"):
    return not [e for e in _actions(eng, task, "HARNESS_STEP") if e.get("name") == HANDLER_STEP]


# -- each kind wakes the one planner with the right why -------------------------------------

def test_each_idle_kind_wakes_the_planner_with_the_right_why(home):
    """start -> plan a, b; a blocks -> stuck; the planner drops it and adds c; c costs past the
    budget -> over_budget (final); a drained round is covered by the end-to-end test below."""
    eng = _eng(home)
    eng.declare_task(None, title="Kinds", auto=True, max_cost_usd=1.0)

    def act(run):
        kind = run.why.get("kind")
        if run.role == PLANNER and kind == "start":
            run.report("Plan.", items=_items(("a",), ("b", "a")))
        elif run.role == PLANNER and kind == "stuck":
            run.report("Replace a.", items=_items(("c",)))
        elif run.role == PLANNER and kind == "over_budget":
            run.report("Out of money.", close="BUDGET_LIMITED")
        elif run.item == "a":
            run.block("the API is down")
        elif run.item == "c":
            run.report()
            return 5.0

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "BUDGET_LIMITED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 3
    start, stuck, final = _wakes(eng)
    created = eng.get_blackboard_state("t1")["entries"][0]["id"]
    assert [w["key"] for w in (start, stuck, final)] == ["planner@1", "planner@2", "planner@3"]
    assert start["why"] == {"kind": "start", "blocked": [], "basis_id": created} and not start["final"]
    assert not stuck["final"] and stuck["why"]["kind"] == "stuck"
    assert stuck["why"]["blocked"] == [{"key": "a", "reason": "the API is down", "role": EXPLORER}]
    assert final["final"] and final["why"]["kind"] == "over_budget"
    assert agents.log == ["planner@1", "a", "planner@2", "c", "planner@3"]
    assert _no_handler_errors(eng)


# -- end to end ------------------------------------------------------------------------------

def test_declared_auto_task_runs_to_resolved_with_a_fake_planner(home):
    eng = _eng(home)
    eng.declare_task(None, title="End to end", auto=True)
    assert "kind" not in eng.get_blackboard_state("t1")

    def act(run):
        if run.role != PLANNER:
            return run.report(f"{run.item} is done.")
        if run.why["kind"] == "start":
            return run.report("Two steps.", items=_items(("a",), ("b", "a")))
        assert run.why["kind"] == "drained"
        return run.close_confirmed("Both done.")

    d, agents = _scheduler(home, act)   # the default idle step
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 2 and [w["why"]["kind"] for w in _wakes(eng)] == ["start", "drained"]
    assert agents.log == ["planner@1", "a", "b", "planner@2", "planner@2"]      # the drained turn asks, then closes
    [resolved] = _actions(eng, "t1", "RESOLVE_TASK")
    assert resolved["outcome"] == "RESOLVED" and resolved["summary"]["title"] == "Both done."
    assert _no_handler_errors(eng)


def test_stuck_planner_retries_the_blocked_item_and_its_dependants_run(home):
    eng = _eng(home)
    eng.declare_task(None, title="Retry", auto=True)
    seen = {}

    def act(run):
        if run.role == PLANNER:
            kind = run.why["kind"]
            if kind == "start":
                return run.report("Plan.", items=_items(("a",), ("b", "a"), ("c", "b")))
            if kind == "stuck":
                state = run.eng.get_blackboard_state(run.task)
                seen["waiting"] = {k: item_state(state, k) for k in ("b", "c")}
                seen["blocked"] = [dict(b) for b in run.why["blocked"]]
                return run.report("Try a again.", retry=["a"])
            return run.close_confirmed()
        if run.item == "a" and run.n == 0:
            return run.block("flaky network")
        return run.report()

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 3 and len(_wakes(eng)) == 3
    assert agents.log == ["planner@1", "a", "planner@2", "a", "b", "c", "planner@3", "planner@3"]
    assert seen["waiting"] == {"b": "waiting", "c": "waiting"}
    assert seen["blocked"] == [{"key": "a", "reason": "flaky network", "role": EXPLORER}]
    assert [r["item"] for r in _actions(eng, "t1", "RETRY")] == ["a"]
    assert _actions(eng, "t1", "DROP") == []


def test_stuck_planner_replaces_the_blocked_item_which_is_dropped_with_its_dependants(home):
    eng = _eng(home)
    eng.declare_task(None, title="Replace", auto=True)

    def act(run):
        if run.role == PLANNER:
            kind = run.why["kind"]
            if kind == "start":
                return run.report("Plan.", items=_items(("a",), ("b", "a")))
            if kind == "stuck":
                return run.report("Another way.", items=_items(("a2",), ("b2", "a2")))
            return run.close_confirmed()
        if run.item == "a":
            return run.block("dead end")
        return run.report()

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 3
    assert agents.log == ["planner@1", "a", "planner@2", "a2", "b2", "planner@3", "planner@3"]
    entries = eng.get_blackboard_state("t1")["entries"]
    i = [n for n, e in enumerate(entries) if e.get("action") == "REPORT" and e.get("item", "").startswith("planner@")][1]
    report, drop, a2, b2 = entries[i:i + 4]          # one append: REPORT, DROP, then the new ITEMs
    assert report["items"] == ["a2", "b2"]
    assert drop["action"] == "DROP" and drop["keys"] == ["a", "b"]
    assert (a2["key"], b2["key"]) == ("a2", "b2")
    state = eng.get_blackboard_state("t1")
    assert item_state(state, "a") == item_state(state, "b") == "dropped"


def test_over_budget_starts_no_more_work_and_a_final_planner_closes(home):
    eng = _eng(home)
    eng.declare_task(None, title="Budget", auto=True, max_cost_usd=1.0)

    def act(run):
        if run.role == PLANNER:
            if run.why["kind"] == "start":
                return run.report("Plan.", items=_items(("a",), ("b", "a"), ("c",)))
            assert run.why["kind"] == "over_budget"
            return run.report("Spent.", close="BUDGET_LIMITED")
        run.report()
        return 0.8

    # One explorer slot: a and c run one after the other; the second pushes the cost past 1.0.
    d = Scheduler(home, interval=0.02, alive=ALIVE)
    agents = Agents(act, d.roles())
    d._runner = agents
    d.subscribe(_spec(PLANNER)).subscribe(_spec(EXPLORER, max_running=1))
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "BUDGET_LIMITED")
    finally:
        d.stop()
    start, final = _wakes(eng)
    assert final["final"] and final["why"]["kind"] == "over_budget"
    workers = [k for k in agents.log if not k.startswith("planner@")]
    assert len(workers) == 2 and agents.log[-1] == "planner@2"
    left = ({"a", "b", "c"} - set(workers)).pop()       # never started: the task was over budget
    assert left not in agents.log and _actions(eng, "t1", "RESOLVE_TASK")[0]["outcome"] == "BUDGET_LIMITED"


# -- waiting instead of closing behind a person's back ------------------------------------------

def test_a_blocked_planner_leaves_the_task_open_and_a_retry_resumes_it(home):
    eng = _eng(home)
    eng.declare_task(None, title="Fails", auto=True)

    def act(run):
        assert run.role == PLANNER
        if run.n == 0:
            return run.block("cannot make sense of the task")
        run.report("Cannot be done.", close="ABANDONED")  # a woken turn may not close RESOLVED

    d, agents = _scheduler(home, act)
    try:
        assert _scan_until(d, lambda: item_state(_task(eng), "planner@1") == "blocked")
        _settle(d)
        assert len(_planner_items(eng)) == 1 and len(agents.log) == 1 and len(_wakes(eng)) == 1
        assert _status(eng) == "OPEN" and _actions(eng, "t1", "RESOLVE_TASK") == []
        eng.retry_item("t1", "planner@1", author="person")
        assert folded(_task(eng))["planner@1"]["attempts"] == 0  # a fresh attempt count
        assert _scan_until(d, lambda: _status(eng) == "ABANDONED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 1 and len(agents.log) == 2  # the same planner item ran again
    assert _no_handler_errors(eng)


def test_a_blocked_final_planner_waits_without_another_wake(home):
    eng = _eng(home)
    eng.declare_task(None, title="Fails late", auto=True, max_cost_usd=1.0)

    def act(run):
        if run.role == PLANNER and run.why["kind"] == "start":
            return run.report("Plan.", items=_items(("a",), ("b", "a")))
        if run.role == PLANNER:
            run.block("crashed while closing")
            return 0.0
        run.report()
        return 2.0

    d, agents = _scheduler(home, act)
    try:
        assert _scan_until(d, lambda: len(_wakes(eng)) == 2 and item_state(_task(eng), "planner@2") == "blocked")
        _settle(d)
    finally:
        d.stop()
    start, final = _wakes(eng)
    assert final["final"] and agents.log == ["planner@1", "a", "planner@2"]
    assert _status(eng) == "OPEN" and _actions(eng, "t1", "RESOLVE_TASK") == []
    assert _no_handler_errors(eng)


def test_the_wake_cap_parks_the_task_and_a_persons_message_lifts_it(home):
    eng = _eng(home)
    eng.declare_task(None, title="Endless", auto=True)

    def act(run):
        if run.role == PLANNER:   # never closes: one more item every round
            turns = [r for r in _actions(run.eng, run.task, "REPORT") if r["item"].startswith("planner@")]
            return run.report("One more.", items=_items((f"w{len(turns) + 1}",)))
        return run.report()

    d, agents = _scheduler(home, act, handler=lambda task, why: reconcile_idle(task, why, max_directors=3))
    try:
        assert _scan_until(d, lambda: _reported(eng, "w3"))
        _settle(d)
        assert len(_wakes(eng)) == 3 and len(_planner_items(eng)) == 3
        assert _status(eng) == "OPEN" and _actions(eng, "t1", "RESOLVE_TASK") == []
        eng.message_planner("t1", "Keep going.")                       # a person steps in: the count restarts
        assert _scan_until(d, lambda: len(_wakes(eng)) == 4)                # w4, then a wake again
        assert _reported(eng, "w4") and "planner@4" in agents.log   # 3 wakes, then the reply turn
    finally:
        d.stop()
    assert _no_handler_errors(eng)


# -- replay -----------------------------------------------------------------------------------

def test_a_replay_after_a_crash_finds_the_planner_ready_and_does_not_fire_again(home):
    """The scheduler adds the planner item, then crashes before it starts. The next scheduler
    sees a ready planner item, so the task is not idle and the handler does not fire: there is no
    replay with the same basis_id in the scan. Calling the handler again by hand gives the same
    item, which ``add`` skips; ``apply`` treats "nothing new" as a handler error."""
    eng = _eng(home)
    eng.declare_task(None, title="Crash", auto=True)
    calls = []

    def counting(task, why):
        calls.append(why)
        return reconcile_idle(task, why)

    first = Scheduler(home, alive=DEAD, reconcile_idle=counting).subscribe(_spec(PLANNER))
    first.throttle.observe(billing_error=True, outcome="error")  # added, but nothing may start
    assert first.scan() == []
    first.stop()
    [planner] = _planner_items(eng)
    assert [w.kind for w in calls] == ["start"] and len(_wakes(eng)) == 1

    state = eng.get_blackboard_state()["tasks"]["t1"]
    replay = reconcile_idle(state, calls[0])                  # the same firing, replayed: the planner is open
    assert not isinstance(replay, Wake)
    assert eng.wake_director("t1", PLANNER, _wakes(eng)[0]["why"]) is None   # the same basis wakes nothing

    def act(run):
        run.close_confirmed("Nothing to do.")

    second, agents = _scheduler(home, act, handler=counting)
    try:
        assert second.scan() == [("alpha", "t1")]
        assert _scan_until(second, lambda: _status(eng) == "RESOLVED")   # it asks, then the resume closes
    finally:
        second.stop()
    assert agents.log == ["planner@1", "planner@1"] and len(calls) == 1 and len(_planner_items(eng)) == 1
    assert _no_handler_errors(eng)

    # What apply does with a replay today: nothing is written; the scheduler records no failure.
    eng.declare_task(None, title="Apply", auto=True)
    wake = Wake(role=PLANNER, why={"kind": "start", "blocked": [], "basis_id": "t2#1"}, summary="Plan the task")
    third = Scheduler(home, alive=DEAD)
    try:
        assert third.apply("alpha", "t2", wake) is True
        assert third.apply("alpha", "t2", wake) is False
    finally:
        third.stop()
    assert _actions(eng, "t2", "HARNESS_STEP") == []
    assert ("alpha", "t2", HANDLER_STEP) not in third._failed


# -- run_once -----------------------------------------------------------------------------------

def test_run_once_for_one_role_does_not_call_the_handler_or_block_other_roles(home):
    eng = _eng(home)
    eng.declare_task(None, title="By hand", auto=True)
    roles = Scheduler(home, alive=DEAD).roles()
    eng.add_items("t1", [Item("a", "explore", EXPLORER), Item("r", "review", REVIEWER)], roles=roles,
                  author="human")
    eng.declare_task(None, title="Idle", auto=True)              # t2: idle (start), nothing to run
    seen = []

    def run(home, project, assignment, spec, **kw):
        seen.append((assignment.task, assignment.item))
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True, "outcome": "ok"}

    result = Scheduler(home, runner=run, alive=DEAD).run_once("alpha", "t1", _spec(EXPLORER))
    assert result["ran"] and seen == [("t1", "a")]
    idle = Scheduler(home, runner=run, alive=DEAD).run_once("alpha", "t2", _spec(EXPLORER))
    assert idle["skipped"] == "nothing to do" and len(seen) == 1
    for task in ("t1", "t2"):
        assert _actions(eng, task, "BLOCKED") == []                    # r has no agent, yet not blocked
        assert _planner_items(eng, task) == []                         # no handler fired
        assert _actions(eng, task, "HARNESS_STEP") == []


# -- people: approval, human items, hold, drop, retry (docs/design/work-items.md, People) ---------

def _scan_until(d, cond, timeout=10.0):
    """Scan by hand until ``cond()``: runs finish in their worker threads between scans."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        d.scan()
        if cond():
            return True
        time.sleep(0.02)
    return False


def _settle(d, scans=5):
    """A few more scans, for checks that something does *not* happen."""
    for _ in range(scans):
        d.scan()
        time.sleep(0.02)


def _task(eng, task="t1"):
    return eng.get_blackboard_state()["tasks"][task]


def _reported(eng, key, task="t1"):
    return any(e.get("item") == key for e in _actions(eng, task, "REPORT"))


def _answer(eng, d, key, approved):
    """A person fills the card of approval item ``key``: ``approved`` is yes or no."""
    return eng.report_item("t1", key, f"{approved}.", roles=d.roles(), author="human", form={"approved": approved})


def test_approve_writes_mounts_a_human_approval_item_that_holds_a_writer_until_it_says_yes(home):
    from blast.core.items import board, idle
    eng = _eng(home)
    eng.declare_task(None, title="Gated writes", auto=True, approve="writes")

    def act(run):
        if run.role == PLANNER:
            if run.why["kind"] == "start":
                return run.report("Measure, then fix.", items=[
                    {"key": "a", "title": "Measure", "role": EXPLORER},
                    {"key": "fix", "title": "Fix it", "role": IMPLEMENTER, "after": ["a"]}])
            return run.close_confirmed()
        return run.report()

    d, agents = _scheduler(home, act, roles=(EXPLORER, IMPLEMENTER))
    try:
        assert _scan_until(d, lambda: _reported(eng, "a"))
        ask = next(i for i in _actions(eng, "t1", "ITEM") if i["key"] == "approve-fix")
        assert (ask["role"], ask["after"], ask["next"]) == ("human", ["a"], {"yes": "fix", "no": None})
        assert not [i for i in _actions(eng, "t1", "ITEM") if i["key"] == "approve-a"]
        _settle(d)
        state = _task(eng)
        assert item_state(state, "fix") == "staged" and board(state).on_person("approve-fix")
        assert not idle(state) and "fix" not in agents.log and len(_wakes(eng)) == 1
        _answer(eng, d, "approve-fix", "yes")
        assert _scan_until(d, lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 2 and len(_wakes(eng)) == 2
    assert agents.log == ["planner@1", "a", "fix", "planner@2", "planner@2"]


def test_approve_all_a_no_leaves_the_route_to_the_planner_and_a_yes_runs_the_other(home):
    eng = _eng(home)
    eng.declare_task(None, title="Gated all", auto=True, approve="all")
    seen = {}

    def act(run):
        if run.role == PLANNER:
            if run.why["kind"] == "start":
                return run.report("Two ways.", items=_items(("a",), ("b",)))
            seen["why"] = run.why
            return run.report("a was refused.", close="ABANDONED")
        return run.report()

    d, agents = _scheduler(home, act)
    try:
        assert _scan_until(d, lambda: len(_actions(eng, "t1", "ITEM")) == 5)
        _settle(d)
        assert agents.log == ["planner@1"]                                  # both wait for a person
        _answer(eng, d, "approve-a", "no")
        _answer(eng, d, "approve-b", "yes")
        assert _scan_until(d, lambda: _status(eng) == "ABANDONED")
    finally:
        d.stop()
    assert "a" not in agents.log and "b" in agents.log and _reported(eng, "b")
    assert seen["why"]["kind"] == "stuck" and list(seen["why"]["dead_ends"]) == ["approve-a"]
    [dropped] = [e for e in _actions(eng, "t1", "DROP") if "a" in e["keys"]]    # closing drops the staged a
    assert dropped["keys"] == ["a"]


def test_a_gated_item_whose_dependency_is_blocked_lets_the_task_go_stuck_without_a_person(home):
    eng = _eng(home)
    eng.declare_task(None, title="Gated stuck", auto=True, approve="all")
    seen = {}

    def act(run):
        if run.role == PLANNER:
            if run.why["kind"] == "start":
                return run.report("a, then b.", items=_items(("a",), ("b", "a")))
            seen["why"] = run.why
            return run.report("Give up.", close="ABANDONED")
        return run.block("no data")

    d, agents = _scheduler(home, act)
    try:
        assert _scan_until(d, lambda: len(_actions(eng, "t1", "ITEM")) == 5)
        _answer(eng, d, "approve-a", "yes")                            # approve-b waits for a, never answered
        assert _scan_until(d, lambda: _status(eng) == "ABANDONED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 2
    assert agents.log == ["planner@1", "a", "planner@2"]
    assert seen["why"]["kind"] == "stuck" and [b["key"] for b in seen["why"]["blocked"]] == ["a"]


def test_hold_starts_nothing_new_and_keeps_the_handler_quiet_until_release(home):
    eng = _eng(home)
    eng.declare_task(None, title="Hold", auto=True)
    gates = {"a": threading.Event(), "b": threading.Event()}

    def act(run):
        if run.role == PLANNER:
            if run.why["kind"] == "start":
                return run.report("a, then b.", items=_items(("a",), ("b", "a")))
            return run.close_confirmed()
        assert gates[run.item].wait(10)
        return run.report()

    d, agents = _scheduler(home, act)
    try:
        assert _scan_until(d, lambda: "a" in agents.log)
        eng.set_task_settings("t1", {"run": "paused"}, note="Lunch.")
        gates["a"].set()                                               # a running item finishes
        assert _wait(lambda: _reported(eng, "a"))
        _settle(d)
        assert "b" not in agents.log and item_state(_task(eng), "b") == "waiting"
        eng.set_task_settings("t1", {"run": "running"})
        assert _scan_until(d, lambda: "b" in agents.log)
        eng.set_task_settings("t1", {"run": "paused"}, note="Again.")
        gates["b"].set()
        assert _wait(lambda: _reported(eng, "b"))
        _settle(d)                                                     # drained, but held: no wake
        assert len(_wakes(eng)) == 1 and _status(eng) == "OPEN"
        eng.set_task_settings("t1", {"run": "running"})
        assert _scan_until(d, lambda: _status(eng) == "RESOLVED")
    finally:
        for g in gates.values():
            g.set()
        d.stop()
    assert len(_planner_items(eng)) == 2 and len(_wakes(eng)) == 2


def _cli(home, *argv):
    from blast.cli import main
    return main(["bb", *argv], engine=_eng(home))


def test_a_persons_drop_of_a_running_item_stops_the_run(home, monkeypatch):
    import sys
    from blast.agents.runs import pid_alive
    from blast.harness.handlers import Close
    for name in ("BLAST_TASK", "BLAST_ITEM", "BLAST_AUTHOR"):
        monkeypatch.delenv(name, raising=False)
    eng = _eng(home)
    eng.declare_task(None, title="Drop", auto=True)
    roles = Scheduler(home, alive=DEAD).roles()
    eng.add_items("t1", _items(("a",)), roles=roles, author="human")
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=60,
                    command=lambda ctx: [sys.executable, "-c", "import time; time.sleep(60)"])
    d = Scheduler(home, reconcile_idle=lambda t, w: Close("ABANDONED", "x"))
    d.subscribe(spec)
    try:
        assert len(d.scan()) == 1
        assert _wait(lambda: len(d.live) == 1)
        [started] = _actions(eng, "t1", "AGENT_STARTED")
        assert _cli(home, "drop", "t1/a", "--summary", "Wrong idea.") == 0
        d.scan()
        assert _wait(lambda: ("alpha", "t1", "a") not in d.running())
        assert _wait(lambda: not pid_alive(started["pid"]))
        [finished] = _actions(eng, "t1", "AGENT_FINISHED")
        assert finished["started"] == started["id"] and finished["outcome"] == "dropped"
    finally:
        d.stop()


def test_a_persons_retry_of_a_blocked_item_restarts_its_attempt_count(home, monkeypatch):
    for name in ("BLAST_TASK", "BLAST_ITEM", "BLAST_AUTHOR"):
        monkeypatch.delenv(name, raising=False)
    eng = _eng(home)
    eng.declare_task(None, title="Retry", run="running", director="none")

    def act(run):
        if run.n == 1:
            return run.report("Second time lucky.")
        return None                     # neither REPORT nor BLOCKED: a failed attempt

    d, agents = _scheduler(home, act)
    # a person directs the task (director none), so no planner steps in when a blocks.
    eng.add_items("t1", [Item("a", "Flaky", EXPLORER, max_attempts=1), Item("q", "Watch it", "human")],
                  roles=d.roles(), author="human")
    try:
        assert _scan_until(d, lambda: item_state(_task(eng), "a") == "blocked")
        assert agents.log == ["a"] and "Retries exhausted" in _actions(eng, "t1", "BLOCKED")[0]["summary"]["title"]
        assert _cli(home, "retry", "a") == 0
        assert _scan_until(d, lambda: _reported(eng, "a"))
    finally:
        d.stop()
    assert agents.log == ["a", "a"] and [r["item"] for r in _actions(eng, "t1", "RETRY")] == ["a"]
    assert _planner_items(eng) == []




# -- independent planner turns (docs/design/interactive-planner.md §3.2) ---------------------------

def test_an_interactive_task_runs_the_planner_only_on_a_persons_message(home):
    eng = _eng(home)
    eng.declare_task(None, title="Talk", run="running", director="none")  # a person directs it

    def act(run):
        assert run.role != PLANNER or run.why["kind"] == "message"
        if run.role == PLANNER and run.item == "planner@1":
            return run.report("Option B is simpler.")                  # discussion only
        if run.role == PLANNER:
            return run.report("Exploring.", items=_items(("explore",)))
        return run.report()

    d, agents = _scheduler(home, act)
    try:
        _settle(d)
        assert agents.log == [] and _planner_items(eng) == []          # N = 0: no planner until spoken to
        eng.message_planner("t1", "Compare A and B.")
        eng.set_task_settings("t1", {"director": "none"})              # a message hands the planner duty: the person takes it back
        assert _scan_until(d, lambda: _reported(eng, "planner@1"))
        _settle(d)
        assert agents.log == ["planner@1"] and _status(eng) == "OPEN"
        eng.message_planner("t1", "Go with B: explore it.")
        eng.set_task_settings("t1", {"director": "none"})
        assert _scan_until(d, lambda: _reported(eng, "explore"))
        _settle(d)
    finally:
        d.stop()
    assert agents.log == ["planner@1", "planner@2", "explore"] and len(_planner_items(eng)) == 2
    assert _wakes(eng) == [] and _status(eng) == "OPEN"                # drained: it waits, never closes
    assert _no_handler_errors(eng)


def test_handing_the_direction_to_the_planner_wakes_the_same_planner_on_a_drained_task(home):
    eng = _eng(home)
    eng.declare_task(None, title="Hand over", run="running", director="none")

    def act(run):
        if run.role == PLANNER and run.why.get("kind") == "drained":
            return run.close_confirmed("Done here.")
        if run.role == PLANNER:
            return run.report("Explore.", items=_items(("explore",)))
        return run.report()

    d, agents = _scheduler(home, act)
    try:
        eng.message_planner("t1", "Start with an explorer.")
        assert _scan_until(d, lambda: _reported(eng, "explore"))
        # the message already put the planner on duty (director != none)
        assert _scan_until(d, lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    [w] = _wakes(eng)
    assert w["key"] == "planner@2" and w["why"]["kind"] == "drained"
    assert agents.log == ["planner@1", "explore", "planner@2", "planner@2"] and len(_planner_items(eng)) == 2
