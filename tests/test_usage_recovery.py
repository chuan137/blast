"""Usage records from native collection and the proxy: counted once, recovered for unfinished runs."""
import json
import time

import pytest

from blast.agents import EXPLORER, proxycost, usage
from blast.agents.runner import _thread_grew
from blast.agents.runs import reconcile_runs
from blast.bus import LocalBus
from blast.core.common import AGENT_FINISHED
from blast.core.items import Item, RoleTraits
from blast.extract.native import ClaudeStream, ClaudeTranscript, CodexStream, Identity
from fakes import FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731
MODEL = "claude-sonnet-5-5"


def message(mid, out, *, stop="end_turn", cache_read=1000):
    return {"type": "assistant", "uuid": f"u-{mid}-{out}", "session_id": "s-1", "sessionId": "s-1",
            "timestamp": "2026-01-02T03:04:05Z",
            "message": {"id": mid, "model": MODEL, "stop_reason": stop, "content": [],
                        "usage": {"input_tokens": 10, "output_tokens": out, "cache_read_input_tokens": cache_read,
                                  "cache_creation_input_tokens": 0}}}


def claude(events, at, cls=ClaudeStream):
    adapter = cls(Identity(run_id="r1"), clock=lambda: at)
    for event in events:
        adapter.feed(json.dumps(event))
    return adapter.usage()


