import contextlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from blast import BlastEngine
from blast.agents.prompting import item_work
from blast.cli import _on_person, build_parser, main
from blast.core.items import items_of
from blast.core.run_context import fingerprint
from conftest import AGENT_RUN_ENV
from fakes import FakeEmbedder, bound_engine
from policy_helpers import run_policy


pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


def test_cli_module_entry_point(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    result = subprocess.run(
        [sys.executable, "-m", "blast.cli", "setup", "--help"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "claude" in result.stdout
    assert "agent" not in result.stdout and "copilot" not in result.stdout


def test_mem_stale_replace_and_retire(run, engine, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "x.py").write_text("value = 1\n")
    git("add", ".")
    git("commit", "-m", "initial")
    anchor = git("rev-parse", "HEAD").stdout.strip()
    (repo / "x.py").write_text("value = 2\n")
    git("add", ".")
    git("commit", "-m", "change")
    monkeypatch.chdir(repo)
    old = engine.push_memory(
        "The behavior is documented in x.py.",
        repo="repo",
        category="observation",
        payload={"source": {"repo": str(repo), "commit": anchor, "task": "t7"}},
    )

    code, out, _ = run("mem", "stale", "--json")
    assert code == 0
    assert json.loads(out)[0]["id"] == old
    assert json.loads(out)[0]["changed_paths"] == ["x.py"]

    code, out, _ = run("mem", "replace", old, "The corrected durable rule.")
    assert code == 0 and "replaced" in out
    replacement = engine._get_fold_cache()["memories"][old]
    assert replacement["status"] == "SUPERSEDED"

    to_retire = engine.push_memory("Obsolete preference.", repo="repo", category="constraint")
    code, out, _ = run("mem", "retire", to_retire, "--reason", "No longer applicable")
    assert code == 0 and "retired" in out
    assert engine._get_fold_cache()["memories"][to_retire]["status"] == "DEPRECATED"


@pytest.fixture(autouse=True)
def healthy_server(monkeypatch):
    """Most tests are about the board, not the server: pretend a healthy one runs."""
    monkeypatch.setattr("blast.cli.views._server_problem", lambda: None)


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


@pytest.fixture
def run(engine, capsys, monkeypatch):
    for name in ("BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM", "BLAST_PLAN_ROLES", "BLAST_STEP", "CLAUDECODE",
                 "BLAST_TURN"):
        monkeypatch.delenv(name, raising=False)

    def _run(*argv, stdin=None, item=None):
        if item is not None:  # the run of a work item: $BLAST_ITEM, as the scheduler sets it
            monkeypatch.setenv("BLAST_ITEM", item)
        else:
            monkeypatch.delenv("BLAST_ITEM", raising=False)
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def _declare(run, budget=3):
    code, out, _ = run("bb", "declare", "Cache policy", "--goal", "pick one",
                       "--constraint", "16MB", "--json")
    assert code == 0
    return json.loads(out)["task"]


def test_context_reads_card_text_and_ref_headers_only(run, engine, monkeypatch):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    doc = "---\ntitle: Cache\ndescription: Check freshness before reuse.\n---\n" + "private body " * 35
    code, _, err = run("bb", "report", "--summary", "Cache invalidated", "--point", "TTL expired",
                       "--field", f"findings={doc}", item="a")
    assert code == 0, err
    monkeypatch.setenv("BLAST_TASK", "t1")
    code, text, err = run("bb", "context")
    assert code == 0, err
    assert "Cache invalidated" in text and "TTL expired" in text
    assert "Check freshness before reuse." in text and "private body" not in text
    index = json.loads(run("bb", "context", "t1", "--json")[1])
    assert index["refs"] == json.loads(run("bb", "refs", "--json")[1])
    cards = json.loads(run("bb", "context", "--cards", "--json")[1])
    assert cards["cards"] == index["cards"] and cards["refs"] == []
    assert run("bb", "refs", index["refs"][0]["name"])[1].rstrip() == doc.rstrip()


def test_refs_task_directory_and_short_reads(run, engine, monkeypatch):
    _declare(run)
    assert run("bb", "refs", "--json")[:2] == (0, "[]\n")
    _declare(run)
    monkeypatch.setenv("BLAST_TASK", "t1")
    root = engine.refs_dir("t1")
    (root / "spec").mkdir(parents=True)
    body = "# Plan\n\n" + "detail " * 100
    (root / "spec/plan.md").write_text(body)
    (root / "empty").touch()
    other = engine.refs_dir("t2")
    other.mkdir(exist_ok=True)
    (other / "plan.md").write_text("other")
    (root / "link").symlink_to(other / "plan.md")
    code, out, _ = run("bb", "refs", "--json", item="worker")
    assert code == 0
    rows = json.loads(out)
    assert [r["name"] for r in rows] == ["empty", "spec/plan.md"]
    assert rows[1]["summary"].startswith("# Plan detail") and len(rows[1]["summary"]) <= 120
    assert run("bb", "refs", "plan.md", item="worker")[:2] == (0, body + "\n")
    assert run("bb", "refs", "refs/t1/spec/plan.md")[:2] == (0, body + "\n")
    assert run("bb", "refs", "t2", "plan.md")[:2] == (0, "other\n")
    assert run("bb", "refs", "plan.md", "--json") == run("bb", "ref", "refs/t1/spec/plan.md", "--json")
    for bad in ("link", "../board.jsonl", str(other / "plan.md"), "missing"):
        assert run("bb", "refs", bad)[0] == 2
    (root / "plan.md").write_text("top")
    code, _, err = run("bb", "refs", "plan.md")
    assert code == 2 and "./spec/plan.md" in err
    assert run("bb", "refs", "./plan.md")[:2] == (0, "top\n")
    assert run("bb", "refs", "spec/plan.md")[:2] == (0, body + "\n")


def test_task_required_when_ambiguous(run):
    _declare(run)
    _declare(run)
    code, _, err = run("bb", "show")
    assert code == 2 and "several open tasks" in err


def test_extend_task_brief(run, engine):
    code, out, _ = run("bb", "declare", "Plan", "--goal", "First", "--constraint", "Keep", "--json")
    assert code == 0
    tid = json.loads(out)["task"]
    args = ("set", tid, "--add-goal", "Second", "--add-constraint", "Keep", "--add-constraint", "Verify")
    assert run(*args)[0] == 0
    assert run(*args)[1].startswith("no change")
    assert run("set", tid, "--add-goal", "Third", "--add-constraint", "a\nb")[0] == 2
    task = engine.get_blackboard_state(tid)
    assert task["goal"] == "First\n\nSecond"
    assert task["constraints"] == ["Keep", "Verify"]
    assert task["run"] == "draft"
    assert len([e for e in task["events"] if e["action"] == "TASK_UPDATED"]) == 1


def test_tags_declare_tag_ls_and_show(run, engine):
    code, out, _ = run("bb", "declare", "Tagged", "--tag", "Perf", "--tag", "cli,ux", "--json")
    assert code == 0
    tagged = json.loads(out)["task"]
    other = _declare(run)
    assert engine.get_blackboard_state(tagged)["tags"] == ["perf", "cli", "ux"]

    code, out, _ = run("set", tagged, "--tag", "Docs", "--untag", "ux")
    assert code == 0 and "TASK_UPDATED" in out and "tags=[perf, cli, docs]" in out and "tags      perf, cli, docs" in out
    code, out, _ = run("set", tagged, "--tag", "docs")
    assert code == 0 and out.startswith("no change")
    code, _, err = run("set", tagged, "--tag", " ")
    assert code == 2 and "non-empty" in err
    code, out, _ = run("set", tagged)  # no option: the settings
    assert code == 0 and out.startswith(f"settings of {tagged}") and "tags      perf, cli, docs" in out
    code, _, err = run("set", tagged, "--tag", "auto")
    assert code == 2 and "not a tag" in err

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
    assert code == 0 and "  [perf, cli, docs]" in out.splitlines()[1]


def test_checkpoint_updates_bounded_context(run, engine):
    tid = _declare(run)
    code, out, _ = run("bb", "checkpoint", tid, "--summary", "T1: proposed A")
    assert code == 0 and "CHECKPOINT" in out
    code, out, _ = run("bb", "show", tid)
    assert "checkpoint" in out and "(no entries since the checkpoint)" in out


def test_checkpoint_on_a_closed_task_is_refused_and_writes_nothing(run, engine):
    tid = _declare(run)
    assert run("bb", "resolve", tid, "--summary", "Done.")[0] == 0
    before = engine.board_file(tid).read_bytes()
    code, _, err = run("bb", "checkpoint", tid, "--summary", "Too late.")
    assert code == 3 and "is closed (RESOLVED)" in err, err
    assert engine.board_file(tid).read_bytes() == before


@pytest.mark.parametrize("flag", [
    ["--chosen", "t1.1"], ["--learnings", "[]"], ["--category", "decision"], ["--tag", "x"], ["--repo", "x"],
])
def test_resolve_removed_flags_are_rejected(run, engine, capsys, flag):
    tid = _declare(run)
    before = engine.board_file(tid).read_bytes()
    with pytest.raises(SystemExit) as ex:
        run("bb", "resolve", tid, "--summary", "Done.", *flag)
    assert ex.value.code == 2
    assert f"unrecognized arguments: {flag[0]}" in capsys.readouterr().err
    assert engine.board_file(tid).read_bytes() == before


@pytest.mark.parametrize("env, flags, author", [
    (None, [], "human"), ("claude-planner", [], "claude-planner"), ("claude-planner", ["--author", "bo"], "bo"),
])
def test_resolve_author_defaults_to_human_in_a_terminal(run, engine, monkeypatch, env, flags, author):
    tid = _declare(run)
    if env:
        monkeypatch.setenv("BLAST_AUTHOR", env)
    code, _, err = run("bb", "resolve", tid, "--summary", "Done.", *flags)
    assert code == 0, err
    [res] = [e for e in _entries(engine) if e.get("action") == "RESOLVE_TASK"]
    assert res["author"] == author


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


def test_the_stop_hook_command_is_gone():
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["hook", "stop"])
    assert exc.value.code == 2


def test_the_debate_and_housekeeping_commands_are_gone():
    parser = build_parser()
    for command in ("act", "propose", "spike", "critique", "compact", "record", "decide", "check", "extend",
                    "number", "migrate-items"):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["bb", command, "--summary", "legacy"])
        assert exc.value.code == 2


def test_the_summary_comes_from_stdin_or_a_file(run, engine, tmp_path):
    tid = _declare(run)
    code, _, _ = run("bb", "checkpoint", tid, "--summary", "-", stdin="from stdin\n")
    assert code == 0 and engine.get_blackboard_state(tid)["entries"][-1]["summary"]["title"] == "from stdin"
    f = tmp_path / "c.txt"
    f.write_text("from file")
    code, _, _ = run("bb", "checkpoint", tid, "--summary", f"@{f}")
    assert code == 0 and engine.get_blackboard_state(tid)["entries"][-1]["summary"]["title"] == "from file"


# ---------------------------------------------------------------- setup

@pytest.mark.parametrize("integration", ["agent", "copilot"])
def test_setup_no_longer_installs_persistent_integrations(integration):
    with pytest.raises(SystemExit) as exc:
        main(["setup", integration])
    assert exc.value.code == 2


def test_setup_claude_installs_skill_hooks_and_env_by_default(tmp_path, capsys):
    claude = tmp_path / ".claude"
    claude.mkdir()
    settings = claude / "settings.json"
    settings.write_text(json.dumps({
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
    }))
    for _ in range(2):
        assert main(["setup", "claude", "--dir", str(tmp_path), "--blast-home", str(tmp_path / "home")]) == 0
    capsys.readouterr()

    merged = json.loads(settings.read_text())
    assert "Bash(ls:*)" in merged["permissions"]["allow"]
    assert "Bash(blast bb:*)" in merged["permissions"]["allow"]
    local = json.loads((claude / "settings.local.json").read_text())
    assert local["env"]["BLAST_HOME"] == str((tmp_path / "home").resolve())
    assert (claude / "skills" / "blast" / "SKILL.md").is_file()


def test_setup_claude_no_skill_only_configures_environment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["setup", "claude", "--user", "--no-skill", "--blast-home", str(tmp_path / "home")]) == 0
    capsys.readouterr()

    settings = tmp_path / ".claude" / "settings.json"
    assert json.loads(settings.read_text())["env"]["BLAST_HOME"] == str((tmp_path / "home").resolve())
    assert not (tmp_path / ".claude" / "skills").exists()


