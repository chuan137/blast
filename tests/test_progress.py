"""The progress sidecar: PROGRESS notes of a running Claude run (t63)."""
import json
import os
import threading

import pytest

from blast.cli import main
from blast.agents import progress, runner
from blast.agents.runtimes import runtime_for
from blast.core.common import MESSAGE_ACTIONS, SUMMARY_ACTIONS
from blast.core.items import ITEM_ACTIONS, Item
from blast.core.items import RoleTraits


def _setup(engine):
    tid = "t1"
    engine.declare_task(None, title="P", approve="none")
    engine.add_items(tid, [Item(key="k", title="do k", role="explorer")],
                     roles={"explorer": RoleTraits()})
    run = engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "sid1"},
                           timeout=60, item="k")
    return tid, run["id"]


def _line(tool, **inp):
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "working"}, {"type": "tool_use", "name": tool, "input": inp}]}}) + "\n"


def _sidecar(engine, tmp_path, tid, rid, **kw):
    return progress.Sidecar(engine, tid, rid, author="claude", item="k", cwd="/w/x", sid="sid1",
                            interval=kw.pop("interval", 0.05), projects=tmp_path, **kw)


def _tr(tmp_path):
    d = tmp_path / "-w-x"
    d.mkdir(exist_ok=True)
    return d / "sid1.jsonl"


def _notes(engine, tid):
    return [e for e in engine.get_blackboard_state(tid)["entries"] if e.get("action") == "PROGRESS"]


def test_schema_accepts_progress_without_making_it_an_item_action():
    assert "PROGRESS" in MESSAGE_ACTIONS and "PROGRESS" in SUMMARY_ACTIONS
    assert "PROGRESS" not in ITEM_ACTIONS


def test_a_tick_writes_a_structured_note_and_skips_when_nothing_is_new(engine, tmp_path):
    tid, rid = _setup(engine)
    sc = _sidecar(engine, tmp_path, tid, rid)
    assert sc.tick(10) is False                      # no transcript yet
    tr = _tr(tmp_path)
    tr.write_text(_line("Edit", file_path="/w/x/a.py") + _line("Bash", command="pytest -q tests"))
    assert sc.tick(10) is True
    n = _notes(engine, tid)
    assert len(n) == 1 and n[0]["item"] == "k" and len(n[0]["summary"]["title"]) <= 160
    text = " ".join(n[0]["summary"]["points"])
    assert "a.py" in text and "pytest -q tests" in text
    assert sc.tick(20) is False                      # no new transcript content
    assert len(_notes(engine, tid)) == 1
    state = engine.get_blackboard_state(tid)
    assert [e["action"] for e in state["entries"] if e.get("item") == "k"].count("PROGRESS") == 1


def test_read_only_progress_and_late_error_are_visible_in_titles(engine, tmp_path):
    tid, rid = _setup(engine)
    sc = _sidecar(engine, tmp_path, tid, rid)
    tr = _tr(tmp_path)
    tr.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "private text"},
        {"type": "text", "text": "定位检查点的生成位置"},
        {"type": "tool_use", "id": "g1", "name": "Grep", "input": {"pattern": "progress_run"}},
    ]}}) + "\n")
    assert sc.tick(3)
    note = _notes(engine, tid)[0]["summary"]
    assert "定位检查点的生成位置" in note["title"] and "Grep progress_run" in note["title"]
    assert "private text" not in str(note)

    with tr.open("a") as f:
        f.write(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "g1", "is_error": True, "content": "raw result"},
        ]}}) + "\n")
    assert sc.tick(6)
    note = _notes(engine, tid)[1]["summary"]
    assert "工具报错 · Grep progress_run" in note["title"]
    assert "raw result" not in str(note) and "定位检查点" not in str(note)
    assert not sc.tick(9)


def test_a_run_gets_at_most_the_limit_of_notes(engine, tmp_path):
    tid, rid = _setup(engine)
    sc = _sidecar(engine, tmp_path, tid, rid)
    tr = _tr(tmp_path)
    for i in range(5):
        with open(tr, "a") as f:
            f.write(_line("Read", file_path=f"/w/x/{i}.py"))
        sc.tick(i)
    assert len(_notes(engine, tid)) == progress.MAX_PROGRESS == 3


