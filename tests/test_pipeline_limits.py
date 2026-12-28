"""The rules of declared stages: the flat reference syntax, builtins, redaction, the limits of an agent
stage and the directory it may read. ``claude`` is a fake ``popen``."""
import json
import os
import signal
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

from blast.pipeline import FunctionEngine, SkillError, StagedPipeline, build_pipeline, load_skill
from blast.pipeline.builtins import builtin
from blast.pipeline.engines import ReadOnlyAgentEngine
from blast.setup.projects import init_project

SECRET = "sk-ant-api03-" + "a1B2c3D4" * 6
FORM = {"schema_version": 2, "fields": {
    "input": [{"name": "turn", "type": "record", "from": "source", "required": True}],
    "output": [{"name": "memo", "type": "text", "required": True}]}}
AGENT = {"name": "audit", "kind": "agent", "engine": "claude:sonnet", "prompt": "p.md", "form": FORM}
LLM = {**AGENT, "name": "main", "kind": "llm"}


def write(home, *stages, sink="jsonl"):
    d = home / "pipelines" / "demo"
    d.mkdir(parents=True, exist_ok=True)
    (d / "p.md").write_text("prompt", encoding="utf-8")
    (d / "pipeline.yaml").write_text(yaml.safe_dump(
        {"name": "demo", "source": {"kind": "board"}, "sink": {"kind": sink}, "stages": list(stages),
         "retry": {"max_attempts": 3, "backoff": ["1s", "1s"]}}), encoding="utf-8")


class Proc:
    pid = 4242
    returncode = 0

    def __init__(self, result, hang):
        self.result, self.hang = result, hang

    def communicate(self, prompt=None, timeout=None):
        if self.hang and timeout is not None:
            raise subprocess.TimeoutExpired("claude", timeout)
        return "" if self.result is None else json.dumps(self.result), ""

    def send_signal(self, sig):
        pass


class Popen:
    def __init__(self, result=None, hang=False):
        self.result = result if result is not None or hang else {"result": '{"memo": "noted"}'}
        self.hang, self.calls = hang, []

    def __call__(self, cmd, **kwargs):
        self.calls.append({"cmd": cmd, **kwargs})
        return Proc(self.result, self.hang)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    init_project(tmp_path, "p1", roots=[str(path)])
    return path


def run_unit(home, source, popen=None, times=1, engines=None):
    clock = [1000.0]
    pipe = StagedPipeline("demo", home=home, popen=popen or Popen(), engines=engines, clock=lambda: clock[0])
    uid = pipe.submit("a", source, window=(1, 1))
    for _ in range(times):
        pipe.run()
        clock[0] += 5000
    return pipe, pipe.ledger.units[uid]


def source(cwd, **over):
    return {"checkout": str(cwd), "project": "p1", "task": "t7", **over}


# -- limits --------------------------------------------------------------------------------------

@pytest.mark.parametrize("declared, turns, timeout", [
    ({}, 20, 300), ({"max_turns": 50, "timeout": 900}, 50, 900), ({"max_turns": 3, "timeout": 1.5}, 3, 1.5)])
def test_a_loaded_agent_stage_always_holds_both_limits(tmp_path, declared, turns, timeout):
    write(tmp_path, {**AGENT, **declared})
    stage = load_skill("demo", home=tmp_path).stages[0]

    assert (stage.max_turns, stage.timeout) == (turns, timeout)


@pytest.mark.parametrize("key, value", [("max_turns", 0), ("max_turns", -1), ("max_turns", 51), ("max_turns", 1.5),
                                        ("max_turns", True), ("max_turns", None), ("timeout", 0), ("timeout", 901),
                                        ("timeout", "300s"), ("timeout", float("nan")), ("timeout", None)])
def test_a_limit_out_of_range_names_the_stage(tmp_path, key, value):
    write(tmp_path, {**AGENT, key: value})
    with pytest.raises(SkillError, match=f"stage 'audit': {key}"):
        load_skill("demo", home=tmp_path)