def test_guide_prints_the_cli_guide(capsys):
    assert main(["guide"]) == 0
    out = capsys.readouterr().out
    assert "Blast CLI guide" in out and "Common commands" in out
    assert "blast bb ref" in out and "blast bb report" in out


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
    assert (tmp_path / ".claude" / "skills" / "blast" / "SKILL.md").is_file()
    assert not (sub / ".claude").exists()

    # inside a Claude Code session the project dir wins
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(other))
    assert main(["setup", "claude"]) == 0
    assert (other / ".claude" / "settings.local.json").exists()
    assert (other / ".claude" / "skills" / "blast" / "SKILL.md").is_file()


@pytest.mark.parametrize("flag", [
    ["--auto"], ["--worktree"], ["--via", "x"], ["--task", "t9"], ["--summary", "s"], ["--point", "p"],
])
def test_declare_removed_flags_are_rejected(run, engine, capsys, flag):
    with pytest.raises(SystemExit) as ex:
        run("bb", "declare", "X", *flag)
    assert ex.value.code == 2 and "unrecognized arguments" in capsys.readouterr().err
    assert engine.get_blackboard_state()["tasks"] == {}


def test_declare_in_an_item_run_drafts_but_does_not_start(run, engine):
    code, _, err = run("bb", "declare", "Child", "--running", item="a")
    assert code == 2 and "--running" in err
    assert engine.get_blackboard_state()["tasks"] == {}
    code, _, err = run("bb", "declare", "Child", item="a")
    assert code == 0, err
    assert engine.get_blackboard_state()["tasks"]["t1"]["run"] == "draft"


