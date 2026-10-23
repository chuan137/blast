"""The reviewer role on blast.agents: due policy, isolated claude command, Stop hook."""
import io
import json
import sys

import pytest

from blast.agents.policy import REVIEWER, REVIEWER_AUTHOR, reviewer_due
from blast.agents.runner import RunContext
from blast.reviewer import INSTRUCTIONS, build_command, reviewer_env, reviewer_spec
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
    engine.record_turn(tid, "CRITIQUE", "LRU holds", links=[{"relation": "reviews", "entry_id": eid}],
                       critique_type="ENDORSEMENT", author=REVIEWER_AUTHOR)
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


def test_command_is_isolated_and_carries_instructions_and_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    ctx = _ctx(tmp_path)
    cmd = build_command(ctx, model="sonnet")
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[2] == "Take one reviewer turn on blast topic t_1: review PROPOSE b_1 (turn 1)."
    assert cmd[cmd.index("--session-id") + 1] == "sid-1" and "--resume" not in cmd
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    for flag in ("--strict-mcp-config", "--disable-slash-commands"):
        assert flag in cmd
    assert cmd[cmd.index("--setting-sources") + 1] == "project"
    assert "--plugin-dir" not in cmd and "Skill" not in cmd[cmd.index("--tools") + 1]
    system = cmd[cmd.index("--append-system-prompt") + 1]
    assert REVIEWER_AUTHOR in system and "# Reviewer turn" in system
    hook = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert hook.endswith("-m blast.reviewer hook-stop") and sys.executable in hook

    resumed = build_command(_ctx(tmp_path, resume=True))
    assert resumed[resumed.index("--resume") + 1] == "sid-1"
    assert build_command(_ctx(tmp_path, kind="finish"))[2] == (
        "Finish your open reviewer turn on blast topic t_1: PROPOSE b_1 is on the board "
        "but the turn is not closed. Run the decider (steps 4-5 of the reviewer turn), "
        "and resolve on STOP."
    )

    env = reviewer_env(ctx)
    assert env["BLAST_PROJECT"] == TEST_PROJECT and env["BLAST_TOPIC"] == "t_1"
    assert env["BLAST_AUTHOR"] == REVIEWER_AUTHOR and "CLAUDECODE" not in env

    spec = reviewer_spec()
    assert spec.name == REVIEWER and spec.author == REVIEWER_AUTHOR


def _hook(tmp_path, tid, **data):
    env = {"BLAST_TOPIC": tid, "BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT,
           "BLAST_AUTHOR": REVIEWER_AUTHOR}
    return hook_stop(io.StringIO(json.dumps(data)), env)


def test_hook_blocks_until_reviewed(engine, tmp_path):
    tid = _topic(engine)
    eid = _author_turn(engine, tid)
    out = json.loads(_hook(tmp_path, tid))
    assert out["decision"] == "block" and eid in out["reason"]
    assert f"blast bb record {tid} --kind critique" in out["reason"]
    assert _hook(tmp_path, tid, stop_hook_active=True) is None  # blocks once, never loops

    engine.record_turn(tid, "CRITIQUE", "holds", links=[{"relation": "reviews", "entry_id": eid}],
                       critique_type="ENDORSEMENT", author=REVIEWER_AUTHOR)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"tool_result": f"recorded {state(engine, tid)['entries'][-1]['entry_id']}"}))
    out = json.loads(_hook(tmp_path, tid, transcript_path=str(transcript)))
    assert "no decider check" in out["reason"]  # critique recorded, decider owed

    engine.decide_turn(tid, "CONTINUE", "author next", author=REVIEWER_AUTHOR)
    assert _hook(tmp_path, tid, transcript_path=str(transcript)) is None


def test_hook_is_silent_outside_reviewer_sessions(tmp_path):
    assert hook_stop(io.StringIO("{}"), {}) is None
    assert hook_stop(io.StringIO("not json"), {"BLAST_TOPIC": "t_x", "BLAST_HOME": str(tmp_path)}) is None


def test_instructions_ship_in_the_package():
    assert INSTRUCTIONS.read_text().startswith("# Reviewer turn")
