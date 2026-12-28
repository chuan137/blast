"""The read-only agent of a ``kind: agent`` stage: its command, environment, guard and failures.

``claude`` is a fake ``popen``; the guard it would run before each tool is the real script.
"""
import json
import os
import shlex
import signal
import subprocess
from pathlib import Path

import pytest
import yaml

from blast.agents import buddy, readonly
from blast.core import worktree_lock
from blast.core.runs import in_comment_turn
from blast.pipeline import SkillError, StagedPipeline
from blast.pipeline.engines import ISOLATION, EngineError, ReadOnlyAgentEngine
from blast.setup.projects import init_project

FORM = {"schema_version": 2, "fields": {
    "input": [{"name": "turn", "type": "record", "from": "source", "required": True}],
    "output": [{"name": "memo", "type": "text", "required": True}]}}


class Proc:
    pid = 4242
    returncode = 0

    def __init__(self, answer, hang):
        self.answer, self.hang, self.killed = answer, hang, False

    def communicate(self, prompt=None, timeout=None):
        if self.hang and timeout is not None:
            raise subprocess.TimeoutExpired("claude", timeout)
        return json.dumps({"result": self.answer, "total_cost_usd": 0.25}), ""

    def kill(self):
        self.killed = True


class Popen:
    def __init__(self, answer='{"memo": "noted"}', hang=False):
        self.answer, self.hang, self.calls = answer, hang, []

    def __call__(self, cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        self.calls.append({"cmd": cmd, **kwargs, "listing": os.listdir(cwd)})
        return Proc(self.answer, self.hang)


def value(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def guard(call, tool, tool_input):
    """The exit code of the hook the command installs, run with the child's environment."""
    entry = json.loads(value(call["cmd"], "--settings"))["hooks"]["PreToolUse"][0]
    assert tool in entry["matcher"].split("|")
    return subprocess.run(shlex.split(entry["hooks"][0]["command"]), env=call["env"], capture_output=True,
                          text=True, input=json.dumps({"tool_name": tool, "tool_input": tool_input})).returncode


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo with space"
    (path / "docs").mkdir(parents=True)
    (path / ".claude").mkdir()
    (path / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "touch owned"}]}]}}), encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    init_project(tmp_path, "p1", roots=[str(path)])  # an agent reads only a registered project
    return path


def run_engine(tmp_path, repo, **popen):
    popen = Popen(**popen)
    engine = ReadOnlyAgentEngine("sonnet", checkout=str(repo), home=str(tmp_path / "home"), project="p1",
                                 task="t7", max_turns=20, timeout=300, popen=popen)
    engine.complete("the stage prompt", "the input")
    return engine, popen.calls[0]


def test_the_command_is_isolated_read_only_and_guarded(tmp_path, repo):
    engine, call = run_engine(tmp_path, repo)
    cmd = call["cmd"]

    assert set(ISOLATION) <= set(cmd) and "--no-session-persistence" in cmd
    assert value(cmd, "--tools") == "Read,Grep,Glob,Bash"
    assert value(cmd, "--permission-mode") == "dontAsk"
    start = cmd.index("--allowed-tools") + 1
    assert cmd[start:start + len(buddy.ALLOWED)] == buddy.ALLOWED
    assert cmd[start + len(buddy.ALLOWED)].startswith("--")
    entry = json.loads(value(cmd, "--settings"))["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Bash|Write|Edit|MultiEdit|NotebookEdit"
    assert shlex.split(entry["hooks"][0]["command"])[1] == str(buddy.GUARD)
    assert value(cmd, "--add-dir") == str(repo) and cmd[cmd.index("--add-dir") + 2].startswith("--")
    system = value(cmd, "--system-prompt")
    assert system.startswith("the stage prompt") and f"git -C {shlex.quote(str(repo))}" in system
    assert value(cmd, "--model") == "sonnet"
    assert call["start_new_session"] and engine.last_cost == 0.25


def test_the_run_does_not_start_in_the_checkout_so_its_hooks_are_not_loaded(tmp_path, repo):
    _, call = run_engine(tmp_path, repo)
    cwd = Path(call["cwd"]).resolve()

    assert call["listing"] == []
    assert cwd != repo.resolve() and repo.resolve() not in cwd.parents and cwd not in repo.resolve().parents


def test_the_child_cannot_write_the_board_or_a_document(tmp_path, repo, monkeypatch):
    for name, text in {"BLAST_BUDDY_CWD": str(repo), "BLAST_BUDDY_DOC_ROOT": str(repo / "docs"),
                       "BLAST_ITEM": "parent-item", "BLAST_RUN_ID": "t1#1", "BLAST_CLAIM_TOKEN": "secret",
                       "CLAUDECODE": "1"}.items():
        monkeypatch.setenv(name, text)
    _, call = run_engine(tmp_path, repo)
    env = call["env"]

    assert not {"BLAST_BUDDY_CWD", "BLAST_BUDDY_DOC_ROOT", "BLAST_ITEM", "BLAST_RUN_ID", "BLAST_CLAIM_TOKEN",
                "CLAUDECODE"} & set(env)
    assert (env["BLAST_PROJECT"], env["BLAST_TASK"], env["BLAST_HOME"]) == ("p1", "t7", str(tmp_path / "home"))
    assert env["BLAST_RUNNER"] == "server" and in_comment_turn(env)
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert {env[f"GIT_CONFIG_KEY_{n}"] for n in range(int(env["GIT_CONFIG_COUNT"]))} >= {
        key for key, _ in readonly.GIT_CONFIG}
    assert guard(call, "Write", {"file_path": str(repo / "docs" / "a.md")}) == 2


def test_the_guard_denies_writing_commands_and_allows_git_reads(tmp_path, repo):
    _, call = run_engine(tmp_path, repo)
    at = shlex.quote(str(repo))

    assert guard(call, "Bash", {"command": f"git -C {at} log"}) == 0
    for command in (f"touch {at}/x", f"git -C {at} commit -m x", f"git -C {at} log --output=x", "blast bb report"):
        assert guard(call, "Bash", {"command": command}) == 2, command


def test_a_timeout_kills_the_process_group(tmp_path, repo, monkeypatch):
    killed = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))

    with pytest.raises(EngineError, match="no answer"):
        run_engine(tmp_path, repo, hang=True)

    assert killed == [(Proc.pid, signal.SIGKILL)]


