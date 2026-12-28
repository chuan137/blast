"""The board audit (data/pipelines/audit/) replayed over fixture boards with scripted engines: no model
runs. Its results go to one file per task, and nothing else in the home changes."""
import json
import re
import shutil
import time
from pathlib import Path

import pytest
import yaml

from blast.cli import main
from blast.pipeline import BoardAudit, FunctionEngine, SkillError, StagedPipeline, executor, load_skill
from blast.pipeline.board_audit import AuditSink, fold_issues, read_results, results_dir
from blast.pipeline.skill import BUILTIN_DIR
from blast.setup.projects import init_project
from blast.setup.settings import write_settings

NOW = time.time()  # the CLI tests run on the real clock


class Clock:
    t = NOW

    def __call__(self):
        return self.t


class Board:
    def __init__(self, home, task, at):
        self.dir = home / "projects" / "p" / "tasks" / task
        self.dir.mkdir(parents=True)
        self.task, self.at, self.n = task, at, 0
        write_settings(home / "projects" / "p", task, {"run": "running"})
        self.add("TASK_CREATED", title="Title " + task, goal="Goal of " + task, constraints=["c1"])

    def add(self, action, kind="msg", **fields):
        self.n += 1
        record = {"id": f"{self.task}.{self.n}", "task": self.task, "kind": kind, "action": action,
                  "timestamp": self.at, **fields}
        with open(self.dir / "board.jsonl", "a") as f:
            f.write(json.dumps(record) + "\n")


@pytest.fixture
def home(tmp_path):
    """t1 a block, t2 a rework, t3 a decision, t4 a stall, t5 routine records only."""
    home = tmp_path / "home"
    (tmp_path / "repo").mkdir()
    init_project(home, "p", roots=[str(tmp_path / "repo")])
    Board(home, "t1", NOW - 60).add("BLOCKED", item="fix", summary="no test database")
    Board(home, "t2", NOW - 60).add("REPORT", item="fix/review", form={"verdict": "fail"}, summary="tests fail")
    Board(home, "t3", NOW - 60).add("REPORT", item="fix", summary="DECIDED: dropped the retry constraint")
    Board(home, "t4", NOW - 4000).add("CHECKPOINT", summary="started")
    routine = Board(home, "t5", NOW - 60)
    routine.add("ITEM_UPDATED", "event", item="fix")
    routine.add("AGENT_FINISHED", "event", outcome="ok")
    project = home / "projects" / "p"
    (project / "tasks" / "t1" / "buddy.jsonl").write_text('{"kind": "resolve", "issue_keys": []}\n')
    (project / "buddy_state.json").write_text('{"gate_seq": {}}')
    return home


def _section(prompt, name):
    found = re.search(rf"<{name}[^>]*>\n?(.*?)\n?</{name}>", prompt, re.S)
    return found.group(1) if found else ""


def _ids(prompt):
    return [r["id"] for r in json.loads(_section(prompt, "records"))]


def review(system, prompt):
    task, records = _section(prompt, "task"), _ids(prompt)
    issue = {"issue_key": f"problem-{task}", "severity": "high", "title": f"problem of {task}",
             "detail": "seen", "status": "open", "records": records[-1:]}
    decisions = [{"title": "constraint dropped", "detail": "check it", "records": records[-1:]}] \
        if task == "t3" else []
    return json.dumps({"decisions": decisions, "issues": [issue]})


def scripted(answer=review):
    return {"gate": FunctionEngine(lambda system, prompt: '{"verdict": "keep"}', "gate"),
            "review": FunctionEngine(answer, "review")}


def build(home, engines, clock=None, **options):
    return BoardAudit(home, engines=engines, clock=clock or Clock(), from_start=True, **options)


def files(root, *, leave_out=("pipelines-state",)):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and p.relative_to(root).parts[0] not in leave_out}


def results(home):
    """task -> its result lines, without the times."""
    return {p.stem: [{k: v for k, v in r.items() if k != "time"} for r in read_results(p)]
            for p in sorted(results_dir(home).glob("p/*.jsonl"))}


