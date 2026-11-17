"""The reviewer role on blast.agents: due policy, isolated claude command, Stop hook."""
import io
import json
import sys
from pathlib import Path

import pytest

from blast.agents import REVIEWER, REVIEWER_AUTHOR
from blast.agents.prompting import item_work
from blast.agents.runner import RunAssignment, RunContext
from blast.reviewer import INSTRUCTIONS, build_command, reviewer_env, reviewer_spec
from blast.core.items import Item, ItemRejected, RoleTraits, items_of
from blast.reviewer.hook import hook_stop, reviewer_due
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _task(engine, budget=4):
    engine.declare_task("t_1", "Cache policy", target="pick one", budget_max_turns=budget)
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
    tid = _task(engine)
    eid = _author_turn(engine, tid, action="SPIKE_RESULT")
    assert reviewer_due(state(engine, tid))["id"] == eid


def test_not_due_while_awaiting_decider_or_after_stop(engine):
    tid = _task(engine)
    engine.record_turn(tid, "PROPOSE", "idea", author="architect")
    assert reviewer_due(state(engine, tid)) is None  # turn not finished
    engine.decide_turn(tid, "STOP", "done", author="architect")
    assert reviewer_due(state(engine, tid)) is None  # halted


def test_not_due_after_own_critique_or_without_budget(engine):
    tid = _task(engine, budget=2)
    eid = _author_turn(engine, tid)
    engine.record_turn(tid, "CRITIQUE", "LRU holds", links=[{"relation": "reviews", "id": eid}],
                       critique_type="ENDORSEMENT", author=REVIEWER_AUTHOR)
    engine.decide_turn(tid, "CONTINUE", "author next", author=REVIEWER_AUTHOR)
    assert reviewer_due(state(engine, tid)) is None  # reviewer's own turn
    engine.declare_task("t_2", "x", budget_max_turns=1)
    engine.record_turn("t_2", "PROPOSE", "idea", author="architect")
    engine.decide_turn("t_2", "CONTINUE", "more", author="architect")
    assert reviewer_due(state(engine, "t_2")) is None  # budget used up


def _ctx(tmp_path, kind="review", resume=False):
    entry = {"action": "PROPOSE", "id": "b_1", "turn": 1}
    return RunContext(home=tmp_path, project=TEST_PROJECT, task="t_1", role=REVIEWER, author=REVIEWER_AUTHOR,
                      cwd=str(tmp_path), work={"kind": kind, "entry": entry}, session_id="sid-1", resume=resume)


def test_command_is_isolated_and_carries_instructions_and_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    ctx = _ctx(tmp_path)
    cmd = build_command(ctx, model="sonnet")
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[2] == "Take one reviewer turn on blast task t_1: review PROPOSE b_1 (turn 1)."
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
        "Finish your open reviewer turn on blast task t_1: PROPOSE b_1 is on the board "
        "but the turn is not closed. Run the decider (steps 4-5 of the reviewer turn), "
        "and resolve on STOP."
    )

    env = reviewer_env(ctx)
    assert env["BLAST_PROJECT"] == TEST_PROJECT and env["BLAST_TASK"] == "t_1"
    assert env["BLAST_AUTHOR"] == REVIEWER_AUTHOR and "CLAUDECODE" not in env

    spec = reviewer_spec()
    assert spec.name == REVIEWER and spec.author == REVIEWER_AUTHOR


def _hook(tmp_path, tid, **data):
    env = {"BLAST_TASK": tid, "BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT,
           "BLAST_AUTHOR": REVIEWER_AUTHOR}
    return hook_stop(io.StringIO(json.dumps(data)), env)


def test_hook_blocks_until_reviewed(engine, tmp_path):
    tid = _task(engine)
    eid = _author_turn(engine, tid)
    out = json.loads(_hook(tmp_path, tid))
    assert out["decision"] == "block" and eid in out["reason"]
    assert f"blast bb record {tid} --kind critique" in out["reason"]
    assert _hook(tmp_path, tid, stop_hook_active=True) is None  # blocks once, never loops

    engine.record_turn(tid, "CRITIQUE", "holds", links=[{"relation": "reviews", "id": eid}],
                       critique_type="ENDORSEMENT", author=REVIEWER_AUTHOR)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"tool_result": f"recorded {state(engine, tid)['entries'][-1]['id']}"}))
    out = json.loads(_hook(tmp_path, tid, transcript_path=str(transcript)))
    assert "no decider check" in out["reason"]  # critique recorded, decider owed

    engine.decide_turn(tid, "CONTINUE", "author next", author=REVIEWER_AUTHOR)
    assert _hook(tmp_path, tid, transcript_path=str(transcript)) is None


