"""Side Task v1 backend: tasks/<T>/sidetasks.jsonl storage and GET/POST /api/tasks/sidetask (docs/design/sidetask.md).

The side thread is read-only with respect to the board: an ask never touches board.jsonl."""
import json
import subprocess
import urllib.error
import urllib.request

import pytest

from blast import BlastEngine, embeddings
from blast.agents.traits import default_role_traits
from blast.core.config import write_config
from blast.core.projects import init_project
from blast.pipeline import engines
from fakes import FakeEmbedder

_DIRECT = embeddings._DIRECT
GOAL = "Land one cache layer."
ITEM_GOAL = "Add an LRU cache to store.py."
RESULT = "LRU-RESULT-MARK"
ANSWER = "ANSWER-MARK"


class Recorder:
    """Stands in for ClaudeCLIEngine: records the model each engine was built with and every prompt."""
    models = []
    prompts = []

    def __init__(self, model=None, **kw):
        self.model = model
        self.name = f"claude:{model}"
        self.last_cost = 0.0
        Recorder.models.append(model)

    def complete(self, system, prompt, **kw):
        Recorder.prompts.append(prompt)
        return ANSWER


@pytest.fixture
def recorder(monkeypatch):
    Recorder.models.clear()
    Recorder.prompts.clear()
    monkeypatch.setattr(engines, "ClaudeCLIEngine", Recorder)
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
    return board, board.with_name("sidetasks.jsonl")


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


def test_multi_turn_history_is_sent_to_the_model(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    history = [{"question": "PRIOR-QUESTION-MARK", "answer": "PRIOR-ANSWER-MARK"}]
    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                                  "question": "Follow-up?", "history": history})
    assert code == 200, res
    prompt = recorder.prompts[-1]
    assert "PRIOR-QUESTION-MARK" in prompt and "PRIOR-ANSWER-MARK" in prompt and "Follow-up?" in prompt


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
    assert _lines(side) == []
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


def test_diff_target_adds_the_file_hunk(start_server, tmp_path, recorder):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "a.txt").write_text("base\n")
    git("add", "a.txt")
    git("commit", "-m", "init")
    (repo / "a.txt").write_text("base\nDIFF-LINE-MARK\n")

    home = tmp_path / "home"
    home.mkdir()
    _home(home, roots=[str(repo)])
    srv = start_server(FakeEmbedder("served-model"), home=home)
    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1",
                                                  "target": {"kind": "diff", "path": "a.txt"},
                                                  "question": "Is this safe?"})
    assert code == 200, res
    assert "DIFF-LINE-MARK" in recorder.prompts[-1]


def test_fast_is_the_default_and_uses_haiku(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "Default?"})[0] == 200
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "Fast?", "mode": "fast"})[0] == 200
    assert recorder.models == ["haiku", "haiku"]


def test_deep_uses_the_project_explorer_model(start_server, tmp_path, recorder):
    _home(tmp_path)
    write_config(tmp_path, {"roles": {"explorer": {"model": "opus"}}})
    srv = start_server(FakeEmbedder("served-model"))
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "Deep?", "mode": "deep"})[0] == 200
    assert recorder.models == ["opus"]


@pytest.mark.parametrize("body", [
    {"task": "t9", "target": {"kind": "task"}, "question": "Unknown task?"},
    {"task": "t1", "target": {"kind": "item", "item": "nope"}, "question": "Unknown item?"},
    {"task": "t1", "target": {"kind": "task"}, "question": ""},
    {"task": "t1", "target": {"kind": "task"}, "question": "   "},
    {"task": "t1", "target": {"kind": "branch"}, "question": "Bad kind?"},
], ids=["unknown-task", "unknown-item", "empty-question", "blank-question", "bad-kind"])
def test_invalid_asks_are_4xx_and_write_nothing(start_server, tmp_path, recorder, body):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("served-model"))
    board, side = _board(tmp_path)
    # a valid ask first: the endpoint must work, so the refusals below are judged on their own merits
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "Valid first?"})[0] == 200
    board_before = board.read_bytes()
    side_before = side.read_bytes()
    prompts_before = len(recorder.prompts)

    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", **body})
    assert 400 <= code < 500, res
    assert side.read_bytes() == side_before
    assert board.read_bytes() == board_before
    assert len(recorder.prompts) == prompts_before
