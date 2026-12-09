"""Side Task backend review follow-ups: project model override, untracked / non-ASCII diff targets, long history."""
import subprocess

from test_sidetask import _api, _home, recorder  # noqa: F401
from blast.core.projects import update_project_settings
from fakes import FakeEmbedder


def _repo(tmp_path, name):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    git("init", "-b", "main")
    git("config", "user.email", "t@e.com")
    git("config", "user.name", "T")
    (repo / "a.txt").write_text("x\n")
    git("add", "a.txt")
    git("commit", "-m", "i")
    (repo / name).write_text("NEW-FILE-MARK\n")
    return repo


def _diff_ask(start_server, tmp_path, name, ask_path=None):
    repo = _repo(tmp_path, name)
    home = tmp_path / "home"
    home.mkdir()
    _home(home, roots=[str(repo)])
    srv = start_server(FakeEmbedder("m"), home=home)
    return _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "question": "?",
                                             "target": {"kind": "diff", "path": ask_path or name}})


def test_untracked_file_diff(start_server, tmp_path, recorder):
    code, res = _diff_ask(start_server, tmp_path, "new.txt")
    assert code == 200, res
    assert "NEW-FILE-MARK" in recorder.prompts[-1]


def test_non_ascii_path_diff(start_server, tmp_path, recorder):
    code, res = _diff_ask(start_server, tmp_path, "café.txt")
    assert code == 200, res
    assert "NEW-FILE-MARK" in recorder.prompts[-1]


def test_file_without_changes_is_4xx_and_calls_no_model(start_server, tmp_path, recorder):
    code, _ = _diff_ask(start_server, tmp_path, "new.txt", ask_path="a.txt")
    assert 400 <= code < 500
    assert recorder.prompts == []


def test_project_model_override_wins_for_deep(start_server, tmp_path, recorder):
    _home(tmp_path)
    update_project_settings(tmp_path, "p", models={"explorer": "sonnet"})
    srv = start_server(FakeEmbedder("m"))
    body = {"project": "p", "task": "t1", "target": {"kind": "task"}, "question": "?", "mode": "deep"}
    assert _api(srv, "/api/tasks/sidetask", body)[0] == 200
    assert recorder.models == ["sonnet"]


def test_long_history_keeps_the_question(start_server, tmp_path, recorder):
    _home(tmp_path)
    srv = start_server(FakeEmbedder("m"))
    hist = [{"question": "q" * 5000, "answer": "a" * 5000}] * 5
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "target": {"kind": "task"},
                                             "question": "CURRENT-Q", "history": hist})[0] == 200
    assert "CURRENT-Q" in recorder.prompts[-1] and "Land one cache layer." in recorder.prompts[-1]


def test_many_items_do_not_crowd_out_the_target(start_server, tmp_path, recorder):
    from blast import BlastEngine
    from blast.agents.traits import default_role_traits
    eng = _home(tmp_path)
    eng.add_items("t1", [{"key": f"k{n}", "title": "T" * 115, "role": "explorer", "goal": "g", "next": "done"}
                         for n in range(45)], roles=default_role_traits(), author="human")
    srv = start_server(FakeEmbedder("m"))
    code, res = _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "question": "?",
                                                  "target": {"kind": "item", "item": "impl"}})
    assert code == 200, res
    assert "LRU-RESULT-MARK" in recorder.prompts[-1] and "Add an LRU cache" in recorder.prompts[-1]
