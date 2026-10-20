import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from blast.cli import main
from blast.cli.setup_common import SKILL_SRC
from blast.cli.setup_copilot import HOOKS
from fakes import bound_engine


def test_setup_copilot_installs_repo_skill_and_idempotent_hooks(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "pkg"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "other"))
    home = tmp_path / "blast home"
    path = repo / ".github" / "hooks" / "blast.json"
    path.parent.mkdir(parents=True)
    other = {"type": "command", "bash": "other hook stop"}
    path.write_text(json.dumps({"version": 1, "hooks": {"agentStop": [other], "sessionEnd": [other]}}))
    unrelated = path.with_name("other.json")
    unrelated.write_text('{"version":1,"hooks":{}}')
    monkeypatch.setattr("blast.cli.setup_copilot.blast_executable", lambda: "blast")

    for _ in range(2):
        assert main(["setup", "copilot", "--blast-home", str(home)]) == 0
    assert str(path) in capsys.readouterr().out
    settings = json.loads(path.read_text())
    assert settings["version"] == 1
    assert settings["hooks"]["sessionEnd"] == [other]
    for event, handler in HOOKS.items():
        entries = settings["hooks"][event]
        blast_hooks = [entry for entry in entries if entry != other]
        assert len(blast_hooks) == 1
        entry = blast_hooks[0]
        assert entry["type"] == "command" and entry["timeoutSec"] == 30
        assert shlex.split(entry["bash"])[:5] == ["blast", "--home", str(home), "hook", handler]
    assert settings["hooks"]["agentStop"][0] == other
    assert unrelated.read_text() == '{"version":1,"hooks":{}}'
    assert (repo / ".agents" / "skills" / "blast-blackboard" / "SKILL.md").read_bytes() == SKILL_SRC.read_bytes()
    assert not (repo / ".claude").exists()
    assert not (sub / ".github").exists()


@pytest.mark.parametrize("content", [
    "not json", "[]", '{"version":2}', '{"hooks":[]}', '{"hooks":{"agentStop":{}}}',
])
def test_setup_copilot_rejects_invalid_config_without_overwriting(tmp_path, capsys, content):
    path = tmp_path / ".github" / "hooks" / "blast.json"
    path.parent.mkdir(parents=True)
    path.write_text(content)
    assert main(["setup", "copilot", "--dir", str(tmp_path)]) == 2
    assert "error:" in capsys.readouterr().err
    assert path.read_text() == content
    assert not (tmp_path / ".agents").exists()


def test_setup_copilot_validates_project_pin(tmp_path, capsys):
    home = tmp_path / "home"
    engine = bound_engine(str(home))
    repo = tmp_path / "repo"
    assert main(["--home", str(home), "setup", "copilot", "--dir", str(repo),
                 "--project", "missing"]) == 2
    assert not repo.exists()
    assert main(["--home", str(home), "setup", "copilot", "--dir", str(repo),
                 "--project", engine.project_id]) == 0
    capsys.readouterr()
    settings = json.loads((repo / ".github" / "hooks" / "blast.json").read_text())
    assert f"--project {engine.project_id}" in settings["hooks"]["sessionStart"][0]["bash"]


def test_installed_copilot_hooks_inject_context_and_enforce_turns(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    home = tmp_path / "blast home"
    engine = bound_engine(str(home))
    engine.declare_topic("t_test", title="Test")
    action = engine.record_turn("t_test", "PROPOSE", "idea")
    transcript = tmp_path / "events.jsonl"
    transcript.write_text(json.dumps({"type": "tool.execution_complete",
                                     "data": {"result": {"content": f"recorded {action}  T1 PROPOSE"}}}) + "\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.delenv("BLAST_PROJECT", raising=False)
    monkeypatch.delenv("BLAST_HOOK_DEBUG", raising=False)
    monkeypatch.setattr("blast.cli.setup_copilot.blast_executable",
                        lambda: f"{shlex.quote(sys.executable)} -m blast.cli")
    assert main(["--home", str(home), "setup", "copilot", "--dir", str(repo),
                 "--project", engine.project_id]) == 0
    capsys.readouterr()
    hooks = json.loads((repo / ".github" / "hooks" / "blast.json").read_text())["hooks"]

    def invoke(event, **extra):
        result = subprocess.run(
            ["bash", "-c", hooks[event][0]["bash"]],
            input=json.dumps({"cwd": str(repo), "sessionId": "test", **extra}),
            capture_output=True, text=True, cwd=repo, env=os.environ.copy(), timeout=10,
        )
        assert result.returncode == 0, result.stderr
        log = tmp_path / ".blast-hook.log"
        assert not log.read_text(), log.read_text()
        return json.loads(result.stdout) if result.stdout.strip() else None

    context = invoke("sessionStart")
    assert "t_test" in context["additionalContext"]
    assert engine.project_id in context["additionalContext"]
    for event in ("agentStop", "subagentStop"):
        assert invoke(event, transcriptPath=str(transcript))["decision"] == "block"
        assert invoke(event, transcriptPath=str(transcript), stop_hook_active=True) is None
    transcript.write_text(f"read {action}, but did not write it")
    assert invoke("agentStop", transcriptPath=str(transcript)) is None
    decider = engine.decide_turn("t_test", "STOP", "done")
    transcript.write_text(f"recorded {decider}")
    assert "not resolved" in invoke("agentStop", transcriptPath=str(transcript))["reason"]
    engine.resolve_topic("t_test", "done")
    assert invoke("agentStop", transcriptPath=str(transcript)) is None
    assert invoke("sessionStart") is None