@pytest.mark.parametrize("argv, why", [
    (("set", "t1", "--run", "running"), "for people only"), (("bb", "msg", "t1", "Plan it."), "a person starts it"),
])
def test_an_item_run_cannot_start_a_draft(run, engine, argv, why):
    assert run("bb", "declare", "Child", item="a")[0] == 0
    before = len(engine.get_blackboard_state()["tasks"]["t1"]["entries"])
    code, _, err = run(*argv, item="a")
    assert code == 2 and why in err
    t = engine.get_blackboard_state()["tasks"]["t1"]
    assert (t["run"], len(t["entries"])) == ("draft", before)
    assert run(*argv)[0] == 0  # a person can
    # a running task takes a message from an item run; settings stay people-only
    assert run(*argv, item="a")[0] == (2 if argv[0] == "set" else 0)


def test_an_item_run_cannot_start_a_task_stopped_just_before_the_write(run, engine, monkeypatch):
    method, argv = "message_planner", ("bb", "msg", "t1", "Plan it.")
    assert run("bb", "declare", "Child", "--running")[0] == 0
    write = getattr(engine, method)

    def stopped_first(*args, **kwargs):  # a person sets it back to draft between the command and its write
        monkeypatch.setattr(engine, method, write)
        engine.set_task_settings("t1", {"run": "draft"})
        return write(*args, **kwargs)

    monkeypatch.setattr(engine, method, stopped_first)
    code, _, err = run(*argv, item="a")
    assert code == 2 and "a person starts it" in err
    t = engine.get_blackboard_state()["tasks"]["t1"]
    assert (t["run"], t["max_cost_usd"]) == ("draft", 5.0)


