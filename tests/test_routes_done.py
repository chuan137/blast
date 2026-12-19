"""One routes_done: ``core.items`` owns ``dead_ends`` / ``routes_done`` (answered dead ends count as
processed, the caller's ``director_roles`` decide who answers), and ``drained_waiting`` and
``harness.handlers.reconcile_idle`` agree on whether a directed task has parked at Wait."""
import pytest

from blast.core import items as core_items
from blast.core.common import summary_of
from blast.core.items import why_idle
from coding_roles import drained_waiting
from blast.harness import handlers
from blast.harness.handlers import Wait, Wake
from coding_roles import reconcile_idle
from fakes import patches_for


class Board:
    """A task dict with the entries the engine would have written."""

    def __init__(self, director="planner"):
        self.entries = [{"id": "t1#1", "kind": "event", "action": "TASK_CREATED"}]
        self.director = director

    def add(self, action, **kw):
        n = sum(1 for e in self.entries if e["kind"] == "msg") + 1
        if isinstance(kw.get("summary"), str):
            kw["summary"] = summary_of(kw["summary"])
        self.entries.append({"id": f"t1.{n}", "kind": "msg", "action": action, **kw})
        return self

    def item(self, key, role="explorer", after=(), **kw):
        return self.add("ITEM", key=key, title=key, role=role, after=list(after), **kw)

    def report(self, key, **kw):
        return self.add("REPORT", item=key, summary={"title": "done", "points": []}, **kw)

    @property
    def task(self):
        return {"task": "t1", "entries": self.entries, "patches": patches_for(self.entries),
                "max_cost_usd": None, "director": self.director, "run": "running"}


def _dead_end(director, director_role_key=None):
    """A reviewer's fail with no next step (a dead end), then ``merge`` staged, a ``wrapup`` route that
    reached ``done``, and the director ``director`` as a done item."""
    key = director_role_key or director
    b = Board(director=director).item(key, role=key).report(key)
    b.item("review", role="reviewer", next={"pass": "merge", "fail": None})
    b.item("merge", staged=True)
    b.add("REPORT", item="review", summary="fails", next=None, form={"verdict": "fail"})
    b.item("wrapup", next="done").add("REPORT", item="wrapup", summary="ok", next=["done"])
    return b


def _answer(b, how, director_key):
    if how == "director":
        return b.report(director_key)
    return b.add("HUMAN_REPLY", item="review", summary="skip it", reject=False, open=True)


# -- one implementation ------------------------------------------------------------------------

def test_routes_done_and_dead_ends_are_defined_once_in_core_items():
    assert getattr(core_items, "routes_done", None) is not None
    assert getattr(core_items, "dead_ends", None) is not None
    assert handlers.routes_done is core_items.routes_done
    assert handlers.dead_ends is core_items.dead_ends


def test_handlers_still_export_routes_done_and_dead_ends():
    assert "routes_done" in handlers.__all__ and "dead_ends" in handlers.__all__


# -- answered dead end: drained_waiting and reconcile_idle agree (both treat it as processed) ----------

@pytest.mark.parametrize("how", ["director", "human"])
def test_answered_dead_end_parks_drained_waiting_and_on_idle_alike(how):
    b = _answer(_dead_end("planner"), how, "planner")
    task = b.task
    assert drained_waiting(task) is True
    res = reconcile_idle(task, why_idle(task))
    assert isinstance(res, Wait) and "All routes finished" in res.reason


# -- custom director name -----------------------------------------------------------------------

def test_custom_director_name_answers_a_dead_end():
    b = _answer(_dead_end("lead", director_role_key="lead"), "director", "lead")
    task = b.task
    assert core_items.dead_ends(task, director_roles=("lead",)) == []
    assert core_items.routes_done(task, director_roles=("lead",)) is True


def test_custom_director_name_on_idle_parks_instead_of_waking_stuck():
    b = _answer(_dead_end("lead", director_role_key="lead"), "director", "lead")
    task = b.task
    res = reconcile_idle(task, why_idle(task), role="lead", director_roles=("lead",))
    assert isinstance(res, Wait) and "All routes finished" in res.reason


# -- unanswered dead end and running work keep their old verdicts ------------------------------

def test_unanswered_dead_end_is_not_routes_done_nor_drained_waiting():
    b = _dead_end("planner")
    task = b.task
    assert handlers.dead_ends(task, director_roles=("planner", "chair")) == ["review"]
    assert handlers.routes_done(task, director_roles=("planner", "chair")) is False
    assert drained_waiting(task) is False


def test_unanswered_dead_end_wakes_the_director_stuck():
    task = _dead_end("planner").task
    res = reconcile_idle(task, why_idle(task))
    assert isinstance(res, Wake) and res.why["dead_ends"] == ["review"]


def test_a_running_item_keeps_drained_waiting_false_after_an_answer():
    b = _answer(_dead_end("planner"), "director", "planner")
    b.item("late", role="explorer")  # ready, not done: the task is not drained
    assert drained_waiting(b.task) is False