def codex(home, run_id, at, *totals, project="", **kw):
    adapter = CodexStream(Identity(run_id=run_id, project=project, agent="codex"), clock=lambda: at, **kw)
    adapter.feed(json.dumps({"type": "thread.started", "thread_id": "th-1"}))
    for total_in, cached, out in totals:
        adapter.feed(json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": total_in, "cached_input_tokens": cached, "output_tokens": out}}))
    usage.publish(LocalBus(home), adapter.usage())


def exchange(home, mid=None, out=5, cache_read=1000):
    data = {"session_id": "s-1", "model": MODEL, "usage": {"input_tokens": 10, "output_tokens": out,
                                                          "cache_read_input_tokens": cache_read}}
    LocalBus(home).publish("extract", "exchange.captured", {**data, **({"message_id": mid} if mid else {})})


def test_repeated_and_partial_observations_count_once(tmp_path):
    bus, now = LocalBus(tmp_path), time.time()
    usage.publish(bus, claude([message("m1", 1, stop=None)], now))  # flushed at an interruption
    usage.publish(bus, claude([message("m1", 40)], now + 5))
    usage.publish(bus, claude([message("m1", 40)], now + 9))  # replay
    exchange(tmp_path, "m1", out=40)
    rec = proxycost.recover(tmp_path, "s-1", now - 1, now + 60)
    assert rec["usage"] == {"in": 10, "cache_write": 0, "cache_read": 1000, "out": 40}
    assert (rec["calls"], rec["source"]) == (1, "proxy+native")
    assert "usage_estimated" not in rec and "usage_missing" not in rec
    assert proxycost.recover(tmp_path, "s-1", now + 2) is None  # a replay does not move it into a later run


def test_transcript_usage_keeps_the_time_it_happened(tmp_path):
    usage.publish(LocalBus(tmp_path), claude([message("m1", 4)], time.time(), ClaudeTranscript))
    assert proxycost.recover(tmp_path, "s-1", time.time() - 60) is None
    assert proxycost.recover(tmp_path, "s-1", 0.0)["usage"]["out"] == 4


def test_proxy_calls_without_an_id_are_not_added_to_native_ones(tmp_path):
    exchange(tmp_path)
    exchange(tmp_path)
    old = proxycost.recover(tmp_path, "s-1", 0.0)  # history: two calls, summed as before
    assert (old["calls"], old["usage"]["out"], old["source"]) == (2, 10, "proxy")
    usage.publish(LocalBus(tmp_path), claude([message("m1", 5)], time.time()))
    mixed = proxycost.recover(tmp_path, "s-1", 0.0)  # may be the same reply: the fuller side only
    assert mixed["usage"]["out"] == 10 and mixed["usage_estimated"]
    usage.publish(LocalBus(tmp_path), claude([message("m2", 5), message("m3", 5)], time.time()))
    assert proxycost.recover(tmp_path, "s-1", 0.0)["usage"]["out"] == 15


def test_independent_records_survive_the_fallback(tmp_path):
    exchange(tmp_path, out=100)  # an old proxy call that may be m1
    LocalBus(tmp_path).publish("extract", "exchange.captured", {  # another model: cannot be m1
        "session_id": "s-1", "model": "claude-opus-5-5", "usage": {"output_tokens": 7}})
    exchange(tmp_path, "p-1", out=3)  # seen by the proxy under its own id
    usage.publish(LocalBus(tmp_path), claude([message("m1", 5)], time.time()))
    rec = proxycost.recover(tmp_path, "s-1", 0.0)
    assert (rec["usage"]["out"], rec["calls"], rec["usage_estimated"]) == (110, 3, True)


def test_estimates_and_missing_counts_are_marked(tmp_path):
    record = {"session_id": "s-1", "event_id": "m1", "at": 10.0, "output_tokens": 3, "estimated": True}
    assert usage.publish(LocalBus(tmp_path), [record, {**record, "session_id": ""}]) == 1
    fields = proxycost.recovered_fields(proxycost.recover(tmp_path, "s-1", 0.0))
    assert fields["usage_estimated"] and fields["usage_missing"] == ["in", "cache_read"]
    assert fields["recovered_from"] == "native"


def test_codex_totals_become_per_run_deltas(tmp_path):
    codex(tmp_path, "r1", 100.0, (100, 40, 7))
    assert usage.last_total(tmp_path, "th-1") == {"input_tokens": 100, "cached_input_tokens": 40,
                                                   "output_tokens": 7}
    codex(tmp_path, "r2", 200.0, (150, 60, 10), resumed=True)  # the host had no baseline
    second = proxycost.recover(tmp_path, "th-1", 150.0, model="codex")
    assert second["usage"] == {"in": 30, "cache_write": 0, "cache_read": 20, "out": 3}
    assert second["session_usage"] == {"in": 90, "cache_read": 60, "out": 10}
    assert "usage_estimated" not in second and second["cost_usd"] > 0
    codex(tmp_path, "r3", 300.0, (170, 60, 11), baseline=usage.last_total(tmp_path, "th-1"), resumed=True)
    assert proxycost.recover(tmp_path, "th-1", 250.0)["usage"]["in"] == 20
    assert proxycost.recover(tmp_path, "th-1", 0.0)["usage"] == {"in": 110, "cache_write": 0,
                                                                 "cache_read": 60, "out": 11}


def test_resume_delta_survives_shrinking_uncached_input(tmp_path):
    codex(tmp_path, "r1", 100.0, (100, 40, 7))
    codex(tmp_path, "r2", 200.0, (110, 55, 9), resumed=True)
    assert proxycost.recover(tmp_path, "th-1", 150.0)["usage"] == {
        "in": 0, "cache_write": 0, "cache_read": 15, "out": 2}
    assert _thread_grew({"in": 60, "cache_read": 40, "out": 7}, {"in": 55, "cache_read": 55, "out": 9})
    assert not _thread_grew({"in": 60, "cache_read": 40, "out": 7}, {"in": 20, "cache_read": 0, "out": 1})


@pytest.mark.parametrize("model", ["claude", "codex"])
def test_live_and_orphaned_runs_recover_native_usage(tmp_path, model):
    engine = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    engine.declare_task("t1", title="T", auto=True)
    engine.add_items("t1", [Item("work", "Work", EXPLORER)], roles={EXPLORER: RoleTraits()}, author="human")
    sid = "s-1" if model == "claude" else "uuid-at-start"  # Codex names its thread only later
    started = engine.start_run("t1", EXPLORER, lambda t, tasks: {"pid": 999999, "session_id": sid,
                                                                 "model": model},
                               timeout=60, item="work")
    at = started["timestamp"] + 1
    if model == "claude":
        usage.publish(LocalBus(tmp_path), claude([message("m1", 1000)], at))
    else:
        codex(tmp_path, started["id"], at, (500, 100, 50), project=engine.project_id)
        codex(tmp_path, started["id"], at, (900, 0, 90), project="other")  # the same run id elsewhere
    run = {"started": started["id"], "session_id": sid, "started_at": started["timestamp"], "model": model}
    lv = proxycost.live(tmp_path, run, now=at + 1, project=engine.project_id)
    spent = {"in": 10, "cache_write": 0, "cache_read": 1000, "out": 1000} if model == "claude" else {
        "in": 400, "cache_write": 0, "cache_read": 100, "out": 50}
    assert lv["calls"] == 1 and lv["usage"] == spent and lv["cost_usd"] > 0
    if model == "codex":  # looked up by the thread id too, the other project's tokens stay out
        by_thread = proxycost.recover(tmp_path, "th-1", 0.0, project=engine.project_id, run_id=started["id"])
        assert by_thread["usage"] == spent
    assert reconcile_runs(engine, "t1", alive=DEAD, now=at + 5) == 1
    fin = next(e for e in engine.get_blackboard_state("t1")["entries"] if e.get("action") == AGENT_FINISHED)
    assert fin["cost_usd"] == pytest.approx(lv["cost_usd"]) and fin["data"]["recovered_from"] == "native"
    assert fin["data"]["usage"] == spent
    if model == "codex":  # the next resume continues this thread and subtracts this total
        assert fin["session_id"] == "th-1"
        assert fin["data"]["session_usage"] == {"in": 400, "cache_read": 100, "out": 50}
