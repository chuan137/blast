"""The planner and explorer roles: commands, prompts, model choice, fresh sessions, stop hooks."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from blast.agents import EXPLORER, PLANNER
from blast.agents import runner as agent_runner
from blast.agents.roles import (
    EXPLORER_ALLOWED,
    PLANNER_ALLOWED,
    explorer_prompt,
    explorer_spec,
    plan_rules,
    planner_prompt,
    planner_spec,
)
from blast.agents.runner import RunContext
from blast.cli import _plan_next, main
from blast.core.plans import PlanLimits, StepRole
from blast.core.projects import add_root
from blast.harness.hooks import hook_stop
from blast.harness.scheduler import Scheduler
from blast.reviewer.role import ISOLATION
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731


def ctx(role=PLANNER, task="t1", work=None, resume=False, model=None):
    return RunContext(home=Path("/h"), project="p", task=task, role=role, author=f"claude-{role}", cwd="/c",
                      work=work or {"kind": "plan", "entry": None}, session_id="sid", resume=resume, model=model)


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
    assert flag(cmd, "--tools") == "Bash,Read,Grep,Glob" and flag(cmd, "--permission-mode") == "dontAsk"
    allowed = cmd[cmd.index("--allowed-tools") + 1: cmd.index("--permission-mode")]
    assert allowed == PLANNER_ALLOWED and "Bash(blast bb:*)" in allowed
    assert flag(cmd, "--model") == "opus"
    hook = json.loads(flag(cmd, "--settings"))["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert hook.endswith("-m blast.agents hook-stop planner")
    assert planner_spec().name == PLANNER


def test_planner_resumes_only_a_recent_session():
    spec = planner_spec()
    assert spec.resume is True and spec.resume_within == 300.0
    cmd = spec.command(ctx(resume=True))
    assert flag(cmd, "--resume") == "sid" and "--session-id" not in cmd


def test_planner_prompt_says_why_it_was_started():
    assert "has no plan running" in planner_prompt(ctx())
    p = planner_prompt(ctx(work={"kind": "failed", "failed": ["t3", "t4"], "entry": None}))
    assert "(failed)" in p and "t3, t4 used up their retries" in p
    p = planner_prompt(ctx(work={"kind": "escalated", "entry": {"decision": "escalate",
                                                                 "summary": "c gives no numbers.\n\nDetails."}}))
    assert "the plan was escalated: c gives no numbers." in p
    p = planner_prompt(ctx(work={"kind": "finish", "entry": {"decision": "give_up"}}))
    assert "says give_up" in p


def test_planner_is_the_only_plan_decision_maker():
    system = flag(planner_spec().command(ctx()), "--append-system-prompt")
    assert "You are the only decision maker" in system
    assert "The scheduler starts" in system and "it does not judge their results" in system


def test_step_runs_get_the_step_procedure():
    from blast.reviewer import reviewer_spec

    cmd = explorer_spec().command(ctx(EXPLORER, "t3", {"kind": "step", "entry": None}))
    assert "Do plan step" in cmd[2] and "explorer" in cmd[2] and "Explorer step" in flag(cmd, "--append-system-prompt")
    cmd = reviewer_spec().command(ctx("reviewer", "t4", {"kind": "step", "entry": None}, model="haiku"))
    assert "Do plan step" in cmd[2] and "reviewer" in cmd[2] and "Reviewer step" in flag(cmd, "--append-system-prompt")
    assert flag(cmd, "--model") == "haiku"
    cmd = explorer_spec().command(ctx(EXPLORER, "t3", {"kind": "turn", "entry": None}))
    assert "Explorer turn" in flag(cmd, "--append-system-prompt")  # a task driven by hand


def test_planner_system_prompt_states_the_enforced_limits():
    limits = PlanLimits(max_stages=2, roles={"explorer": StepRole(models=("haiku",), writes=False)})
    text = plan_rules(limits)
    assert "at most 2 stages" in text and "`explorer` (models: haiku; read-only)" in text
    assert "implementer" not in text
    system = flag(planner_spec(limits=limits).command(ctx()), "--append-system-prompt")
    assert "at most 2 stages" in system and "blast bb plan --decision plan" in system


def test_explorer_runs_on_the_steps_model_and_resumes_its_session():
    spec = explorer_spec()
    assert (spec.max_running, spec.max_per_cwd, spec.resume) == (2, 2, True)
    cmd = spec.command(ctx(EXPLORER, "t3", {"kind": "turn", "entry": None}, resume=True, model="haiku"))
    assert flag(cmd, "--model") == "haiku" and flag(cmd, "--resume") == "sid"
    allowed = cmd[cmd.index("--allowed-tools") + 1: cmd.index("--permission-mode")]
    assert allowed == EXPLORER_ALLOWED
    assert flag(spec.command(ctx(EXPLORER, "t3", {"kind": "turn", "entry": None})), "--model") == "sonnet"


def test_explorer_prompts():
    assert explorer_prompt(ctx(EXPLORER, "t3", {"kind": "turn", "entry": None})) == "Take one explorer turn on blast task t3."
    p = explorer_prompt(ctx(EXPLORER, "t3", {"kind": "finish", "entry": {"action": "SPIKE_RESULT", "id": "t3.2"}}))
    assert "SPIKE_RESULT t3.2" in p and "resolve on STOP" in p


# -- scheduler-dispatched role runs ---------------------------------------------------------

class FakeProc:
    pid = 4_000_000  # no such process: killpg finds nothing
    returncode = 0
    stdout = None
    stderr = None

    def __init__(self, cmd, on_run):
        self.cmd = cmd
        self.on_run = on_run

    def communicate(self, timeout=None):
        self.on_run()
        return json.dumps({"session_id": "from-claude", "total_cost_usd": 0.02}), ""

    def wait(self):
        return self.returncode


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("why")
    return eng


def test_steps_run_on_their_model_and_the_planner_resumes_a_recent_session(tmp_path, e):
    e.declare_task(None, title="Auto", auto=True)
    seen = []

    def popen(cmd, **kw):
        seen.append(cmd)
        if "planner" in flag(cmd, "--settings"):
            def plan():
                e.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], author="claude-planner",
                              stages=[{"id": "s1", "steps": [{"id": "a", "role": "explorer", "model": "haiku",
                                                              "title": "A", "target": "a"}]}])
            return FakeProc(cmd, plan)
        # Step runs on t1 (parent task); step workers don't use turns
        return FakeProc(cmd, lambda: None)  # explorer run ends without reporting

    popen_impl = {"call": popen}

    def run_with_popen(home, project, assignment, spec, *, live=None, validate=None):
        return agent_runner.run(home, project, assignment, spec, popen=popen_impl["call"],
                                live=live, validate=validate)

    out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
        TEST_PROJECT, "t1", planner_spec())
    assert out["outcome"] == "ok" and "--session-id" in seen[-1]
    # Now the explorer step "a" should be due on t1
    out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
        TEST_PROJECT, "t1", explorer_spec())
    assert out["ran"] and flag(seen[-1], "--model") == "haiku"
    started = [r for r in e.get_blackboard_state("t1")["entries"] if r["action"] == "AGENT_STARTED"][-1]
    assert started["model"] == "haiku" and started["role"] == EXPLORER
    assert started["plan"] == e.plan_status("t1")["plan"]["id"] and started["step"] == "a"

    # The planner runs again right away: it resumes its own session (the cache is still warm).
    e.report_step("t1", "a", "Done.", refs=["refs/note.md"], author="claude-explorer")
    popen_impl["call"] = lambda cmd, **kw: seen.append(cmd) or FakeProc(
        cmd, lambda: e.record_plan("t1", "done", "Done.", refs=["refs/note.md"]))
    out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
        TEST_PROJECT, "t1", planner_spec())
    assert out["ran"] and flag(seen[-1], "--resume") == "from-claude" and "--session-id" not in seen[-1]
    started = [r for r in e.get_blackboard_state("t1")["entries"] if r["action"] == "AGENT_STARTED"][-1]
    assert started["work"]["kind"] in ("stage_done", "step")  # planner or step run


def test_step_run_result_is_stored_with_a_size_limit(tmp_path, e):
    e.declare_task(None, title="Auto", auto=True)
    e.record_plan("t1", "plan", "Go.", author="claude-planner", refs=["refs/note.md"],
                  stages=[{"id": "s1", "steps": [
                      {"id": "a", "role": EXPLORER, "title": "A", "target": "A"}]}])
    output = "x" * 1500

    class ResultProc(FakeProc):
        def communicate(self, timeout=None):
            return json.dumps({"session_id": "from-claude", "total_cost_usd": 0.02, "result": output}), ""

    def run_with_result(home, project, assignment, spec, *, live=None, validate=None):
        return agent_runner.run(home, project, assignment, spec,
                                popen=lambda cmd, **kw: ResultProc(cmd, lambda: None), live=live,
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


def test_planner_hook_blocks_until_the_task_needs_nothing_from_it(tmp_path, e):
    e.declare_task(None, title="Auto", auto=True)
    out = json.loads(hook_stop(PLANNER, io.StringIO("{}"), _env(tmp_path, "t1")))
    assert out["decision"] == "block" and "no plan running" in out["reason"]
    assert hook_stop(PLANNER, io.StringIO('{"stop_hook_active": true}'), _env(tmp_path, "t1")) is None
    e.record_plan("t1", "done", "Nothing to do.")  # closes the task: nobody owes anything
    assert hook_stop(PLANNER, io.StringIO("{}"), _env(tmp_path, "t1")) is None


def test_planner_due_ignores_its_own_active_run(tmp_path, e):
    e.declare_task(None, title="Auto", auto=True)
    e.start_run("t1", PLANNER, lambda task, tasks: {"pid": os.getpid(), "session_id": "s"},
                timeout=600)

    out = json.loads(hook_stop(PLANNER, io.StringIO("{}"), _env(tmp_path, "t1")))
    assert out["decision"] == "block"
    assert "no plan running" in out["reason"]
    tasks = e.get_blackboard_state()["tasks"]
    assert "no plan running" in _plan_next(tasks["t1"], tasks)


def test_step_hooks_block_until_the_step_reports(tmp_path, e, capsys):
    from blast.reviewer import hook_stop as reviewer_hook

    e.declare_task(None, title="Auto", auto=True)
    pid = e.record_plan("t1", "plan", "Go.", refs=["refs/note.md"], stages=[{"id": "s1", "steps": [
        {"id": "a", "role": "explorer", "title": "A", "target": "a"},
        {"id": "r", "role": "reviewer", "title": "R", "target": "r"}]}])
    # Write a STEP_START so the hook sees an active step
    e.start_step("t1", "a", plan_id=pid, stage_id="s1", stage_index=0, role="explorer", model=None)
    env_with_step = {**_env(tmp_path, "t1"), "BLAST_STEP": "a"}
    out = json.loads(hook_stop(EXPLORER, io.StringIO("{}"), env_with_step))
    assert "has no report" in out["reason"] and "blast bb report" in out["reason"]
    # report via blast bb report t1 --step a
    import os
    os.environ["BLAST_STEP"] = "a"  # so the CLI picks it up
    assert main(["bb", "report", "t1", "--step", "a", "--summary", "Answered.", "--handoff", "the finding"],
                engine=e) == 0
    capsys.readouterr()
    assert hook_stop(EXPLORER, io.StringIO("{}"), env_with_step) is None


def test_explorer_hook_on_a_hand_driven_task_keeps_the_turn_rule(tmp_path, e, capsys):
    e.declare_task(None, title="By hand")
    transcript = tmp_path / "t.jsonl"
    assert main(["bb", "record", "t1", "--kind", "spike", "--summary", "Found it."], engine=e) == 0
    transcript.write_text(capsys.readouterr().out)
    out = json.loads(hook_stop(EXPLORER, io.StringIO(json.dumps({"transcript_path": str(transcript)})),
                               _env(tmp_path, "t1")))
    assert "has no decider check" in out["reason"]


def test_plan_note_text_becomes_a_ref(tmp_path, e, capsys):
    e.declare_task(None, title="Auto", auto=True)
    assert main(["bb", "plan", "t1", "--decision", "ask", "--summary", "Need a call.",
                 "--question", "Dependency ok?", "--note", "Considered vendoring; too big."], engine=e) == 0
    rec = e.get_blackboard_state("t1")["entries"][-1]
    assert rec["refs"] == [f"refs/{rec['id']}-note.md"]
    assert (e.project_dir / rec["refs"][0]).read_text() == "Considered vendoring; too big.\n"


# -- blast-server flags -----------------------------------------------------------------------

def _server_specs(*argv):
    from blast.server import agent_specs, build_parser
    return {s.name: s for s in agent_specs(build_parser().parse_args(list(argv)))}


def test_server_runs_every_role_unless_told_not_to():
    assert _server_specs("--no-agents") == {}
    specs = _server_specs("--explorer-max", "3", "--planner-model", "sonnet")
    assert set(specs) == {"planner", "explorer", "reviewer"}
    assert specs["planner"].model == "sonnet"
    assert specs["explorer"].max_running == 3 and specs["planner"].resume is True
    cmd = specs["planner"].command(ctx())
    assert flag(cmd, "--model") == "sonnet"
    assert "`explorer`" in flag(cmd, "--append-system-prompt")
    assert "`implementer`" not in flag(cmd, "--append-system-prompt")  # no implementer runs here
    assert specs["planner"].env(ctx())["BLAST_PLAN_ROLES"] == "explorer,reviewer"


def test_a_planner_without_workers_is_told_it_can_plan_no_steps():
    spec = planner_spec(step_roles=[])
    assert spec.env(ctx())["BLAST_PLAN_ROLES"] == ""
    assert "no worker role runs on this server" in flag(spec.command(ctx()), "--append-system-prompt")


def test_the_cli_refuses_steps_for_roles_that_do_not_run(tmp_path, e, capsys, monkeypatch):
    e.declare_task(None, title="Auto", auto=True)
    monkeypatch.setenv("BLAST_PLAN_ROLES", "explorer")
    stages = json.dumps([{"id": "s1", "steps": [{"id": "a", "role": "implementer", "title": "A", "target": "a"}]}])
    code = main(["bb", "plan", "t1", "--decision", "plan", "--summary", "Go.", "--note", "n", "--stages", stages],
                engine=e)
    assert code == 3 and "role 'implementer' is not available (roles: explorer)" in capsys.readouterr().err
    stages = stages.replace("implementer", "explorer")
    assert main(["bb", "plan", "t1", "--decision", "plan", "--summary", "Go.", "--note", "n", "--stages", stages],
                engine=e) == 0


def test_scheduler_logs_run_lifecycle_without_board_readback(tmp_path, e, caplog):
    import logging

    from blast.agents.runner import log_run

    e.declare_task(None, title="Auto", auto=True)

    def popen(cmd, **kw):
        if "planner" in flag(cmd, "--settings"):
            return FakeProc(cmd, lambda: e.record_plan(
                "t1", "plan", "Go.", refs=["refs/note.md"], author="claude-planner",
                stages=[{"id": "a", "steps": [{"id": "look", "role": "explorer", "title": "A", "target": "a"}]}]))

        pid_ref = []  # capture plan entry id written by planner

        def work():
            e.report_step("t1", "look", "Done.", refs=["refs/note.md"], author="claude-explorer")
        return FakeProc(cmd, work)

    def run_with_popen(home, project, assignment, spec, *, live=None, validate=None):
        return agent_runner.run(home, project, assignment, spec, popen=popen, live=live,
                                validate=validate)

    out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
        TEST_PROJECT, "t1", planner_spec())
    assert "wrote" not in out
    with caplog.at_level(logging.INFO, logger="blast.agents"):
        out = Scheduler(tmp_path, runner=run_with_popen, alive=DEAD).run_once(
            TEST_PROJECT, "t1", explorer_spec())
    started = next(r for r in caplog.records if "started" in r.message)
    assert started.role == "explorer[sonnet]" and started.topic == "test:t1"  # type: ignore[attr-defined]
    assert "run t1#" in started.message and "started pid=4000000" in started.message
    caplog.clear()
    assert "wrote" not in out
    assert {entry["action"] for entry in e.get_blackboard_state("t1")["entries"]} >= {
        "STEP_START", "REPORT"}
    with caplog.at_level(logging.INFO, logger="blast.agents"):
        log_run(out)
    finished = next((r for r in caplog.records if "ok" in r.message), None)
    assert finished is not None
    assert finished.role == "explorer[sonnet]" and finished.topic == "test:t1"  # type: ignore[attr-defined]
    assert finished.cost_usd == "$0.0200" and finished.elapsed == "0s"  # type: ignore[attr-defined]