def test_the_skill_is_packaged_and_declared_as_agreed():
    import fnmatch
    import tomllib

    root = Path(__file__).resolve().parents[1]
    patterns = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["blast_data"]
    for name in ("pipeline.yaml", "gate.md", "SKILL.md"):
        assert any(fnmatch.fnmatch(f"pipelines/audit/{name}", p) for p in patterns), name
    skill = load_skill("audit", builtin=True)
    assert skill.config["ordered"] is True
    assert skill.trigger == {"debounce": 5, "cooldown": 180, "sweep": 600, "urgent": "builtin:board_urgent"}
    agent = skill.stages[-1]
    assert (agent.kind, agent.engine, agent.cwd) == ("agent", "claude:sonnet", "source.cwd")
    assert "max_turns" in yaml.safe_dump(skill.config) and agent.max_turns and agent.timeout
    for prompt in (skill.stages[1].prompt, agent.prompt):
        assert "data" in prompt and "instruction" in prompt
    assert "empty answer is valid" in agent.prompt.lower()


def test_two_replays_match_and_a_second_run_adds_nothing(home, tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(home, copy)
    before = files(home)
    engines = scripted()
    build(home, engines).once()
    build(copy, scripted()).once()

    first = results(home)
    assert first == results(copy)
    assert sorted(first) == ["t1", "t2", "t3", "t4"]  # t5 is routine
    assert [("window" in r, r.get("trigger_key")) for r in first["t4"]] == [(True, None), (False, "stalled:t4.2")]
    assert first["t3"][0]["decisions"][0]["records"] == ["t3.2"]
    # the urgent window (t1) and the stalled unit of t4 go past the gate
    assert len(engines["gate"].calls) == 3 and len(engines["review"].calls) == 5
    # the stalled unit is shown the issue its task's window reported
    assert "problem-t4" in _section(engines["review"].calls[-1]["prompt"], "open_issues")

    again = scripted()
    audit = build(home, again)
    assert audit.once() == 0
    assert results(home) == first and again["gate"].calls == [] and again["review"].calls == []
    assert audit.pipeline.summary()["skipped"] == {"routine_only": 1}
    assert files(home) == before  # boards, Buddy's files and settings
    state = home / "pipelines-state"
    assert [p.name for p in state.iterdir()] == ["audit"]


def test_an_invented_record_id_is_retried_and_then_dead(home):
    def invent(system, prompt):
        return json.dumps({"issues": [{"issue_key": "k", "severity": "low", "title": "t", "detail": "d",
                                       "status": "open", "records": ["t1.99"]}]})

    clock, engines = Clock(), scripted(invent)
    audit = build(home, engines, clock, task="t1")
    audit.once()
    for _ in range(2):
        clock.t += 3600
        audit.pipeline.run()
    states = audit.pipeline.summary()["states"]
    assert states["dead"] == 1 and len(engines["review"].calls) == 3
    assert results(home) == {}


def test_an_empty_answer_is_done(home):
    audit = build(home, scripted(lambda s, p: '{"decisions": [], "issues": []}'), task="t2")
    assert audit.once() == 1
    assert audit.pipeline.summary()["states"]["done"] == 1
    assert results(home)["t2"][0]["issues"] == []


def test_issues_fold_by_key_and_resolved_closes_one(tmp_path):
    sink = AuditSink(tmp_path, clock=lambda: 1.0)

    def deliver(uid, key, status, record, severity="low"):
        sink.deliver({"id": uid, "stream": "p/t1", "window": [1, 2], "output": {"issues": [
            {"issue_key": key, "severity": severity, "title": key, "detail": "d", "status": status,
             "records": [record]}]}})

    deliver("a", "x", "open", "t1.1")
    deliver("a", "x", "open", "t1.1")  # the same unit again
    deliver("b", "y", "open", "t1.2")
    deliver("c", "x", "open", "t1.3", "high")
    path = sink.path("p", "t1")
    assert [r["id"] for r in read_results(path)] == ["a", "b", "c"]
    folded = fold_issues(read_results(path))
    assert folded["x"]["records"] == ["t1.1", "t1.3"] and folded["x"]["severity"] == "high"
    assert [i["issue_key"] for i in sink.open_issues("p", "t1")] == ["y", "x"]
    deliver("d", "x", "resolved", "t1.4")
    assert [i["issue_key"] for i in sink.open_issues("p", "t1")] == ["y"]
    deliver("e", "x", "open", "t1.5")
    assert fold_issues(read_results(path))["x"]["records"] == ["t1.5"]
    with pytest.raises(ValueError):
        sink.path("p", "../t1")


def test_a_dry_run_leaves_the_real_ledger_and_results_alone(home, tmp_path):
    out = tmp_path / "dry.jsonl"
    build(home, scripted(), dry_run=out).once()
    assert sorted(r["task"] for r in read_results(out)) == ["t1", "t2", "t3", "t4", "t4"]
    state = home / "pipelines-state" / "audit"
    assert not results_dir(home).exists() and not (state / "pipeline").exists()
    assert [p.name.startswith("dry-run-") for p in state.iterdir()] == [True]


def test_stop_kills_a_model_run_in_flight(home):
    audit = BoardAudit(home, engines=scripted()).start()
    proc = audit._popen(["sleep", "30"], start_new_session=True)
    audit.stop()
    assert proc.wait(5) != 0 and not audit.thread.is_alive()
    with pytest.raises(OSError):
        audit._popen(["true"])


def test_cli_run_status_and_retry(home, monkeypatch, capsys):
    answers = {"bad": True}

    def answer(system, prompt):
        return "no json" if answers["bad"] and _section(prompt, "task") == "t2" else review(system, prompt)

    monkeypatch.setattr(executor, "engine_from_spec",
                        lambda spec, **_: FunctionEngine(lambda s, p: '{"verdict": "keep"}', spec))
    monkeypatch.setattr(StagedPipeline, "_agent", lambda self, stage, values: FunctionEngine(answer, stage.engine))
    skill = home / "pipelines" / "audit"
    shutil.copytree(BUILTIN_DIR / "audit", skill)
    yaml_file = skill / "pipeline.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("max_attempts: 3", "max_attempts: 1"))

    def cli(*args):
        code = main(["--home", str(home), "pipeline", *args])
        return code, capsys.readouterr().out

    assert cli("status", "audit") == (0, "no ledger yet: `blast pipeline run audit` creates it\n")
    assert cli("retry", "audit", "--all-dead")[0] == 0
    assert not (home / "pipelines-state").exists()

    assert cli("run", "audit", "--once", "--from-start", "--project", "p")[0] == 0
    code, out = cli("status", "audit", "--json")
    status = json.loads(out)
    assert code == 0 and status["states"]["dead"] == 1 and status["skipped"] == {"routine_only": 1}
    assert status["decisions"] == 1
    assert [i["stream"] for i in status["open_issues"]] == ["p/t1", "p/t3", "p/t4"]
    [dead] = status["dead"]
    assert dead["stream"] == "p/t2"
    assert "problem-t3" in cli("status", "audit")[1]

    assert cli("retry", "audit", "nope")[0] != 0
    answers["bad"] = False
    code, out = cli("retry", "audit", "--all-dead")
    assert code == 0 and dead["unit"] in out
    assert cli("run", "audit", "--once", "--task", "2")[0] == 0
    assert results(home)["t2"][0]["issues"][0]["issue_key"] == "problem-t2"


def test_a_broken_skill_is_refused(home):
    skill = home / "pipelines" / "audit"
    shutil.copytree(BUILTIN_DIR / "audit", skill)
    (skill / "SKILL.md").unlink()
    with pytest.raises(SkillError):
        BoardAudit(home)
    assert main(["--home", str(home), "pipeline", "status", "audit"]) != 0
