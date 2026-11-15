"""The ``planned`` task handler under the scheduler: a fake planner and fake workers write to the
board through the engine (``report_item``, ``block_item``), as real agents will through the CLI."""
import os
import threading
import time

import pytest

from blast.agents import EXPLORER, IMPLEMENTER, PLANNER, REVIEWER
from blast.agents.runner import RoleSpec
from blast.core import BlastEngine
from blast.core.items import Item, item_state
from blast.core.projects import init_project
from blast.harness.handlers import Planned
from blast.harness.scheduler import HANDLER_STEP, Scheduler
from fakes import FakeEmbedder, bound_engine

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
    ``run`` has the item, its role, its payload and how many runs of that item came before."""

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
        run = Run(eng, assignment.task, assignment.item, spec.name, assignment.work.get("payload"), n,
                  spec.author, self.roles)
        cost = self.act(run)
        cost = float(cost) if isinstance(cost, (int, float)) else 0.0
        eng.finish_run(assignment.task, started["id"], "ok", session_id=started["session_id"], cost_usd=cost)
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True, "outcome": "ok",
                "started": started["id"], "cost_usd": cost}


class Run:
    def __init__(self, eng, task, item, role, payload, n, author, roles):
        self.eng, self.task, self.item, self.role, self.payload, self.n = eng, task, item, role, payload, n
        self.author, self.roles = author, roles

    @property
    def why(self):
        return (self.payload or {}).get("why") or {}

    def report(self, summary="Done.", **kw):
        return self.eng.report_item(self.task, self.item, summary, roles=self.roles, author=self.author, **kw)

    def block(self, reason):
        return self.eng.block_item(self.task, self.item, reason, author=self.author)


def _scheduler(home, act, *, roles=(EXPLORER,), handler=None, **kw):
    """A started scheduler with the planner and ``roles`` subscribed and the runner ``Agents(act)``."""
    handlers = {"planned": handler} if handler is not None else None
    d = Scheduler(home, interval=0.02, alive=ALIVE, handlers=handlers, **kw)
    agents = Agents(act, d.roles())
    d._runner = agents
    d.subscribe(_spec(PLANNER))
    for name in roles:
        d.subscribe(_spec(name, max_running=2, max_per_cwd=2))
    return d, agents


def _items(*specs):
    return [{"key": k, "title": f"do {k}", "role": EXPLORER, "after": list(after)} for k, *after in specs]


def _status(eng, task="t1"):
    return eng.get_blackboard_state(task)["status"]


def _planner_items(eng, task="t1"):
    return [i for i in _actions(eng, task, "ITEM") if i["role"] == PLANNER]


def _no_handler_errors(eng, task="t1"):
    return not [e for e in _actions(eng, task, "HARNESS_STEP") if e.get("name") == HANDLER_STEP]


# -- each kind adds the right planner -------------------------------------------------------

def test_each_idle_kind_adds_the_right_planner_item(home):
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
    start, stuck, final = _planner_items(eng)
    created = eng.get_blackboard_state("t1")["entries"][0]["id"]
    assert (start["key"], start["final"]) == ("planner@init", False)
    assert start["payload"] == {"why": {"kind": "start", "blocked": [], "basis_id": created}}
    assert not stuck["final"] and stuck["key"] == "planner@unblock-2"
    assert stuck["payload"]["why"]["kind"] == "stuck"
    assert stuck["payload"]["why"]["blocked"] == [{"key": "a", "reason": "the API is down", "role": EXPLORER}]
    assert final["final"] and final["payload"]["why"]["kind"] == "over_budget"
    assert final["key"] == "planner@wrapup-3"
    assert agents.log == [start["key"], "a", stuck["key"], "c", final["key"]]
    assert _no_handler_errors(eng)


# -- end to end ------------------------------------------------------------------------------

def test_declared_auto_task_runs_to_resolved_with_a_fake_planner(home):
    eng = _eng(home)
    eng.declare_task(None, title="End to end", auto=True)
    assert eng.get_blackboard_state("t1")["kind"] == "planned"

    def act(run):
        if run.role != PLANNER:
            return run.report(f"{run.item} is done.")
        if run.why["kind"] == "start":
            return run.report("Two steps.", items=_items(("a",), ("b", "a")))
        assert run.why["kind"] == "drained"
        return run.report("Both done.", close="RESOLVED")

    d, agents = _scheduler(home, act)   # the registered handler: TASK_HANDLERS["planned"]
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    first, second = (i["key"] for i in _planner_items(eng))
    assert agents.log == [first, "a", "b", second]
    [resolved] = _actions(eng, "t1", "RESOLVE_TASK")
    assert resolved["status"] == "RESOLVED" and resolved["summary"] == "Both done."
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
            return run.report("Done.", close="RESOLVED")
        if run.item == "a" and run.n == 0:
            return run.block("flaky network")
        return run.report()

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    p1, p2, p3 = (i["key"] for i in _planner_items(eng))
    assert agents.log == [p1, "a", p2, "a", "b", "c", p3]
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
            return run.report("Done.", close="RESOLVED")
        if run.item == "a":
            return run.block("dead end")
        return run.report()

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    p1, p2, p3 = (i["key"] for i in _planner_items(eng))
    assert agents.log == [p1, "a", p2, "a2", "b2", p3]
    entries = eng.get_blackboard_state("t1")["entries"]
    i = next(n for n, e in enumerate(entries) if e.get("action") == "REPORT" and e.get("item") == p2)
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
    p1, final = _planner_items(eng)
    assert final["final"] and final["payload"]["why"]["kind"] == "over_budget"
    workers = [k for k in agents.log if k not in (p1["key"], final["key"])]
    assert len(workers) == 2 and agents.log[-1] == final["key"]
    left = ({"a", "b", "c"} - set(workers)).pop()       # never started: the task was over budget
    assert left not in agents.log and _actions(eng, "t1", "RESOLVE_TASK")[0]["status"] == "BUDGET_LIMITED"


# -- closing instead of adding a planner -------------------------------------------------------

def test_a_blocked_planner_closes_the_task_abandoned(home):
    eng = _eng(home)
    eng.declare_task(None, title="Fails", auto=True)

    def act(run):
        assert run.role == PLANNER
        run.block("cannot make sense of the task")

    d, agents = _scheduler(home, act)
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "ABANDONED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 1 and len(agents.log) == 1
    [resolved] = _actions(eng, "t1", "RESOLVE_TASK")
    assert "cannot make sense of the task" in resolved["summary"] and resolved["author"] == "blast"
    assert _no_handler_errors(eng)


def test_a_blocked_final_planner_closes_budget_limited_without_another_planner(home):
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
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "BUDGET_LIMITED")
    finally:
        d.stop()
    p1, final = _planner_items(eng)
    assert final["final"] and agents.log == [p1["key"], "a", final["key"]]
    [resolved] = _actions(eng, "t1", "RESOLVE_TASK")
    assert "crashed while closing" in resolved["summary"]
    assert _no_handler_errors(eng)


def test_the_planner_limit_closes_the_task_as_a_close_not_a_handler_error(home):
    eng = _eng(home)
    eng.declare_task(None, title="Endless", auto=True)

    def act(run):
        if run.role == PLANNER:   # never closes: one more item every round
            return run.report("One more.", items=_items((f"w{len(_planner_items(run.eng, run.task))}",)))
        return run.report()

    d, agents = _scheduler(home, act, handler=Planned(max_directors=3))
    d.start()
    try:
        assert _wait(lambda: _status(eng) == "ABANDONED")
    finally:
        d.stop()
    assert len(_planner_items(eng)) == 3
    [resolved] = _actions(eng, "t1", "RESOLVE_TASK")
    assert "limit of 3 planner items" in resolved["summary"]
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

    class Counting(Planned):
        def on_idle(self, task, why):
            calls.append(why)
            return super().on_idle(task, why)

    first = Scheduler(home, alive=DEAD, handlers={"planned": Counting()}).subscribe(_spec(PLANNER))
    first.throttle.observe(billing_error=True, outcome="error")  # added, but nothing may start
    assert first.scan() == []
    first.stop()
    [planner] = _planner_items(eng)
    assert [w.kind for w in calls] == ["start"]

    state = eng.get_blackboard_state()["tasks"]["t1"]
    replay = Planned().on_idle(state, calls[0])                  # the same firing, replayed
    assert [it.key for it in replay] == [planner["key"]]
    assert eng.add_items("t1", replay, roles=first.roles(), author="blast", from_handler=True) == []

    def act(run):
        run.report("Nothing to do.", close="RESOLVED")

    second, agents = _scheduler(home, act, handler=Counting())
    try:
        assert second.scan() == [("alpha", "t1")]
        assert _wait(lambda: _status(eng) == "RESOLVED")
    finally:
        second.stop()
    assert agents.log == [planner["key"]] and len(calls) == 1 and len(_planner_items(eng)) == 1
    assert _no_handler_errors(eng)

    # What apply does with a replay today: nothing is written but a HARNESS_STEP error.
    eng.declare_task(None, title="Apply", auto=True)
    item = Item(key="planner@x", title="Plan", role=PLANNER)
    third = Scheduler(home, alive=DEAD)
    try:
        assert third.apply("alpha", "t2", [item]) is True
        assert third.apply("alpha", "t2", [item]) is False
    finally:
        third.stop()
    [error] = _actions(eng, "t2", "HARNESS_STEP")
    assert error["name"] == HANDLER_STEP and "adds nothing new" in error["detail"]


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


def test_approve_writes_holds_a_writer_after_its_dependencies_until_approved(home):
    from blast.core.items import idle, waits_on_person
    eng = _eng(home)
    eng.declare_task(None, title="Gated writes", auto=True, approve="writes")

    def act(run):
        if run.role == PLANNER:
            if run.why["kind"] == "start":
                return run.report("Measure, then fix.", items=[
                    {"key": "a", "title": "Measure", "role": EXPLORER},
                    {"key": "fix", "title": "Fix it", "role": IMPLEMENTER, "after": ["a"]}])
            return run.report("Done.", close="RESOLVED")
        return run.report()

    d, agents = _scheduler(home, act, roles=(EXPLORER, IMPLEMENTER))
    try:
        assert _scan_until(d, lambda: _reported(eng, "a"))
        fix = next(i for i in _actions(eng, "t1", "ITEM") if i["key"] == "fix")
        assert fix["approve"] and not next(i for i in _actions(eng, "t1", "ITEM") if i["key"] == "a")["approve"]
        _settle(d)
        state = _task(eng)
        assert item_state(state, "fix") == "waiting" and waits_on_person(state, "fix")
        assert not idle(state) and "fix" not in agents.log and len(_planner_items(eng)) == 1
        eng.approve_item("t1", "fix", author="human")
        assert _scan_until(d, lambda: _status(eng) == "RESOLVED")
    finally:
        d.stop()
    p1, p2 = (i["key"] for i in _planner_items(eng))
    assert agents.log == [p1, "a", "fix", p2]


def test_approve_all_a_person_rejects_one_item_of_a_batch_and_approves_the_other(home):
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
        assert _scan_until(d, lambda: len(_actions(eng, "t1", "ITEM")) == 3)
        _settle(d)
        assert agents.log == [_planner_items(eng)[0]["key"]]           # both wait for a person
        eng.reply_task("t1", "Not this one.", item="a", reject=True, author="human")
        eng.approve_item("t1", "b", author="human")
        assert _scan_until(d, lambda: _status(eng) == "ABANDONED")
    finally:
        d.stop()
    assert "a" not in agents.log and "b" in agents.log and _reported(eng, "b")
    assert [r["item"] for r in _actions(eng, "t1", "BLOCKED")] == ["a"]
    assert seen["why"]["kind"] == "stuck"
    assert [dict(b) for b in seen["why"]["blocked"]] == [{"key": "a", "reason": "Not this one.", "role": EXPLORER}]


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
        assert _scan_until(d, lambda: len(_actions(eng, "t1", "ITEM")) == 3)
        eng.approve_item("t1", "a", author="human")                    # b is never answered
        assert _scan_until(d, lambda: _status(eng) == "ABANDONED")
    finally:
        d.stop()
    p1, p2 = (i["key"] for i in _planner_items(eng))
    assert agents.log == [p1, "a", p2]
    assert seen["why"]["kind"] == "stuck" and [b["key"] for b in seen["why"]["blocked"]] == ["a"]
    assert [a["item"] for a in _actions(eng, "t1", "APPROVE")] == ["a"] and not _actions(eng, "t1", "HUMAN_REPLY")


@pytest.mark.parametrize("reject", [False, True])
def test_a_human_item_waits_for_a_reply_and_a_reject_blocks_it(home, reject):
    from blast.core.items import idle
    eng = _eng(home)
    eng.declare_task(None, title="Ask", auto=True)
    seen = []

    def act(run):
        if run.role == PLANNER:
            seen.append(run.why)
            if run.why["kind"] == "start":
                return run.report("Ask first.", items=[{"key": "q", "title": "Which size?", "role": "human"},
                                                       {"key": "go", "title": "Measure it", "role": EXPLORER,
                                                        "after": ["q"]}])
            return run.report("Over.", close="RESOLVED" if run.why["kind"] == "drained" else "ABANDONED")
        return run.report()

    d, agents = _scheduler(home, act)
    try:
        assert _scan_until(d, lambda: len(_actions(eng, "t1", "ITEM")) == 3)
        _settle(d)
        assert not idle(_task(eng)) and len(agents.log) == 1 and len(_planner_items(eng)) == 1
        eng.reply_task("t1", "Not now." if reject else "10k entries.", item="q", reject=reject, author="human")
        if not reject:
            eng.resolve_item("t1", "q", author="human")     # the reply alone leaves the question open
        assert _scan_until(d, lambda: _status(eng) != "EXPLORING")
    finally:
        d.stop()
    p1, p2 = (i["key"] for i in _planner_items(eng))
    if reject:
        assert _status(eng) == "ABANDONED" and agents.log == [p1, p2]
        assert seen[1]["kind"] == "stuck" and seen[1]["blocked"][0]["key"] == "q"
    else:
        assert _status(eng) == "RESOLVED" and agents.log == [p1, "go", p2] and seen[1]["kind"] == "drained"


def test_hold_starts_nothing_new_and_keeps_the_handler_quiet_until_release(home):
    eng = _eng(home)
    eng.declare_task(None, title="Hold", auto=True)
    gates = {"a": threading.Event(), "b": threading.Event()}

    def act(run):
        if run.role == PLANNER:
            if run.why["kind"] == "start":
                return run.report("a, then b.", items=_items(("a",), ("b", "a")))
            return run.report("Done.", close="RESOLVED")
        assert gates[run.item].wait(10)
        return run.report()

    d, agents = _scheduler(home, act)
    try:
        assert _scan_until(d, lambda: "a" in agents.log)
        eng.hold_task("t1", "Lunch.", author="human")
        gates["a"].set()                                               # a running item finishes
        assert _wait(lambda: _reported(eng, "a"))
        _settle(d)
        assert "b" not in agents.log and item_state(_task(eng), "b") == "waiting"
        eng.release_task("t1", author="human")
        assert _scan_until(d, lambda: "b" in agents.log)
        eng.hold_task("t1", "Again.", author="human")
        gates["b"].set()
        assert _wait(lambda: _reported(eng, "b"))
        _settle(d)                                                     # drained, but held: no planner
        assert len(_planner_items(eng)) == 1 and _status(eng) == "EXPLORING"
        eng.release_task("t1", author="human")
        assert _scan_until(d, lambda: _status(eng) == "RESOLVED")
    finally:
        for g in gates.values():
            g.set()
        d.stop()
    assert len(_planner_items(eng)) == 2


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
    d = Scheduler(home, handlers={"planned": type("C", (), {"on_idle": lambda self, t, w: Close("ABANDONED", "x")})()})
    d.subscribe(spec)
    try:
        assert len(d.scan()) == 1
        assert _wait(lambda: len(d.live) == 1)
        [started] = _actions(eng, "t1", "AGENT_STARTED")
        assert _cli(home, "drop", "t1/a", "--reason", "Wrong idea.") == 0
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
    eng.declare_task(None, title="Retry", auto=True)

    def act(run):
        if run.n == 1:
            return run.report("Second time lucky.")
        return None                     # neither REPORT nor BLOCKED: a failed attempt

    d, agents = _scheduler(home, act)
    # q waits on a person, so the task never goes idle and no planner steps in.
    eng.add_items("t1", [Item("a", "Flaky", EXPLORER, max_attempts=1), Item("q", "Watch it", "human")],
                  roles=d.roles(), author="human")
    try:
        assert _scan_until(d, lambda: item_state(_task(eng), "a") == "blocked")
        assert agents.log == ["a"] and "Retries exhausted" in _actions(eng, "t1", "BLOCKED")[0]["reason"]
        assert _cli(home, "retry", "a") == 0
        assert _scan_until(d, lambda: _reported(eng, "a"))
    finally:
        d.stop()
    assert agents.log == ["a", "a"] and [r["item"] for r in _actions(eng, "t1", "RETRY")] == ["a"]
    assert _planner_items(eng) == []
