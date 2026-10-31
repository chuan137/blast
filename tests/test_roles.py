"""The planner and explorer roles: commands, prompts, model choice, fresh sessions, stop hooks."""
import io
import json
from pathlib import Path

import pytest

from blast.agents.hooks import hook_stop
from blast.agents.policy import EXPLORER, PLANNER
from blast.agents.roles import (
    EXPLORER_ALLOWED,
    PLANNER_ALLOWED,
    explorer_prompt,
    explorer_spec,
    plan_rules,
    planner_prompt,
    planner_spec,
)
from blast.agents.runner import RunContext, run_round
from blast.cli import main
from blast.core.plans import PlanLimits, StepRole
from blast.projects import add_root
from blast.reviewer.role import ISOLATION
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

DEAD = lambda pid: False  # noqa: E731


def ctx(role=PLANNER, task="t1", work=None, resume=False, model=None):
    return RunContext(home=Path("/h"), project="p", task=task, role=role, author=f"claude-{role}", cwd="/c",
                      work=work or {"kind": "plan", "entry": None}, session_id="sid", resume=resume, model=model)


def flag(cmd, name):
    return cmd[cmd.index(name) + 1]


# -- commands -----------------------------------------------------------------------------

def test_planner_command_is_isolated_read_only_and_fresh():
    cmd = planner_spec().command(ctx(resume=True))  # even when asked to resume, the spec never does
    assert cmd[:2] == ["claude", "-p"] and all(f in cmd for f in ISOLATION)
    assert flag(cmd, "--tools") == "Bash,Read,Grep,Glob" and flag(cmd, "--permission-mode") == "dontAsk"
    allowed = cmd[cmd.index("--allowed-tools") + 1: cmd.index("--permission-mode")]
    assert allowed == PLANNER_ALLOWED and "Bash(blast bb:*)" in allowed
    assert flag(cmd, "--model") == "opus"
    hook = json.loads(flag(cmd, "--settings"))["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert hook.endswith("-m blast.agents hook-stop planner")
    assert planner_spec().resume is False and planner_spec().name == PLANNER


def test_planner_prompt_says_why_it_was_started():
    assert "has no plan yet" in planner_prompt(ctx())
    p = planner_prompt(ctx(work={"kind": "stuck", "stuck": ["t3", "t4"], "entry": None}))
    assert "(stuck)" in p and "t3, t4 cannot move" in p
    p = planner_prompt(ctx(work={"kind": "finish", "entry": {"decision": "give_up"}}))
    assert "says give_up" in p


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
    p = explorer_prompt(ctx(EXPLORER, "t3", {"kind": "finish", "entry": {"action": "SPIKE_RESULT", "entry_id": "t3.2"}}))
    assert "SPIKE_RESULT t3.2" in p and "resolve on STOP" in p


# -- run_round ------------------------------------------------------------------------------

class FakeProc:
    pid = 4_000_000  # no such process: killpg finds nothing
    returncode = 0

    def __init__(self, cmd, on_run):
        self.cmd = cmd
        self.on_run = on_run

    def communicate(self, timeout=None):
        self.on_run()
        return json.dumps({"session_id": "from-claude", "total_cost_usd": 0.02}), ""


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    eng.refs_dir.mkdir(parents=True, exist_ok=True)
    (eng.refs_dir / "note.md").write_text("why")
    return eng


def test_steps_run_on_their_model_and_the_planner_never_resumes(tmp_path, e):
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
        return FakeProc(cmd, lambda: e.record_turn("t2", "PROPOSE", "Idea.", author="claude-explorer"))

    out = run_round(tmp_path, TEST_PROJECT, "t1", planner_spec(), popen=popen, alive=DEAD)
    assert out["outcome"] == "ok" and "--session-id" in seen[-1]
    out = run_round(tmp_path, TEST_PROJECT, "t2", explorer_spec(), popen=popen, alive=DEAD)
    assert out["ran"] and flag(seen[-1], "--model") == "haiku"
    started = [r for r in e.get_blackboard_state("t2")["entries"] if r["action"] == "AGENT_STARTED"][-1]
    assert started["model"] == "haiku" and started["role"] == EXPLORER

    # The parent's planner runs again later: still a new session, not --resume.
    e.resolve_task("t2", "Done.", refs=["refs/note.md"], author="claude-explorer")
    out = run_round(tmp_path, TEST_PROJECT, "t1", planner_spec(), popen=lambda cmd, **kw: seen.append(cmd) or
                    FakeProc(cmd, lambda: e.record_plan("t1", "done", "Done.", refs=["refs/note.md"])), alive=DEAD)
    assert out["ran"] and "--resume" not in seen[-1] and flag(seen[-1], "--session-id") != "from-claude"
    started = [r for r in e.get_blackboard_state("t1")["entries"] if r["action"] == "AGENT_STARTED"][-1]
    assert started["work"]["kind"] == "replan"


# -- stop hooks -----------------------------------------------------------------------------

def _env(tmp_path, task):
    return {"BLAST_HOME": str(tmp_path), "BLAST_PROJECT": TEST_PROJECT, "BLAST_TASK": task}


def test_planner_hook_blocks_until_the_task_needs_nothing_from_it(tmp_path, e):
    e.declare_task(None, title="Auto", auto=True)
    out = json.loads(hook_stop(PLANNER, io.StringIO("{}"), _env(tmp_path, "t1")))
    assert out["decision"] == "block" and "no plan yet" in out["reason"]
    assert hook_stop(PLANNER, io.StringIO('{"stop_hook_active": true}'), _env(tmp_path, "t1")) is None
    e.record_plan("t1", "done", "Nothing to do.", refs=["refs/note.md"])
    out = json.loads(hook_stop(PLANNER, io.StringIO("{}"), _env(tmp_path, "t1")))
    assert "Close the task" in out["reason"]
    e.resolve_task("t1", "Nothing to do.", author="claude-planner")
    assert hook_stop(PLANNER, io.StringIO("{}"), _env(tmp_path, "t1")) is None


def test_explorer_hook_blocks_an_unclosed_turn_and_names_the_handoff(tmp_path, e, capsys):
    e.declare_task(None, title="Auto", auto=True)
    e.record_plan("t1", "plan", "Go.", refs=["refs/note.md"],
                  stages=[{"id": "s1", "steps": [{"id": "a", "role": "explorer", "title": "A", "target": "a"}]}])
    transcript = tmp_path / "t.jsonl"
    env = _env(tmp_path, "t2")
    assert main(["bb", "record", "t2", "--kind", "spike", "--summary", "Found it."], engine=e) == 0
    transcript.write_text(capsys.readouterr().out)
    out = json.loads(hook_stop(EXPLORER, io.StringIO(json.dumps({"transcript_path": str(transcript)})), env))
    assert "has no decider check" in out["reason"]
    assert main(["bb", "decide", "t2", "stop", "--summary", "Answered."], engine=e) == 0
    transcript.write_text(transcript.read_text() + capsys.readouterr().out)
    out = json.loads(hook_stop(EXPLORER, io.StringIO(json.dumps({"transcript_path": str(transcript)})), env))
    assert "said STOP" in out["reason"] and "--handoff" in out["reason"]
    assert main(["bb", "resolve", "t2", "--summary", "Answered.", "--handoff", "the finding"], engine=e) == 0
    capsys.readouterr()
    assert hook_stop(EXPLORER, io.StringIO(json.dumps({"transcript_path": str(transcript)})), env) is None
    res = e.get_blackboard_state("t2")["entries"][-1]
    assert (e.project_dir / f"refs/{res['entry_id']}-handoff.md").read_text() == "the finding\n"


def test_plan_note_text_becomes_a_ref(tmp_path, e, capsys):
    e.declare_task(None, title="Auto", auto=True)
    assert main(["bb", "plan", "t1", "--decision", "ask", "--summary", "Need a call.",
                 "--question", "Dependency ok?", "--note", "Considered vendoring; too big."], engine=e) == 0
    rec = e.get_blackboard_state("t1")["entries"][-1]
    assert rec["refs"] == [f"refs/{rec['entry_id']}-note.md"]
    assert (e.project_dir / rec["refs"][0]).read_text() == "Considered vendoring; too big.\n"


# -- blast-server flags -----------------------------------------------------------------------

def _server_specs(*argv):
    from blast.server import agent_specs, build_parser
    return {s.name: s for s in agent_specs(build_parser().parse_args(list(argv)))}


def test_server_runs_every_role_unless_told_not_to():
    assert _server_specs("--no-agents") == {}
    specs = _server_specs("--explorer-max", "3", "--planner-model", "sonnet")
    assert set(specs) == {"planner", "explorer", "reviewer"}
    assert specs["explorer"].max_running == 3 and specs["planner"].resume is False
    cmd = specs["planner"].command(ctx())
    assert flag(cmd, "--model") == "sonnet"
    assert "`explorer`" in flag(cmd, "--append-system-prompt")
    assert "`implementer`" not in flag(cmd, "--append-system-prompt")  # no implementer runs here
    assert specs["planner"].env(ctx())["BLAST_PLAN_ROLES"] == "explorer"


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


def test_the_server_log_says_what_a_run_wrote(tmp_path, e, caplog):
    import logging

    from blast.agents.runner import log_run

    e.declare_task(None, title="Auto", auto=True)

    def popen(cmd, **kw):
        if "planner" in flag(cmd, "--settings"):
            return FakeProc(cmd, lambda: e.record_plan(
                "t1", "plan", "Go.", refs=["refs/note.md"], author="claude-planner",
                stages=[{"id": "a", "steps": [{"id": "look", "role": "explorer", "title": "A", "target": "a"}]}]))

        def turn():
            e.record_turn("t2", "SPIKE_RESULT", "Found it.", author="claude-explorer")
            e.decide_turn("t2", "STOP", "Answered.", author="claude-explorer")
            e.resolve_task("t2", "Done.", refs=["refs/note.md"], author="claude-explorer")
        return FakeProc(cmd, turn)

    out = run_round(tmp_path, TEST_PROJECT, "t1", planner_spec(), popen=popen, alive=DEAD)
    assert out["wrote"] == ["PLAN t1.2 plan", "started t2 (look, explorer)"]
    with caplog.at_level(logging.INFO, logger="blast.agents"):
        out = run_round(tmp_path, TEST_PROJECT, "t2", explorer_spec(), popen=popen, alive=DEAD)
    assert "explorer[sonnet] test:t2 run t2.1: started pid=4000000" in caplog.text  # the role's default
    caplog.clear()
    assert out["wrote"] == ["SPIKE_RESULT t2.2", "DECIDER_CHECK t2.3 STOP", "RESOLVE_TASK t2.4 RESOLVED"]
    with caplog.at_level(logging.INFO, logger="blast.agents"):
        log_run(out)
    assert ("explorer[sonnet] test:t2 run t2.1..t2.5: ok $0.0200 0s, wrote SPIKE_RESULT t2.2, DECIDER_CHECK t2.3 STOP, "
            "RESOLVE_TASK t2.4 RESOLVED (turn, session from-cla new)") in caplog.text
