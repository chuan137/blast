"""The side thread over HTTP: POST /api/tasks/sidetask is an alias of /api/tasks/buddy and keeps its turns in
tasks/<T>/buddy.jsonl (docs/design/buddy-ui-plan.md Phase 2). The old sidetask calls keep working.

The thread is read-only with respect to the board: an ask never touches board.jsonl."""
import json
import urllib.error
import urllib.request

import pytest

from blast import BlastEngine, embeddings
from blast.agents import buddy
from blast.agents.traits import default_role_traits
from blast.setup.projects import init_project, update_project_settings
from fakes import FakeEmbedder

_DIRECT = embeddings._DIRECT
GOAL = "Land one cache layer."
ITEM_GOAL = "Add an LRU cache to store.py."
RESULT = "LRU-RESULT-MARK"
ANSWER = "ANSWER-MARK"


class Recorder:
    """Stands in for the claude process of a Buddy turn: records every command's model and prompt."""
    models = []
    prompts = []
    commands = []

    @classmethod
    def run(cls, cmd, cwd, env, timeout, cancel):
        cls.commands.append(cmd)
        cls.models.append(cmd[cmd.index("--model") + 1])
        cls.prompts.append(cmd[cmd.index("-p") + 1])
        sid = cmd[cmd.index("--resume" if "--resume" in cmd else "--session-id") + 1]
        return json.dumps({"result": ANSWER, "session_id": sid}), "", 0


@pytest.fixture
def recorder(monkeypatch):
    for seen in (Recorder.models, Recorder.prompts, Recorder.commands):
        seen.clear()
    monkeypatch.setattr(buddy, "run_process", Recorder.run)  # before the server builds its runner
    return Recorder


def _api(srv, path, body):
    req = urllib.request.Request(srv.url + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with _DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _get(srv, path):
    try:
        with _DIRECT.open(srv.url + path, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _home(tmp_path, roots=None, goal=GOAL):
    init_project(tmp_path, "p", roots=roots or [str(tmp_path)])
    eng = BlastEngine(tmp_path, project="p")
    eng.declare_task("t1", title="Pick a cache", goal=goal)
    roles = default_role_traits()
    eng.add_items("t1", [{"key": "impl", "title": "Write the LRU", "role": "explorer",
                          "goal": ITEM_GOAL, "next": "done"}], roles=roles, author="human")
    eng.report_item("t1", "impl", RESULT, roles=roles, form={"findings": "x"})
    return eng


def _board(tmp_path):
    board = next(tmp_path.rglob("tasks/t1/board.jsonl"))
    return board, board.with_name("buddy.jsonl")


def _lines(path):
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


def test_ask_appends_one_turn_and_never_touches_board_jsonl(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    board, side = _board(tmp_path)
    board_before = board.read_bytes()
    assert not side.exists()

    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                                  "question": "Why a cache?", "mode": "fast"})
    assert code == 200, res
    assert res["answer"] == ANSWER
    assert board.read_bytes() == board_before
    assert len(_lines(side)) == 1
    assert "Why a cache?" in side.read_text() and ANSWER in side.read_text()

    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                                  "question": "And the size?"})
    assert code == 200, res
    assert len(_lines(side)) == 2
    assert board.read_bytes() == board_before

    code, got = _get(srv, "/api/tasks/sidetask?project=p&task=t1")
    assert code == 200
    dumped = json.dumps(got, ensure_ascii=False)
    assert "Why a cache?" in dumped and "And the size?" in dumped and ANSWER in dumped


def test_the_second_ask_resumes_the_session(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    body = {"project": "p", "task": "t1", "target": {"kind": "task"}, "question": "Follow-up?"}
    first = _api(srv, "/api/tasks/sidetask", body)[1]
    assert _api(srv, "/api/tasks/sidetask", body)[0] == 200
    cmd = recorder.commands[-1]
    assert cmd[cmd.index("--resume") + 1] == first["session_id"]
    assert "<board_delta" in recorder.prompts[-1]


def test_buddy_endpoint_lists_turns_and_running_state(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    code, res = _api(srv, "/api/tasks/buddy", {"project": "p", "task": "t1", "question": "Hello?"})
    assert code == 200, res
    code, got = _get(srv, "/api/tasks/buddy?project=p&task=t1")
    assert code == 200
    assert got["running"] is None and got["board_seq"] == res["board_seq"]
    assert [(t["kind"], t["question"]) for t in got["turns"]] == [("chat", "Hello?")]
    assert _api(srv, "/api/tasks/buddy", {"project": "p", "task": "t1", "action": "digest"})[0] == 400


def test_clear_empties_the_side_thread_and_keeps_the_board(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    board, side = _board(tmp_path)
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "Clear me?"})[0] == 200
    board_before = board.read_bytes()
    assert len(_lines(side)) == 1

    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "action": "clear"})
    assert code == 200, res
    assert [x["kind"] for x in _lines(side)] == ["cursor"]  # no turn left, only how far the board was seen
    assert board.read_bytes() == board_before
    code, got = _get(srv, "/api/tasks/sidetask?project=p&task=t1")
    assert code == 200 and "Clear me?" not in json.dumps(got, ensure_ascii=False)


def test_task_target_context_has_goal_and_item_summaries(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "Overview?"})[0] == 200
    prompt = recorder.prompts[-1]
    assert GOAL in prompt and "Write the LRU" in prompt


def test_item_target_adds_the_item_brief_and_report(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1",
                                                  "target": {"kind": "item", "item": "impl"},
                                                  "question": "What did it do?"})
    assert code == 200, res
    prompt = recorder.prompts[-1]
    assert ITEM_GOAL in prompt and RESULT in prompt and GOAL in prompt


def test_diff_target_names_the_file_for_buddy_to_read(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    body = {"project": "p", "task": "t1", "question": "Is this safe?"}
    code, res = _api(srv, "/api/tasks/sidetask", {**body, "target": {"kind": "diff", "path": "src/a.txt"}})
    assert code == 200, res
    assert "src/a.txt" in recorder.prompts[-1]
    assert _api(srv, "/api/tasks/sidetask", {**body, "target": {"kind": "diff"}})[0] == 400


def test_model_is_sonnet_unless_the_project_sets_buddy(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    body = {"project": "p", "task": "t1", "question": "Which?", "mode": "deep"}  # the old mode is ignored
    assert _api(srv, "/api/tasks/sidetask", body)[0] == 200
    update_project_settings(tmp_path, "p", models={"buddy": "haiku"})
    assert _api(srv, "/api/tasks/sidetask", body)[0] == 200
    assert recorder.models == ["sonnet", "haiku"]


def test_invalid_asks_are_4xx_and_write_nothing(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    board, side = _board(tmp_path)
    # a valid ask first: the endpoint must work, so the refusals below are judged on their own merits
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "Valid first?"})[0] == 200
    board_before = board.read_bytes()
    side_before = side.read_bytes()
    prompts_before = len(recorder.prompts)

    invalid_requests = [
        {"task": "t9", "target": {"kind": "task"}, "question": "Unknown task?"},
        {"task": "t1", "target": {"kind": "item", "item": "nope"}, "question": "Unknown item?"},
        {"task": "t1", "target": {"kind": "task"}, "question": ""},
        {"task": "t1", "target": {"kind": "task"}, "question": "   "},
        {"task": "t1", "target": {"kind": "branch"}, "question": "Bad kind?"},
    ]
    for body in invalid_requests:
        code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", **body})
        assert 400 <= code < 500, (body, res)
        assert side.read_bytes() == side_before, body
        assert board.read_bytes() == board_before, body
        assert len(recorder.prompts) == prompts_before, body