def test_the_thread_writes_on_its_interval_and_stops_before_the_run_finishes(engine, tmp_path):
    tid, rid = _setup(engine)
    _tr(tmp_path).write_text("")
    sc = _sidecar(engine, tmp_path, tid, rid, interval=0.05).start()
    with open(_tr(tmp_path), "a") as f:
        f.write(_line("Edit", file_path="/w/x/a.py"))
    for _ in range(100):
        if _notes(engine, tid):
            break
        threading.Event().wait(0.05)
    sc.stop()
    assert len(_notes(engine, tid)) == 1
    engine.finish_run(tid, rid, "ok")
    with open(_tr(tmp_path), "a") as f:
        f.write(_line("Edit", file_path="/w/x/b.py"))
    assert sc.tick(30) is False                      # stopped
    assert len(_notes(engine, tid)) == 1


def test_nothing_is_written_after_the_run_finished(engine, tmp_path):
    tid, rid = _setup(engine)
    _tr(tmp_path).write_text(_line("Edit", file_path="/w/x/a.py"))
    sc = _sidecar(engine, tmp_path, tid, rid)
    engine.finish_run(tid, rid, "ok")
    assert sc.tick(10) is False
    assert engine.progress_run(tid, rid, "late") is None
    assert _notes(engine, tid) == []


def test_a_failing_write_is_only_logged(engine, tmp_path, caplog):
    tid, rid = _setup(engine)
    _tr(tmp_path).write_text("")

    class Boom:
        def progress_run(self, *a, **k):
            raise RuntimeError("board gone")
    sc = progress.Sidecar(Boom(), tid, rid, author="c", item="k", cwd="/w/x", sid="sid1", interval=0.02,
                          projects=tmp_path).start()
    with open(_tr(tmp_path), "a") as f:
        f.write(_line("Edit", file_path="/w/x/a.py"))
    with caplog.at_level("ERROR", logger="blast.progress"):
        for _ in range(100):
            if "failed" in caplog.text:
                break
            threading.Event().wait(0.05)
        sc.stop()                                    # no exception reaches the caller
    assert sc.written == 0
    assert "progress sidecar of" in caplog.text and "board gone" in caplog.text


def test_only_claude_gets_a_sidecar():
    assert runtime_for(None).transcript_progress is True
    assert runtime_for("codex:gpt-5").transcript_progress is False
    assert runtime_for("copilot").transcript_progress is False
    assert hasattr(runner, "_stop_sidecar")
    runner._stop_sidecar(None)                        # no sidecar: no error


def test_a_resumed_session_counts_only_new_lines(engine, tmp_path):
    tid, rid = _setup(engine)
    _tr(tmp_path).write_text(_line("Edit", file_path="/w/x/old.py") * 3)   # an earlier run's activity
    off = progress.start_offset("/w/x", "sid1", True, tmp_path)   # fixed before the process starts
    sc = _sidecar(engine, tmp_path, tid, rid, interval=3600, offset=off).start()
    assert sc.tick(10) is False                       # nothing new yet: old lines are skipped
    with open(_tr(tmp_path), "a") as f:
        f.write(_line("Edit", file_path="/w/x/new.py"))
    assert sc.tick(10) is True
    sc.stop()
    assert sc._digest.steps == 1 and sc._digest.files == ["/w/x/new.py"]
    assert "old.py" not in json.dumps(_notes(engine, tid))


def test_stop_returns_on_timeout_when_the_thread_is_stuck(engine, tmp_path, caplog):
    import time
    tid, rid = _setup(engine)
    sc = _sidecar(engine, tmp_path, tid, rid, interval=0.01)
    release = threading.Event()
    sc._thread = threading.Thread(target=release.wait, daemon=True)
    sc._thread.start()
    t0 = time.monotonic()
    sc.stop(timeout=0.2)
    release.set()
    assert time.monotonic() - t0 < 2
    assert "did not stop" in caplog.text


@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_AUTHOR", raising=False)

    def _run(*argv):
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def test_bb_show_lists_a_running_progress_note(run, engine, tmp_path):
    tid, rid = _setup(engine)
    _tr(tmp_path).write_text(_line("Edit", file_path="/w/x/a.py"))
    assert _sidecar(engine, tmp_path, tid, rid).tick(10) is True
    code, out, _ = run("bb", "show", tid)
    assert code == 0 and "progress" in out
    code, out, _ = run("bb", "show", tid, "--item", "k")
    assert code == 0 and "当前步骤" in out
    code, out, _ = run("bb", "show", tid, "--item", "k", "--json")
    assert "PROGRESS" in [r["action"] for r in json.loads(out)["records"]]


