"""Side thread follow-ups: what a cold turn carries when the thread or the board is long."""
from test_sidetask import _api, _home, recorder  # noqa: F401
from blast.agents import buddy
from blast.setup.projects import load_project
from fakes import FakeEmbedder


def test_long_history_keeps_the_question(start_server, tmp_path, recorder):
    _home(tmp_path)
    for _ in range(5):  # an old thread with no session: the turn starts cold and carries only its tail
        buddy.append_buddy_turn(load_project(tmp_path, "p"), "t1",
                                {"kind": "chat", "question": "q" * 5000, "answer": "a" * 5000})
    srv = start_server(FakeEmbedder("m"))
    assert _api(srv, "/api/tasks/sidetask", {"project": "p", "task": "t1", "question": "CURRENT-Q"})[0] == 200
    prompt = recorder.prompts[-1]
    assert "CURRENT-Q" in prompt and "Land one cache layer." in prompt and len(prompt) < 12_000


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
