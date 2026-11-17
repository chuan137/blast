"""Cost recovery from the capture proxy for runs that never printed a result."""
import json
import time

import pytest

from blast.agents import EXPLORER
from blast.agents.proxycost import recover
from blast.agents.runs import reconcile_runs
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