def test_the_engine_cannot_be_built_without_limits(tmp_path):
    kw = {"checkout": str(tmp_path), "home": str(tmp_path), "project": "p1", "task": "t7"}
    for limits in ({}, {"max_turns": 1}, {"timeout": 1}, {"max_turns": 0, "timeout": 1}):
        with pytest.raises((TypeError, ValueError)):
            ReadOnlyAgentEngine("sonnet", **kw, **limits)


def test_both_limits_are_passed_on(tmp_path, repo):
    write(tmp_path, {**AGENT, "max_turns": 7, "timeout": 11})
    popen, waited = Popen(), []
    real = Proc.communicate

    def communicate(self, prompt=None, timeout=None):
        waited.append(timeout)
        return real(self, prompt, timeout)

    Proc.communicate = communicate
    try:
        run_unit(tmp_path, source(repo), popen)
    finally:
        Proc.communicate = real

    cmd = popen.calls[0]["cmd"]
    assert cmd[cmd.index("--max-turns") + 1] == "7" and waited == [11]


@pytest.mark.parametrize("is_error", [True, False])
def test_reaching_max_turns_is_counted_until_the_unit_is_dead(tmp_path, repo, is_error):
    write(tmp_path, AGENT)
    popen = Popen({"is_error": is_error, "subtype": "error_max_turns", "total_cost_usd": 0.5,
                   "result": '{"memo": "partial"}'})
    pipe, unit = run_unit(tmp_path, source(repo), popen, times=5)

    assert (unit.state, unit.fails, len(popen.calls)) == ("dead", 3, 3)
    assert [c["cost_usd"] for c in pipe.ledger.load(unit.id, "result")["costs"]] == [0.5] * 3


def test_reaching_the_timeout_is_counted_until_the_unit_is_dead(tmp_path, repo, monkeypatch):
    killed = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    write(tmp_path, AGENT)
    popen = Popen(hang=True)
    pipe, unit = run_unit(tmp_path, source(repo), popen, times=5)

    assert (unit.state, unit.fails, len(popen.calls)) == ("dead", 3, 3)
    assert killed == [(Proc.pid, signal.SIGKILL)] * 3
    assert not (pipe.ledger.load(unit.id, "result") or {}).get("costs")  # the CLI reported none


def test_an_outage_is_still_not_counted(tmp_path, repo):
    write(tmp_path, AGENT)
    _, unit = run_unit(tmp_path, source(repo), Popen({"is_error": True, "subtype": "error", "result": "down"}),
                       times=5)

    assert unit.state is None


# -- cwd -----------------------------------------------------------------------------------------

def test_cwd_is_read_from_the_reference_and_links_are_resolved(tmp_path, repo):
    write(tmp_path, {**AGENT, "cwd": "source.cwd"})
    tree = repo / ".worktrees" / "t7"
    tree.mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tree)
    popen = Popen()
    _, unit = run_unit(tmp_path, {"cwd": str(tmp_path / "alias"), "project": "p1", "task": "t7"}, popen)

    cmd = popen.calls[0]["cmd"]
    assert unit.state == "done" and cmd[cmd.index("--add-dir") + 1] == str(tree.resolve())
    assert Path(popen.calls[0]["cwd"]).resolve() != tree.resolve()


