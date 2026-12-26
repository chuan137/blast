"""``AGENT_STARTED.work.from``: the ids of the people's records that triggered a run, and ``reply_to``
on a person's message (t153)."""
import sys

import pytest

from blast.agents import runner as agent_runner
from blast.agents.runner import RoleSpec, RunAssignment
from blast.core.items import HUMAN_ROLE, Item, RoleTraits, folded, items_of, start_sources
from blast.core.items.view import item_work
from blast.setup.projects import add_root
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
    spec = RoleSpec(name=item.role, author=f"claude-{item.role}", timeout=30.0, directs=ROLES[item.role].directs,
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
    work = _start(board, "planner@1")
    assert work["from"] == [first] and "reply" not in work
    e.report_item("t1", "planner@1", "Done.", roles=ROLES)
    again = e.message_planner("t1", "And more.")
    work = _start(board, "planner@2")
    assert work["from"] == [again] and "reply" not in work
    assert all(folded(_task(e))[f"planner@{n}"]["attempts"] == 1 for n in (1, 2))
    starts = [r for r in _task(e)["entries"] if r["action"] == "AGENT_STARTED"]
    assert [s["resumed"] for s in starts] == [False, True]
    assert starts[0]["session_id"] == starts[1]["session_id"]


def test_queued_messages_have_one_source_per_turn(board):
    e = board[0]
    e.message_planner("t1", "Plan it.")
    run = _claim(board, "planner@1", "planner")
    ids = [e.message_planner("t1", f"m{i}") for i in range(7)]
    e.report_item("t1", "planner@1", "Done.", roles=ROLES)
    e.finish_run("t1", run["id"], "ok", session_id="s")
    for n, rid in enumerate(ids, 2):
        key = f"planner@{n}"
        work = _start(board, key)
        assert work["from"] == [rid] and "reply" not in work
        e.report_item("t1", key, "Done.", roles=ROLES)


def test_legacy_queued_replies_remain_sources_after_a_dead_run():
    ids = [f"t1.{i}" for i in range(3, 10)]
    entries = [{"action": "HUMAN_REPLY", "item": "planner", "id": rid} for rid in ids]
    entries += [{"action": "AGENT_STARTED", "item": "planner", "id": "run"},
                {"action": "AGENT_FINISHED", "started": "run", "outcome": "abandoned"},
                {"action": "HUMAN_REPLY", "item": "planner", "id": "last"}]
    assert start_sources({"entries": entries}, "planner", reply="last") == ids + ["last"]


def test_new_message_while_waiting_does_not_redirect_a_late_answer(board):
    e = board[0]
    e.message_planner("t1", "Plan it.")
    run = _claim(board, "planner@1", "planner")
    _ask(e, "planner@1", "q", "claude-planner")
    e.finish_run("t1", run["id"], "ok", session_id="original")
    rid = e.message_planner("t1", "Independent question.", fresh=True)
    assert _start(board, "planner@2")["from"] == [rid]
    e.report_item("t1", "planner@2", "Answered.", roles=ROLES)
    answer = e.report_item("t1", "q", "yes", roles=ROLES, author="human")
    work = _start(board, "planner@1")
    assert work["from"] == [answer] and work["yielded"] == ["q"]
    _, second, continuation = [r for r in _task(e)["entries"] if r["action"] == "AGENT_STARTED"]
    assert not second["resumed"] and second["session_id"] != "original"
    assert continuation["resumed"] and continuation["session_id"] == "original"


def test_a_resume_names_only_the_answer_of_its_own_yield(board):
    e = board[0]
    e.message_planner("t1", "Plan it.")
    answers = []
    for card in ("q1", "q2"):
        run = _claim(board, "planner@1", "planner")
        _ask(e, "planner@1", card, "claude-planner")
        e.finish_run("t1", run["id"], "ok", session_id="s")
        answers.append(e.report_item("t1", card, "yes", roles=ROLES, author="human"))
        work = _start(board, "planner@1")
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
    assert "from" not in _start(board, "planner@1")
    e.add_items("t1", [Item("work", "work", "explorer")], roles=ROLES)
    assert "from" not in _start(board, "work")


def test_reply_to_is_written_only_when_given(board):
    e = board[0]
    first = e.message_planner("t1", "Plan it.")
    second = e.message_planner("t1", "Yes.", reply_to=first)
    third = e.reply_task("t1", "Also.", item="planner", reply_to=second)
    got = {r["id"]: r for r in _task(e)["entries"]}
    assert "reply_to" not in got[first]["why"]
    assert got[second]["why"]["reply_to"] == first and got[third]["why"]["reply_to"] == second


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
    assert "reply_to" not in got[first["id"]]["why"] and [got[i]["why"]["reply_to"] for i in ids] == [first["id"]] * 2
