"""Cost recovery from the capture proxy for runs that never printed a result."""
import json
import time

import pytest

from blast.agents import EXPLORER, proxycost
from blast.agents.proxycost import recover
from blast.agents.runs import reconcile_runs
from blast.bus import LocalBus
from blast.core.common import AGENT_FINISHED
from blast.core.items import Item, RoleTraits
from fakes import FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731


def _exchange(home, session, ts, model="claude-sonnet-5-5", **usage):
    bus = home / "bus"
    bus.mkdir(exist_ok=True)
    u = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
         "output_tokens": 0, **usage}
    rec = {"type": "exchange.captured", "source": "extractor", "ts": ts,
           "data": {"session_id": session, "model": model, "usage": u}}
    with open(bus / "extract.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def test_recover_sums_one_session_inside_the_window(tmp_path):
    _exchange(tmp_path, "s-1", 99.0, output_tokens=1000)  # before the run
    _exchange(tmp_path, "s-1", 101.0, cache_read_input_tokens=1_000_000, output_tokens=2000)
    _exchange(tmp_path, "s-1", 102.0, cache_creation_input_tokens=10_000, output_tokens=500)
    _exchange(tmp_path, "s-2", 101.5, output_tokens=7000)  # another session
    _exchange(tmp_path, "s-1", 300.0, output_tokens=9999)  # a later resume
    rec = recover(tmp_path, "s-1", 100.0, 200.0)
    assert rec["usage"] == {"in": 0, "cache_write": 10_000, "cache_read": 1_000_000, "out": 2500}
    assert rec["calls"] == 2
    # 0.208 + 0.026 + 0.026 USD at the default sonnet rates
    assert rec["cost_usd"] == pytest.approx(0.208 + 10_000 * 2.6e-6 + 2500 * 10.4e-6)
    assert list(rec["models"]) == ["claude-sonnet-5-5"]


def test_recover_returns_none_without_calls_or_channel(tmp_path):
    assert recover(tmp_path, "s-1", 0.0) is None  # no bus at all
    assert recover(tmp_path, None, 0.0) is None
    _exchange(tmp_path, "s-1", 10.0)  # a call with no tokens
    assert recover(tmp_path, "s-1", 0.0) is None


def test_unknown_model_keeps_tokens_but_not_a_cost(tmp_path):
    _exchange(tmp_path, "s-1", 10.0, model="claude-mystery-9", output_tokens=100)
    rec = recover(tmp_path, "s-1", 0.0)
    assert rec["usage"]["out"] == 100 and rec["cost_usd"] is None and rec["models"] == {}


def test_prices_file_overrides_defaults(tmp_path):
    (tmp_path / "prices.json").write_text(json.dumps({"claude-sonnet-5-5": {"out": 100.0}}))
    _exchange(tmp_path, "s-1", 10.0, output_tokens=1_000_000)
    assert recover(tmp_path, "s-1", 0.0)["cost_usd"] == pytest.approx(100.0)


def test_reconcile_gives_an_orphaned_run_its_recovered_cost(tmp_path):
    engine = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    engine.declare_task("t1", title="T", auto=True)
    engine.add_items("t1", [Item("work", "Work", EXPLORER)], roles={EXPLORER: RoleTraits()}, author="human")
    started = engine.start_run("t1", EXPLORER, lambda t, tasks: {"pid": 999999, "session_id": "s-1"},
                               timeout=60, item="work")
    _exchange(tmp_path, "s-1", started["timestamp"] + 1, cache_read_input_tokens=500_000, output_tokens=1000)
    assert reconcile_runs(engine, "t1", alive=DEAD, now=time.time() + 5) == 1
    entries = engine.get_blackboard_state("t1")["entries"]
    fin = next(e for e in entries if e.get("action") == AGENT_FINISHED)
    assert fin["outcome"] == "abandoned" and fin["data"]["subtype"] == "orphaned_run"
    assert fin["cost_usd"] == pytest.approx(500_000 * 0.208e-6 + 1000 * 10.4e-6)
    assert fin["data"]["cost_estimated"] is True and fin["data"]["recovered_from"] == "proxy"
    assert fin["data"]["usage"]["cache_read"] == 500_000


def test_fuller_usage_takes_the_proxy_when_the_result_undercounts(tmp_path):
    _exchange(tmp_path, "s-1", 10.0, cache_read_input_tokens=379_061, output_tokens=5083)
    rec = recover(tmp_path, "s-1", 0.0)
    from blast.agents.proxycost import fuller_usage
    short = {"in": 4, "cache_write": 0, "cache_read": 42_502, "out": 66}
    assert fuller_usage(short, rec) == rec["usage"]
    assert fuller_usage(rec["usage"], rec) is None  # equal: keep Claude's
    assert fuller_usage(short, None) is None


def test_live_spend_of_a_running_run(tmp_path):
    from blast.agents.proxycost import live
    _exchange(tmp_path, "s-1", 101.0, output_tokens=1000)
    _exchange(tmp_path, "s-1", 50.0, output_tokens=1000)  # before it started
    lv = live(tmp_path, {"session_id": "s-1", "started_at": 100.0})
    assert lv["calls"] == 1 and lv["usage"]["out"] == 1000 and lv["cost_usd"] == pytest.approx(0.0104)
    assert live(tmp_path, {"session_id": "s-1", "started_at": None}) is None


def test_backfill_handles_null_timestamp_and_zero_cost(tmp_path):
    import subprocess, sys
    _exchange(tmp_path, "s-1", 101.0, output_tokens=1000)
    pdir = tmp_path / "projects" / "blast" / "tasks" / "t1"
    pdir.mkdir(parents=True)
    recs = [
        {"id": "a1", "action": "AGENT_STARTED", "task": "t", "session_id": "s-1", "timestamp": 100.0},
        {"id": "f1", "action": "AGENT_FINISHED", "task": "t", "started": "a1", "outcome": "abandoned",
         "cost_usd": None, "timestamp": None},
        {"id": "a2", "action": "AGENT_STARTED", "task": "t", "session_id": "s-1", "timestamp": 100.0},
        {"id": "f2", "action": "AGENT_FINISHED", "task": "t", "started": "a2", "outcome": "abandoned",
         "cost_usd": 0.0, "timestamp": 200.0},
    ]
    (pdir / "board.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    out = subprocess.run([sys.executable, "scripts/backfill_run_cost.py", "--home", str(tmp_path), "--apply"],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    lines = [json.loads(x) for x in (pdir / "board.jsonl").read_text().splitlines()]
    assert lines[1]["cost_usd"] is not None and lines[3]["cost_usd"] == 0.0


def test_last_ctx_tokens_is_the_latest_call_of_the_main_model(tmp_path):
    bus = LocalBus(tmp_path)
    for model, fresh, read in [("claude-opus-5-5", 10, 1000), ("claude-opus-5-5", 20, 2000), ("claude-haiku-5-5", 5, 0)]:
        bus.publish(proxycost.CHANNEL, "exchange.captured", {"session_id": "s", "model": model, "usage": {
            "input_tokens": fresh, "cache_read_input_tokens": read, "output_tokens": 7}})
    rec = proxycost.recover(tmp_path, "s", 0)
    assert rec["last_ctx_tokens"] == 2020 and proxycost.recovered_fields(rec)["last_ctx_tokens"] == 2020