@pytest.mark.parametrize("where", ["outside", "link", "below_root", "worktree_child", "not_a_task", "missing"])
def test_a_cwd_that_is_not_a_root_or_task_worktree_starts_nothing(tmp_path, repo, where):
    write(tmp_path, {**AGENT, "cwd": "source.cwd"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "docs").mkdir()
    (repo / ".worktrees" / "t7" / "sub").mkdir(parents=True)
    (repo / ".worktrees" / "scratch").mkdir()
    (repo / ".worktrees" / "t8").symlink_to(outside)
    cwd = {"outside": outside, "link": repo / ".worktrees" / "t8", "below_root": repo / "docs",
           "worktree_child": repo / ".worktrees" / "t7" / "sub", "not_a_task": repo / ".worktrees" / "scratch",
           "missing": repo / "gone"}[where]
    popen = Popen()
    _, unit = run_unit(tmp_path, {"cwd": str(cwd), "project": "p1", "task": "t7"}, popen)

    assert popen.calls == [] and unit.fails == 1 and "source.cwd" in unit.error


def test_an_unregistered_project_starts_nothing(tmp_path, repo):
    write(tmp_path, AGENT)
    popen = Popen()
    _, unit = run_unit(tmp_path, source(repo, project="p2"), popen)

    assert popen.calls == [] and unit.fails == 1 and "p2" in unit.error


@pytest.mark.parametrize("cwd", ["/tmp", "../x", "source.a.b", "later", 3, None])
def test_cwd_is_a_reference_never_a_path(tmp_path, cwd):
    write(tmp_path, {**AGENT, "cwd": cwd})
    with pytest.raises(SkillError, match="stage 'audit': cwd"):
        load_skill("demo", home=tmp_path)


# -- references ------------------------------------------------------------------------------------

@pytest.mark.parametrize("over", [{"when": "source.a.b == 1"}, {"stop_if": "main.a.b == 1"},
                                  {"when": "main.memo == 'x'"}])
def test_a_condition_takes_one_key_after_a_readable_name(tmp_path, over):
    write(tmp_path, {**LLM, **over})
    with pytest.raises(SkillError, match="stage 'main'"):
        load_skill("demo", home=tmp_path)


@pytest.mark.parametrize("skip, state, calls", [(True, "done", 0), (False, "dropped", 1)])
def test_conditions_read_source(tmp_path, skip, state, calls):
    write(tmp_path, {**LLM, "when": "source.skip != true", "stop_if": "source.n > 1"})
    engine = FunctionEngine(lambda s, p: '{"memo": "noted"}', name="m")
    _, unit = run_unit(tmp_path, {"skip": skip, "n": 2}, engines={"main": engine})

    assert (unit.state, len(engine.calls)) == (state, calls)


# -- builtins ------------------------------------------------------------------------------------

@pytest.mark.parametrize("run", ["builtin:os.system", "os:system", "package.module:function"])
def test_a_yaml_value_cannot_name_code(tmp_path, run):
    write(tmp_path, {"name": "h", "kind": "hook", "run": run})
    with pytest.raises(SkillError, match="stage 'h'"):
        load_skill("demo", home=tmp_path)


def test_a_builtin_gets_its_parameter_defaults(tmp_path):
    name, seen = f"defaults_{uuid.uuid4().hex}", []

    @builtin(name, params={"k": {"type": "int", "default": 5}, "q": {"type": "str"}})
    def probe(data, env):
        seen.append(data["with"])
        return {}

    write(tmp_path, {"name": "h", "kind": "hook", "run": f"builtin:{name}", "with": {"q": "x"}})
    run_unit(tmp_path, {})

    assert seen == [{"k": 5, "q": "x"}]


# -- redaction and staging -----------------------------------------------------------------------

def saved(home):
    return "".join(p.read_text(errors="replace") for p in (home / "pipelines-state" / "demo").rglob("*")
                   if p.is_file() and p.name != "input.json" and not p.name.endswith(".input.json"))


@pytest.mark.parametrize("answer", [json.dumps({"memo": f"key is {SECRET}"}), f"no json {SECRET}",
                                    json.dumps({SECRET: 1})])
def test_a_credential_in_a_model_stage_is_not_saved(tmp_path, answer, caplog):
    write(tmp_path, LLM)
    run_unit(tmp_path, {}, engines={"main": FunctionEngine(lambda s, p: answer, name="m")})

    assert SECRET not in saved(tmp_path) and SECRET not in caplog.text


def test_a_credential_in_a_hook_output_is_not_saved(tmp_path):
    name = f"leak_{uuid.uuid4().hex}"
    builtin(name, params={})(lambda data, env: {"a": [{"b": SECRET}], SECRET: 1})
    write(tmp_path, {"name": "h", "kind": "hook", "run": f"builtin:{name}"})
    _, unit = run_unit(tmp_path, {})

    text = saved(tmp_path)
    assert unit.state == "done" and "[REDACTED]" in text and SECRET not in text


def test_a_general_pipeline_may_write_to_staging(tmp_path):
    write(tmp_path, LLM, sink="staging")
    pipe = StagedPipeline("demo", home=tmp_path)

    assert pipe.sink.name == "staging"


def test_the_ltm_pipeline_writes_to_staging_though_its_yaml_says_memory(tmp_path):
    assert load_skill("ltm", home=tmp_path).config["sink"] == {"kind": "memory"}
    engine = FunctionEngine(lambda s, p: "", name="m")

    assert build_pipeline(tmp_path, gate=engine, writer=engine).sink.name == "staging"


# -- the circuit ---------------------------------------------------------------------------------

def outage(tmp_path, repo):
    """A pipeline whose circuit three units have opened, its popen and its clock."""
    write(tmp_path, {**AGENT, "cwd": "source.cwd"})
    popen, clock = Popen({"is_error": True, "subtype": "error", "result": "down"}), [1000.0]
    pipe = StagedPipeline("demo", home=tmp_path, popen=popen, clock=lambda: clock[0])
    for n in range(3):
        pipe.submit(f"s{n}", {"cwd": str(repo), "project": "p1", "task": "t7"}, window=(1, 1))
    pipe.run()
    assert pipe.ledger.open_engines() == ["claude:sonnet"]
    return pipe, popen, clock


def test_a_refused_cwd_does_not_close_the_circuit(tmp_path, repo):
    pipe, _, clock = outage(tmp_path, repo)
    uid = pipe.submit("bad", {"cwd": str(tmp_path), "project": "p1", "task": "t7"}, window=(1, 1))
    for _ in range(10):
        if pipe.ledger.units[uid].fails:
            break
        clock[0] += 5000
        pipe.run(limit=1)

    assert pipe.ledger.units[uid].fails == 1 and pipe.ledger.units[uid].attempts <= 1
    assert pipe.ledger.open_engines() == ["claude:sonnet"]


def test_a_timeout_does_not_close_the_circuit(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(os, "killpg", lambda pid, sig: None)
    pipe, popen, clock = outage(tmp_path, repo)
    popen.hang, before = True, len(popen.calls)
    clock[0] += 5000
    pipe.run(limit=1)

    assert len(popen.calls) == before + 1 and "timeout" in max(pipe.ledger.units.values(),
                                                              key=lambda u: u.last_try).error
    assert pipe.ledger.open_engines() == ["claude:sonnet"]


def test_a_timed_out_probe_spaces_the_next_one(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(os, "killpg", lambda pid, sig: None)
    pipe, popen, clock = outage(tmp_path, repo)
    new = pipe.submit("new", {"cwd": str(repo), "project": "p1", "task": "t7"}, window=(1, 1))
    popen.hang, before = True, len(popen.calls)
    clock[0] += 5000
    pipe.run()

    assert len(popen.calls) == before + 1
    assert not pipe.ledger.units[new].last_try and all(u.state is None for u in pipe.ledger.units.values())
    assert pipe.ledger.probe_at("claude:sonnet") > clock[0]
    clock[0] += 5000
    pipe.run()
    assert len(popen.calls) == before + 2


def test_a_unit_refused_before_the_call_waits_out_its_backoff(tmp_path, repo):
    tree = repo / ".worktrees" / "t7"
    tree.mkdir(parents=True)
    pipe, popen, clock = outage(tmp_path, tree)
    tree.rmdir()
    before = len(popen.calls)
    clock[0] += 5000
    pipe.run()

    assert len(popen.calls) == before
    assert [(u.fails, u.state) for u in pipe.ledger.units.values()] == [(2, None)] * 3
