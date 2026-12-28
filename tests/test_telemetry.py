"""Run telemetry: the warnings' thresholds, the audit, and what a run records."""
import json
import sys

import pytest

from blast.agents import proxycost, runner as agent_runner
from blast.agents.runs import runs_summary
from blast.bus import LocalBus
from blast.core import telemetry
from blast.core.runs import pair_runs
from test_runs import _item_task, _spec, _state, engine, project_root  # noqa: F401  (fixtures)
from blast.agents.runner import RunAssignment
from fakes import TEST_PROJECT


def _run(n, item="work", resumed=False, handoff=False, sid="s", start=0.0, end=None, cost=0.5, **data):
    work = {"kind": "item", **({"handoff": ["work/review"]} if handoff else {})}
    out = [{"action": "AGENT_STARTED", "id": f"t1#{n}", "item": item, "role": "implementer", "resumed": resumed,
            "session_id": sid, "timestamp": start, "work": work}]
    if end is not None:
        out.append({"action": "AGENT_FINISHED", "id": f"t1#{n}f", "started": f"t1#{n}", "session_id": sid,
                    "timestamp": end, "outcome": "ok", "cost_usd": cost, "data": data})
    return out


def _reads(reads, chars):
    return {"context": {"refs_listed": 0, "refs_read": [{"path": "refs/t1/a.diff", "reads": reads, "chars": chars}]}}


@pytest.mark.parametrize(("tag", "resumed", "hit", "miss"), [
    ("cold_reload", True, {"first_call_in": telemetry.COLD_RELOAD_TOKENS},
     {"first_call_in": telemetry.COLD_RELOAD_TOKENS - 1}),
    ("session_snowball", False, {"last_ctx_tokens": telemetry.SNOWBALL_CTX_TOKENS},
     {"last_ctx_tokens": telemetry.SNOWBALL_CTX_TOKENS - 1}),
    ("ref_storm", False, _reads(telemetry.REF_STORM_READS, 10), _reads(telemetry.REF_STORM_READS - 1, 10)),
    ("dup_large_ref", False, _reads(2, telemetry.LARGE_REF_CHARS), _reads(1, telemetry.LARGE_REF_CHARS)),
    ("dup_large_ref", False, _reads(2, telemetry.LARGE_REF_CHARS), _reads(2, telemetry.LARGE_REF_CHARS - 1)),
])
def test_each_warning_fires_at_its_threshold_and_not_below(tag, resumed, hit, miss):
    started = _run(1, resumed=resumed)[0]
    assert telemetry.run_warnings(hit, started) == [tag]
    assert telemetry.run_warnings(miss, started) == []
    assert telemetry.run_warnings({}, started) == []


def test_a_fresh_runs_large_first_call_is_not_a_cold_reload():
    started = _run(1, resumed=False)[0]
    assert telemetry.run_warnings({"first_call_in": 10**6}, started) == []


def test_high_rework_counts_the_items_handoff_runs():
    entries = _run(1, end=1) + _run(2, handoff=True, end=2) + _run(3, item="other", handoff=True, end=3)
    once = telemetry.handoff_rounds(entries, entries[2])
    assert once == 1 and telemetry.run_warnings({}, entries[2], once) == []
    entries += _run(4, handoff=True, start=4.0, end=5)
    assert telemetry.handoff_rounds(entries, entries[-2]) == 2
    assert telemetry.run_warnings({}, entries[-2], 2) == ["high_rework"]
    health = telemetry.run_health(entries)
    assert [health[f"t1#{n}"]["warnings"] for n in (2, 3, 4)] == [[], [], ["high_rework"]]
    assert health["t1#4"]["gap_s"] == 1.0  # the session's previous run ended at 3


def test_gap_is_since_the_same_sessions_previous_run():
    entries = _run(1, sid="a", end=10.0) + _run(2, sid="b", end=50.0) + _run(3, sid="a", start=70.0)
    assert telemetry.gap_seconds(entries, entries[-1]) == 60.0
    assert telemetry.gap_seconds(entries, entries[0]) is None


def test_audit_splits_cost_and_degrades_without_telemetry():
    entries = (_run(1, end=1, cost=1.0, **_reads(2, 30_000))
               + _run(2, resumed=True, end=2, cost=0.25)
               + _run(3, resumed=True, end=3, cost=2.0, first_call_in=90_000, first_call_cr=0, last_ctx_tokens=5,
                      prompt_sections={"materials": 10})
               + _run(4, item="x", end=4, cost=None) + _run(5, item="y"))
    got = telemetry.audit(entries)
    assert {k: v["cost_usd"] for k, v in got["attribution"].items()} == {
        "first": 1.0, "rework": 0.25, "cold_reload": 2.0}
    assert (got["cost_usd"], got["finished_runs"], got["running_runs"], got["unpriced_runs"]) == (3.25, 4, 1, 1)
    assert got["warnings"] == {"cold_reload": 1, "dup_large_ref": 1}
    assert got["hotspots"] == [{"path": "refs/t1/a.diff", "reads": 2, "runs": 1, "chars": 30_000,
                                "total_chars": 60_000}]
    assert got["missing"] == {"first_call_in": 3, "last_ctx_tokens": 3, "prompt_sections": 3, "refs_read": 3}
    assert "first_call_in" not in got["runs"][0]


def test_prompt_sections_are_the_top_level_blocks():
    prompt = '<assignment task="t1">\ngo\n</assignment>\n\n<materials>\n<inner>\nx\n</inner>\n</materials>'
    got = telemetry.prompt_sections(prompt)
    assert set(got) == {"assignment", "materials", "other"} and sum(got.values()) == len(prompt)
    assert telemetry.prompt_sections("") == {}


