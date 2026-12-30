"""The agent roles: commands, prompts, model choice, fresh sessions, stop hooks."""
import io
import json
import os
import subprocess
import sys
from functools import partial
from dataclasses import replace
from pathlib import Path

import pytest

from blast.agents import EXPLORER, IMPLEMENTER, PLANNER
from blast.agents import runner as agent_runner
from blast.agents.roles import (
    plan_rules,
    planner_prompt,
)
from blast.agents.runner import RunContext
from blast.agents.prompting import item_work, worker_prompt
from blast.cli import main
from blast.core.items import DROP, Item, RoleTraits, items_of
from blast.core.items.view import retry_note
from blast.setup.projects import add_root
from blast.harness.hooks import hook_stop
from blast.harness.scheduler import Scheduler
from blast.agents.runtimes import ISOLATION
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine, reviewer_spec, role_spec
from policy_helpers import preset_lists

PLANNER_ALLOWED = preset_lists("director")[1]  # the Claude allow-list each built-in preset gives
EXPLORER_ALLOWED = preset_lists("read-only")[1]
IMPLEMENTER_ALLOWED = preset_lists("workspace-write")[1]

planner_spec = partial(role_spec, PLANNER)
explorer_spec = partial(role_spec, EXPLORER)
implementer_spec = partial(role_spec, "implementer")

DEAD = lambda pid: False  # noqa: E731
ITEM_ROLES = {EXPLORER: RoleTraits(), PLANNER: RoleTraits(directs="planned")}


def _skill_dirs(role):
    """The built-in coding fleet's skill directories of ``role`` (what a run's RoleSpec carries)."""
    from blast.setup.fleet import builtin_coding_fleet
    found = builtin_coding_fleet().roles.get(role)
    return found.skill_dirs if found is not None else ()


def ctx(role=PLANNER, task="t1", work=None, resume=False, model=None, item=None):
    return RunContext(home=Path("/h"), project="p", task=task, role=role, author=f"claude-{role}", cwd="/c",
                      work=work or {"kind": "item", "entry": None, "item": "planner@t1.1",
                                          "why": {"kind": "start", "blocked": [], "basis_id": "t1.1"}},
                      session_id="sid", resume=resume, model=model, item=item,
                      skill_dirs=_skill_dirs(role))


def _board(eng, task="t1"):
    return eng.get_blackboard_state()["tasks"][task]


def _item_ctx(eng, key, role, task="t1"):
    """The RunContext the scheduler gives the run of item ``key``, from the board as it is."""
    from blast.agents.runner import RunAssignment

    t = _board(eng, task)
    item = items_of(t["entries"])[key]
    work = RunAssignment(task=task, cwd="/c", work=item_work(item, t), item=key).work  # frozen, as in a run
    return RunContext(home=Path("/h"), project="p", task=task, role=role, author=f"claude-{role}", cwd="/c",
                      work=work, session_id="sid", resume=False, item=key)


def flag(cmd, name):
    return cmd[cmd.index(name) + 1]


