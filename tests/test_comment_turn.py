"""A comment turn: a person's reply on a question (a `human` item) answered by one headless
`claude -p` of the asking role, read-only, and a Stop hook that owes nothing for a `human` item."""
import io
import json
from pathlib import Path

import pytest

from blast.agents import EXPLORER, PLANNER
from blast.agents.roles import (COMMENT_ALLOWED, COMMENT_BUDGET_USD, explorer_spec, implementer_spec,
                                planner_spec)
from blast.agents.runner import RunContext
from blast.core.items import HUMAN_ROLE, Item, RoleTraits
from blast.core.projects import add_root
from blast.harness.hooks import hook_stop, item_owed
from blast.reviewer.hook import hook_stop as reviewer_hook
from blast.reviewer.role import ISOLATION
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

ROLES = {EXPLORER: RoleTraits(), PLANNER: RoleTraits(directs="planned"), HUMAN_ROLE: RoleTraits()}


def flag(cmd, name):
    return cmd[cmd.index(name) + 1]


def comment_ctx(resume=True, role=PLANNER, **reply):
    work = {"kind": "comment", "item": "ask1", "question": "Use sqlite or postgres?", "by": "planner@t1.1",
            "reply": {"reply": "t1.9", "text": "Why not sqlite?", "author": "human", "fresh": not resume,
                      "refs": [], "earlier": [{"reply": "t1.8", "author": "human", "text": "Any constraints?"}],
                      **reply}}
    return RunContext(home=Path("/h"), project="p", task="t1", role=role, author=f"claude-{role}", cwd="/c",
                      work=work, session_id="sid", resume=resume, item="ask1")


@pytest.mark.parametrize("spec", [planner_spec, explorer_spec, implementer_spec])
def test_comment_command_is_read_only_capped_and_never_reports(spec):
    cmd = spec().command(comment_ctx())
    assert cmd[:2] == ["claude", "-p"] and flag(cmd, "--output-format") == "json"
    assert all(a in cmd for a in ISOLATION)
    assert flag(cmd, "--tools") == "Bash,Read,Grep,Glob" and flag(cmd, "--permission-mode") == "dontAsk"
    i = cmd.index("--allowed-tools")
    allowed = cmd[i + 1:i + 1 + len(COMMENT_ALLOWED)]
    assert allowed == COMMENT_ALLOWED and not any("report" in a for a in allowed)
    assert not any("report" in a for a in cmd[i + 1:i + 9] if a.startswith("Bash("))
    assert flag(cmd, "--max-budget-usd") == f"{COMMENT_BUDGET_USD:g}" and "--max-turns" not in cmd
    system = flag(cmd, "--append-system-prompt")
    assert "<resolution>" in system and "Do not run `blast bb report`" in system


def test_comment_command_resumes_or_starts_fresh_and_budget_is_a_parameter():
    assert flag(planner_spec().command(comment_ctx(resume=True)), "--resume") == "sid"
    fresh = planner_spec().command(comment_ctx(resume=False))
    assert "--resume" not in fresh and flag(fresh, "--session-id") == "sid"
    assert flag(planner_spec(comment_budget=0.25).command(comment_ctx()), "--max-budget-usd") == "0.25"


def test_item_runs_are_unchanged():
    work = {"kind": "item", "entry": None, "item": "planner@t1.1", "payload": {}, "items": [], "task": {},
            "after": [], "final": False, "title": "Plan", "role": PLANNER, "retry_note": None, "reply": None,
            "spend": {}}
    ctx = comment_ctx()
    ctx = RunContext(**{**ctx.__dict__, "work": work, "item": "planner@t1.1"})
    cmd = planner_spec().command(ctx)
    assert "--max-budget-usd" not in cmd and "blast bb report:*" in " ".join(cmd)


def test_resumed_prompt_has_the_comments_only():
    prompt = flag(planner_spec().command(comment_ctx(resume=True)), "-p")
    assert "Why not sqlite?" in prompt and "Any constraints?" in prompt
    assert prompt.index("Any constraints?") < prompt.index("Why not sqlite?")  # oldest first
    assert "The question:" not in prompt and "Use sqlite or postgres?" not in prompt


def test_fresh_prompt_carries_the_question_and_the_thread():
    prompt = flag(planner_spec().command(comment_ctx(resume=False)), "-p")
    assert "The question:" in prompt and "Use sqlite or postgres?" in prompt
    assert "planner@t1.1" in prompt and "ask1" in prompt and "blast bb show" in prompt
    assert "Why not sqlite?" in prompt and "Any constraints?" in prompt


