"""Reading an agent's pipes (blast.agents.procio) and what the runner keeps of them."""
import json
import subprocess
import sys
import threading
import time

import pytest

from blast.agents import procio, runner
from blast.agents.runner import LiveRuns, _wait, kill_group
from blast.agents.runtimes import CODEX, COPILOT, runtime_for
from fakes import popen_ready

THREAD = {"type": "thread.started", "thread_id": "th-1"}
MESSAGE = {"type": "item.completed", "item": {"type": "agent_message", "text": "done é"}}
TURN = {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7}}
USAGE = {"input_tokens": 60, "cache_read_input_tokens": 40, "output_tokens": 7}


def _proc(code: str, popen=subprocess.Popen) -> subprocess.Popen:
    return popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                 text=True, start_new_session=True)


def _emit(*events) -> str:
    text = "".join(json.dumps(e) + "\n" for e in events)
    return f"import sys, time; sys.stdout.write({text!r}); sys.stdout.flush()"


def _drain(proc, timeout=20.0, **kw):
    try:
        return procio.drain(proc, timeout, kill=kill_group, **kw)
    finally:
        runner._reap(proc)


def test_both_pipes_are_drained_past_their_buffers_with_bounded_tails():
    code = ("import sys\n"
            "for i in range(4000):\n"
            "    sys.stdout.write('o%d ' % i + 'x' * 500 + '\\n'); sys.stderr.write('e' * 500 + '\\n')\n"
            "sys.stderr.write('last error\\n')")
    lines = []
    out, err, timed_out = _drain(_proc(code), on_line=lines.append, stdout_limit=1000)
    assert not timed_out and len(lines) == 4000 and lines[-1].startswith("o3999 ")
    assert len(out) == 1000 and out.endswith("x\n")
    assert len(err) == procio.STDERR_LIMIT and err.endswith("last error\n")


def test_partial_lines_wait_and_an_overlong_line_is_skipped():
    code = ("import os, time\n"
            "for part in (b'hal', b'f \\xc3', b'\\xa9\\n', b'y' * 300, b'y\\nnext\\nunterminated'):\n"
            "    os.write(1, part); time.sleep(0.05)")
    lines = []
    _drain(_proc(code), on_line=lines.append, line_limit=100)
    assert lines == ["half é", "next", "unterminated"]


def test_a_slow_or_failing_collector_does_not_block_the_pipes():
    release = threading.Event()
    sink = procio.LineSink(lambda line: release.wait(), limit=1000)
    t0 = time.monotonic()
    _drain(_proc("print(('z' * 99 + '\\n') * 20000)"), on_line=sink.offer)
    threading.Timer(0.5, release.set).start()
    sink.close(timeout=0.2)
    assert time.monotonic() - t0 < 15 and sink.dropped > 19000

    def boom(line):
        raise RuntimeError(line)
    res, _ = _wait(_proc(_emit(THREAD, MESSAGE, TURN)), 10, decoder=CODEX.decoder(), collect=boom)
    assert res["result"] == "done é" and res["usage"] == USAGE


def test_the_collector_gets_every_line_before_wait_returns():
    seen = []
    _wait(_proc("print('{}'); print('two')"), 10, collect=lambda line: (time.sleep(0.05), seen.append(line)))
    assert seen == ["{}", "two"]


def test_wait_does_not_return_while_the_collector_is_still_running(monkeypatch):
    monkeypatch.setattr(procio.LineSink.close, "__defaults__", (0.1,))
    started, release, returned, calls = threading.Event(), threading.Event(), threading.Event(), []

    def collect(line):
        calls.append(line)
        started.set()
        release.wait(20)
        calls.append("finished")

    waiter = threading.Thread(target=lambda: (_wait(_proc("print('one'); print('two')"), 10, collect=collect),
                                              returned.set()), daemon=True)
    waiter.start()
    assert started.wait(10) and not returned.wait(1.0)
    release.set()
    assert returned.wait(10) and calls == ["one", "finished"]


@pytest.mark.parametrize("rt", [CODEX, COPILOT])
def test_a_resume_error_followed_by_long_diagnostics_is_still_resume_failed(rt):
    code = ("import sys; sys.stderr.write('Error: cannot resume session\\n' + 'x' * %d + '\\nlast\\n'); "
            "sys.exit(1)" % (procio.STDERR_LIMIT + 1000))
    res, _ = _wait(_proc(code), 10, decoder=rt.decoder())
    assert res["subtype"] == "resume_failed" and res["is_error"] and res["result"].endswith("last")
    assert len(res["result"]) == 2000


def test_the_resume_signal_survives_a_split_between_reads():
    decoder = CODEX.decoder()
    decoder.feed_stderr(b"cannot RES")
    decoder.feed_stderr(b"UME it")
    assert decoder.result("", "tail without the word", 1)["subtype"] == "resume_failed"


def test_streamed_result_equals_the_parsed_one():
    events = (THREAD, MESSAGE, TURN)
    res, timed_out = _wait(_proc(_emit(*events)), 10, decoder=CODEX.decoder())
    assert not timed_out
    assert res == CODEX.parse_result("".join(json.dumps(e) + "\n" for e in events), "", 0)


@pytest.mark.parametrize("rt, events, kept", [
    (CODEX, (THREAD,), {"session_id": "th-1"}),
    (CODEX, (THREAD, TURN), {"session_id": "th-1", "usage": USAGE}),
    (COPILOT, ({"type": "session.start", "data": {"sessionId": "c-1"}},), {"session_id": "c-1"}),
])
def test_a_timeout_keeps_the_session_and_usage_already_seen(rt, events, kept):
    code = _emit(*events) + "; print('ready', file=sys.stderr, flush=True); time.sleep(30)"
    res, timed_out = _wait(_proc(code, popen_ready), 0.25, decoder=rt.decoder())
    assert timed_out and res == {"is_error": True, "subtype": "timeout", "result": "", **kept}


def test_cancelling_the_group_keeps_what_was_seen():
    proc = _proc(_emit(THREAD, TURN) + "; time.sleep(30)")
    live = LiveRuns()
    live.add("k", proc)
    seen = threading.Event()
    threading.Thread(target=lambda: seen.wait(10) and live.stop("k", "abandoned"), daemon=True).start()
    res, timed_out = _wait(proc, 20, decoder=CODEX.decoder(),
                           collect=lambda line: "turn.completed" in line and seen.set())
    assert not timed_out and res["is_error"] and res["session_id"] == "th-1" and res["usage"] == USAGE


def test_a_child_holding_the_pipe_cannot_outlast_the_timeout(monkeypatch):
    monkeypatch.setattr(procio, "DRAIN_GRACE", 0.2)
    code = ("import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'], start_new_session=True)\n"
            "print('out', flush=True)")
    t0 = time.monotonic()
    out, _, timed_out = _drain(_proc(code), timeout=1.0)
    assert timed_out and out == "out\n" and time.monotonic() - t0 < 6


def test_malformed_events_are_skipped():
    decoder = CODEX.decoder()
    for line in ("not json", "{broken", "[1]", '{"type": "item.completed", "item": "text"}', json.dumps(THREAD)):
        decoder.feed(line)
    assert decoder.events == 1 and decoder.observed() == {"session_id": "th-1"}


def test_capture_capabilities_are_separate_and_only_claude_has_them():
    names = ("wraps_capture", "transcript_progress", "recovers_usage")
    assert all(getattr(runtime_for(None), n) for n in names) and runtime_for(None).decoder() is None
    for model in ("codex", "copilot"):
        rt = runtime_for(model)
        assert not any(getattr(rt, n) for n in names) and rt.decoder() is not rt.decoder()