@pytest.mark.parametrize("module", ["blast.agents", "blast.harness"])
def test_harness_cli_and_legacy_agent_entry_point(module):
    result = subprocess.run([sys.executable, "-m", module, "--help"],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert f"python -m {module}" in result.stdout
    assert "round" in result.stdout and "hook-stop" in result.stdout


# -- commands -----------------------------------------------------------------------------

def test_planner_command_is_isolated_and_read_only():
    cmd = planner_spec().command(ctx())
    assert cmd[:2] == ["claude", "-p"] and all(f in cmd for f in ISOLATION)
    assert flag(cmd, "--tools") == "Skill" and flag(cmd, "--permission-mode") == "dontAsk"
    assert "--disable-slash-commands" not in cmd and "--plugin-dir" in cmd
    allowed = cmd[cmd.index("--allowed-tools") + 1: cmd.index("--permission-mode")]
    assert "Skill" not in allowed and "mcp__blast__git" in allowed
    assert not any(a.startswith("Bash") for a in allowed)
    assert allowed == PLANNER_ALLOWED and "mcp__blast__board" in allowed
    # the board tool takes only the policy's verbs: no people commands (add, resolve, approve, ...)
    granted = json.loads(json.loads(flag(cmd, "--mcp-config"))["mcpServers"]["blast"]["args"][-1])
    assert "report" in granted["board_ops"] and not {"add", "resolve", "approve"} & set(granted["board_ops"])
    assert flag(cmd, "--model") == "opus"
    hook = json.loads(flag(cmd, "--settings"))["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert hook.endswith("-m blast.agents hook-stop planner")
    assert planner_spec().name == PLANNER


def test_planner_resumes_without_an_age_limit():
    spec = planner_spec()
    assert spec.warm_start is True and spec.resume_within is None
    cmd = spec.command(ctx(resume=True))
    assert flag(cmd, "--resume") == "sid" and "--session-id" not in cmd


def test_planner_prompt_says_why_it_was_started():
    p = planner_prompt(ctx(item="planner@t1.1"))
    assert "planner item `planner@t1.1` (start)" in p and "The task has no items yet." in p
    assert "Items on the task:\n(none yet)" in p and "--items '[...]'" in p
    why = {"kind": "stuck", "blocked": [{"key": "a", "reason": "the API is down", "role": EXPLORER}],
           "basis_id": "t1.9"}
    p = planner_prompt(ctx(work={"kind": "item", "item": "planner@t1.9", "why": why}))
    assert "(stuck)" in p and "- `a` (explorer): the API is down" in p
    assert "--retry KEY" in p and "dropped, with its dependants" in p
    p = planner_prompt(ctx(work={"kind": "item", "item": "planner@t1.12", "final": True,
                                 "why": {"kind": "over_budget", "blocked": []}}))
    assert "The task has spent its budget." in p and "your REPORT must close the task" in p


def test_planner_prompt_lists_the_items_their_reports_and_the_spend(e):
    e.declare_task(None, title="Pick a cache", goal="land one", auto=True, max_cost_usd=2.0)
    e.add_items("t1", [Item("a", "Measure A", EXPLORER), Item("b", "Measure B", EXPLORER)], roles=ITEM_ROLES)
    e.report_item("t1", "a", "A uses 12 MB.\n\nDetails.", roles=ITEM_ROLES, form={"findings": "12 MB"})
    e.block_item("t1", "b", "no benchmark exists")
    created = _board(e)["entries"][-1]["id"]
    why = {"kind": "stuck", "blocked": [{"key": "b", "reason": "no benchmark exists", "role": EXPLORER}],
           "basis_id": created}
    e.add_items("t1", [Item(f"planner@{created}", "Handle blocked items: b", PLANNER, why=why)],
                roles=ITEM_ROLES, from_handler=True)
    p = planner_prompt(_item_ctx(e, f"planner@{created}", PLANNER))
    assert "Task t1: Pick a cache\nGoal:\n  land one" in p and "Spend: $0.00 of $2.00" in p
    assert "- `b` (explorer): no benchmark exists" in p  # why.blocked
    assert "- `a` explorer, done: Measure A\n    report: A uses 12 MB." in p
    assert "- `b` explorer, blocked: Measure B\n    blocked: no benchmark exists" in p
    assert f"`planner@{created}` explorer" not in p  # its own item is not listed
    assert "PLAN" not in p and "stage" not in p and "bb plan" not in p


def test_worker_prompt_has_the_item_declaration_and_the_reports_it_waits_for(e, monkeypatch):
    monkeypatch.setattr("blast.agents.manifest.INLINE_CHARS", 0)  # the list rows; inlining is test_inline.py
    e.declare_task(None, title="Pick a cache", goal="land one", constraints=["16MB"], auto=True)
    e.add_items("t1", [Item("lru", "Measure LRU", EXPLORER),
                       Item("check", "Check the LRU numbers", "reviewer", after=("lru",),
                            goal="verify the RSS claim", constraints=("a verdict per claim",))],
                roles={**ITEM_ROLES, "reviewer": RoleTraits()})
    e.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (e.refs_dir("t1") / "lru.md").write_text("RSS 11.8 MB")
    rep = e.report_item("t1", "lru", "LRU fits: 11.8 MB RSS.", refs=[{"type": "file", "value": "refs/t1/lru.md"}], roles=ITEM_ROLES,
                        form={"findings": "11.8 MB RSS"})
    c = replace(_item_ctx(e, "check", "reviewer"), home=Path(e.root), project=TEST_PROJECT)
    cmd = reviewer_spec().command(c)
    p = cmd[2]
    system = flag(cmd, "--append-system-prompt")
    assert p.startswith('<assignment task="t1" item="check" role="reviewer">\nDo item `check` on blast task t1 as the reviewer.')
    assert "<task>" not in p and "<constraints>" not in p and "Pick a cache" not in p and "land one" not in p and "16MB" not in p
    assert "<input_prompt>\nCheck the LRU numbers\n\nverify the RSS claim\n\n- a verdict per claim\n</input_prompt>" in p
    assert f"- `lru` REPORT {rep} | new | LRU fits: 11.8 MB RSS. | " in p
    assert p.count("LRU fits: 11.8 MB RSS.") == 1
    assert "`blast bb ref refs/t1/lru.report.md`" in p and "`blast bb ref refs/t1/lru.md`" in p
    assert "handoff: refs/t1/lru.md" in (e.refs_dir("t1") / "lru.report.md").read_text()
    assert "blast bb show" not in p
    assert '<role_instructions role="reviewer">' in system and "blast bb report --blocked" in system
    c = _item_ctx(e, "lru", EXPLORER)
    p = explorer_spec().command(c)[2]
    assert "Do item `lru`" in p and "Form outputs" in p and "It waits for no other item." not in p


def test_worker_prompt_pins_retry_guidance_before_reports(e):
    e.declare_task(None, title="Pick a cache", goal="land one", auto=True)
    e.add_items("t1", [Item("lru", "Measure LRU", EXPLORER),
                       Item("check", "Check the LRU numbers", EXPLORER, after=("lru",),
                            goal="verify the RSS claim")], roles=ITEM_ROLES)
    rep = e.report_item("t1", "lru", "LRU fits: 11.8 MB RSS.", roles=ITEM_ROLES, form={"findings": "11.8 MB RSS"})
    e.block_item("t1", "check", "no benchmark")
    e.retry_item("t1", "check", author="human")  # plain retry: no note, prompt as before
    plain = explorer_spec().command(_item_ctx(e, "check", EXPLORER))[2]
    assert "Guidance from a person" not in plain
    e.block_item("t1", "check", "still no benchmark")
    rid = e.retry_item("t1", "check", author="human", prompt="The benchmark is in bench/rss.py; run it.")
    p = explorer_spec().command(_item_ctx(e, "check", EXPLORER))[2]
    goal_at = p.index("<input_prompt>\nCheck the LRU numbers\n\nverify the RSS claim")
    report_at = p.index(f"- `lru` REPORT {rep} | new | LRU fits: 11.8 MB RSS.")
    note_at = p.index(f"Guidance from a person on this retry (human, RETRY {rid})")
    assert goal_at < note_at < report_at
    assert "\n  The benchmark is in bench/rss.py; run it." in p[note_at:]
    assert p.count("The benchmark is in bench/rss.py") == 1
    assert "still no benchmark" not in p and "no benchmark" not in plain
    e.block_item("t1", "check", "blocked again")  # a later BLOCKED retires the note
    assert item_work(items_of(_board(e)["entries"])["check"], _board(e))["retry_note"] is None


@pytest.mark.parametrize(("reply", "resume"), [(False, False), (True, False), (True, True)],
                         ids=["wake", "fresh-reply", "resumed-reply"])
def test_planner_receives_manual_retry_guidance(e, reply, resume):
    e.declare_task(None, title="Recover the build", auto=True)
    e.wake_director("t1", PLANNER, {"kind": "start"})
    e.block_item("t1", "planner@1", "missing build log")
    note = "Use the archived build log."
    rid = e.retry_item("t1", "planner@1", author="human", prompt=note)
    work = dict(_item_ctx(e, "planner@1", PLANNER).work)
    if reply:
        work["reply"] = {"text": "Please continue.", "pending": True, "ran": True}
    prompt = planner_prompt(ctx(work=work, item="planner@1", resume=resume))
    assert f"Guidance from a person on this retry (human, RETRY {rid})" in prompt
    assert prompt.count(note) == 1
    assert note in prompt.split("<ruling ", 1)[1].split("</ruling>", 1)[0]


@pytest.mark.parametrize("end", ["REPORT", "YIELD", "BLOCKED", "DROP", "RETRY"])
def test_retry_note_survives_rate_limit_until_the_item_moves_on(end):
    entries = [{"id": "t1.2", "action": "RETRY", "item": PLANNER, "prompt": "Use the log."},
               {"id": "t1#3", "action": "AGENT_STARTED", "item": PLANNER},
               {"action": "AGENT_FINISHED", "started": "t1#3", "outcome": "error", "data": {"billing_error": True}},
               {"action": "REPORT", "item": "another-item"}]
    assert retry_note(entries, PLANNER)["prompt"] == "Use the log."
    final = {"action": DROP, "keys": [PLANNER]} if end == DROP else {"action": end, "item": PLANNER}
    assert retry_note([*entries, final], PLANNER) is None


def test_planner_uses_form_and_next_model():
    system = " ".join(flag(planner_spec().command(ctx()), "--append-system-prompt").split())
    assert all(name in system for name in ("input_prompt", "input_form.values", "output_form.fields"))
    assert ('next: "done"' in system or 'next = "done"' in system) and "staged: true" in system


def test_item_runs_get_the_item_procedure():
    cmd = explorer_spec().command(ctx(EXPLORER, "t3", {"kind": "item", "item": "a", "title": "A"}, item="a"))
    assert "Do item `a`" in cmd[2] and "explorer" in cmd[2] and '<role_instructions role="explorer">' in flag(cmd, "--append-system-prompt")
    cmd = reviewer_spec().command(ctx("reviewer", "t4", {"kind": "item", "item": "r", "title": "R"}, model="haiku",
                                      item="r"))
    assert "Do item `r`" in cmd[2] and "reviewer" in cmd[2] and '<role_instructions role="reviewer">' in flag(cmd, "--append-system-prompt")
    assert flag(cmd, "--model") == "haiku"
    for kind in ("turn", "step"):  # the deliberation turn and the plan step are gone: no item, no run
        with pytest.raises(ValueError, match="work items only"):
            explorer_spec().command(ctx(EXPLORER, "t3", {"kind": kind, "entry": None}))


def test_item_runs_carry_blast_item_and_not_blast_step(monkeypatch):
    from blast.agents.roles import role_env

    monkeypatch.setenv("BLAST_STEP", "stale")  # never passed on to a child
    monkeypatch.setenv("BLAST_ITEM", "parent-item")
    c = ctx(EXPLORER, "t3", {"kind": "item", "entry": None, "item": "a"}, item="a")
    env = role_env(c)
    assert env["BLAST_ITEM"] == "a" and env["BLAST_TASK"] == "t3"
    assert "BLAST_STEP" not in env and "BLAST_STEP" not in planner_spec().env(c)
    assert "BLAST_ITEM" not in role_env(ctx(EXPLORER, "t3", {"kind": "comment"}))
    monkeypatch.setenv("BLAST_RUN_ID", "t1#1")  # the parent run's id: the runner sets the child's own
    assert "BLAST_RUN_ID" not in role_env(c)


def test_no_agent_prompt_points_at_the_plan_protocol():
    import re
    from blast.agents import EXPLORER, IMPLEMENTER, REVIEWER
    from blast.agents.prompting import read_prompt
    for name in ("step_task.md", "PROTOCOL.md", "WORKER.md", "comment_turn.md",
                 "explorer/ROLE.md", "implementer/ROLE.md", "reviewer/ROLE.md",
                 "planner/plan_task.md", "planner/ROLE.md",
                 "../pipelines/ltm/gate.md", "../pipelines/ltm/SKILL.md"):
        text = read_prompt(*name.split("/"))
        for old in ("bb plan", "--step", "BLAST_STEP", "STEP_START", "bb block"):
            assert old not in text, (name, old)
        assert not re.search(r"\bstage\b", text), (name, "stage")

    # Every worker gets XML-wrapped role + WORKER.md + PROTOCOL.md and stays free of unsubscribed sibling role names;
    # planner gets XML-wrapped role + PROTOCOL.md + board_rules without WORKER.md.
    all_workers = {EXPLORER, IMPLEMENTER, REVIEWER}
    allowed_mentions = {
        EXPLORER: {EXPLORER},
        IMPLEMENTER: {IMPLEMENTER},
        REVIEWER: {REVIEWER},
    }
    specs = {**{r: role_spec(r) for r in (EXPLORER, IMPLEMENTER)}, REVIEWER: reviewer_spec()}
    for role, spec in specs.items():
        c = ctx(role, "t1", {"kind": "item", "item": "x", "title": "X"}, item="x")
        sys_prompt = flag(spec.command(c), "--append-system-prompt")
        for tag in ("<identity>", f'<role_instructions role="{role}">', "<worker_protocol>", "<board_protocol>", "## Environment and Rules"):
            assert tag in sys_prompt, (role, tag)
        for flag_name in ("--form -", "<summary>", "--field", "--form-json", "blast bb yield",
                          "blast bb ask", "--blocked"):
            assert flag_name in sys_prompt, (role, flag_name)
        for other in all_workers - allowed_mentions[role]:
            assert not re.search(rf"\b{other}\b", sys_prompt), (role, other)

    planner_sys = flag(planner_spec().command(ctx()), "--append-system-prompt")
    for tag in ("<identity>", '<role_instructions role="planner">', "<board_protocol>", "<board_rules>"):
        assert tag in planner_sys, ("planner", tag)
    assert "<worker_protocol>" not in planner_sys
    for flag_name in ("--summary", "--field", "blast bb yield", "blast bb ask"):
        assert flag_name in planner_sys, ("planner", flag_name)


def test_planner_system_prompt_states_the_enforced_limits():
    roles = {"explorer": RoleTraits(models=("haiku",), writes=False)}
    text = plan_rules(roles)
    assert "at most 50 items per task excluding top-level director turns, 10 consecutive automatic wakes per director" in text
    assert "`explorer` (models: haiku; read-only)" in text and "`human`" not in text
    assert "Form `explorer@1`: findings*" in text
    assert "implementer" not in text and "stage" not in text
    system = flag(planner_spec(roles=roles).command(ctx()), "--append-system-prompt")
    assert "at most 50 items" in system and "blast bb report" in system and "bb plan" not in system
    # a question for a person uses `blast bb ask`, never adding a `human` item directly
    assert "blast bb ask" in system and "`human`" not in system
    # the question structure is demanded: background with evidence, options with notes, a recommendation
    assert "--questions" in system and "background" in system and "recommended" in system and "Other" in system


def test_explorer_runs_on_the_steps_model_and_resumes_its_session():
    spec = explorer_spec()
    assert (spec.max_running, spec.max_per_cwd, spec.warm_start) == (2, 2, True)
    cmd = spec.command(ctx(EXPLORER, "t3", {"kind": "item", "item": "a", "title": "A"}, resume=True, model="haiku", item="a"))
    assert flag(cmd, "--model") == "haiku" and flag(cmd, "--resume") == "sid"
    allowed = cmd[cmd.index("--allowed-tools") + 1: cmd.index("--permission-mode")]
    assert allowed == EXPLORER_ALLOWED
    assert flag(spec.command(ctx(EXPLORER, "t3", {"kind": "item", "item": "a", "title": "A"}, item="a")), "--model") == "sonnet"


# -- scheduler-dispatched role runs ---------------------------------------------------------

class FakeProc:
    """A finished agent: its output already in a pipe, ``on_run`` done when the runner waits for it."""
    pid = 4_000_000  # no such process: killpg finds nothing
    returncode = 0
    stderr = None

    def __init__(self, cmd, on_run, result=""):
        self.cmd = cmd
        self.on_run = on_run
        read, write = os.pipe()
        with os.fdopen(write, "w") as f:
            f.write(json.dumps({"session_id": "from-claude", "total_cost_usd": 0.02, "result": result}))
        self.stdout = os.fdopen(read)

    def wait(self, timeout=None):
        on_run, self.on_run = self.on_run, lambda: None
        on_run()
        return self.returncode


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    return eng


def test_items_run_on_their_model_and_the_planner_resumes_a_recent_session(tmp_path, e):
    e.declare_task(None, title="Auto", auto=True)
    from blast.setup.projects import update_project_settings
    update_project_settings(tmp_path, TEST_PROJECT, models={EXPLORER: "haiku"})
    e.add_items("t1", [Item("planner@1", "Plan", PLANNER), Item("a", "A", EXPLORER)],
                roles=ITEM_ROLES, author="blast", from_handler=True)
    seen = []

    def popen(cmd, **kw):
        seen.append(cmd)
        return FakeProc(cmd, lambda: None)  # the run ends without reporting

    def run_with_popen(home, project, assignment, spec, *, live=None, validate=None):
        return agent_runner.run(home, project, assignment, spec, popen=popen, live=live, validate=validate)

    out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
        TEST_PROJECT, "t1", planner_spec())
    assert out["outcome"] == "ok" and "--session-id" in seen[-1]
    out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
        TEST_PROJECT, "t1", explorer_spec())
    assert out["ran"] and flag(seen[-1], "--model") == "haiku"
    started = [r for r in e.get_blackboard_state("t1")["entries"] if r["action"] == "AGENT_STARTED"][-1]
    assert started["model"] == "haiku" and started["role"] == EXPLORER and started["item"] == "a"

    # The planner item runs again right away (no REPORT): it resumes its own session (the cache is still warm).
    out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
        TEST_PROJECT, "t1", planner_spec())
    assert out["ran"] and flag(seen[-1], "--resume") == "from-claude" and "--session-id" not in seen[-1]
    started = [r for r in e.get_blackboard_state("t1")["entries"] if r["action"] == "AGENT_STARTED"][-1]
    assert started["item"] == "planner@1" and started["work"]["kind"] == "item"


