"""The reviewer: the coding fleet's declarative role (``reviewer.yaml``) built by ``spec_from_role``:
isolated claude command, verdict form, Stop hook."""
import io
import json
import sys

import pytest

from blast.agents import manifest

from blast.agents import REVIEWER, REVIEWER_AUTHOR
from blast.agents.prompting import item_work
from blast.agents.runner import RunAssignment, RunContext
from blast.core.items import Item, ItemRejected, RoleTraits, items_of
from blast.agents.roles import role_env
from blast.harness.hooks import hook_stop as shared_hook
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine, reviewer_spec


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def hook_stop(stdin=None, env=None):
    return shared_hook(REVIEWER, stdin, env)


def state(engine, tid):
    return engine.get_blackboard_state(tid)


def test_a_run_without_an_item_is_refused(tmp_path):
    ctx = RunContext(home=tmp_path, project=TEST_PROJECT, task="t11", role=REVIEWER, author=REVIEWER_AUTHOR,
                     cwd=str(tmp_path), work={"kind": "turn", "entry": None}, session_id="sid-1", resume=False)
    with pytest.raises(ValueError, match="work items only"):
        reviewer_spec().command(ctx)


def _hook(tmp_path, tid, **data):
    env = {"BLAST_TASK": tid, "BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT,
           "BLAST_AUTHOR": REVIEWER_AUTHOR}
    return hook_stop(io.StringIO(json.dumps(data)), env)


def test_hook_is_silent_outside_reviewer_sessions(tmp_path):
    assert hook_stop(io.StringIO("{}"), {}) is None
    assert hook_stop(io.StringIO("not json"), {"BLAST_TASK": "t52", "BLAST_HOME": str(tmp_path)}) is None


# -- work items ------------------------------------------------------------------------------

ROLES = {"explorer": RoleTraits(), REVIEWER: RoleTraits()}


def _item_task(engine):
    engine.declare_task(None, title="Pick a cache", goal="land one", auto=True)
    engine.add_items("t1", [Item("lru", "Measure LRU", "explorer"),
                            Item("check", "Check the LRU numbers", REVIEWER, after=("lru",),
                                 goal="verify the RSS claim", constraints=("a verdict per claim",))],
                     roles=ROLES)
    return engine.report_item("t1", "lru", "LRU fits: 11.8 MB RSS.", refs=[{"type": "record", "value": "t1.1"}], roles=ROLES,
                              form={"findings": "11.8 MB RSS"})


def _item_ctx(engine, tmp_path, key="check"):
    t = engine.get_blackboard_state()["tasks"]["t1"]
    work = RunAssignment(task="t1", cwd=str(tmp_path), work=item_work(items_of(t["entries"])[key], t), item=key).work
    return RunContext(home=tmp_path, project=TEST_PROJECT, task="t1", role=REVIEWER, author=REVIEWER_AUTHOR,
                      cwd=str(tmp_path), work=work, session_id="sid-1", resume=False, item=key)


def test_item_run_prompt_is_built_from_the_item(engine, tmp_path, monkeypatch):
    rep = _item_task(engine)
    monkeypatch.setattr(manifest, "INLINE_CHARS", 0)  # the list rows; inlining is test_inline.py
    monkeypatch.setenv("BLAST_STEP", "stale")
    ctx = _item_ctx(engine, tmp_path)
    cmd = reviewer_spec().command(ctx)
    prompt, system = cmd[2], cmd[cmd.index("--append-system-prompt") + 1]
    assert prompt.startswith('<assignment task="t1" item="check" role="reviewer">\nDo item `check` on blast task t1 as the reviewer.')
    assert "<input_prompt>\nCheck the LRU numbers\n\nverify the RSS claim\n\n- a verdict per claim\n</input_prompt>" in prompt
    assert f"- `lru` REPORT {rep} | new | see handoff_note | " in prompt
    assert prompt.count("LRU fits: 11.8 MB RSS.") == 1  # in the handoff note, not again in its row
    assert "`blast bb ref refs/t1/lru.report.md`" in prompt
    body = (engine.refs_dir("t1") / "lru.report.md").read_text()
    assert "LRU fits: 11.8 MB RSS." in body and "refs: t1.1 (record)" in body
    assert cmd[cmd.index("--session-id") + 1] == "sid-1"
    assert "--strict-mcp-config" in cmd and "--plugin-dir" not in cmd
    assert json.loads(cmd[cmd.index("--settings") + 1])["disableBundledSkills"] is True
    assert cmd[cmd.index("--setting-sources") + 1] == "project" and "Skill" not in cmd[cmd.index("--tools") + 1]
    hook = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert hook.endswith("-m blast.agents hook-stop reviewer") and sys.executable in hook
    assert '<role_instructions role="reviewer">' in system and "blast bb record" not in system and "--step" not in system
    env = role_env(ctx)
    assert env["BLAST_ITEM"] == "check" and "BLAST_STEP" not in env


def test_hook_on_an_item_run_waits_for_its_report_or_block(engine, tmp_path):
    _item_task(engine)
    env = {"BLAST_TASK": "t1", "BLAST_ITEM": "check", "BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT,
           "BLAST_AUTHOR": REVIEWER_AUTHOR}
    out = json.loads(hook_stop(io.StringIO("{}"), env))
    assert out["decision"] == "block" and "end item check before stopping" in out["reason"]
    assert "blast bb report --blocked" in out["reason"]
    engine.block_item("t1", "check", "the log is missing")
    assert hook_stop(io.StringIO("{}"), env) is None
    engine.retry_item("t1", "check")
    assert json.loads(hook_stop(io.StringIO("{}"), env))["decision"] == "block"
    engine.report_item("t1", "check", "Holds.", roles=ROLES, form={"verdict": "pass"})
    assert hook_stop(io.StringIO("{}"), env) is None


def test_reviewer_verdict_is_a_required_form_field_and_out_of_scope_notes_do_not_change_it(engine):
    _item_task(engine)
    with pytest.raises(ItemRejected, match="verdict"):
        engine.report_item("t1", "check", "Holds.", roles=ROLES)
    with pytest.raises(ItemRejected, match="verdict"):
        engine.report_item("t1", "check", "Holds.", roles=ROLES, form={"verdict": "MAYBE"})
    handoff_note = "Holds. Note (out of scope): a cache benchmark would be nice."
    engine.report_item("t1", "check", handoff_note, roles=ROLES, form={"verdict": "pass", "findings": "verified"})
    rec = [e for e in engine.get_blackboard_state()["tasks"]["t1"]["entries"] if e.get("item") == "check"][-1]
    assert rec["action"] == "REPORT" and rec["form"]["verdict"] == "pass" and "verdict" not in rec


def test_reviewer_prompts_judge_only_against_the_target():
    from blast.agents.prompting import read_prompt
    text = read_prompt("reviewer", "ROLE.md")
    assert "strictly against" in text and "**NEVER** let out-of-scope notes change `verdict`" in text
    assert "verdict=pass" in text and "verdict=fail" in text and ("out-of-scope" in text or "out of scope" in text)


def test_stop_hook_names_the_required_fields_and_reviewer_hook_delegates(engine, tmp_path):
    _item_task(engine)
    env = {"BLAST_TASK": "t1", "BLAST_ITEM": "check", "BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT}
    out = json.loads(hook_stop(io.StringIO("{}"), env))
    assert "<verdict>\npass|fail|redesign\n</verdict>" in out["reason"] and out["reason"].startswith("blast reviewer:")
    assert hook_stop(io.StringIO('{"stop_hook_active": true}'), env) is None