def test_resume_offset_is_taken_before_the_process_starts(tmp_path):
    _tr(tmp_path).write_text(_line("Edit", file_path="/w/x/old.py"))
    size = _tr(tmp_path).stat().st_size
    assert progress.start_offset("/w/x", "sid1", True, tmp_path) == size
    assert progress.start_offset("/w/x", "sid1", False, tmp_path) == 0
    assert progress.start_offset("/w/x", "nope", True, tmp_path) == 0


def test_new_session_reads_from_zero(engine, tmp_path):
    tid, rid = _setup(engine)
    _tr(tmp_path).write_text(_line("Edit", file_path="/w/x/a.py"))   # written before the sidecar starts
    sc = _sidecar(engine, tmp_path, tid, rid, interval=3600, offset=0).start()
    assert sc.tick(10) is True
    sc.stop()
    assert sc._digest.files == ["/w/x/a.py"]


def test_runner_fixes_the_offset_before_spawn():
    import inspect
    src = inspect.getsource(runner)
    assert src.index("progress.start_offset") < src.index("proc = _spawn(ctx, spec, popen, cmd=cmd")


def test_progress_run_gives_up_when_the_board_is_locked(engine):
    import fcntl
    import time
    tid, rid = _setup(engine)
    with engine._open_board(tid) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        t0 = time.monotonic()
        with engine._open_board(tid) as g:
            pass
        assert engine.progress_run(tid, rid, "x", lock_timeout=0.3) is None
        assert time.monotonic() - t0 < 2
        fcntl.flock(f, fcntl.LOCK_UN)
    assert engine.progress_run(tid, rid, "x") is not None


def test_offset_probe_failure_still_spawns_without_sidecar(tmp_path, engine, monkeypatch, caplog):
    import logging
    import subprocess
    import sys
    from blast.agents import EXPLORER
    from blast.agents.runner import RoleSpec, RunAssignment
    from blast.setup.projects import add_root
    from fakes import TEST_PROJECT
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    tid = "t44"
    engine.declare_task(tid, title="Runs")
    monkeypatch.setattr(progress, "start_offset",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no home")))
    made = []
    monkeypatch.setattr(progress, "Sidecar", lambda *a, **k: made.append(1))
    procs = []

    def spawn(*a, **k):
        procs.append(subprocess.Popen(*a, **k))
        return procs[-1]
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=30.0, env=lambda ctx: dict(os.environ),
                    command=lambda ctx: [sys.executable, "-c", "print('{}')"])
    caplog.set_level(logging.ERROR)
    runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=str(root), work={"kind": "assigned"}),
               spec, popen=spawn)
    assert len(procs) == 1 and not made
    assert "no home" in caplog.text


@pytest.mark.parametrize("stage", ["construct", "start"])
def test_sidecar_init_failure_does_not_stop_the_run(tmp_path, engine, monkeypatch, caplog, stage):
    import logging
    import subprocess
    import sys
    from blast.agents import EXPLORER
    from blast.agents.runner import RoleSpec, RunAssignment
    from blast.setup.projects import add_root
    from fakes import TEST_PROJECT
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    tid = "t44"
    engine.declare_task(tid, title="Runs")
    monkeypatch.setattr(progress, "start_offset", lambda *a, **k: 0)   # the sidecar branch is reached

    class Boom:
        def __init__(self, *a, **k):
            if stage == "construct":
                raise RuntimeError("sidecar-ctor-boom")

        def start(self):
            raise RuntimeError("sidecar-start-boom")

        def stop(self, *a, **k):
            pass

    monkeypatch.setattr(progress, "Sidecar", Boom)
    procs = []

    def spawn(*a, **k):
        procs.append(subprocess.Popen(*a, **k))
        return procs[-1]
    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=30.0, env=lambda ctx: dict(os.environ),
                    command=lambda ctx: [sys.executable, "-c", "print('{}')"])
    caplog.set_level(logging.ERROR)
    runner.run(tmp_path, TEST_PROJECT, RunAssignment(task=tid, cwd=str(root), work={"kind": "assigned"}),
               spec, popen=spawn)
    assert len(procs) == 1 and procs[0].returncode == 0
    assert "progress sidecar not started" in caplog.text
    assert f"sidecar-{'ctor' if stage == 'construct' else 'start'}-boom" in caplog.text