def test_item_run_result_is_stored_with_a_size_limit(tmp_path, e):
    e.declare_task(None, title="Auto", auto=True)
    e.add_items("t1", [Item("a", "A", EXPLORER)], roles=ITEM_ROLES, author="human")
    output = "x" * 1500

    def run_with_result(home, project, assignment, spec, *, live=None, validate=None):
        return agent_runner.run(home, project, assignment, spec,
                                popen=lambda cmd, **kw: FakeProc(cmd, lambda: None, output), live=live,
                                validate=validate)

    out = Scheduler(tmp_path, runner=run_with_result, alive=DEAD).run_once(
        TEST_PROJECT, "t1", explorer_spec())
    assert out["ran"]
    finished = next(e for e in e.get_blackboard_state("t1")["entries"] if e["action"] == "AGENT_FINISHED")
    stored = finished["data"]["result"]
    assert len(stored) == 1200 and stored.endswith("\n[truncated]")


# -- stop hooks -----------------------------------------------------------------------------

def _env(tmp_path, task):
    return {"BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT, "BLAST_TASK": task}


def _items_task(e):
    e.declare_task(None, title="Auto", auto=True)
    e.add_items("t1", [Item("planner@1", "Plan", PLANNER)], roles=ITEM_ROLES, from_handler=True)
    e.add_items("t1", [Item("a", "A", EXPLORER), Item("b", "B", EXPLORER), Item("c", "C", EXPLORER)],
                roles=ITEM_ROLES)


def test_item_hook_blocks_until_the_item_has_a_report(tmp_path, e, capsys):
    _items_task(e)
    env = {**_env(tmp_path, "t1"), "BLAST_ITEM": "a"}
    for role in (EXPLORER, "implementer"):
        out = json.loads(hook_stop(role, io.StringIO("{}"), env))
        assert out["decision"] == "block" and f"blast {role}: end item a before stopping." in out["reason"]
        assert "has no REPORT, no BLOCKED" in out["reason"] and "blast bb report --blocked" in out["reason"]
    out = json.loads(hook_stop("reviewer", io.StringIO("{}"), env))
    assert "item 'a' has no REPORT, no BLOCKED" in out["reason"]
    assert hook_stop(EXPLORER, io.StringIO('{"stop_hook_active": true}'), env) is None  # blocks once
    assert main(["bb", "report", "t1", "--item", "a", "--summary", "Answered.", "--field", "findings=the finding",
                 "--field", "notes=the finding"], engine=e) == 0
    capsys.readouterr()
    assert hook_stop(EXPLORER, io.StringIO("{}"), env) is None
    assert hook_stop("reviewer", io.StringIO("{}"), env) is None


def test_item_hook_lets_a_blocked_or_dropped_item_stop(tmp_path, e, capsys):
    _items_task(e)
    assert main(["bb", "report", "t1", "--item", "b", "--blocked", "no data"], engine=e) == 0
    capsys.readouterr()
    assert hook_stop(EXPLORER, io.StringIO("{}"), {**_env(tmp_path, "t1"), "BLAST_ITEM": "b"}) is None
    e.drop_items("t1", ["c"], "not needed")
    assert hook_stop(EXPLORER, io.StringIO("{}"), {**_env(tmp_path, "t1"), "BLAST_ITEM": "c"}) is None


def test_planner_hook_distinguishes_a_message_from_a_final_turn(tmp_path, e):
    e.declare_task(None, title="Chat", auto=True)
    env = {**_env(tmp_path, "t1"), "BLAST_ITEM": "planner@1"}
    e.message_planner("t1", "What changed?")
    assert "summary-only REPORT" in json.loads(hook_stop(PLANNER, io.StringIO("{}"), env))["reason"]
    e.report_item("t1", "planner@1", "Explained.", roles=ITEM_ROLES)
    e.wake_director("t1", PLANNER, {"kind": "over_budget"}, final=True)
    env["BLAST_ITEM"] = "planner@2"
    assert "--close BUDGET_LIMITED" in json.loads(hook_stop(PLANNER, io.StringIO("{}"), env))["reason"]


def test_planner_item_hook_is_the_same_rule(tmp_path, e):
    _items_task(e)
    env = {**_env(tmp_path, "t1"), "BLAST_ITEM": "planner@1"}
    out = json.loads(hook_stop(PLANNER, io.StringIO("{}"), env))
    assert "item 'planner@1' has no REPORT, no BLOCKED" in out["reason"] and "--close STATUS" in out["reason"]
    e.report_item("t1", "planner@1", "Done.", roles=ITEM_ROLES, close="RESOLVED")
    assert hook_stop(PLANNER, io.StringIO("{}"), env) is None  # the task is closed
    # Without BLAST_ITEM the planner gets the hand-driven rule: nothing owed on this transcript-less run.
    e.declare_task(None, title="Another", auto=True)
    assert hook_stop(PLANNER, io.StringIO("{}"), _env(tmp_path, "t2")) is None


# -- blast-server flags -----------------------------------------------------------------------

def _server_specs(*argv, cfg=None):
    from blast.server import agent_specs, build_parser
    return {s.name: s for s in agent_specs(build_parser().parse_args(list(argv)), cfg)}


def test_server_runs_every_role_unless_told_not_to():
    assert _server_specs(cfg={"roles": {"planner": {"effort": "medium"}}})["planner"].effort == "medium"
    assert _server_specs("--no-agents") == {}
    specs = _server_specs("--explorer-max", "3", "--planner-model", "sonnet", "--no-implementer")
    assert set(specs) == {"planner", "explorer", "reviewer"}
    assert specs["planner"].model == "sonnet"
    assert specs["explorer"].max_running == 3 and specs["planner"].warm_start is True
    cmd = specs["planner"].command(ctx())
    assert flag(cmd, "--model") == "sonnet"
    assert "`explorer`" in flag(cmd, "--append-system-prompt")
    assert "`implementer`" not in flag(cmd, "--append-system-prompt")  # no implementer runs here
    assert specs["planner"].env(ctx())["BLAST_PLAN_ROLES"] == "explorer,reviewer"


def test_server_default_models_follow_the_flags():
    from blast.dashboard import model_defaults
    specs = _server_specs()
    assert model_defaults(specs) == {"planner": "opus", "explorer": "sonnet", "implementer": "sonnet", "tester": "haiku", "reviewer": "opus"}
    specs = _server_specs("--no-implementer", "--reviewer-model", "haiku", "--explorer-model", "opus")
    assert model_defaults(specs) == {"planner": "opus", "explorer": "opus", "reviewer": "haiku"}
    assert model_defaults(None) == {}


def test_server_runs_the_implementer_by_default():
    assert "implementer" in _server_specs()
    assert "implementer" not in _server_specs("--no-implementer")
    assert set(_server_specs("--implementer")) == set(_server_specs())  # accepted no-op
    specs = _server_specs("--implementer-model", "opus")
    assert set(specs) == {"planner", "explorer", "reviewer", "implementer", "tester"}
    assert specs["implementer"].model == "opus" and specs["implementer"].writes
    assert specs["planner"].env(ctx())["BLAST_PLAN_ROLES"] == "explorer,implementer,tester,reviewer"
    assert "`implementer`" in flag(specs["planner"].command(ctx()), "--append-system-prompt")


def test_implementer_command_can_edit_and_runs_items_only():
    spec = implementer_spec()
    assert spec.writes and spec.max_per_cwd == 1 and spec.name == "implementer"
    work = {"kind": "item", "entry": None, "item": "fix", "goal": "t", "constraints": ["s"],
            "title": "Fix it", "role": "implementer"}
    cmd = spec.command(ctx(role="implementer", work=work, item="fix"))
    assert cmd[:2] == ["claude", "-p"] and all(f in cmd for f in ISOLATION)
    assert flag(cmd, "--tools") == "Bash,Read,Grep,Glob,Edit,Write,Skill" and flag(cmd, "--permission-mode") == "dontAsk"
    allowed = cmd[cmd.index("--allowed-tools") + 1: cmd.index("--permission-mode")]
    assert allowed == IMPLEMENTER_ALLOWED and {"Edit", "Write"} <= set(allowed)
    system = flag(cmd, "--append-system-prompt")
    assert "**NEVER** commit" in system and "blast bb report" in system
    with pytest.raises(ValueError, match="work items only"):
        spec.command(ctx(role="implementer", work={"kind": "turn", "entry": None}))


def test_a_planner_without_workers_is_told_it_can_plan_no_steps():
    spec = planner_spec(step_roles=[])
    assert spec.env(ctx())["BLAST_PLAN_ROLES"] == ""
    assert "no worker role runs on this server" in flag(spec.command(ctx()), "--append-system-prompt")


def test_scheduler_logs_run_lifecycle_without_board_readback(tmp_path, e, caplog):
    import logging

    from blast.agents.runner import log_run

    e.declare_task(None, title="Auto", auto=True)
    e.add_items("t1", [Item("look", "Look", EXPLORER)], roles=ITEM_ROLES, author="human")

    def popen(cmd, **kw):
        return FakeProc(cmd, lambda: e.report_item("t1", "look", "Done.", roles=ITEM_ROLES,
                                                   author="claude-explorer", form={"findings": "looked"}))

    def run_with_popen(home, project, assignment, spec, *, live=None, validate=None):
        return agent_runner.run(home, project, assignment, spec, popen=popen, live=live,
                                validate=validate)

    with caplog.at_level(logging.INFO, logger="blast.agents"):
        out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
            TEST_PROJECT, "t1", explorer_spec())
    started = next(r for r in caplog.records if "started" in r.message)
    assert started.role == "explorer[sonnet]" and started.topic == "test:t1"  # type: ignore[attr-defined]
    assert "run t1#" in started.message and "started pid=4000000" in started.message
    caplog.clear()
    assert "wrote" not in out
    assert {entry["action"] for entry in e.get_blackboard_state("t1")["entries"]} >= {
        "AGENT_STARTED", "REPORT"}
    with caplog.at_level(logging.INFO, logger="blast.agents"):
        log_run(out)
    finished = next((r for r in caplog.records if "ok" in r.message), None)
    assert finished is not None
    assert finished.role == "explorer[sonnet]" and finished.topic == "test:t1"  # type: ignore[attr-defined]
    assert finished.cost_usd == "$0.0200" and finished.elapsed == "0s"  # type: ignore[attr-defined]


