import io
import json

import pytest

from blast import BlastEngine
from blast.cli import main
from fakes import FakeEmbedder


@pytest.fixture
def engine(tmp_path):
    return BlastEngine(str(tmp_path), embedder=FakeEmbedder())


@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TOPIC", raising=False)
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
    return json.loads(out)["topic"]


def test_full_turn_loop(run, engine, tmp_path):
    tid = _declare(run)

    code, out, _ = run("bb", "show")  # only open topic is picked implicitly
    assert code == 0 and tid in out and "turn 1/3 is open" in out

    code, out, _ = run("bb", "propose", "--title", "LRU", "--content", "OrderedDict LRU", "--author", "perf")
    assert code == 0 and "PROPOSE" in out and "End the turn" in out
    idea = engine.get_blackboard_state(tid)["entries"][-1]["entry_id"]

    # A second action in the same turn is refused with exit 3 and a next: hint
    code, _, err = run("bb", "spike", "--finding", "x")
    assert code == 3 and "refused" in err and "next:" in err

    code, out, _ = run("bb", "check")
    assert code == 0 and out.startswith("CONTINUE")
    code, out, _ = run("bb", "decide", "continue", "--reason", "need RSS spike")
    assert code == 0 and "[CONTINUE]" in out

    report = tmp_path / "bench.md"
    report.write_text("# bench\n11.8MB\n")
    code, out, _ = run("bb", "spike", tid, "--idea", idea, "--finding", "11.8MB RSS",
                       "--data", '{"rss_mb": 11.8}', "--attach", str(report))
    assert code == 0
    spike = engine.get_blackboard_state(tid)["entries"][-1]
    assert spike["data"] == {"rss_mb": 11.8}
    rel = f"refs/{spike['entry_id']}.md"
    assert rel in spike["refs"] and (tmp_path / rel).read_text() == "# bench\n11.8MB\n"

    code, out, _ = run("bb", "decide", "stop", "--reason", "constraints met", "--target-answered")
    assert code == 0 and "[STOP]" in out and "resolve" in out

    code, out, _ = run("bb", "resolve", "--conclusion", "Adopt LRU", "--chosen", idea,
                       "--learning", "OrderedDict LRU fits 16MB at 100k items", "--repo", "rt")
    assert code == 0 and "learnings -> long-term memory: 1" in out
    t = engine.get_blackboard_state(tid)
    assert t["status"] == "RESOLVED" and len(t["learning_ids"]) == 1

    code, out, _ = run("bb", "ls")
    assert "no open topics" in out
    code, out, _ = run("bb", "ref", rel)
    assert "11.8MB" in out


def test_stdin_and_file_text(run, engine, tmp_path):
    tid = _declare(run)
    code, _, _ = run("bb", "propose", tid, "--title", "A", "--content", "-", stdin="from stdin\n")
    assert code == 0
    assert engine.get_blackboard_state(tid)["entries"][-1]["content"] == "from stdin\n"
    run("bb", "decide", tid, "continue", "--reason", "r")
    f = tmp_path / "c.txt"
    f.write_text("from file")
    code, _, _ = run("bb", "critique", tid, "--type", "endorsement", "--content", f"@{f}")
    rec = engine.get_blackboard_state(tid)["entries"][-1]
    assert code == 0 and rec["content"] == "from file" and rec["critique_type"] == "ENDORSEMENT"


def test_topic_required_when_ambiguous(run):
    _declare(run)
    _declare(run)
    code, _, err = run("bb", "show")
    assert code == 2 and "several open topics" in err


def test_failed_record_removes_attachment(run, engine, tmp_path):
    tid = _declare(run)
    run("bb", "propose", tid, "--title", "A")
    f = tmp_path / "x.md"
    f.write_text("x")
    code, _, _ = run("bb", "spike", tid, "--finding", "y", "--attach", str(f))
    assert code == 3
    assert list((tmp_path / "refs").iterdir()) == []


def test_mechanical_stop_is_reported(run, engine):
    tid = _declare(run, budget=1)
    run("bb", "propose", tid, "--title", "A")
    code, out, _ = run("bb", "decide", tid, "continue", "--reason", "more")
    assert code == 0 and "forced to STOP" in out


def test_extend_is_human_only(run):
    tid = _declare(run)
    code, _, err = run("bb", "extend", tid, "--author", "architect-agent")
    assert code == 2 and "only 'decider' or 'human'" in err
    code, _, _ = run("bb", "extend", tid, "--turns", "2")
    assert code == 0