def test_hook_is_silent_outside_reviewer_sessions(tmp_path):
    assert hook_stop(io.StringIO("{}"), {}) is None
    assert hook_stop(io.StringIO("not json"), {"BLAST_TASK": "t_x", "BLAST_HOME": str(tmp_path)}) is None


def test_instructions_ship_in_the_package():
    assert INSTRUCTIONS.read_text().startswith("# Reviewer turn")


# -- work items ------------------------------------------------------------------------------

ROLES = {"explorer": RoleTraits(), REVIEWER: RoleTraits()}


def _item_task(engine):
    engine.declare_task(None, title="Pick a cache", target="land one", auto=True)
    engine.add_items("t1", [Item("lru", "Measure LRU", "explorer"),
                            Item("check", "Check the LRU numbers", REVIEWER, after=("lru",),
                                 payload={"target": "verify the RSS claim", "success": "a verdict per claim"})],
                     roles=ROLES)
    return engine.report_item("t1", "lru", "LRU fits: 11.8 MB RSS.", refs=["t1.1"], roles=ROLES)


def _item_ctx(engine, tmp_path, key="check"):
    t = engine.get_blackboard_state()["tasks"]["t1"]
    work = RunAssignment(task="t1", cwd=str(tmp_path), work=item_work(items_of(t["entries"])[key], t), item=key).work
    return RunContext(home=tmp_path, project=TEST_PROJECT, task="t1", role=REVIEWER, author=REVIEWER_AUTHOR,
                      cwd=str(tmp_path), work=work, session_id="sid-1", resume=False, item=key)


def test_item_run_prompt_is_built_from_the_item(engine, tmp_path, monkeypatch):
    rep = _item_task(engine)
    monkeypatch.setenv("BLAST_STEP", "stale")
    ctx = _item_ctx(engine, tmp_path)
    cmd = build_command(ctx)
    prompt, system = cmd[2], cmd[cmd.index("--append-system-prompt") + 1]
    assert prompt.startswith("Do item `check` on blast task t1 as the reviewer: Check the LRU numbers")
    assert "- target: verify the RSS claim" in prompt and "- success: a verdict per claim" in prompt
    assert f"`lru` (REPORT {rep}; refs: t1.1):\n    LRU fits: 11.8 MB RSS." in prompt
    assert "# Reviewer item" in system and "blast bb record" not in system and "--step" not in system
    env = reviewer_env(ctx)
    assert env["BLAST_ITEM"] == "check" and "BLAST_STEP" not in env


def test_hook_on_an_item_run_waits_for_its_report_or_block(engine, tmp_path):
    _item_task(engine)
    env = {"BLAST_TASK": "t1", "BLAST_ITEM": "check", "BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT,
           "BLAST_AUTHOR": REVIEWER_AUTHOR}
    out = json.loads(hook_stop(io.StringIO("{}"), env))
    assert out["decision"] == "block" and "end item check before stopping" in out["reason"]
    assert "blast bb report --blocked --reason" in out["reason"]
    engine.block_item("t1", "check", "the log is missing")
    assert hook_stop(io.StringIO("{}"), env) is None
    engine.retry_item("t1", "check")
    assert json.loads(hook_stop(io.StringIO("{}"), env))["decision"] == "block"
    engine.report_item("t1", "check", "Holds.", roles=ROLES)
    assert hook_stop(io.StringIO("{}"), env) is None


def test_reviewer_verdict_is_a_parsed_field_and_out_of_scope_notes_do_not_change_it(engine):
    _item_task(engine)
    with pytest.raises(ItemRejected):
        engine.report_item("t1", "check", "Holds.", roles=ROLES, verdict="MAYBE")
    handoff_note = "Holds. Note (out of scope): a cache benchmark would be nice."
    engine.report_item("t1", "check", handoff_note, roles=ROLES, verdict="endorse")
    rec = [e for e in engine.get_blackboard_state()["tasks"]["t1"]["entries"] if e.get("item") == "check"][-1]
    assert rec["action"] == "REPORT" and rec["verdict"] == "ENDORSE"


def test_reviewer_prompts_judge_only_against_the_target():
    for name in ("review_step.md", "review_turn.md"):
        text = (Path(__file__).parent.parent / "blast" / "prompts" / "reviewer" / name).read_text()
        assert "only against" in text and "never changes the verdict" in text
        assert "CHALLENGE" in text and "out-of-scope" in text or "out of scope" in text