def test_fresh_prompt_for_a_persons_question_points_at_the_message_it_hangs_under():
    ctx = comment_ctx(resume=False)
    ctx = RunContext(**{**ctx.__dict__, "work": {**ctx.work, "by": None, "under": "t1.6",
                                                 "under_refs": ["refs/t1.6.md"]}})
    prompt = flag(planner_spec().command(ctx), "-p")
    assert "a person wrote this question" in prompt and "asked by" not in prompt
    assert "`blast bb ref t1.6`" in prompt and "`blast bb ref refs/t1.6.md`" in prompt
    assert any(a == "Bash(blast bb ref:*)" for a in COMMENT_ALLOWED)
    system = flag(planner_spec().command(ctx), "--append-system-prompt")
    assert "planned" not in system and "the planner makes it" not in system


def test_single_comment_prompt():
    prompt = flag(planner_spec().command(comment_ctx(earlier=[])), "-p")
    assert "New comment:" in prompt and "New comments" not in prompt


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    eng.declare_task(None, title="Auto", auto=True)
    eng.add_items("t1", [Item("planner@1", "Plan", PLANNER)], roles=ROLES, from_handler=True)
    eng.add_items("t1", [Item("a", "A", EXPLORER), Item("ask", "Sqlite?", HUMAN_ROLE)], roles=ROLES)
    return eng


def test_hook_owes_nothing_for_a_human_item_but_a_report_for_a_normal_one(tmp_path, e):
    t = e.get_blackboard_state()["tasks"]["t1"]
    assert item_owed(t, "t1", "ask") is None
    assert "no REPORT" in item_owed(t, "t1", "a")
    env = {"BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT, "BLAST_TASK": "t1", "BLAST_ITEM": "ask"}
    assert hook_stop(PLANNER, io.StringIO("{}"), env) is None
    assert reviewer_hook(io.StringIO("{}"), env) is None
    out = json.loads(hook_stop(PLANNER, io.StringIO("{}"), {**env, "BLAST_ITEM": "a"}))
    assert out["decision"] == "block"


def test_a_comment_turns_environment_marks_it_and_the_stop_hook_then_owes_nothing(tmp_path, e):
    from blast.agents.roles import role_env
    env = role_env(comment_ctx())
    assert env["BLAST_TURN"] == "comment" and env["BLAST_ITEM"] == "ask1"
    item_ctx = RunContext(**{**comment_ctx().__dict__, "work": {"kind": "item"}})
    assert "BLAST_TURN" not in role_env(item_ctx)
    hook_env = {"BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT, "BLAST_TASK": "t1", "BLAST_ITEM": "a"}
    assert hook_stop(EXPLORER, io.StringIO("{}"), hook_env) is not None             # a's run owes a REPORT
    assert hook_stop(EXPLORER, io.StringIO("{}"), {**hook_env, "BLAST_TURN": "comment"}) is None
    assert reviewer_hook(io.StringIO("{}"), {**hook_env, "BLAST_TURN": "comment"}) is None


def test_an_item_that_reported_and_awaits_approval_owes_nothing(e):
    e.add_items("t1", [Item("p", "Propose", EXPLORER, approve=True)], roles=ROLES)
    e.report_item("t1", "p", "v2.", roles=ROLES)
    e.ask_item("t1", "p", "v1 or v2?")
    assert item_owed(e.get_blackboard_state()["tasks"]["t1"], "t1", "p") is None


def test_fresh_prompt_on_an_asked_item_says_what_the_thread_is_about():
    ctx = comment_ctx(resume=False)
    ctx = RunContext(**{**ctx.__dict__, "item": "a", "work": {**ctx.work, "item": "a", "root": "asked",
                                                              "title": "Pick a db", "by": None,
                                                              "question": "Sqlite or postgres?"}})
    prompt = flag(planner_spec().command(ctx), "-p")
    assert "item `a` (Pick a db)" in prompt and "asked a person a question" in prompt
    assert "Sqlite or postgres?" in prompt and "Why not sqlite?" in prompt
    resumed = RunContext(**{**ctx.__dict__, "resume": True})
    prompt = flag(planner_spec().command(resumed), "-p")
    assert "commented on the thread of item `a`" in prompt and "Sqlite or postgres?" not in prompt
