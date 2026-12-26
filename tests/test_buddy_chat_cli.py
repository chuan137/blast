"""``blast buddy chat``: one question from the command line (no model: BuddyRunner.chat or the claude process replaced)."""
import json

import pytest

from blast import BlastEngine
from blast.agents import buddy
from blast.cli import main
from blast.setup.projects import init_project
from test_buddy_runtime import FakeClaude

pytestmark = pytest.mark.feature

TURN = {"id": "b1", "ts": 1.0, "kind": "chat", "question": "q", "answer": "回答 ANSWER", "proposals": [],
        "cost_usd": 0.1}


@pytest.fixture
def project(tmp_path, monkeypatch):
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(home, project="p")
    eng.declare_task("t1", title="Pick a cache", goal="Land one cache layer.")
    monkeypatch.delenv("BLAST_TASK", raising=False)

    def run(*rest):
        return main(["--home", str(home), "--project", "p", "buddy", "chat", *rest])

    return eng, run


@pytest.fixture
def chat(project, monkeypatch):
    calls, turn = [], dict(TURN)

    def fake(self, project, task, question, target=None):
        calls.append((task, question))
        if isinstance(turn.get("raise"), Exception):
            raise turn["raise"]
        return turn

    monkeypatch.setattr(buddy.BuddyRunner, "chat", fake)
    return project[1], calls, turn


def test_one_argument_is_the_question_two_are_task_and_question(chat, tmp_path):
    run, calls, _ = chat
    f = tmp_path / "q.txt"
    f.write_text("line 1\nline 2", encoding="utf-8")
    for args, want in [(["t1"], ("t1", "t1")), (["1", "why?"], ("t1", "why?")), ([f"@{f}"], ("t1", "line 1\nline 2"))]:
        assert run(*args) == 0, args
        assert calls[-1] == want, args
    assert run("t1", "why", "not") == 2 and len(calls) == 3


def test_text_output_lists_finding_proposals_and_doc_edits(chat, capsys):
    run, _, turn = chat
    turn.update(finding={"severity": "warn", "title": "Check it"},
                proposals=[{"type": "dispatch", "label": "Fix", "message": "MSG"},
                           {"type": "task", "label": "New", "title": "TITLE", "goal": "GOAL"},
                           {"type": "todos", "title": "DO", "items": [{"id": "a", "text": "STEP"}]}],
                doc_edits=[{"path": "docs/a.md", "status": "modified", "added": 3, "deleted": 1}])
    assert run("q") == 0
    out = capsys.readouterr().out
    for part in ("回答 ANSWER", "[warn] Check it", "dispatch  Fix: MSG", "task  TITLE: GOAL", "todos  DO", "- STEP",
                 "docs/a.md  +3/-1"):
        assert part in out, part


def test_json_prints_the_whole_turn(chat, capsys):
    run, _, turn = chat
    assert run("q", "--json") == 0
    out = capsys.readouterr().out
    assert json.loads(out) == turn and "回答" in out


@pytest.mark.parametrize("error, code", [(ValueError("need a question"), 2), (buddy.BuddyError("boom"), 1)])
def test_a_failed_chat_exits_with_its_code(chat, capsys, error, code):
    run, _, turn = chat
    turn["raise"] = error
    assert run("q") == code
    assert str(error) in capsys.readouterr().err


def test_the_turn_lands_in_the_thread_the_web_reads(project, monkeypatch, capsys):
    eng, run = project
    fake = FakeClaude("REPLY")
    monkeypatch.setattr(buddy, "run_process", fake)
    eng.declare_task("t2", title="Another", goal="Another goal.")
    monkeypatch.setenv("BLAST_TASK", "t2")
    assert run("FIRST-QUESTION") == 0
    assert "REPLY" in capsys.readouterr().out and "FIRST-QUESTION" in fake.prompt()
    turn, = buddy.buddy_turns(eng.project, "t2")
    assert (turn["kind"], turn["question"], turn["answer"]) == ("chat", "FIRST-QUESTION", "REPLY")
    assert buddy.buddy_turns(eng.project, "t1") == []


@pytest.mark.parametrize("question", ["  ", "@bad"])
def test_a_question_that_cannot_be_asked_exits_2_and_writes_nothing(project, monkeypatch, tmp_path, capsys, question):
    eng, run = project
    fake = FakeClaude()
    monkeypatch.setattr(buddy, "run_process", fake)
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"\xff\xfe")
    assert run("t1", f"@{bad}" if question == "@bad" else question) == 2
    assert capsys.readouterr().err.startswith("error: ")
    assert not fake.calls and buddy.buddy_turns(eng.project, "t1") == []