def test_proxy_reports_the_main_models_first_call(tmp_path):
    bus = LocalBus(tmp_path)
    for model, fresh, write, read in [("claude-haiku-5-5", 5, 0, 0), ("claude-opus-5-5", 10, 500, 1000),
                                      ("claude-opus-5-5", 20, 0, 2000)]:
        bus.publish(proxycost.CHANNEL, "exchange.captured", {"session_id": "s", "model": model, "usage": {
            "input_tokens": fresh, "cache_creation_input_tokens": write, "cache_read_input_tokens": read,
            "output_tokens": 7}})
    rec = proxycost.recover(tmp_path, "s", 0)
    assert (rec["first_call_in"], rec["first_call_cr"]) == (510, 1000)
    fields = proxycost.recovered_fields(rec)
    assert (fields["first_call_in"], fields["first_call_cr"]) == (510, 1000)


def _execute(tmp_path, engine, project_root, tid):
    script = "print('{\"usage\": {\"input_tokens\": 5}, \"total_cost_usd\": 0.1}')"
    spec = _spec(script)
    command = spec.command
    spec.command = lambda ctx: [*command(ctx), "-p", "<materials>\nabc\n</materials>"]
    out = agent_runner.run(tmp_path, TEST_PROJECT,
                           RunAssignment(task=tid, cwd=str(project_root), work={"kind": "x"}, item="work"), spec)
    assert out["outcome"] == "ok", out
    return _state(engine, tid)["entries"]


def test_a_run_records_its_measurements_and_health(tmp_path, engine, project_root, monkeypatch):
    tid = _item_task(engine)
    monkeypatch.setattr(agent_runner.proxycost, "recover", lambda *a, **k: {
        "usage": {"in": 1}, "models": {}, "calls": 1, "cost_usd": None,
        "last_ctx_tokens": telemetry.SNOWBALL_CTX_TOKENS, "first_call_in": 7, "first_call_cr": 0})
    entries = _execute(tmp_path, engine, project_root, tid)
    data = entries[-1]["data"]
    assert (data["first_call_in"], data["first_call_cr"]) == (7, 0)
    assert data["prompt_sections"] == {"materials": len("<materials>\nabc\n</materials>")}
    assert data["warnings"] == ["session_snowball"] and "gap_s" not in data
    row = runs_summary(entries)[0]
    assert row["health"]["category"] == "first" and row["health"]["warnings"] == ["session_snowball"]
    second = _execute(tmp_path, engine, project_root, tid)  # warm start: the same session
    run = pair_runs(second)[-1]
    assert run["started"]["resumed"] and run["finished"]["data"]["gap_s"] >= 0


def test_a_run_without_capture_leaves_the_first_call_out(tmp_path, engine, project_root, monkeypatch):
    tid = _item_task(engine)
    monkeypatch.setattr(agent_runner.proxycost, "recover", lambda *a, **k: None)
    data = _execute(tmp_path, engine, project_root, tid)[-1]["data"]
    assert not {"first_call_in", "first_call_cr", "last_ctx_tokens", "warnings"} & set(data)


@pytest.mark.parametrize(("usage", "expected"), [
    ({"input_tokens": 9, "output_tokens": 1}, {"first_call_in": 9}),
    ({"cache_read_input_tokens": 9, "output_tokens": 1}, {"first_call_cr": 9}),
    ({"input_tokens": 9, "cache_read_input_tokens": None}, {"first_call_in": 9}),
    ({"input_tokens": 0, "cache_read_input_tokens": 9}, {"first_call_in": 0, "first_call_cr": 9}),
    ({"input_tokens": 9, "cache_read_input_tokens": 0}, {"first_call_in": 9, "first_call_cr": 0}),
])
def test_a_partly_captured_first_call_leaves_the_missing_count_out(tmp_path, usage, expected):
    LocalBus(tmp_path).publish(proxycost.CHANNEL, "exchange.captured",
                               {"session_id": "s", "model": "claude-opus-5-5", "usage": usage})
    rec = proxycost.recover(tmp_path, "s", 0)
    for fields in (rec, proxycost.recovered_fields(rec)):
        assert {k: v for k, v in fields.items() if k.startswith("first_call_")} == expected


@pytest.mark.parametrize(("tokens", "tagged"), [(100000, True), (99999, False)], ids=["at-100k", "below-100k"])
def test_session_snowball_fires_at_100k_context(tokens, tagged):
    started = _run(1, resumed=True)[0]
    assert telemetry.run_warnings({"last_ctx_tokens": tokens}, started) == (["session_snowball"] if tagged else [])


@pytest.mark.parametrize(("threshold", "tagged"), [(50000, True), (50001, False)], ids=["at", "below"])
def test_session_snowball_follows_the_configured_threshold(tmp_path, engine, project_root, monkeypatch,
                                                           threshold, tagged):
    (tmp_path / "settings.json").write_text(json.dumps({"session": {"compact_ctx_tokens": threshold}}))
    monkeypatch.setattr(agent_runner.proxycost, "recover", lambda *a, **k: {
        "usage": {"in": 1}, "models": {}, "calls": 1, "cost_usd": None, "last_ctx_tokens": 50000})
    tid = _item_task(engine)
    entries = _execute(tmp_path, engine, project_root, tid)
    assert entries[-1]["data"].get("warnings", []) == (["session_snowball"] if tagged else [])
