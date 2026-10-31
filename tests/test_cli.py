import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from blast import BlastEngine
from blast.cli import build_parser, main
from fakes import FakeEmbedder, bound_engine


def test_cli_module_entry_point(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    result = subprocess.run(
        [sys.executable, "-m", "blast.cli", "setup", "--help"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "claude" in result.stdout
    assert "agent" not in result.stdout and "copilot" not in result.stdout


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_AUTHOR", raising=False)

    def _run(*argv, stdin=None):
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def _declare(run, budget=3):
    code, out, _ = run("bb", "declare", "Cache policy", "--target", "pick one",
                       "--constraint", "16MB", "--budget", str(budget), "--json")
    assert code == 0
    return json.loads(out)["task"]


def test_full_turn_loop(run, engine, tmp_path):
    tid = _declare(run)

    code, out, _ = run("bb", "show")  # only open task is picked implicitly
    assert code == 0 and tid in out and "turn 1/3 is open" in out

    code, out, _ = run("bb", "record", "--kind", "propose", "--summary", "OrderedDict LRU", "--author", "perf")
    assert code == 0 and "PROPOSE" in out and "End the turn" in out
    assert "optional preview" in out
    idea = engine.get_blackboard_state(tid)["entries"][-1]["entry_id"]

    # A second action in the same turn is refused with exit 3 and a next: hint
    code, _, err = run("bb", "record", "--kind", "spike", "--summary", "x")
    assert code == 3 and "refused" in err and "next:" in err

    code, out, _ = run("bb", "check")
    assert code == 0 and out.startswith("CONTINUE")
    code, out, _ = run("bb", "decide", "continue", "--summary", "need RSS spike")
    assert code == 0 and "[CONTINUE]" in out

    report = tmp_path / "bench.md"
    report.write_text("# bench\n11.8MB\n")
    code, out, _ = run("bb", "record", tid, "--kind", "spike", "--link", f"tests={idea}",
                       "--summary", "11.8MB RSS", "--attach", str(report))
    assert code == 0
    spike = engine.get_blackboard_state(tid)["entries"][-1]
    assert spike["links"] == [{"relation": "tests", "entry_id": idea}]
    rel = f"refs/{spike['entry_id']}.md"
    assert rel in spike["refs"] and (engine.project_dir / rel).read_text() == "# bench\n11.8MB\n"

    code, out, _ = run("bb", "decide", "stop", "--summary", "target and constraints are met")
    assert code == 0 and "[STOP]" in out and "resolve" in out

    code, out, _ = run("bb", "resolve", "--summary", "Adopt LRU", "--chosen", idea,
                       "--learning", "OrderedDict LRU fits 16MB at 100k items", "--repo", "rt")
    assert code == 0 and "learnings -> long-term memory: 1" in out
    t = engine.get_blackboard_state(tid)
    assert t["status"] == "RESOLVED" and len(t["learning_ids"]) == 1

    code, out, _ = run("bb", "ls")
    assert "no open tasks" in out
    code, out, _ = run("bb", "ref", rel)
    assert "11.8MB" in out


def test_stdin_and_file_text(run, engine, tmp_path):
    tid = _declare(run)
    code, _, _ = run("bb", "record", tid, "--kind", "propose", "--summary", "-", stdin="from stdin\n")
    assert code == 0
    assert engine.get_blackboard_state(tid)["entries"][-1]["summary"] == "from stdin"
    run("bb", "decide", tid, "continue", "--summary", "r")
    f = tmp_path / "c.txt"
    f.write_text("from file")
    code, _, _ = run("bb", "record", tid, "--kind", "critique", "--verdict", "endorsement", "--summary", f"@{f}")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert code == 0 and rec["summary"] == "from file" and rec["critique_type"] == "ENDORSEMENT"


def test_task_required_when_ambiguous(run):
    _declare(run)
    _declare(run)
    code, _, err = run("bb", "show")
    assert code == 2 and "several open tasks" in err


def test_record_dispatches_by_kind(run, engine):
    tid = _declare(run)
    code, _, _ = run("bb", "record", tid, "--kind", "propose", "--summary", "A", "--confidence", "0.7",
                     "--link", "refines=b_parent")
    assert code == 0
    proposal = engine.get_blackboard_state(tid)["entries"][-1]
    assert proposal["action"] == "PROPOSE" and proposal["confidence"] == 0.7
    assert proposal["links"] == [{"relation": "refines", "entry_id": "b_parent"}]

    run("bb", "decide", tid, "continue", "--summary", "test spike")
    code, _, _ = run("bb", "record", tid, "--kind", "spike", "--summary", "Measured", "--link",
                     f"tests={proposal['entry_id']}")
    assert code == 0
    spike = engine.get_blackboard_state(tid)["entries"][-1]
    assert spike["action"] == "SPIKE_RESULT"
    assert spike["links"] == [{"relation": "tests", "entry_id": proposal["entry_id"]}]
    assert "changed_files" not in spike

    run("bb", "decide", tid, "continue", "--summary", "review result")
    code, _, _ = run("bb", "record", tid, "--kind", "critique", "--summary", "Accepted", "--link",
                     f"reviews={proposal['entry_id']}", "--verdict", "endorsement")
    assert code == 0
    critique = engine.get_blackboard_state(tid)["entries"][-1]
    assert critique["action"] == "CRITIQUE" and critique["critique_type"] == "ENDORSEMENT"
    assert critique["links"] == [{"relation": "reviews", "entry_id": proposal["entry_id"]}]


def test_old_action_commands_are_removed():
    parser = build_parser()
    for command in ("act", "propose", "spike", "critique", "compact"):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["bb", command, "--summary", "legacy"])
        assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["bb", "record", "--kind", "spike", "--summary", "x", "--data", "{}"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["bb", "record", "--kind", "spike", "--summary", "x", "--turn", "1"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["bb", "record", "--kind", "spike", "--summary", "x", "--changed-file", "src/a.py"])
    assert exc.value.code == 2
    for command in ("check", "decide"):
        argv = ["bb", command, "--target-answered"]
        if command == "decide":
            argv.insert(2, "stop")
            argv += ["--summary", "done"]
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2


def test_failed_record_removes_attachment(run, engine, tmp_path):
    tid = _declare(run)
    run("bb", "record", tid, "--kind", "propose", "--summary", "A")
    f = tmp_path / "x.md"
    f.write_text("x")
    code, _, _ = run("bb", "record", tid, "--kind", "spike", "--summary", "y", "--attach", str(f))
    assert code == 3
    assert list(engine.refs_dir.iterdir()) == []


def test_project_ref_attachment_is_not_copied(run, engine):
    tid = _declare(run)
    run("bb", "record", tid, "--kind", "propose", "--summary", "A")
    run("bb", "decide", tid, "continue", "--summary", "more")
    attachment = engine.refs_dir / "shared-report.md"
    attachment.write_text("central artifact")

    code, _, _ = run("bb", "record", tid, "--kind", "spike", "--summary", "B", "--attach", str(attachment))
    assert code == 0
    spike = engine.get_blackboard_state(tid)["entries"][-1]
    assert spike["refs"] == ["refs/shared-report.md"]
    assert list(engine.refs_dir.iterdir()) == [attachment]

    code, out, _ = run("bb", "ref", "refs/shared-report.md")
    assert code == 0 and "central artifact" in out


def test_mechanical_stop_is_reported(run, engine):
    tid = _declare(run, budget=1)
    run("bb", "record", tid, "--kind", "propose", "--summary", "A")
    code, out, _ = run("bb", "decide", tid, "continue", "--summary", "more")
    assert code == 0 and "forced to STOP" in out


def test_extend_is_human_only(run):
    tid = _declare(run)
    code, _, err = run("bb", "extend", tid, "--author", "architect-agent")
    assert code == 2 and "only a person ('human')" in err
    code, _, _ = run("bb", "extend", tid, "--turns", "2")
    assert code == 0


def test_tags_declare_tag_ls_and_show(run, engine):
    code, out, _ = run("bb", "declare", "Tagged", "--tag", "Perf", "--tag", "cli,ux", "--json")
    assert code == 0
    tagged = json.loads(out)["task"]
    other = _declare(run)
    assert engine.get_blackboard_state(tagged)["tags"] == ["perf", "cli", "ux"]

    code, out, _ = run("bb", "tag", tagged, "--add", "Docs", "--remove", "ux")
    assert code == 0 and "TAG_TASK" in out and "[+docs -ux]" in out and "tags: perf, cli, docs" in out
    code, out, _ = run("bb", "tag", tagged, "--add", "docs")
    assert code == 0 and out.startswith("no change")
    code, _, err = run("bb", "tag", tagged, "--add", " ")
    assert code == 2 and "non-empty" in err
    code, _, err = run("bb", "tag", tagged)
    assert code == 2 and "--add and/or --remove" in err

    # --tag filters with AND semantics; ls shows tags
    code, out, _ = run("bb", "ls")
    assert code == 0 and tagged in out and other in out and "[perf, cli, docs]" in out
    code, out, _ = run("bb", "ls", "--tag", "PERF", "--tag", "docs")
    assert code == 0 and tagged in out and other not in out
    code, out, _ = run("bb", "ls", "--tag", "perf", "--tag", "ux")
    assert code == 0 and "no open tasks" in out and "tagged perf, ux" in out
    code, out, _ = run("bb", "ls", "--tag", "cli", "--json")
    assert [t["task"] for t in json.loads(out)] == [tagged] and json.loads(out)[0]["tags"] == ["perf", "cli", "docs"]

    code, out, _ = run("bb", "show", tagged)
    assert code == 0 and "tags: perf, cli, docs" in out


def test_checkpoint_updates_bounded_context(run, engine):
    tid = _declare(run)
    run("bb", "record", tid, "--kind", "propose", "--summary", "A")
    run("bb", "decide", tid, "continue", "--summary", "r")
    code, out, _ = run("bb", "checkpoint", tid, "--summary", "T1: proposed A")
    assert code == 0 and "CHECKPOINT" in out
    code, out, _ = run("bb", "show", tid)
    assert "checkpoint" in out and "(no entries since the checkpoint)" in out


# ---------------------------------------------------------------- hooks

def _hook(run, name, payload):
    return run("hook", name, stdin=json.dumps(payload))


def test_session_start_lists_open_tasks_or_stays_silent(run):
    code, out, _ = _hook(run, "session-start", {"hook_event_name": "SessionStart"})
    assert code == 0 and out == ""
    tid = _declare(run)
    code, out, _ = _hook(run, "session-start", {})
    assert tid in out and "blast-blackboard skill" in out


def test_session_start_debug_logs_only_to_stderr(run, monkeypatch):
    monkeypatch.delenv("BLAST_HOOK_DEBUG", raising=False)
    code, out, err = _hook(run, "session-start", {})
    assert code == 0 and out == "" and err == ""

    monkeypatch.setenv("BLAST_HOOK_DEBUG", "1")
    code, out, err = _hook(run, "session-start", {"cwd": "/example", "secret": "not logged"})
    assert code == 0 and out == ""
    assert "waiting for JSON on stdin" in err
    assert '"cwd": "/example"' in err
    assert "no open tasks; no context emitted" in err
    assert "not logged" not in err

    tid = _declare(run)
    code, out, err = _hook(run, "session-start", {})
    assert code == 0 and tid in out
    assert "[blast hook]" not in out
    assert "session context emitted" in err and tid in err


def test_stop_hook_blocks_only_this_sessions_unfinished_turn(run, tmp_path):
    tid = _declare(run)
    _, out, _ = run("bb", "record", tid, "--kind", "propose", "--summary", "A")
    transcript = tmp_path / "t.jsonl"

    transcript.write_text("unrelated session\n")
    _, out_other, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    assert out_other == ""  # someone else's pending turn: don't block

    _, shown, _ = run("bb", "show", tid)
    transcript.write_text(json.dumps({"tool_result": shown}) + "\n")
    _, out_read, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    assert out_read == ""  # only read the pending entry: still not this session's turn

    transcript.write_text(json.dumps({"tool_result": out}) + "\n")
    _, hook_out, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    decision = json.loads(hook_out)
    assert decision["decision"] == "block" and "blast bb decide" in decision["reason"]

    # never loops
    _, again, _ = _hook(run, "stop", {"transcript_path": str(transcript), "stop_hook_active": True})
    assert again == ""

    # decider STOP without resolve also blocks
    _, out2, _ = run("bb", "decide", tid, "stop", "--summary", "done")
    transcript.write_text(out + out2)
    _, hook_out, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    assert "not resolved" in json.loads(hook_out)["reason"]

    run("bb", "resolve", tid, "--summary", "done")
    _, hook_out, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    assert hook_out == ""


def test_subagent_stop_uses_agent_transcript(run, tmp_path):
    tid = _declare(run)
    _, out, _ = run("bb", "record", tid, "--kind", "propose", "--summary", "A")
    main_t, agent_t = tmp_path / "main.jsonl", tmp_path / "agent.jsonl"
    main_t.write_text(out)
    agent_t.write_text("nothing")
    _, hook_out, _ = _hook(run, "stop", {"hook_event_name": "SubagentStop",
                                         "transcript_path": str(main_t),
                                         "agent_transcript_path": str(agent_t)})
    assert hook_out == ""


def test_hooks_fail_open(run):
    code, out, _ = run("hook", "stop", stdin="not json")
    assert code == 0 and out == ""


# ---------------------------------------------------------------- setup

@pytest.mark.parametrize("integration", ["agent", "copilot"])
def test_setup_no_longer_installs_persistent_integrations(integration):
    with pytest.raises(SystemExit) as exc:
        main(["setup", integration])
    assert exc.value.code == 2


def test_setup_claude_only_configures_environment(tmp_path, capsys):
    claude = tmp_path / ".claude"
    claude.mkdir()
    settings = claude / "settings.json"
    original_settings = json.dumps({
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
    })
    settings.write_text(original_settings)
    for _ in range(2):
        assert main(["setup", "claude", "--dir", str(tmp_path), "--blast-home", str(tmp_path / "home")]) == 0
    capsys.readouterr()

    assert settings.read_text() == original_settings
    local = json.loads((claude / "settings.local.json").read_text())
    assert local["env"]["BLAST_HOME"] == str((tmp_path / "home").resolve())
    assert not (claude / "skills").exists()


def test_setup_claude_user_configures_environment_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["setup", "claude", "--user", "--blast-home", str(tmp_path / "home")]) == 0
    capsys.readouterr()

    settings = tmp_path / ".claude" / "settings.json"
    assert json.loads(settings.read_text())["env"]["BLAST_HOME"] == str((tmp_path / "home").resolve())
    assert not (tmp_path / ".claude" / "skills").exists()


@pytest.mark.parametrize("source", ["default", "env", "home", "blast-home"])
def test_setup_claude_pins_effective_home(tmp_path, monkeypatch, capsys, source):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BLAST_HOME", raising=False)
    home = tmp_path / ".blast" if source == "default" else tmp_path / "custom-home"
    argv = ["setup", "claude", "--dir", str(tmp_path)]
    if source == "env":
        monkeypatch.setenv("BLAST_HOME", str(home))
    elif source == "home":
        argv = ["--home", str(home), *argv]
    elif source == "blast-home":
        argv += ["--blast-home", str(home)]
    local_path = tmp_path / ".claude" / "settings.local.json"
    local_path.parent.mkdir()
    local_path.write_text(json.dumps({"env": {"OTHER": "keep"}, "permissions": {"allow": []}}))

    for _ in range(2):
        assert main(argv) == 0
    capsys.readouterr()
    local = json.loads(local_path.read_text())
    assert local["env"]["BLAST_HOME"] == str(home.resolve())
    assert local["env"]["OTHER"] == "keep"
    assert local["permissions"] == {"allow": []}


def test_setup_claude_defaults_to_git_root_not_cwd(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BLAST_HOME", raising=False)
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "blast" / "pkg"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    assert main(["setup", "claude"]) == 0
    capsys.readouterr()
    assert (tmp_path / ".claude" / "settings.local.json").exists()
    assert not (tmp_path / ".claude" / "settings.json").exists()
    assert not (sub / ".claude").exists()

    # inside a Claude Code session the project dir wins
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(other))
    assert main(["setup", "claude"]) == 0
    assert (other / ".claude" / "settings.local.json").exists()
    assert not (other / ".claude" / "skills").exists()


def test_declare_reads_summary_from_file(run, tmp_path):
    note = tmp_path / "note.md"
    note.write_text("Headline from a file\nmore detail", encoding="utf-8")
    code, out, _ = run("bb", "declare", "File summary", "--target", "t", "--summary", f"@{note}", "--json")
    assert code == 0
    _, entry, _ = run("bb", "ref", json.loads(out)["entry_id"])
    assert "Headline from a file" in entry and f"@{note}" not in entry


def test_decide_and_resolve_are_signed_by_the_agent(run, engine, monkeypatch):
    tid = _declare(run)
    monkeypatch.setenv("BLAST_AUTHOR", "claude-explorer")
    run("bb", "record", tid, "--kind", "spike", "--summary", "Measured.")
    assert run("bb", "decide", tid, "stop", "--summary", "Answered.")[0] == 0
    assert run("bb", "resolve", tid, "--summary", "Done.")[0] == 0
    authors = [(r["action"], r["author"]) for r in engine.get_blackboard_state(tid)["entries"][1:]]
    assert authors == [("SPIKE_RESULT", "claude-explorer"), ("DECIDER_CHECK", "claude-explorer"),
                       ("RESOLVE_TASK", "claude-explorer")]
    code, _, err = run("bb", "extend", tid, "--author", "decider")
    assert code == 2 and "only a person" in err
