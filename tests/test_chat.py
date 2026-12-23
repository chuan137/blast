import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from blast.cli import main
from blast.collab import chat
from fakes import bound_engine


@pytest.fixture
def channel(tmp_path, capsys, monkeypatch):
    eng = bound_engine(str(tmp_path))
    eng.declare_task("t1", "Chat one")
    eng.declare_task("t2", "Chat two")
    for key in ("BLAST_TASK", "BLAST_ITEM", "BLAST_SESSION_ID", "BLAST_RUN_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "alice-session")

    def run(*args, fail=None):
        code = main(["bb", *args, "--json"], engine=eng)
        output = capsys.readouterr()
        if fail:
            assert code and fail in output.err
            return
        assert code == 0, output.err
        return json.loads(output.out)

    return run


def test_channel_delivery_and_rejoin(channel, monkeypatch):
    run = channel
    run("join", "t1", "--name", "alice")
    bob = ("--session", "bob-session")
    run("join", "t1", "--name", "bob", *bob)
    run("join", "t1", "--name", "alice", "--session", "other", fail="already joined")
    assert [m["name"] for m in run("members")["members"]] == ["alice", "bob"]
    sent = run("send", "@bob 请看 @bob 与 me@example.org")
    assert sent["mentions"] == ["bob"]
    assert run("poll", "--timeout", "0")["messages"] == []
    received = run("poll", "--timeout", "0", *bob)["messages"]
    assert len(received) == 1 and received[0]["mentioned"]
    assert received[0]["text"] == sent["text"]
    assert "sender" not in received[0]
    run("leave", *bob)
    run("send", "t1", "still here")
    run("send", "t1", "hello", *bob, fail="join the channel")
    monkeypatch.setenv("BLAST_SESSION_ID", "bob-session")
    run("join", "t1", "--name", "bob")
    messages = run("poll", "--timeout", "0")["messages"]
    assert [m["text"] for m in messages] == ["still here"]
    assert not messages[0]["mentioned"]


def test_channel_selection(channel, monkeypatch):
    run = channel
    run("join", "t1", "--name", "alice")
    run("join", "t2", "--name", "alice")
    run("poll", "--timeout", "0", fail="several channels")
    monkeypatch.setenv("BLAST_TASK", "t1")
    assert run("members")["task"] == "t1"
    assert run("send", "t2", "hello")["task"] == "t2"
    assert run("send", "hello")["task"] == "t1"
    run("poll", "--timeout", "nan", fail="between")
    run("join", "--name", "a b", fail="letters")
    run("send", "  ", fail="nonempty")


def test_waiting_poll_releases_lock_and_consumes_only_once(tmp_path, monkeypatch):
    from threading import Event
    import time

    chat.join(tmp_path, "one", "a")
    chat.join(tmp_path, "two", "b")
    waiting = Event()
    sleep = time.sleep

    def wait(seconds):
        waiting.set()
        sleep(seconds)

    monkeypatch.setattr(chat.time, "sleep", wait)
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(chat.poll, tmp_path, "two", 3)
        assert waiting.wait(1)
        chat.send(tmp_path, "one", "hi")
        assert future.result(timeout=2)[0]["text"] == "hi"
        chat.send(tmp_path, "one", "again")
        results = list(pool.map(lambda _: chat.poll(tmp_path, "two", 0), range(2)))
        assert [m["text"] for batch in results for m in batch] == ["again"]


def test_presence_and_poll_expiry(tmp_path, monkeypatch):
    chat.join(tmp_path, "one", "a")
    now = chat.time.time()
    monkeypatch.setattr(chat.time, "time", lambda: now + chat.ONLINE_SECONDS + 1)
    assert not chat.list_members(tmp_path)[0]["online"]
    assert chat.poll(tmp_path, "one", 0.01) == []
    assert chat.list_members(tmp_path)[0]["online"]