def test_compact_defaults_to_everything_since_checkpoint(run, engine):
    tid = _declare(run)
    run("bb", "propose", tid, "--title", "A")
    run("bb", "decide", tid, "continue", "--reason", "r")
    code, out, _ = run("bb", "compact", tid, "--summary", "T1: proposed A")
    assert code == 0 and "supersedes 2 entries" in out
    code, out, _ = run("bb", "show", tid)
    assert "checkpoint" in out and "(no entries since the checkpoint)" in out


# ---------------------------------------------------------------- hooks

def _hook(run, name, payload):
    return run("hook", name, stdin=json.dumps(payload))


def test_session_start_lists_open_topics_or_stays_silent(run):
    code, out, _ = _hook(run, "session-start", {"hook_event_name": "SessionStart"})
    assert code == 0 and out == ""
    tid = _declare(run)
    code, out, _ = _hook(run, "session-start", {})
    assert tid in out and "blast-blackboard skill" in out


def test_stop_hook_blocks_only_this_sessions_unfinished_turn(run, tmp_path):
    tid = _declare(run)
    _, out, _ = run("bb", "propose", tid, "--title", "A")
    transcript = tmp_path / "t.jsonl"

    transcript.write_text("unrelated session\n")
    _, out_other, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    assert out_other == ""  # someone else's pending turn: don't block

    transcript.write_text(json.dumps({"tool_result": out}) + "\n")
    _, hook_out, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    decision = json.loads(hook_out)
    assert decision["decision"] == "block" and "blast bb decide" in decision["reason"]

    # never loops
    _, again, _ = _hook(run, "stop", {"transcript_path": str(transcript), "stop_hook_active": True})
    assert again == ""

    # decider STOP without resolve also blocks
    _, out2, _ = run("bb", "decide", tid, "stop", "--reason", "done")
    transcript.write_text(out + out2)
    _, hook_out, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    assert "not resolved" in json.loads(hook_out)["reason"]

    run("bb", "resolve", tid, "--conclusion", "done")
    _, hook_out, _ = _hook(run, "stop", {"transcript_path": str(transcript)})
    assert hook_out == ""


def test_subagent_stop_uses_agent_transcript(run, tmp_path):
    tid = _declare(run)
    _, out, _ = run("bb", "propose", tid, "--title", "A")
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

def test_setup_claude_is_idempotent_and_keeps_other_hooks(tmp_path, capsys):
    claude = tmp_path / ".claude"
    claude.mkdir()
    other = {"type": "command", "command": "echo hi"}
    (claude / "settings.json").write_text(json.dumps({
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {"Stop": [{"hooks": [other]}]},
    }))
    for _ in range(2):
        assert main(["setup", "claude", "--dir", str(tmp_path), "--blast-home", str(tmp_path / "home")]) == 0
    capsys.readouterr()

    s = json.loads((claude / "settings.json").read_text())
    assert s["permissions"]["allow"][0] == "Bash(ls:*)" and "Bash(blast bb:*)" in s["permissions"]["allow"]
    assert len(s["permissions"]["allow"]) == len(set(s["permissions"]["allow"]))
    stop_cmds = [h["command"] for g in s["hooks"]["Stop"] for h in g["hooks"]]
    assert stop_cmds.count("echo hi") == 1
    assert sum(c.endswith("hook stop") for c in stop_cmds) == 1
    assert any(h["command"].endswith("hook session-start") for g in s["hooks"]["SessionStart"] for h in g["hooks"])
    assert (claude / "skills" / "blast-blackboard" / "SKILL.md").read_text().startswith("---\nname: blast-blackboard")
    local = json.loads((claude / "settings.local.json").read_text())
    assert local["env"]["BLAST_HOME"] == str((tmp_path / "home").resolve())


def test_setup_claude_defaults_to_git_root_not_cwd(tmp_path, monkeypatch, capsys):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "blast" / "pkg"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    assert main(["setup", "claude"]) == 0
    capsys.readouterr()
    assert (tmp_path / ".claude" / "settings.json").exists()
    assert not (sub / ".claude").exists()

    # inside a Claude Code session the project dir wins
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(other))
    assert main(["setup", "claude"]) == 0
    assert (other / ".claude" / "skills" / "blast-blackboard" / "SKILL.md").exists()