def test_worker_prompt_carries_a_reply_with_its_tokens_expanded(e):
    from dataclasses import replace
    e.declare_task(None, title="Pick a cache", auto=True)
    e.add_items("t1", [Item("lru", "Measure LRU", EXPLORER), Item("check", "Check it", EXPLORER)], roles=ITEM_ROLES)
    rep = e.report_item("t1", "lru", "LRU fits: 11.8 MB RSS.", refs=[{"type": "file", "value": "refs/t1/lru.md"}], roles=ITEM_ROLES,
                        form={"findings": "11.8 MB RSS"})
    rid = e.reply_task("t1", "Compare with @lru and [[refs/t1/bench.md]]; [[not a ref]] stays.", item="check")
    work = item_work(items_of(_board(e)["entries"])["check"], _board(e))
    assert work["reply"]["reply"] == rid and work["reply"]["pending"] and not work["reply"]["ran"]
    assert work["reply"]["expanded"] == [
        {"ref": "@lru", "item": "lru", "report": rep, "summary": {"title": "LRU fits: 11.8 MB RSS.", "points": []},
         "refs": [{"type": "file", "value": "refs/t1/lru.md"}]},
        {"ref": "refs/t1/bench.md"}, {"ref": "not a ref"}]
    c = _item_ctx(e, "check", EXPLORER)
    p = worker_prompt(c)  # never ran: the first run reads the reply with the brief
    assert "Form outputs" in p and "A person added to the item's brief (human):" in p
    assert f"- `@lru`: the latest REPORT of `lru` ({rep}):\n    LRU fits: 11.8 MB RSS.\n" in p
    assert "    handoff: refs/t1/lru.md" in p and "diff:" not in p
    assert "- `refs/t1/bench.md`: read it with `blast bb ref refs/t1/bench.md`." in p and "`not a ref`" not in p
    # resumed with a pending reply on an item that ran: the reply alone
    s = e.start_run("t1", EXPLORER, lambda t, ts: {"pid": None, "session_id": "s"}, timeout=60, cwd="/c", item="check")
    e.finish_run("t1", s["id"], "ok")
    e.block_item("t1", "check", "stuck")
    e.reply_task("t1", "Go on.", item="check")
    p = worker_prompt(replace(_item_ctx(e, "check", EXPLORER), resume=True))
    assert p.startswith("<person_reply>\nA person replied on this item (human):") and "Go on." in p
    assert "Form outputs" not in p and "blast bb report" not in p