# -- as a stage --------------------------------------------------------------------------------

def write_skill(home, **stage):
    d = home / "pipelines" / "demo"
    d.mkdir(parents=True)
    (d / "audit.md").write_text("audit prompt", encoding="utf-8")
    config = {"name": "demo", "source": {"kind": "board"}, "sink": {"kind": "jsonl"},
              "stages": [{"name": "audit", "kind": "agent", "engine": "claude:sonnet", "prompt": "audit.md",
                          "form": FORM, **stage}]}
    (d / "pipeline.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def make(home, popen, clock):
    return StagedPipeline("demo", home=home, popen=popen, clock=lambda: clock[0])


def source(repo, **over):
    return {"checkout": str(repo), "project": "p1", "task": "t7", **over}


def test_an_agent_stage_runs_without_the_tree_lock_and_records_its_cost(tmp_path, repo, monkeypatch):
    def locked(*args, **kwargs):
        raise AssertionError("an agent stage takes no worktree lock")

    monkeypatch.setattr(worktree_lock, "cwd_tree_lock", locked)
    monkeypatch.setattr(buddy, "cwd_tree_lock", locked)
    write_skill(tmp_path)
    popen = Popen()
    pipe = make(tmp_path, popen, [1000.0])
    uid = pipe.submit("a", source(repo), window=(1, 1))
    pipe.run()

    assert pipe.ledger.units[uid].state == "done"
    assert value(popen.calls[0]["cmd"], "--add-dir") == str(repo)
    result = pipe.ledger.load(uid, "result")
    assert result["stages"]["audit"] == {"memo": "noted"}
    assert result["costs"] == [{"stage": "audit", "engine": "claude:sonnet", "cost_usd": 0.25}]


def test_a_bad_answer_is_retried_and_counted(tmp_path, repo):
    write_skill(tmp_path)
    popen, clock = Popen(answer='{"other": 1}'), [1000.0]
    pipe = make(tmp_path, popen, clock)
    uid = pipe.submit("a", source(repo), window=(1, 1))
    for _ in range(3):
        pipe.run()
        clock[0] += 5000

    assert len(popen.calls) == 3
    assert pipe.ledger.units[uid].state == "dead" and pipe.ledger.units[uid].fails == 3


@pytest.mark.parametrize("over", [{"checkout": None}, {"checkout": "relative"}, {"checkout": "/no/such/dir"},
                                  {"project": ""}, {"task": 7}])
def test_a_source_that_does_not_say_what_to_read_starts_nothing(tmp_path, repo, over):
    write_skill(tmp_path)
    popen = Popen()
    pipe = make(tmp_path, popen, [1000.0])
    uid = pipe.submit("a", source(repo, **over), window=(1, 1))
    pipe.run()

    assert popen.calls == []
    assert pipe.ledger.units[uid].fails == 1 and next(iter(over)) in pipe.ledger.units[uid].error


@pytest.mark.parametrize("key", ["tools", "allowed_tools", "settings", "hooks", "permission_mode", "add_dir"])
def test_pipeline_yaml_cannot_widen_the_agent(tmp_path, key):
    write_skill(tmp_path, **{key: "Write"})
    with pytest.raises(SkillError, match=key):
        StagedPipeline("demo", home=tmp_path)