def test_resuming_an_uncapped_task_adds_no_cap(run, engine):
    from blast.dashboard import task_config
    for title, tid in (("Set", "t1"), ("Dashboard", "t2")):
        assert run("bb", "declare", title)[0] == 0
        assert run("set", tid, "--run", "paused")[0] == 0
    assert run("set", "t1", "--run", "running")[0] == 0
    task_config(engine.project, "t2", state="resume")
    for t in engine.get_blackboard_state()["tasks"].values():
        assert t["run"] == "running" and t.get("max_cost_usd") is None


@pytest.mark.parametrize("start", [
    ("set", "t1", "--run", "running"), ("bb", "msg", "t1", "Plan it."), "dashboard",
])
@pytest.mark.parametrize("cap", [None, 2.0])
def test_a_started_draft_has_a_spend_cap(run, engine, start, cap):
    from blast.dashboard import task_config
    assert run("bb", "declare", "Plain", *([] if cap is None else ["--max-cost", str(cap)]))[0] == 0
    assert engine.get_blackboard_state()["tasks"]["t1"].get("max_cost_usd") == cap
    if start == "dashboard":
        task_config(engine.project, "t1", state="start")
    else:
        assert run(*start)[0] == 0
    t = engine.get_blackboard_state()["tasks"]["t1"]
    assert (t["run"], t["max_cost_usd"]) == ("running", cap or 5.0)