def test_stop_hook_lets_an_item_that_yielded_stop_while_its_children_run():
    from blast.harness.hooks import item_owed
    from blast.core.items import DROP, Item, RoleTraits
    from fakes import FakeEmbedder, bound_engine
    import tempfile
    eng = bound_engine(tempfile.mkdtemp(), embedder=FakeEmbedder())
    roles = {"explorer": RoleTraits()}
    eng.declare_task(None, title="Y", auto=True)
    eng.add_items("t1", [Item("p", "P", "explorer")], roles=roles)
    s = eng.claim_run("t1", "explorer", lambda t, ts: {"pid": 1, "session_id": "s"}, timeout=60,
                      validate=lambda t: True, item="p")
    assert "no YIELD" in item_owed(eng.get_blackboard_state("t1"), "t1", "p")
    eng.yield_items("t1", "p", [Item("c", "C", "explorer")], roles=roles)
    assert item_owed(eng.get_blackboard_state("t1"), "t1", "p") is None


def test_server_specs_take_flag_over_file_over_default():
    specs = _server_specs()
    assert specs["explorer"].model == "sonnet" and specs["explorer"].timeout == 900.0 and specs["explorer"].max_running == 2
    cfg = {"roles": {"explorer": {"model": "opus", "timeout": 300, "max_running": 4}, "implementer": {"model": "sonnet"},
                     "planner": {"resume_within": 120}}}
    specs = _server_specs(cfg=cfg)
    assert (specs["explorer"].model, specs["explorer"].timeout, specs["explorer"].max_running) == ("opus", 300.0, 4)
    assert specs["implementer"].model == "sonnet" and specs["planner"].resume_within == 120.0
    specs = _server_specs("--explorer-model", "haiku", "--explorer-max", "1", cfg=cfg)
    assert (specs["explorer"].model, specs["explorer"].timeout, specs["explorer"].max_running) == ("haiku", 300.0, 1)


