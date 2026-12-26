"""Graceful scheduler stop: a grace window lets in-flight runs finish before SIGKILL.

Public behaviour only: ``Scheduler.stop(grace=...)``, the outcomes recorded on the task, the server's
``BLAST_STOP_GRACE`` wiring, and the launchd plist that runs the server under watchfiles.
"""
import plistlib
import sys
import time
from pathlib import Path

import pytest

from blast.agents import EXPLORER
from blast.agents.runner import RoleSpec
from blast.dashboard import replay_blackboard
from blast.setup.projects import load_project
from blast.harness.scheduler import Scheduler
from test_scheduler import HANG, _actions, _eng, _item_task, _wait, home  # noqa: F401  (fixture re-export)

REPO = Path(__file__).resolve().parent.parent
PLIST = REPO / "scripts" / "com.blast.server.plist"


# A fake Claude run: one JSON result object on stdout, like the real runtime's output.
OK_RUN = ('import json, time; time.sleep(1); '
          'print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done", "session_id": "s1"}))')
FAIL_RUN = ('import json, sys, time; time.sleep(1); '
            'print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "x", "session_id": "s1"})); '
            'sys.exit(3)')


def _spec(code, **kw):
    kw.setdefault("timeout", 60)
    return RoleSpec(name=EXPLORER, author="claude-explorer", command=lambda ctx: [sys.executable, "-c", code], **kw)


def _outcomes(home):
    return [r["outcome"] for r in replay_blackboard(load_project(home, "alpha"))["tasks"][0]["runs"]]


def _active(home):
    return replay_blackboard(load_project(home, "alpha"))["tasks"][0]["active_run"]


def test_run_that_exits_cleanly_inside_the_grace_window_records_ok(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t14", title="A1")
    d = Scheduler(home).subscribe(_spec(OK_RUN))
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop(grace=20.0)
    elapsed = time.time() - t0
    assert elapsed < 10, "stop() must return once the run has finished, not sleep out the grace window"
    assert _outcomes(home) == ["ok"] and _active(home) is None


def test_run_that_exits_nonzero_inside_the_grace_window_records_error_not_abandoned(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t14", title="A1")
    d = Scheduler(home).subscribe(_spec(FAIL_RUN))
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    d.stop(grace=20.0)
    outcomes = _outcomes(home)
    assert outcomes == ["error"], f"a run that finished on its own during grace must keep its real result: {outcomes}"
    assert _active(home) is None


def test_run_still_going_when_the_grace_window_expires_is_killed_and_recorded_abandoned(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t14", title="A1")
    d = Scheduler(home).subscribe(_spec(HANG))
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop(grace=1.5, timeout=5.0)
    elapsed = time.time() - t0
    assert elapsed >= 1.4, "the kill must wait for the grace window to expire"
    assert elapsed < 1.5 + 5.0 + 5.0, "stop() must be bounded by grace + timeout (plus a small margin)"
    assert _outcomes(home) == ["abandoned"] and _active(home) is None
    assert [s["item"] for s in _actions(eng, "t14", "AGENT_STARTED")] == ["a"]


def test_stop_with_grace_and_no_live_run_returns_at_once(home):
    _eng(home, "alpha")
    d = Scheduler(home).subscribe(_spec(HANG))
    t0 = time.time()
    d.stop(grace=30.0)
    assert time.time() - t0 < 5, "with nothing live, stop(grace=...) must not sleep out the grace window"


def test_no_new_run_starts_once_stop_is_requested_even_during_grace(home):
    eng = _eng(home, "alpha")
    # Two items, one run slot: "b" can only start after "a" finishes, which happens inside the grace window.
    _item_task(eng, "t14", "a", "b")
    d = Scheduler(home).subscribe(_spec(OK_RUN))
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    d.stop(grace=10.0)
    started = [s["item"] for s in _actions(eng, "t14", "AGENT_STARTED")]
    assert started == ["a"], f"no run may start after stop() was requested: {started}"
    assert _outcomes(home) == ["ok"]


def test_stop_without_a_grace_argument_still_kills_at_once(home):
    eng = _eng(home, "alpha")
    _item_task(eng, "t14", title="A1")
    d = Scheduler(home).subscribe(_spec(HANG))
    d.scan()
    assert _wait(lambda: len(d.live) == 1)
    t0 = time.time()
    d.stop()
    assert time.time() - t0 < 10
    assert _outcomes(home) == ["abandoned"] and _active(home) is None


# --- server wiring: BLAST_STOP_GRACE -> Scheduler.stop(grace=...) -------------------------------------

def _run_server_main(tmp_path, monkeypatch, env_value):
    """Run blast.server.main just long enough to reach its shutdown path; return the grace it passed."""
    import blast.server as server_mod
    from blast.harness.scheduler import Scheduler as Sched

    (tmp_path / "home").mkdir()
    stops = []
    monkeypatch.setattr(Sched, "start", lambda self: self)
    monkeypatch.setattr(Sched, "stop", lambda self, *a, **kw: stops.append((a, kw)))
    monkeypatch.setattr(server_mod, "agent_specs", lambda *a, **kw: [_spec(HANG)])

    class FakeServer:
        def __init__(self, home):
            self.home = home
            self.url = "http://127.0.0.1:0"
            self.server_address = ("127.0.0.1", 0)
            self.pinned = None
            self.scheduler = None
            self.pipeline = None
            self.next_engine = None
            self.buddy = server_mod.buddy.BuddyRunner(home)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def make(embedder, host, port, home):
        return FakeServer(home)

    monkeypatch.setattr(server_mod, "make_server", make)
    if env_value is None:
        monkeypatch.delenv("BLAST_STOP_GRACE", raising=False)
    else:
        monkeypatch.setenv("BLAST_STOP_GRACE", env_value)
    server_mod.main(["--home", str(tmp_path / "home"), "--no-embed", "--no-next-guess", "--port", "0"])
    assert len(stops) == 1, "shutdown must stop the scheduler exactly once"
    return stops[0]


def _grace_of(call):
    args, kwargs = call
    if "grace" in kwargs:
        return kwargs["grace"]
    return args[1] if len(args) > 1 else None


@pytest.mark.parametrize("env_value, expected", [
    ("90", 90.0),
    ("0", 0.0),
    (None, 0.0),
    ("", 0.0),
    ("soon", 0.0),
])
def test_server_passes_stop_grace_from_the_environment(tmp_path, monkeypatch, env_value, expected):
    call = _run_server_main(tmp_path, monkeypatch, env_value)
    assert _grace_of(call) == pytest.approx(expected)


# --- launchd plist: the server gets a grace window and watchfiles waits longer than it ------------------

def test_plist_sets_stop_grace_to_90_and_watchfiles_waits_longer_than_the_grace():
    plist = plistlib.loads(PLIST.read_bytes())
    assert plist["EnvironmentVariables"]["BLAST_STOP_GRACE"] == "90"
    argv = plist["ProgramArguments"]
    assert "--sigint-timeout" in argv, "watchfiles must wait for the server's graceful stop before SIGKILL"
    assert int(argv[argv.index("--sigint-timeout") + 1]) > 90
