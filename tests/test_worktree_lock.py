"""The write lock a waiting writer keeps on its working tree (docs/design/form-role-fields.md §3.5; §6 case 8)."""
import pytest

from blast.core.items import Item, folded, items_of
from blast.harness.admit import DEFER, ALLOW, writer_gate
from blast.harness.scheduler import Scheduler
from test_role_fields import (PASS, ROLES, Run, add, change, engine, impl, repo, review, t)  # noqa: F401
from test_scheduler import (DEAD, IMPLEMENTER, FakeRunner, _eng, _item, _item_task, _spec, home)  # noqa: F401


def gate(e, key):
    return writer_gate(ROLES)(items_of(t(e)["entries"])[key], t(e), frozenset()).kind


def writer(key, **kw):
    return Item(key=key, title=key, role="implementer", **kw)


def test_waiting_for_a_delegate_keeps_other_writers_off(engine, repo):
    add(engine, impl("impl", next="done"), writer("other"))
    change(engine, "impl", repo, "1\n")
    assert gate(engine, "other") == DEFER and gate(engine, "impl/review") == ALLOW
    review(engine, "impl/review", repo, PASS)
    assert gate(engine, "other") == ALLOW


@pytest.mark.parametrize("role,verdict", [("implementer", DEFER), ("reviewer", DEFER), ("human", ALLOW)])
def test_a_yield_keeps_the_tree_unless_only_a_person_is_awaited(engine, role, verdict):
    add(engine, writer("impl"), writer("other"))
    engine.yield_items("t1", "impl", [Item(key="impl/sub", title="sub", role=role, parent="impl")],
                      roles=ROLES, author="claude-implementer", summary="needs sub")
    assert gate(engine, "other") == verdict
    if role == "implementer":
        assert gate(engine, "impl/sub") == ALLOW  # the work it waits for may write


def test_a_containers_own_steps_may_write_while_it_awaits_the_review(engine, repo):
    add(engine, Item(key="feat", title="feature", role=None), writer("other"))
    add(engine, impl("impl-1", parent="feat", next="impl-2"),
        impl("impl-2", parent="feat", staged=True, after=("impl-1",), next="done"))
    change(engine, "impl-1", repo, "1\n")
    assert gate(engine, "impl-2") == ALLOW and gate(engine, "other") == DEFER


@pytest.mark.parametrize("role,started", [("reviewer", False), ("human", True)])
def test_another_task_on_the_same_cwd_waits_for_the_tree(home, role, started):  # noqa: F811
    eng = _eng(home, "alpha")
    first = _item_task(eng, None, _item("w1", IMPLEMENTER))
    cwd = str((home / "repo-alpha").resolve())
    run = eng.start_run(first, IMPLEMENTER, lambda *a: {"session_id": "s"}, timeout=60, cwd=cwd, item="w1")
    eng.yield_items(first, "w1", [Item(key="w1/sub", title="sub", role=role, parent="w1")],
                   roles=ROLES, author="claude-implementer", summary="needs sub")
    run = [e for e in eng.get_blackboard_state(first)["entries"] if e["action"] == "AGENT_STARTED"][-1]
    eng.finish_run(first, run["id"], "ok")
    second = _item_task(eng, None, _item("w2", IMPLEMENTER), title="second")
    runner = FakeRunner()
    d = Scheduler(home, runner=runner, alive=DEAD).subscribe(_spec(IMPLEMENTER, max_running=2, max_per_cwd=2))
    try:
        effect = d.submit("alpha", second, IMPLEMENTER, item="w2")
        if started:
            assert ("alpha", second, "w2") in d.running()
        else:
            assert "holds the working tree" in effect.result(1).reason
            assert not d.running()
    finally:
        runner.release.set()
        d.stop()