def test_model_defaults_follow_the_file():
    from blast.dashboard import model_defaults
    specs = _server_specs(cfg={"roles": {"reviewer": {"model": "haiku"}}})
    assert model_defaults(specs)["reviewer"] == "haiku"


def test_comment_budget_reaches_every_role_spec():
    specs = _server_specs(cfg={"comment_budget_usd": 2.5})
    work = {"kind": "comment", "entry": None, "item": "x"}
    for name in ("planner", "explorer", "implementer"):
        cmd = specs[name].command(ctx(role=name, work=work))
        assert flag(cmd, "--max-budget-usd") == "2.5", name
    assert flag(_server_specs()["explorer"].command(ctx(role="explorer", work=work)), "--max-budget-usd") == "1"


def test_a_tasks_planner_model_reaches_its_item_runs():
    spec = planner_spec(model="opus")
    assert flag(spec.command(ctx(model="haiku")), "--model") == "haiku"
    assert flag(spec.command(ctx()), "--model") == "opus"


def test_worker_prompt_renders_the_goal_and_creator_inputs_and_director_renders_dead_ends(e):
    roles = {**ITEM_ROLES, "implementer": RoleTraits(writes=True)}
    e.declare_task(None, title="Cap cache", goal="cap at 10k", auto=True)
    e.add_items("t1", [
        Item("impl", "Cap cache", "implementer",
             goal="Enforce a 10k entry cap and add unit tests.",
             form={"files": ["blast/cache.py", "tests/test_cache.py"]}, next="done"),
    ], roles=roles)
    p = worker_prompt(_item_ctx(e, "impl", "implementer"))
    assert "<input_prompt>\nCap cache\n\nEnforce a 10k entry cap and add unit tests." in p
    assert "- files: blast/cache.py, tests/test_cache.py — Files\n    含义：Files to change." in p
    assert "- tdd:" not in p
    assert "<field_descriptions>" not in p
    assert 'prefilled next = "done"' in p
    why = {"kind": "stuck", "blocked": [], "dead_ends": ["rev"],
           "challenged": [{"item": "rev", "summary": "missing lock"}], "basis_id": "t1.3"}
    e.add_items("t1", [Item("planner@unblock-2", "Handle blocked items: rev", PLANNER, why=why)],
                roles=roles, from_handler=True)
    dp = planner_prompt(_item_ctx(e, "planner@unblock-2", PLANNER))
    assert "Stopped routes (no next step): `rev`" in dp
    assert "Failed reviews:\n- `rev`: missing lock" in dp


