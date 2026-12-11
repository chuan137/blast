"""``AGENT_STARTED.work.from``: the ids of the people's records that triggered a run, and ``reply_to``
on a person's message (t153)."""
import sys

import pytest

from blast.agents import runner as agent_runner
from blast.agents.runner import RoleSpec, RunAssignment
from blast.core.items import HUMAN_ROLE, Item, RoleTraits, folded, item_work, items_of
from blast.core.projects import add_root
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine
from test_server import _api, _task_server

ROLES = {"planner": RoleTraits(directs="planned"), "explorer": RoleTraits(), HUMAN_ROLE: RoleTraits()}


@pytest.fixture
def board(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="Sources", auto=True)
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    return e, tmp_path, str(root.resolve())


def _task(e):
    return e.get_blackboard_state("t1")


def _start(board, key):
    """Start item ``key`` through the runner; the ``work`` of its AGENT_STARTED."""
    e, home, cwd = board
    t = _task(e)
    item = items_of(t["entries"])[key]
    spec = RoleSpec(name=item.role, author=f"claude-{item.role}", timeout=30.0, warm_start=False,
                    command=lambda ctx: [sys.executable, "-c", "print('{}')"])
    agent_runner.run(home, TEST_PROJECT, RunAssignment(task="t1", cwd=cwd, work=item_work(item, t), item=key), spec)
    return [r for r in _task(e)["entries"] if r.get("action") == "AGENT_STARTED" and r.get("item") == key][-1]["work"]


def _claim(board, key, role):
    e, _, cwd = board
    return e.claim_run("t1", role, lambda *_: {"pid": None, "session_id": "s"}, timeout=60,
                       validate=lambda _t: True, item=key, cwd=cwd)


def _ask(e, key, card, author):
    e.yield_items("t1", key, [{"key": card, "title": card, "role": HUMAN_ROLE}], roles=ROLES, author=author)


def test_a_message_that_starts_a_run_is_its_source(board):
    e = board[0]
    first = e.message_planner("t1", "Plan it.")
    work = _start(board, "planner")
    assert work["from"] == [first] and "reply" not in work  # the first turn: no reply turn, still an attempt
    assert folded(_task(e))["planner"]["attempts"] == 1
    again = e.message_planner("t1", "And more.")
    work = _start(board, "planner")
    assert work["from"] == [again] and work["reply"] == again
    assert folded(_task(e))["planner"]["attempts"] == 1


def test_queued_messages_are_all_sources_in_order(board):
    e = board[0]
    e.message_planner("t1", "Plan it.")
    run = _claim(board, "planner", "planner")
    ids = [e.message_planner("t1", f"m{i}") for i in range(7)]  # more than the prompt's earlier replies
    e.finish_run("t1", run["id"], "ok", session_id="s")
    dead = _claim(board, "planner", "planner")  # a run that saw nothing
    e.finish_run("t1", dead["id"], "abandoned", session_id="s")
    work = _start(board, "planner")
    assert work["from"] == ids and work["reply"] == ids[-1]


def test_a_resume_names_only_the_answer_of_its_own_yield(board):
    e = board[0]
    e.message_planner("t1", "Plan it.")
    answers = []
    for card in ("q1", "q2"):
        run = _claim(board, "planner", "planner")
        _ask(e, "planner", card, "claude-planner")
        e.finish_run("t1", run["id"], "ok", session_id="s")
        answers.append(e.report_item("t1", card, "yes", roles=ROLES, author="human"))
        work = _start(board, "planner")
        assert work["from"] == [answers[-1]], card
    assert work["yielded"] == ["q1", "q2"]


@pytest.mark.parametrize("how", ["answer", "drop"])
def test_a_workers_ask_names_the_record_that_settled_it(board, how):
    e = board[0]
    e.add_items("t1", [Item("work", "work", "explorer")], roles=ROLES)
    run = _claim(board, "work", "explorer")
    _ask(e, "work", "q", "claude-explorer")
    e.finish_run("t1", run["id"], "ok", session_id="s")
    rid = (e.report_item("t1", "q", "yes", roles=ROLES, author="human") if how == "answer"
           else e.drop_items("t1", ["q"], "stop", author="human"))
    assert _start(board, "work")["from"] == [rid]


def test_a_run_no_person_triggered_has_no_source(board):
    e = board[0]
    e.wake_director("t1", "planner", {"kind": "stuck", "basis_id": "t1.1"})
    assert "from" not in _start(board, "planner")
    e.add_items("t1", [Item("work", "work", "explorer")], roles=ROLES)
    assert "from" not in _start(board, "work")


def test_reply_to_is_written_only_when_given(board):
    e = board[0]
    first = e.message_planner("t1", "Plan it.")
    second = e.message_planner("t1", "Yes.", reply_to=first)
    third = e.reply_task("t1", "Also.", item="planner", reply_to=second)
    got = {r["id"]: r for r in _task(e)["entries"]}
    assert "reply_to" not in got[first]
    assert got[second]["reply_to"] == first and got[third]["reply_to"] == second


def test_the_message_and_reply_apis_take_reply_to(start_server, tmp_path):
    srv, eng = _task_server(start_server, tmp_path)
    _, first = _api(srv, "/api/tasks/message", {"task": "t1", "text": "Plan it."})
    ids = []
    for path, body in (("/api/tasks/message", {"text": "Yes."}), ("/api/items/reply", {"item": "planner", "summary": "Ok."})):
        code, res = _api(srv, path, {"task": "t1", "reply_to": first["id"], **body})
        assert code == 200, res
        ids.append(res["id"])
        assert _api(srv, path, {"task": "t1", "reply_to": 3, **body})[0] == 400, path
    got = {r["id"]: r for r in eng.get_blackboard_state()["tasks"]["t1"]["entries"]}
    assert "reply_to" not in got[first["id"]] and [got[i]["reply_to"] for i in ids] == [first["id"]] * 2