# ---------------------------------------------------------------- shared helpers

from blast.agents.traits import default_role_traits  # noqa: E402
from blast.core.items import Item, item_state  # noqa: E402

ROLES = default_role_traits()
PLANNER_KEY = "planner@t1.0"


def _items_task(engine, *workers, max_cost=None):
    """An auto task with a planner item (added as the task handler would) and ``workers``."""
    engine.declare_task(None, title="Pick a cache", goal="land one", auto=True, max_cost_usd=max_cost)
    why = {"kind": "start", "blocked": [], "basis_id": "t1.0"}
    engine.add_items("t1", [Item(PLANNER_KEY, "Plan the task", "planner", why=why)],
                     roles=ROLES, author="blast", from_handler=True)
    if workers:
        engine.add_items("t1", list(workers), roles=ROLES)
    return "t1"


def _entries(engine, tid="t1"):
    return engine.get_blackboard_state(tid)["entries"]


def _state(engine, key, tid="t1"):
    return item_state(engine.get_blackboard_state()["tasks"][tid], key)


def _plan(engine, *keys):
    """The planner's REPORT, through the engine: explorer items ``keys``, no dependencies."""
    engine.report_item("t1", PLANNER_KEY, "Plan.", roles=ROLES,
                       items=[{"key": k, "title": f"Do {k}", "role": "explorer"} for k in keys])


def _gated(engine, approve="all", items=None):
    """An auto task whose planner REPORT emitted ``items``; under ``approve`` the harness mounts a ``human``
    ``approve-<key>`` item beside each item it holds back."""
    engine.declare_task(None, title="Pick a cache", goal="land one", auto=True, approve=approve)
    why = {"kind": "start", "blocked": [], "basis_id": "t1.0"}
    engine.add_items("t1", [Item(PLANNER_KEY, "Plan the task", "planner", why=why)],
                     roles=ROLES, author="blast", from_handler=True)
    rows = items or [{"key": "lru", "title": "Measure LRU", "role": "explorer"},
                     {"key": "compact", "title": "Measure compaction", "role": "explorer"}]
    engine.report_item("t1", PLANNER_KEY, "Plan.", roles=ROLES, author="claude-planner", items=rows)
    return "t1"


def _last(engine, action, tid="t1"):
    return [e for e in _entries(engine, tid) if e["action"] == action][-1]


@pytest.fixture
def review_flow(monkeypatch):
    from blast.flows import item, seq
    from blast.harness.flowspec import FLOWS
    monkeypatch.delenv("BLAST_FLOWS", raising=False)
    monkeypatch.setitem(FLOWS, "review", seq(item("a", "explorer", "Look"), item("b", "reviewer", "Review")))
    return "review"


def _last_report(engine):
    return [e for e in _entries(engine) if e.get("action") == "REPORT"][-1]


_HEAD = "---\ntitle: Cache trace\ndescription: LRU misses fall after warm-up\n---\n\n"  # a long agent text starts with a header