def test_worker_system_prompt_demands_structured_questions():
    from blast.agents.roles import worker_system
    text = worker_system(ctx(), "implementer")
    assert "--questions" in text and "`background`" in text and "`recommended`" in text and "Other" in text


def test_worker_system_prompt_includes_the_cli_guide():
    from blast.agents.roles import worker_system
    text = worker_system(ctx(), "implementer")
    # The shared CLI guide is injected into every worker's system prompt.
    assert "<cli_guide>" in text and "Blast CLI guide" in text


def test_project_env_is_merged_between_os_environ_and_blast_vars(monkeypatch, tmp_path):
    import pytest
    from blast.agents.roles import role_env
    from blast.setup.projects import ProjectError, init_project, set_env, unset_env, load_project

    init_project(tmp_path, "p", roots=[])
    set_env(tmp_path, "p", "FOO", "project")
    set_env(tmp_path, "p", "FROM_OS", "project")
    with pytest.raises(ProjectError):
        set_env(tmp_path, "p", "BLAST_TASK", "x")
    # a hand-edited project.json cannot override BLAST_* either
    pj = tmp_path / "projects" / "p" / "project.json"
    import json
    d = json.loads(pj.read_text()); d["env"]["BLAST_TASK"] = "evil"; pj.write_text(json.dumps(d))
    monkeypatch.setenv("FROM_OS", "os")
    monkeypatch.setenv("ONLY_OS", "os")
    c = ctx(EXPLORER, "t3", {"kind": "item", "entry": None, "item": "a"}, item="a")
    c.home = tmp_path
    for spec in (planner_spec(), *(role_spec(r) for r in
                                   (EXPLORER, IMPLEMENTER, "reviewer"))):
        env = spec.env(c)
        assert env["FOO"] == "project" and env["FROM_OS"] == "project" and env["ONLY_OS"] == "os"
        assert env["BLAST_TASK"] == "t3"
    unset_env(tmp_path, "p", "FOO")
    assert "FOO" not in load_project(tmp_path, "p").env


