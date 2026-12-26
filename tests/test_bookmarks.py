"""Task bookmarks (feature): one store per task in ``tasks/<T>/bookmarks.json``, keyed by a stable turn id
(``buddy:b<N>`` for a buddy turn, ``planner:<item key>`` for a planner item). Orphans stay in the file but
are not counted or listed (count_existing). The API under test is ``blast.agents.bookmarks``:

- ``set_bookmark(project, task, turn_id, on) -> bool``  (``on`` True/False; idempotent; returns the new state)
- ``list_bookmarks(project, task) -> list[str]``        (existing turns only; ``count`` is ``len`` of it)

The module is imported inside each helper so the red run fails in the test body, not at collection.
"""
import pytest

from blast import BlastEngine
from blast.agents import buddy
from blast.setup.projects import init_project, load_project


@pytest.fixture
def setup(tmp_path):
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(home, project="p")
    eng.declare_task("t1", title="Pick a cache", goal="Land one cache layer.")
    return eng, home, load_project(home, "p")


def _set(project, turn_id, on=True, task="t1"):
    from blast.agents.bookmarks import set_bookmark
    return set_bookmark(project, task, turn_id, on)


def _list(project, task="t1"):
    from blast.agents.bookmarks import list_bookmarks
    return list_bookmarks(project, task)


def _chat(project, question="q", conversation_id=None):
    turn = {"kind": "chat", "question": question, "answer": "a"}
    if conversation_id:
        turn["conversation_id"] = conversation_id
    return buddy.append_buddy_turn(project, "t1", turn)["id"]


def _planner_item(eng):
    """A planner turn: the director item (``planner@N``) the message creates; returns its key."""
    rid = eng.message_planner("t1", "Plan the cache.", fresh=True)
    return next(e for e in eng.get_blackboard_state("t1")["entries"] if e["id"] == rid)["key"]


def test_bookmark_once_is_listed_and_repeat_does_not_count_twice(setup):
    _, _, project = setup
    turn = "buddy:" + _chat(project)
    _set(project, turn, True)
    assert _list(project) == [turn]
    _set(project, turn, True)
    assert _list(project) == [turn]  # count stays 1


def test_unbookmark_removes_it_and_repeat_unbookmark_is_quiet(setup):
    _, _, project = setup
    turn = "buddy:" + _chat(project)
    _set(project, turn, True)
    _set(project, turn, False)
    assert _list(project) == []
    _set(project, turn, False)  # no error on a second unbookmark
    assert _list(project) == []


def test_two_turns_of_one_conversation_bookmark_independently(setup):
    _, _, project = setup
    b1 = "buddy:" + _chat(project, "one", conversation_id="c1")
    b2 = "buddy:" + _chat(project, "two", conversation_id="c1")
    _set(project, b1, True)
    _set(project, b2, True)
    assert sorted(_list(project)) == sorted([b1, b2])  # count 2
    _set(project, b1, False)
    assert _list(project) == [b2]


def test_bookmarks_work_after_the_task_is_closed(setup):
    eng, _, project = setup
    turn = "buddy:" + _chat(project)
    eng.resolve_task("t1", "done", author="human")
    _set(project, turn, True)
    assert _list(project) == [turn]
    _set(project, turn, False)
    assert _list(project) == []


def test_clear_hides_buddy_bookmarks_but_keeps_planner_ones_and_the_records(setup):
    eng, _, project = setup
    b1 = "buddy:" + _chat(project)
    key = _planner_item(eng)
    planner = "planner:" + key
    _set(project, b1, True)
    _set(project, planner, True)
    assert sorted(_list(project)) == sorted([b1, planner])

    buddy.buddy_clear(project, "t1", 0)  # what the runner's clear does to the conversation file

    assert _list(project) == [planner]  # orphan buddy:b1 is not counted
    stored = (project.task_dir("t1") / "bookmarks.json").read_text()
    assert b1 in stored and planner in stored  # the record is kept in the file


def test_bookmarks_survive_a_reload_of_the_project(setup):
    eng, home, project = setup
    turn = "buddy:" + _chat(project)
    _set(project, turn, True)
    reloaded = load_project(home, "p")  # a fresh page load / new process
    assert _list(reloaded) == [turn]
    _set(reloaded, turn, False)
    assert _list(load_project(home, "p")) == []


def test_project_bookmarks_include_independent_answers_newest_first(setup):
    from blast.agents.bookmarks import project_bookmarks
    eng, _, project = setup
    first = _chat(project)
    _set(project, "buddy:" + first)
    eng.declare_task("t2", title="Review", goal="Check it.")
    second = buddy.append_buddy_turn(project, "t2", {
        "kind": "chat", "question": "why?", "answer": "because", "anchor_item": "audit",
    })["id"]
    _set(project, "answer:" + second, task="t2")
    _set(project, "answer:" + first)
    rows = project_bookmarks(project)
    assert [(r["task"], r["turn"]) for r in rows] == [
        ("t1", "answer:" + first), ("t2", "answer:" + second), ("t1", "buddy:" + first)]
    assert rows[1]["answer"] == "because" and rows[1]["anchor"] == "audit"
    assert "question" not in rows[1]
    _set(project, "answer:" + first, False)
    assert _list(project) == ["buddy:" + first]
    buddy.buddy_clear(project, "t2", 0)
    assert len(project_bookmarks(project)) == 1
