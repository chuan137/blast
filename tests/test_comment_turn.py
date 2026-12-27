"""A comment turn: a person's reply on a question (a `human` item) answered by one headless
`claude -p` of the asking role, read-only, and a Stop hook that owes nothing for a `human` item."""
import io
import json
from functools import partial
from pathlib import Path

import pytest

from blast.agents import EXPLORER, PLANNER
from blast.agents.roles import COMMENT_ALLOWED, COMMENT_BUDGET_USD
from blast.agents.runner import RunContext
from blast.core.items import HUMAN_ROLE, Item, RoleTraits
from blast.setup.projects import add_root
from blast.harness.hooks import hook_stop, item_owed
from blast.agents.runtimes import ISOLATION
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine, reviewer_spec, role_spec

planner_spec = partial(role_spec, PLANNER)
explorer_spec = partial(role_spec, EXPLORER)
implementer_spec = partial(role_spec, "implementer")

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
    tools = "Skill" if "--plugin-dir" in cmd else ""  # only the planner has skills
    assert flag(cmd, "--tools") == tools and flag(cmd, "--permission-mode") == "dontAsk"
    i = cmd.index("--allowed-tools")
    allowed = cmd[i + 1:i + 1 + len(COMMENT_ALLOWED)]
    assert allowed == COMMENT_ALLOWED and not any(a.startswith("Bash") for a in allowed)
    server = json.loads(flag(cmd, "--mcp-config"))["mcpServers"]["blast"]
    assert "report" not in json.loads(server["args"][-1])["board_ops"]
    assert flag(cmd, "--max-budget-usd") == f"{COMMENT_BUDGET_USD:g}" and "--max-turns" not in cmd
    system = flag(cmd, "--append-system-prompt")
    assert "<resolution>" in system and "**NEVER** run `blast bb report`" in system and "<comment_protocol>" in system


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
    assert "--max-budget-usd" not in cmd
    assert "report" in json.loads(json.loads(flag(cmd, "--mcp-config"))["mcpServers"]["blast"]["args"][-1])["board_ops"]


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
                                                 "under_refs": [{"type": "file", "value": "refs/t1.6.md"}]}})
    prompt = flag(planner_spec().command(ctx), "-p")
    assert "a person wrote this question" in prompt and "asked by" not in prompt
    assert "`blast bb ref t1.6`" in prompt and "`blast bb ref refs/t1.6.md`" in prompt
    assert "mcp__blast__board" in COMMENT_ALLOWED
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
    assert hook_stop("reviewer", io.StringIO("{}"), env) is None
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
    assert hook_stop("reviewer", io.StringIO("{}"), {**hook_env, "BLAST_TURN": "comment"}) is None




def test_reviewer_comment_turn_uses_the_shared_comment_command():
    from blast.agents import REVIEWER
    cmd = reviewer_spec(comment_budget=0.25).command(comment_ctx(role=REVIEWER))
    assert flag(cmd, "--max-budget-usd") == "0.25" and "<resolution>" in flag(cmd, "--append-system-prompt")
    assert flag(cmd, "--tools") == ""


def test_hook_owes_nothing_while_the_item_yields_and_a_report_once_its_children_settled(tmp_path, e):
    # a CLI run: YIELD with no AGENT_STARTED; the stored ``yielding`` says the item waits on its child
    e.yield_items("t1", "a", [Item("a-sub", "Sub", EXPLORER)], roles=ROLES, author="claude-explorer")
    t = e.get_blackboard_state()["tasks"]["t1"]
    assert item_owed(t, "t1", "a") is None
    e.drop_items("t1", ["a-sub"], reason="not needed")
    t = e.get_blackboard_state()["tasks"]["t1"]
    assert "no REPORT" in item_owed(t, "t1", "a")  # the child settled: the item owes its own outcome


def test_hook_sees_a_yield_on_a_legacy_board_without_stored_yielding(tmp_path, e):
    from fakes import legacy_board
    e.yield_items("t1", "a", [Item("a-sub", "Sub", EXPLORER)], roles=ROLES, author="claude-explorer")
    legacy_board(tmp_path)
    t = e.get_blackboard_state()["tasks"]["t1"]
    assert not any("yielding" in p["changes"] for p in t["patches"])
    assert item_owed(t, "t1", "a") is None  # the fold gives the YIELD's ``yielding`` back
    e.drop_items("t1", ["a-sub"], reason="not needed")
    legacy_board(tmp_path)
    t = e.get_blackboard_state()["tasks"]["t1"]
    assert "no REPORT" in item_owed(t, "t1", "a")


# -- the memory index in a comment turn's command (feature) -----------------------------------------

@pytest.mark.feature
def test_a_comment_turn_command_carries_the_index_only_when_switched_on(tmp_path):
    from dataclasses import replace

    from index_fakes import INDEX_LINE, add_index_memory, set_index_inject
    from fakes import TEST_PROJECT, FakeEmbedder
    from fakes import bound_engine as _bound

    for on in (False, True):
        home = tmp_path / ("on" if on else "off")
        home.mkdir()
        add_index_memory(_bound(str(home), FakeEmbedder()), TEST_PROJECT)
        set_index_inject(home, on)
        cmd = planner_spec().command(replace(comment_ctx(), home=home, project=TEST_PROJECT))
        system = flag(cmd, "--append-system-prompt")
        assert (INDEX_LINE in system) is on