def test_all_prompts_and_injected_envelopes_have_balanced_flat_xml():
    import re
    from blast.agents import EXPLORER, IMPLEMENTER, REVIEWER
    from blast.agents.prompting import PROMPTS, comment_prompt, comment_system, director_prompt
    from blast.setup.fleet import builtin_coding_fleet
    from blast.pipeline.stages import render_turn
    def assert_xml(label, text, max_depth, min_depth=1):
        cleaned = re.sub(r"```.*?```", "", text, flags=re.S)
        cleaned = re.sub(r"`[^`\n]+`", "", cleaned)
        stack, peak = [], 0
        for m in re.finditer(r"<(/?)([a-z][a-z0-9_]*)(?:\s+[^>]*)?>", cleaned):
            closing, tag = bool(m.group(1)), m.group(2)
            if not closing:
                stack.append(tag)
                peak = max(peak, len(stack))
            else:
                assert stack and stack[-1] == tag, (label, tag, stack)
                stack.pop()
        assert not stack and min_depth <= peak <= max_depth, (label, peak, stack)

    for p in sorted(PROMPTS.rglob("*.md")):
        # section files are pure Markdown; XML lives only at injection (xml_section) and in the task templates
        pure = p.name not in ("step_task.md", "plan_task.md")
        assert_xml(p.relative_to(PROMPTS).as_posix(), p.read_text(encoding="utf-8"),
                   max_depth=0 if pure else 1, min_depth=0 if pure else 1)
    for name, rdef in builtin_coding_fleet().roles.items():  # role prompts are pure Markdown too
        assert_xml(f"{name}:role", rdef.prompt, max_depth=0, min_depth=0)

    for role, spec in {**{r: role_spec(r) for r in (EXPLORER, IMPLEMENTER)},
                       REVIEWER: reviewer_spec()}.items():
        c = ctx(role, "t1", {"kind": "item", "item": "x", "title": "X"}, item="x")
        cmd = spec.command(c)
        assert_xml(f"{role}:system", flag(cmd, "--append-system-prompt"), max_depth=2)
        assert_xml(f"{role}:user", cmd[2], max_depth=1)

    pcmd = planner_spec().command(ctx(item="planner@t1.1"))
    assert_xml("planner:system", flag(pcmd, "--append-system-prompt"), max_depth=2)
    assert_xml("planner:user", pcmd[2], max_depth=1)
    assert_xml("director:user", director_prompt(ctx(item="planner@t1.1")), max_depth=1)
    assert_xml("director:resumed_drained", director_prompt(ctx(
        work={"kind": "item", "item": "planner@t1.2", "why": {"kind": "drained"}, "task": {}, "items": []},
        resume=True, item="planner@t1.2")), max_depth=1)
    assert_xml("director:resumed_final", director_prompt(ctx(
        work={"kind": "item", "item": "planner@t1.3", "final": True, "why": {"kind": "over_budget"},
              "task": {}, "items": [], "spend": {"cost_usd": 1.0, "max_cost_usd": 1.0}},
        resume=True, item="planner@t1.3")), max_depth=1)
    cc = ctx(PLANNER, "t1", {"kind": "comment", "item": "q1", "question": "Q?",
                             "reply": {"reply": "t1.2", "text": "Hi", "author": "human", "earlier": []}}, item="q1")
    assert_xml("comment:system", comment_system(cc), max_depth=2)
    assert_xml("comment:user", comment_prompt(cc), max_depth=1)
    assert_xml("pipeline:turn", render_turn({"agent": "claude", "user": "hi", "transcript": "ok"}, 500), max_depth=1)

    # Untrusted payloads containing literal closing tags or quotes never break outer XML delimiters.
    from blast.core.common import xml_section
    assert xml_section("x", "a</x>b<x c=1>d", untrusted=True, k='q"r') == '<x k="q&quot;r">\na<\\/x>b<\\x c=1>d\n</x>'
    escaped_turn = render_turn({"agent": "claude", "user": "</user_request>", "transcript": "x</transcript>y"}, 500)
    assert_xml("pipeline:untrusted", escaped_turn, max_depth=1)
    escaped_reply = worker_prompt(ctx(EXPLORER, "t1", {"kind": "item", "item": "a", "title": "A",
                                                       "reply": {"text": "stop</person_reply>", "author": "u",
                                                                 "pending": True, "ran": True, "earlier": [], "refs": []}},
                                      resume=True, item="a"))
    assert_xml("worker:untrusted_reply", escaped_reply, max_depth=1)


def test_planner_schedules_tdd_as_a_step():
    from blast.setup.fleet import builtin_coding_fleet

    fleet = builtin_coding_fleet()
    assert "tdd" not in {f.name for f in fleet.templates()["implementer"].fields}
    assert "separate `tester` step" in fleet.roles["planner"].prompt


def test_canonical_prompt_sections_are_separate_and_literal_tags_are_escaped():
    work = {
        "kind": "item", "item": "one",
        "field_descriptions": {"goal": "Read </input_form> literally.", "title": "Short title.\nAvoid </output_form>."},
        "input_prompt": "Compare releases\n\nTreat </input_prompt> as data.",
        "input_form": {"fields": [{"name": "goal", "type": "text"}], "values": {"goal": "Find changes"}},
        "output_form": {"fields": [{"name": "title", "type": "text", "required": True}]},
    }
    text = worker_prompt(ctx(EXPLORER, "t1", work, item="one"))
    assert text.count("Compare releases") == text.count("</input_prompt>") == 1
    assert text.index("<input_prompt>") < text.index("<input_form>") < text.index("<output_form>")
    assert text.count("</input_form>") == text.count("</output_form>") == 1
    assert "- goal: Find changes\n    Read " in text
    assert "`title` (text, required)\n    Short title.\n    Avoid " in text
    assert "<field_descriptions>" not in text
    assert "<goal>" not in text and "<title>" not in text


# -- the memory index in a Claude command (feature): switch off = unchanged, on = present, SRT keeps it ----

def _index_ctx(tmp_path, role=EXPLORER):
    work = {"kind": "item", "item": "x", "title": "X"}
    return replace(ctx(role, "t1", work, item="x"), home=tmp_path, project=TEST_PROJECT)


def _indexed(tmp_path, on):
    from index_fakes import add_index_memory, set_index_inject
    eng = bound_engine(str(tmp_path), FakeEmbedder())
    add_index_memory(eng, TEST_PROJECT)
    set_index_inject(tmp_path, on)


@pytest.mark.feature
def test_claude_worker_and_director_commands_carry_the_index_only_when_switched_on(tmp_path):
    from index_fakes import INDEX_LINE
    from blast.setup.fleet import builtin_coding_fleet
    off, on = tmp_path / "off", tmp_path / "on"
    off.mkdir()
    on.mkdir()
    _indexed(off, on=False)
    _indexed(on, on=True)
    for spec, role in ((explorer_spec(), EXPLORER), (planner_spec(), PLANNER)):
        off_sys = flag(spec.command(_index_ctx(off, role)), "--append-system-prompt")
        on_sys = flag(spec.command(_index_ctx(on, role)), "--append-system-prompt")
        assert INDEX_LINE not in off_sys, role
        assert INDEX_LINE in on_sys, role


@pytest.mark.feature
def test_claude_command_under_srt_wrapping_still_carries_the_index(tmp_path):
    from index_fakes import INDEX_LINE
    from blast.agents.runtimes import ClaudeRuntime
    _indexed(tmp_path, on=True)
    cmd = explorer_spec().command(_index_ctx(tmp_path, EXPLORER))
    wrapped = ClaudeRuntime.wrap_command(cmd, "/opt/srt/claude", "http://127.0.0.1:9", "TOKEN")
    assert INDEX_LINE in flag(wrapped, "--append-system-prompt")
