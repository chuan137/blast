"""The reviewer role on blast.agents: due policy, claude command, Stop hook, packaged plugin."""
import io
import json
from pathlib import Path

import pytest

from blast.agents.policy import REVIEWER, REVIEWER_AUTHOR, reviewer_due
from blast.agents.runner import RunContext
from blast.reviewer import PLUGIN_DIR, build_command, reviewer_env, reviewer_spec
from blast.reviewer.hook import hook_stop
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _topic(engine, budget=4):
    engine.declare_topic("t_1", "Cache policy", target="pick one", budget_max_turns=budget)
    return "t_1"


_n = iter(range(10**6))


def _author_turn(engine, tid, verdict="CONTINUE", action="PROPOSE"):
    # distinct text each turn, or the stagnation guard forces STOP
    eid = engine.record_turn(tid, action, f"LRU variant {next(_n)} fits in {next(_n)} MB", author="architect")
    engine.decide_turn(tid, verdict, "check it", author="architect")
    return eid


def state(engine, tid):
    return engine.get_blackboard_state(tid)


def test_spike_is_reviewable(engine):
    tid = _topic(engine)
    eid = _author_turn(engine, tid, action="SPIKE_RESULT")
    assert reviewer_due(state(engine, tid))["entry_id"] == eid


def test_not_due_while_awaiting_decider_or_after_stop(engine):
    tid = _topic(engine)
    engine.record_turn(tid, "PROPOSE", "idea", author="architect")
    assert reviewer_due(state(engine, tid)) is None  # turn not finished
    engine.decide_turn(tid, "STOP", "done", author="architect")
    assert reviewer_due(state(engine, tid)) is None  # halted


def test_not_due_after_own_critique_or_without_budget(engine):
    tid = _topic(engine, budget=2)
    eid = _author_turn(engine, tid)
    engine.record_turn(tid, "CRITIQUE", "LRU holds", idea_id=eid, critique_type="ENDORSEMENT", author=REVIEWER_AUTHOR)
    engine.decide_turn(tid, "CONTINUE", "author next", author=REVIEWER_AUTHOR)
    assert reviewer_due(state(engine, tid)) is None  # reviewer's own turn
    engine.declare_topic("t_2", "x", budget_max_turns=1)
    engine.record_turn("t_2", "PROPOSE", "idea", author="architect")
    engine.decide_turn("t_2", "CONTINUE", "more", author="architect")
    assert reviewer_due(state(engine, "t_2")) is None  # budget used up


def _ctx(tmp_path, kind="review", resume=False):
    entry = {"action": "PROPOSE", "entry_id": "b_1", "turn": 1}
    return RunContext(home=tmp_path, project=TEST_PROJECT, topic="t_1", role=REVIEWER, author=REVIEWER_AUTHOR,
                      cwd=str(tmp_path), work={"kind": kind, "entry": entry}, session_id="sid-1", resume=resume)


def test_command_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    ctx = _ctx(tmp_path)
    cmd = build_command(ctx, PLUGIN_DIR, model="sonnet")
    assert cmd[:2] == ["claude", "-p"] and "b_1" in cmd[2]
    assert cmd[cmd.index("--session-id") + 1] == "sid-1" and "--resume" not in cmd
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    resumed = build_command(_ctx(tmp_path, resume=True), PLUGIN_DIR)
    assert resumed[resumed.index("--resume") + 1] == "sid-1"
    assert "Finish your open reviewer turn" in build_command(_ctx(tmp_path, kind="finish"), PLUGIN_DIR)[2]

    env = reviewer_env(ctx)
    assert env["BLAST_PROJECT"] == TEST_PROJECT and env["BLAST_TOPIC"] == "t_1"
    assert env["BLAST_AUTHOR"] == REVIEWER_AUTHOR and "CLAUDECODE" not in env

    spec = reviewer_spec(plugin=Path("rel/plugin"))
    assert spec.name == REVIEWER and spec.author == REVIEWER_AUTHOR
    assert Path(spec.command(ctx)[spec.command(ctx).index("--plugin-dir") + 1]).is_absolute()


def _hook(tmp_path, tid, **data):
    env = {"BLAST_TOPIC": tid, "BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT,
           "BLAST_AUTHOR": REVIEWER_AUTHOR}
    return hook_stop(io.StringIO(json.dumps(data)), env)


def test_hook_blocks_until_reviewed(engine, tmp_path):
    tid = _topic(engine)
    eid = _author_turn(engine, tid)
    out = json.loads(_hook(tmp_path, tid))
    assert out["decision"] == "block" and eid in out["reason"]
    assert _hook(tmp_path, tid, stop_hook_active=True) is None  # blocks once, never loops

    engine.record_turn(tid, "CRITIQUE", "holds", idea_id=eid, critique_type="ENDORSEMENT", author=REVIEWER_AUTHOR)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"tool_result": state(engine, tid)["entries"][-1]["entry_id"]}))
    out = json.loads(_hook(tmp_path, tid, transcript_path=str(transcript)))
    assert "no decider check" in out["reason"]  # critique recorded, decider owed

    engine.decide_turn(tid, "CONTINUE", "author next", author=REVIEWER_AUTHOR)
    assert _hook(tmp_path, tid, transcript_path=str(transcript)) is None


def test_hook_is_silent_outside_reviewer_sessions(tmp_path):
    assert hook_stop(io.StringIO("{}"), {}) is None
    assert hook_stop(io.StringIO("not json"), {"BLAST_TOPIC": "t_x", "BLAST_HOME": str(tmp_path)}) is None


def test_plugin_ships_in_the_package():
    manifest = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == "blast-reviewer"
    hooks = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text())
    assert "blast.reviewer hook-stop" in hooks["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert (PLUGIN_DIR / "skills" / "review-turn" / "SKILL.md").exists()
