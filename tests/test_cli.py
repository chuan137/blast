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


# ---------------------------------------------------------------- work items: blast bb report / show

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


def test_worker_report_ends_its_item(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"), Item("b", "Use A", "explorer", after=("a",)))
    code, out, err = run("bb", "report", "--summary", "A uses 12 MB.", "--field", "findings=12 MB RSS",
                         "--field", "notes=the numbers", item="a")
    assert code == 0, err
    rep = _entries(engine)[-1]
    assert rep["action"] == "REPORT" and rep["item"] == "a" and "step" not in rep and "plan" not in rep
    assert rep["form"]["findings"] == "12 MB RSS"
    assert rep["form"]["notes"] == "the numbers" and not rep["refs"]
    assert f"recorded {rep['id']}" in out and "next:" not in out
    assert _state(engine, "a") == "done" and _state(engine, "b") == "ready"  # the dependant starts at once
    code, _, err = run("bb", "report", "--summary", "Again.", "--field", "findings=again", item="a")
    assert code == 3 and "item 'a' is already done" in err


@pytest.mark.parametrize("flag", ["--full", "--all", "--ltm"])
def test_show_item_view_refuses_task_view_flags(run, engine, flag):
    _items_task(engine, Item("a", "A", "explorer"))
    before = len(_entries(engine))
    for argv, item in ((("t1/a",), None), (("t1", "--item", "a"), None), ((), "a")):
        code, out, err = run("bb", "show", *argv, flag, item=item)
        assert code == 2 and not out and flag in err and "task view" in err
    assert len(_entries(engine)) == before
    assert run("bb", "show", "t1/a")[0] == 0
    code, out, err = run("bb", "show", "t1", flag)
    assert code == 0 and out, err


@pytest.mark.parametrize("argv", [("--last", "1"), ("--repo", "x")])
def test_show_last_and_repo_are_gone(run, engine, argv):
    _items_task(engine)
    with pytest.raises(SystemExit) as exit_info:
        run("bb", "show", "t1", *argv)
    assert exit_info.value.code == 2


def test_report_is_refused_in_a_questions_comment_turn(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("q", "Which one?", "human"))
    code, _, err = run("bb", "report", "--summary", "Answered.", item="q")  # $BLAST_ITEM is the question
    assert code == 3 and "only a person resolves it" in err
    assert _state(engine, "q") != "done"


def test_report_takes_item_from_flag_and_needs_one(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer"))
    code, _, err = run("bb", "report", "--summary", "Done.")
    assert code == 2 and "pass --item KEY" in err and "$BLAST_ITEM" in err
    with pytest.raises(SystemExit):  # --step (and $BLAST_STEP) are gone
        run("bb", "report", "--step", "a", "--summary", "Done.")
    code, _, err = run("bb", "report", "--item", "b", "--summary", "B done.", "--field", "findings=B ok")
    assert code == 0, err
    assert _state(engine, "b") == "done" and _state(engine, "a") == "ready"
    code, _, err = run("bb", "report", "--item", "zz", "--summary", "x")
    assert code == 3 and "has no item 'zz'" in err


def test_worker_blocked_is_a_valid_end(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer", after=("a",)))
    before = engine.board_file("t1").read_bytes()
    with pytest.raises(SystemExit) as exc:
        run("bb", "report", "--blocked", item="a")
    assert exc.value.code == 2
    code, _, err = run("bb", "report", "--blocked", "x", "--summary", "y", item="a")
    assert code == 2 and "--blocked takes only the reason and --point, not --summary" in err
    assert engine.board_file("t1").read_bytes() == before
    code, out, err = run("bb", "report", "--blocked", "No benchmark exists.", item="a")
    assert code == 0, err
    blk = _entries(engine)[-1]
    assert blk["action"] == "BLOCKED" and blk["item"] == "a" and blk["summary"]["title"] == "No benchmark exists."
    assert f"recorded {blk['id']}" in out and "next:" not in out
    assert _state(engine, "a") == "blocked" and _state(engine, "b") == "waiting"


def test_worker_report_may_not_direct(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    before = engine.board_file("t1").read_bytes()
    for extra in (["--items", '[{"key": "x", "title": "X", "role": "explorer"}]'], ["--retry", "a"],
                  ["--drop", "a"], ["--close", "resolved"]):
        code, _, err = run("bb", "report", "--summary", "Done.", *extra, item="a")
        assert code == 3 and "which does not direct" in err and "nothing was written" in err, extra
    assert engine.board_file("t1").read_bytes() == before


def test_director_report_round_trip(run, engine, tmp_path):
    _items_task(engine)
    items = [{"key": "lru", "title": "Measure LRU", "role": "explorer",
              "goal": "RSS at 10k", "constraints": ["a log"], "refs": ["follow-up:t2", "docs/x.md"]},
             {"key": "check", "title": "Check LRU", "role": "reviewer", "after": ["lru"], "group": "review"}]
    f = tmp_path / "items.json"
    f.write_text(json.dumps(items))
    code, out, err = run("bb", "report", "--summary", "Measure, then check.", "--items", str(f), item=PLANNER_KEY)
    assert code == 0, err
    assert "added items: lru, check" in out
    rep = next(e for e in _entries(engine) if e["action"] == "REPORT")
    assert rep["item"] == PLANNER_KEY and rep["items"] == ["lru", "check"]
    check = next(e for e in _entries(engine) if e.get("key") == "check")
    assert check["after"] == ["lru"] and check["group"] == "review"
    assert _state(engine, "lru") == "ready" and _state(engine, PLANNER_KEY) == "done"

    # Round two (stuck): lru blocked; the next planner retries it, and adds an item from stdin.
    engine.block_item("t1", "lru", "flaky run")
    engine.add_items("t1", [Item("planner@t1.9", "Handle blocked items: lru", "planner")], roles=ROLES,
                     from_handler=True)
    code, out, err = run("bb", "report", "--summary", "Retry lru; add a sweep.", "--retry", "lru", "--items", "-",
                         stdin=json.dumps([{"key": "sweep", "title": "Sweep sizes", "role": "explorer",
                                            "after": ["lru"]}]), item="planner@t1.9")
    assert code == 0, err
    assert "added items: sweep" in out and "retried: lru" in out
    assert _state(engine, "lru") == "ready" and _state(engine, "check") == "waiting"

    # Round three: lru blocked again, not retried: dropped with its dependants; --drop names more.
    engine.block_item("t1", "lru", "really broken")
    engine.add_items("t1", [Item("planner@t1.15", "Handle blocked items: lru", "planner"),
                            Item("spare", "Spare", "explorer")], roles=ROLES, from_handler=True)
    code, out, err = run("bb", "report", "--summary", "Replace lru.", "--drop", "spare",
                         "--items", '[{"key": "lru-2", "title": "Measure LRU again", "role": "explorer"}]',
                         item="planner@t1.15")
    assert code == 0, err
    assert "dropped: lru, check, sweep, spare" in out
    assert {k: _state(engine, k) for k in ("lru", "check", "sweep", "spare", "lru-2")} == {
        "lru": "dropped", "check": "dropped", "sweep": "dropped", "spare": "dropped", "lru-2": "ready"}

    # Last round: close, with a learning.
    engine.report_item("t1", "lru-2", "Fits.", roles=ROLES, form={"findings": "12 MB"})
    engine.add_items("t1", [Item("planner@t1.20", "Re-plan", "planner")], roles=ROLES, from_handler=True)
    code, out, err = run("bb", "report", "--summary", "LRU fits in 12 MB.", "--close", "resolved",
                         "--learning", "LRU fits 10k entries in 12 MB", item="planner@t1.20")
    assert code == 0, err
    assert "task closed (RESOLVED)" in out and "next:" not in out
    res = _entries(engine)[-1]
    assert res["action"] == "RESOLVE_TASK" and res["outcome"] == "RESOLVED" and res["summary"]["title"] == "LRU fits in 12 MB."
    assert res["learnings"][0]["summary"] == "LRU fits 10k entries in 12 MB"
    [stored] = [m for m in engine._get_fold_cache()["active_memories"] if m["summary"] == "LRU fits 10k entries in 12 MB"]
    assert stored["payload"]["source"]["task"] == "t1"
    assert stored["payload"]["source"]["item"] == "planner@t1.20"


def test_start_wake_requires_an_action_without_other_work(run, engine):
    _items_task(engine)
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", item=PLANNER_KEY)
    assert code == 3 and "must carry items, retry or close" in err
    assert engine.board_file("t1").read_bytes() == before


def test_director_report_validation_errors_write_nothing(run, engine):
    engine.declare_task(None, title="Pick a cache", run="running")
    engine.message_planner("t1", "Plan or close.")
    engine.add_items("t1", [Item("old", "Old", "explorer")], roles=ROLES)
    before = engine.board_file("t1").read_bytes()
    invalid_reports = [
        (["--items", "[not json"], 2, "--items is not valid JSON"),
        (["--items", '{"key": "a"}'], 2, "--items must be a JSON array"),
        (["--items", "[]"], 2, "--items is an empty array"),
        (["--items", "nope.json"], 2, "--items: no such file"),
        (["--items", '["a"]'], 2, "--items[0] must be an object"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "final": true}]'], 2,
         "item 'a' has unknown field(s) final"),
        (["--items", '[{"key": "a", "role": "explorer"}]'], 2, "item 'a' needs input_prompt"),
        (["--items", '[{"key": "a", "title": "A", "goal": "G", "role": "explorer", "payload": {}}]'], 2,
         "item 'a' has a payload"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "after": "b"}]'], 2,
         "after must be a list of item keys"),
        (["--items", '[{"key": "a", "title": "A", "role": "wizard"}]'], 3, "item 'a' has unknown role 'wizard'"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "model": "gpt"}]'], 3,
         "configure role models in project settings"),
        (["--items", '[{"key": "a@1", "title": "A", "role": "explorer"}]'], 3, "may not contain '@'"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "after": ["x"]}]'], 3,
         "waits for unknown item 'x'"),
        (["--items", '[{"key": "a", "title": "A", "role": "explorer", "after": ["b"]}, '
                     '{"key": "b", "title": "B", "role": "explorer", "after": ["a"]}]'], 3, "dependency cycle"),
        (["--items", '[{"key": "old", "title": "Something else", "role": "explorer"}]'], 3,
         "item 'old' is already on the board with different content"),
        (["--items", '[{"key": "p2", "title": "Plan more", "role": "planner"}]'], 3,
         "a director may not emit an item with director role 'planner'"),
        (["--retry", "old"], 3, "retry: item 'old' is ready, not blocked"),
        (["--drop", "nope", "--close", "resolved"], 3, "drop: task has no item 'nope'"),
        (["--close", "resolved", "--retry", "old"], 3, "a report that closes the task may not add or retry items"),
        (["--learning", "x"], 2, "--learning goes with --close"),
    ]
    for args, code, message in invalid_reports:
        got, _, err = run("bb", "report", "--summary", "Plan.", *args, item="planner@1")
        assert got == code and message in err, (args, err)
        assert engine.board_file("t1").read_bytes() == before, args
        assert not any(engine.refs_dir("t1").glob("*")), args


def test_director_report_long_notes_are_removed_when_refused(run, engine):
    _items_task(engine)
    code, _, err = run("bb", "report", "--summary", "Plan.", "--field", "notes=" + _HEAD + "n" * 301,
                       "--items", '[{"key": "a", "title": "A", "role": "explorer", "after": ["x"]}]', item=PLANNER_KEY)
    assert code == 3 and "unknown item 'x'" in err
    assert not engine.refs_dir("t1").exists() or not list(engine.refs_dir("t1").glob("*"))


def test_final_director_must_close(run, engine):
    engine.declare_task(None, title="Spent", auto=True)
    engine.add_items("t1", [Item("planner@t1.0", "Close the task: it is over budget", "planner", final=True)],
                     roles=ROLES, from_handler=True)
    code, _, err = run("bb", "report", "--summary", "More.", "--items",
                       '[{"key": "a", "title": "A", "role": "explorer"}]', item=PLANNER_KEY)
    assert code == 3 and "is final: its report must close the task" in err
    code, out, err = run("bb", "report", "--summary", "Out of money.", "--close", "budget_limited", item=PLANNER_KEY)
    assert code == 0 and "task closed (BUDGET_LIMITED)" in out, err


def test_director_report_refuses_roles_this_server_does_not_run(run, engine, monkeypatch):
    _items_task(engine)
    monkeypatch.setenv("BLAST_PLAN_ROLES", "explorer")
    items = '[{"key": "fix", "title": "Fix it", "role": "implementer"}]'
    code, _, err = run("bb", "report", "--summary", "Fix.", "--items", items, item=PLANNER_KEY)
    assert code == 3 and "role 'implementer' does not run on this server (roles: explorer, human, planner)" in err
    code, _, err = run("bb", "report", "--summary", "Fix.", "--items", items.replace("implementer", "explorer"),
                       item=PLANNER_KEY)
    assert code == 0, err


def test_preview_routing_and_pins_share_the_item_context(run, engine):
    _items_task(engine, Item("build", "Build", "explorer"))
    engine.block_item("t1", "build", "needs directions")
    engine.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (engine.refs_dir("t1") / "steps.md").write_text("Use the preview fixture.")
    pin = "refs/t1/steps.md"
    assert run("bb", "report", "--summary", "Try", "--pin", pin, item=PLANNER_KEY)[0] == 2
    code, _, err = run("bb", "report", "--summary", "Only check quantity.", "--retry", "build",
                       "--pin", pin, item=PLANNER_KEY)
    assert code == 0, err
    before = _entries(engine)
    assert run("bb", "show", "t1", "--preview")[0] == 2
    code, out, err = run("bb", "show", "t1/build", "--preview", "--json")
    assert code == 0, err
    preview = json.loads(out)["preview"]
    assert run("bb", "show", "t1/build", "--cwd", str(engine.root))[0] == 2
    assert run("bb", "show", "t1/build", "--preview", "--cwd", str(engine.root / "missing"))[0] == 2
    code, selected, err = run("bb", "show", "t1/build", "--preview", "--cwd", str(engine.root), "--json")
    assert code == 0 and json.loads(selected)["cwd"] == str(engine.root.resolve()), err
    assert "Only check quantity." in preview and pin in preview
    assert run("bb", "show", "t1/build", "--preview")[1].rstrip() == preview.rstrip()
    view = json.loads(run("bb", "show", "t1/build", "--json")[1])
    assert view["routing"] == [PLANNER_KEY]
    assert view["work"]["transfer"]["pins"] == [pin]
    assert "owner: explorer" in run("bb", "show", "t1/build")[1]
    assert _entries(engine) == before


def test_show_a_worker_item(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"),
                Item("b", "Use A", "explorer", after=("a",),
                     goal="compare with A", constraints=("a table",),
                     refs=({"type": "task", "value": "t2", "relation": "follow-up"},)))
    run("bb", "report", "--summary", "A uses 12 MB.\n\nMeasured with bench/rss.py.",
        "--field", "findings=12 MB", "--ref", "docs/log.md", item="a")
    rep = next(e for e in _entries(engine) if e["action"] == "REPORT")
    code, out, err = run("bb", "show", item="b")
    assert code == 0, err
    assert out.startswith("# t1 item b: Use A\n")
    assert "role explorer, state ready, template explorer@1, after a, max_attempts 3" in out
    assert "Input Prompt:\nUse A\n\ncompare with A\n\n- a table\n\nInput Form:" in out and "- t2 (task, follow-up)" in out
    assert f"- `a` (REPORT {rep['id']}):\n" in out
    assert "    A uses 12 MB.\n    - Measured with bench/rss.py.\n    lang: en\n    findings: 12 MB\n    output_lang: en\n" in out
    assert "docs/log.md" in out
    assert "    diff:" not in out   # the step changed no file: no diff line
    assert "next: end item b: blast bb report --summary" in out
    assert "why:" not in out and "PLAN" not in out
    code, out, _ = run("bb", "show", "--item", "a", "--json")
    data = json.loads(out)
    assert data["item"] == "a" and data["state"] == "done" and data["work"]["title"] == "Measure A"
    code, _, err = run("bb", "show", "--item", "zz")
    assert code == 2 and "has no item 'zz'" in err


def test_show_a_planner_item(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"), Item("b", "Measure B", "explorer"), max_cost=2.0)
    run("bb", "report", "--summary", "A uses 12 MB.", "--field", "findings=12 MB", item="a")
    run("bb", "report", "--blocked", "no benchmark for B", item="b")
    why = {"kind": "stuck", "blocked": [{"key": "b", "reason": "no benchmark for B", "role": "explorer"}],
           "basis_id": "t1.7"}
    engine.add_items("t1", [Item("planner@t1.7", "Handle blocked items: b", "planner", why=why)],
                     roles=ROLES, from_handler=True)
    code, out, err = run("bb", "show", item="planner@t1.7")
    assert code == 0, err
    assert "why: stuck (basis t1.7)\n  blocked b (explorer): no benchmark for B" in out
    assert "spend: $0.00 of $2.00" in out
    assert "- `a` explorer, done: Measure A\n    report: A uses 12 MB." in out
    assert "- `b` explorer, blocked: Measure B\n    blocked: no benchmark for B" in out
    assert "next: end item planner@t1.7 with one REPORT" in out and "--retry KEY" in out


def test_show_without_an_item_on_a_running_task_points_at_items(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    code, out, _ = run("bb", "show")
    assert code == 0 and "next: running task, items: 1 ready." in out and "bb plan" not in out.split("next:")[1]


# ---------------------------------------------------------------- people: add, approve, reject, reply,
# drop, retry, hold, release; ls and show (docs/design/work-items.md, People)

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


def test_declare_takes_approve_and_no_kind(run, engine):
    code, out, err = run("bb", "declare", "Gated", "--running", "--approve", "writes", "--json")
    assert code == 0, err
    t = engine.get_blackboard_state(json.loads(out)["task"])
    assert t["approve"] == "writes" and "kind" not in t
    with pytest.raises(SystemExit):
        run("bb", "declare", "Custom", "--kind", "custom")
    with pytest.raises(SystemExit):
        run("bb", "declare", "Bad", "--approve", "some")


@pytest.fixture
def review_flow(monkeypatch):
    from blast.flows import item, seq
    from blast.harness.flowspec import FLOWS
    monkeypatch.delenv("BLAST_FLOWS", raising=False)
    monkeypatch.setitem(FLOWS, "review", seq(item("a", "explorer", "Look"), item("b", "reviewer", "Review")))
    return "review"


def test_declare_fixed_names_a_registered_flow_and_show_prints_it(run, engine, review_flow):
    code, out, err = run("bb", "declare", "Fixed", "--running", "--flow", "review", "--json")
    assert code == 0, err
    tid = json.loads(out)["task"]
    t = engine.get_blackboard_state(tid)
    assert t["flow"] == "review"
    code, out, err = run("bb", "show", tid)
    assert code == 0, err
    assert "flow: review" in out
    code, out, _ = run("bb", "show", tid, "--json")
    assert json.loads(out)["items"]["flow"] == "review"


@pytest.mark.parametrize("argv,match", [
    (["--flow", "nope"], "no flow is registered as 'nope'"),
])
def test_declare_refuses_an_unknown_flow(run, engine, review_flow,
                                                                                       argv, match):
    code, _, err = run("bb", "declare", "Bad", *argv)
    assert code != 0 and match in err
    assert engine.get_blackboard_state()["tasks"] == {}


def test_declare_sees_flows_registered_by_the_modules_in_blast_flows(run, engine, tmp_path, monkeypatch):
    from blast.harness.flowspec import FLOWS
    mod = tmp_path / "mods" / "my_cli_flows.py"
    mod.parent.mkdir()
    mod.write_text("from blast.flows import item, register\n"
                   "register('mine', item('a', 'explorer', 'Look'))\n")
    monkeypatch.syspath_prepend(str(mod.parent))
    monkeypatch.setenv("BLAST_FLOWS", "my_cli_flows")
    monkeypatch.setattr("blast.harness.flowspec.FLOWS", dict(FLOWS))   # the module registers here
    code, out, err = run("bb", "declare", "Mine", "--running", "--flow", "mine", "--json")
    assert code == 0, err
    assert "mine" not in FLOWS
    assert engine.get_blackboard_state(json.loads(out)["task"])["flow"] == "mine"


def test_person_answers_a_human_item_and_its_dependants_become_ready(run, engine):
    _gated(engine, approve="none", items=[{"key": "q", "title": "Which size?", "role": "human"},
                                          {"key": "go", "title": "Measure that size", "role": "explorer",
                                           "after": ["q"]}])
    code, out, err = run("bb", "reply", "--summary", "10k entries.")   # the only item waiting on a person
    assert code == 0, err
    rec = _last(engine, "HUMAN_REPLY")
    assert (rec["item"], rec["summary"]["title"], rec["reject"], rec["author"]) == ("q", "10k entries.", False, "human")
    assert _state(engine, "q") == "waiting" and _state(engine, "go") == "waiting"   # the conversation goes on
    assert "blast bb report t1 --item q --summary" in out and "closes it" in out
    code, out, err = run("bb", "report", "t1", "--item", "q", "--summary", "10k entries.")
    assert code == 0, err
    assert _last(engine, "REPORT")["item"] == "q"
    assert _state(engine, "q") == "done" and _state(engine, "go") == "ready"
    assert "next: q is done. running task, items: 1 ready, 1 done. The scheduler starts go on its next scan." in out
    assert run("bb", "report", "t1", "--item", "q", "--summary", "again")[0] != 0                  # already done


def test_person_rejects_a_human_item(run, engine):
    _gated(engine, approve="none", items=[{"key": "q", "title": "Which size?", "role": "human"}])
    code, _, err = run("bb", "reply", "--mode", "reject", "--summary", "Ask me later.")
    assert code == 0, err
    assert _state(engine, "q") == "blocked"


def test_task_and_key_forms(run, engine):
    _gated(engine)
    engine.declare_task(None, title="Other", auto=True)          # t2: several open tasks now
    code, _, err = run("bb", "reply", "approve-lru", "--summary", "x")
    assert code == 2 and "several open tasks" in err
    assert run("bb", "report", "t1", "--item", "approve-lru", "--summary", "approved", "--field", "approved=yes")[0] == 0
    assert run("bb", "report", "#1", "--item", "approve-compact", "--summary", "approved", "--field", "approved=yes")[0] == 0
    for argv in (("approve", "t1", "approve-lru"),                     # bb approve is gone (use bb report)
                 ("reply", "t1", "x", "--summary", "s", "--answer"),   # so is reply --answer
                 ("reject", "t1", "approve-lru", "--reason", "no")):   # reject is gone too (use reply --mode reject)
        with pytest.raises(SystemExit) as ex:
            run("bb", *argv)
        assert ex.value.code == 2
    assert _state(engine, "lru") == _state(engine, "compact") == "ready"
    code, _, err = run("bb", "retry", "t1/lru", "t2/compact")
    assert code == 2 and "names another task" in err
    code, _, err = run("bb", "retry", "t1", "a", "b")
    assert code == 2 and "too many arguments" in err


def test_person_adds_items_with_and_without_a_key(run, engine):
    _gated(engine, approve="all")
    code, out, err = run("bb", "add", "Check the LRU numbers twice", "--role", "reviewer", "--after", "lru",
                         "--goal", "both runs", "--constraint", "a table", "--ref", "follow-up:t2")
    assert code == 0, err
    rec = _last(engine, "ITEM")
    assert rec["key"] == "check-the-lru-numbers" and rec["author"] == "human" and "payload" not in rec
    assert rec["input_prompt"] == "Check the LRU numbers twice\n\nboth runs\n\n- a table"
    assert rec["refs"] == [{"type": "task", "value": "t2", "relation": "follow-up"}]
    assert (rec["after"], rec["model"]) == (["lru"], None)
    assert "added item check-the-lru-numbers" in out and "next: check-the-lru-numbers starts when lru is done." in out
    code, _, err = run("bb", "add", "t1", "Check", "the", "LRU", "numbers", "twice", "--role", "reviewer")
    assert code == 0, err
    assert _last(engine, "ITEM")["key"] == "check-the-lru-numbers-2"
    code, out, err = run("bb", "add", "Run it now", "--role", "explorer", "--key", "now")
    assert code == 0 and _state(engine, "now") == "ready", err   # not gated by approve: all
    assert "the scheduler starts now on its next scan" in out


def test_add_refusals_write_nothing(run, engine):
    _gated(engine)
    before = engine.board_file("t1").read_bytes()
    for argv, msg in ((["Plan again", "--role", "planner"], "only the task handler may add 'planner'"),
                      (["X", "--role", "wizard"], "unknown role 'wizard'"),
                      (["X", "--role", "explorer", "--after", "nope"], "waits for unknown item 'nope'"),
                      (["X", "--role", "explorer", "--key", "lru"], "already on the board with different content"),
                      (["X", "--role", "explorer", "--key", "a@b"], "may not contain '@'")):
        code, _, err = run("bb", "add", *argv)
        assert code == 3 and msg in err and "nothing was written" in err, (argv, err)
    with pytest.raises(SystemExit):  # argparse: --payload is gone
        run("bb", "add", "X", "--role", "explorer", "--payload", "{}")
    assert engine.board_file("t1").read_bytes() == before


def test_person_drops_and_retries_items(run, engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "A", "role": "explorer"},
                                          {"key": "b", "title": "B", "role": "explorer", "after": ["a"]},
                                          {"key": "c", "title": "C", "role": "explorer"}])
    code, out, err = run("bb", "drop", "a", "--summary", "Not needed.")
    assert code == 0, err
    assert _last(engine, "DROP")["keys"] == ["a", "b"] and "dropped: a, b" in out
    engine.block_item("t1", "c", "flaky")
    code, out, err = run("bb", "retry", "c")
    assert code == 0, err
    assert _last(engine, "RETRY")["item"] == "c" and _state(engine, "c") == "ready"
    assert "attempt count restarts" in out
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "retry", "c")
    assert code == 3 and "is open, not blocked" in err  # the table refuses it, speaking the stored state
    code, _, err = run("bb", "drop", "t1/zz", "--summary", "x")
    assert code == 3 and "has no item 'zz'" in err
    code, _, err = run("bb", "drop", "c")
    assert code == 2 and "needs --summary" in err
    assert engine.board_file("t1").read_bytes() == before
    assert "prompt" not in _last(engine, "RETRY")


def test_retry_with_note_stores_the_note_and_show_displays_it(run, engine):
    _gated(engine, approve="none", items=[{"key": "c", "title": "C", "role": "explorer"}])
    engine.block_item("t1", "c", "blocked by mistake")
    code, _, err = run("bb", "retry", "c", "--note", "")
    assert code == 2 and "--note is empty" in err and _state(engine, "c") == "blocked"
    code, out, err = run("bb", "retry", "t1/c", "--note", "The fixture exists; look in tests/data.")
    assert code == 0, err
    rec = _last(engine, "RETRY")
    assert rec["prompt"] == "The fixture exists; look in tests/data." and _state(engine, "c") == "ready"
    assert "appended to the first prompt of its next attempt" in out
    code, out, err = run("bb", "show", "t1", "--item", "c")
    assert code == 0, err
    assert f"Guidance from a person on this retry (human, RETRY {rec['id']})" in out
    assert "The fixture exists; look in tests/data." in out
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert "note: The fixture exists; look in tests/data." in out


def test_drop_and_retry_refuse_removed_flags_and_long_titles(run, engine, capsys):
    _gated(engine, approve="none", items=[{"key": "c", "title": "C", "role": "explorer"}])
    engine.block_item("t1", "c", "flaky")
    before = engine.board_file("t1").read_bytes()
    for argv, flag in ((("bb", "drop", "c", "--reason", "x"), "--reason"),
                       (("bb", "retry", "c", "--prompt", "x"), "--prompt")):
        with pytest.raises(SystemExit) as exc:
            run(*argv)
        assert exc.value.code == 2
        assert f"unrecognized arguments: {flag}" in capsys.readouterr().err
    code, _, err = run("bb", "drop", "c", "--summary", "Too long. " * 20)
    assert code != 0 and "160" in err, err
    assert engine.board_file("t1").read_bytes() == before
    code, _, err = run("bb", "drop", "c", "--summary", "x" * 160)
    assert code == 0, err
    assert _last(engine, "DROP")["summary"]["title"] == "x" * 160


def test_dropping_a_running_item_says_the_run_is_stopped(run, engine):
    _gated(engine, approve="none")
    engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                     author="claude-explorer", item="lru")
    code, out, err = run("bb", "drop", "lru", "--summary", "Wrong idea.")
    assert code == 0, err
    assert "the scheduler stops the run of lru on its next scan" in out


def test_person_pauses_and_resumes_a_task_with_set(run, engine):
    _gated(engine, approve="none")
    code, out, err = run("set", "--run", "paused", "--reason", "Lunch.")
    assert code == 0, err
    assert _last(engine, "TASK_UPDATED")["reason"] == "Lunch." and "run=paused (Lunch.)" in out
    assert "next:" not in out
    assert _state(engine, "lru") == "waiting"
    before = engine.board_file("t1").read_bytes()
    code, out, _ = run("set", "--run", "paused")  # already paused: nothing to write
    assert code == 0 and out.startswith("no change")
    assert engine.board_file("t1").read_bytes() == before
    code, out, err = run("set", "--run", "running")
    assert code == 0, err
    assert _last(engine, "TASK_UPDATED")["changes"] == {"run": "running"} and _state(engine, "lru") == "ready"
    assert "run=running" in out and "next:" not in out


def test_set_omits_task_settings_when_current_task_is_unclear(run, engine, monkeypatch):
    code, out, err = run("set")
    assert code == 0 and "project settings" in out and "settings of t" not in out and not err

    engine.declare_task(None, title="First")
    code, out, err = run("set")
    assert code == 0 and "project settings" in out and "settings of t1" in out and not err

    engine.declare_task(None, title="Second")
    code, out, err = run("set")
    assert code == 0 and "project settings" in out and "settings of t" not in out and not err
    code, _, err = run("set", "--run", "paused")
    assert code == 2 and "several open tasks" in err

    monkeypatch.setenv("BLAST_TASK", "t2")
    code, out, err = run("set", "--run", "paused")
    assert code == 0 and "settings of t2" in out and not err
    code, out, err = run("set", "--task", "t1")
    assert code == 0 and "settings of t1" in out and "project settings" not in out and not err


def test_set_project_settings_are_atomic_and_omit_env_values(run, engine):
    code, out, err = run("set", "--project", "--lang", "en", "--env", "DEMO=example")
    assert code == 0 and "en" in out and "DEMO" in out and "example" not in out and not err
    code, out, err = run("set", "--project", "--json")
    assert code == 0 and not err
    assert json.loads(out) == {"project": engine.project_id, "lang": "en", "env_names": ["DEMO"]}

    code, out, err = run("set", "--show-env", "--json")
    assert code == 0 and not err
    assert json.loads(out)["env"] == {"DEMO": "example"}

    code, _, err = run("set", "--lang", "de", "--unset-env", "MISSING")
    assert code == 2 and "MISSING" in err
    code, _, err = run("set", "--lang", "de", "--run", "paused")
    assert code == 2 and "either project or task" in err
    code, out, _ = run("set", "--project", "--json")
    assert code == 0 and json.loads(out)["lang"] == "en"

    code, out, err = run("set", "--unset-lang", "--unset-env", "DEMO", "--json")
    assert code == 0 and not err
    assert json.loads(out) == {"project": engine.project_id, "lang": None, "env_names": []}


def test_set_changes_cost_attempts_and_models_and_refuses_bad_values(run, engine):
    _gated(engine, approve="none")
    assert run("set", "--max-cost", "9.5", "--max-attempts", "2")[0] == 0
    assert run("set", "--model", "implementer=opus", "--model", "explorer=haiku")[0] == 0
    assert run("set", "--project", "--effort", "planner=high")[0] == 0
    assert json.loads(run("set", "--project", "--json")[1])["efforts"] == {"planner": "high"}
    assert run("set", "--effort", "planner=")[0] == 0
    assert "efforts" not in json.loads(run("set", "--project", "--json")[1])
    assert run("set", "--model", "explorer=")[0] == 0
    assert json.loads(run("set", "--project", "--json")[1])["models"] == {"implementer": "opus"}
    assert run("set", "--task", "t1", "--model", "explorer=haiku")[0] == 2
    assert run("set", "--max-attempts", "each")[0] == 0
    assert engine.get_blackboard_state("t1")["max_attempts"] is None
    before = engine.board_file("t1").read_bytes()
    for bad in (("--max-cost", "-1"), ("--max-attempts", "0"), ("--max-attempts", "many"), ("--model", "implementer=gpt"),
                ("--model", "nobody=opus"), ("--model", "implementer")):
        code, _, err = run("set", *bad)
        assert code == 2 and err, bad
    assert engine.board_file("t1").read_bytes() == before


def test_link_adds_typed_links_and_refuses_bad_ones(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    code, out, err = run("bb", "link", "t1", "--blocks", "t2", "--relates", "t2")
    assert code == 0, err
    assert engine.get_blackboard_state("t1")["links"] == [{"type": "blocks", "task": "t2"}, {"type": "relates", "task": "t2"}]
    assert _last(engine, "TASK_UPDATED")["changes"]["links"][0] == {"type": "blocks", "task": "t2"}
    code, out, _ = run("bb", "link", "t1", "--blocks", "t2")
    assert code == 0 and out.startswith("no change")
    code, out, _ = run("bb", "link", "t1")
    assert "t1 blocks t2" in out
    code, _, err = run("bb", "link", "t1", "--blocks", "t1")
    assert code == 2 and "itself" in err
    code, _, err = run("bb", "link", "t1", "--unlink", "blocks")
    assert code == 2
    code, _, _ = run("bb", "link", "t1", "--unlink", "relates=t2")
    assert code == 0 and engine.get_blackboard_state("t1")["links"] == [{"type": "blocks", "task": "t2"}]


def test_link_refuses_a_blocks_cycle(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    engine.declare_task("t3", "Third", author="human")
    assert run("bb", "link", "t1", "--blocks", "t2")[0] == 0
    assert run("bb", "link", "t2", "--blocks", "t3")[0] == 0
    before = engine.board_file("t3").read_bytes()
    code, _, err = run("bb", "link", "t3", "--blocks", "t1")
    assert code == 2 and "cycle: t1 blocks t2 blocks t3" in err
    assert engine.board_file("t3").read_bytes() == before
    assert run("bb", "link", "t3", "--relates", "t1")[0] == 0
    assert run("bb", "link", "t1", "--blocks", "t3")[0] == 0  # a second path, no cycle


def test_show_names_the_tasks_that_hold_a_task_back(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    assert "waits for" not in run("bb", "show", "t2")[1]
    run("bb", "link", "t1", "--blocks", "t2")
    code, out, err = run("bb", "show", "t2")
    assert code == 0, err
    assert "waits for: t1 (blocks)" in out
    engine.resolve_task("t1", "Done", author="human")
    assert "waits for" not in run("bb", "show", "t2")[1]


def test_link_no_such_link_reason_alone_and_part_of(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    code, out, _ = run("bb", "link", "t1", "--unlink", "blocks=t2")
    assert code == 0 and out.strip() == "no change: no such link"
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "link", "t1", "--reason", "why")
    assert code == 2 and "--reason" in err
    with pytest.raises(SystemExit) as e:
        run("bb", "link", "t1", "--part-of", "t2")
    assert e.value.code == 2
    assert engine.board_file("t1").read_bytes() == before
    # a part-of link already on a board is still shown, and can be removed
    engine.link_task("t1", add=[{"type": "part-of", "task": "t2"}])
    assert "t1 part-of t2" in run("bb", "link", "t1")[1]
    assert run("bb", "link", "t1", "--unlink", "part-of=t2")[0] == 0
    assert engine.get_blackboard_state("t1")["links"] == []


def test_link_blocks_is_for_people(run, engine):
    _gated(engine, approve="none")
    engine.declare_task("t2", "Other", author="human")
    run("bb", "link", "t1", "--blocks", "t2")
    before = engine.board_file("t1").read_bytes()
    for opt in (("--blocks", "t2"), ("--unlink", "blocks=t2")):
        code, _, err = run("bb", "link", "t1", *opt, item="explorer")
        assert code == 3 and "for people" in err, opt
    assert engine.board_file("t1").read_bytes() == before
    assert run("bb", "link", "t1", "--relates", "t2", item="explorer")[0] == 0
    assert run("bb", "link", "t1", "--unlink", "relates=t2", item="explorer")[0] == 0


def test_ref_points_a_task_item_to_show(run, engine):
    _gated(engine, approve="none")
    code, _, err = run("bb", "ref", "t1/explorer")
    assert code == 2 and "blast bb show t1/explorer" in err


def _every_state(engine):
    """t1 with an item in every state, and one waiting on a person."""
    _gated(engine, approve="writes", items=[
        {"key": "run", "title": "Running item", "role": "explorer"},
        {"key": "rdy", "title": "Ready item", "role": "explorer"},
        {"key": "dep", "title": "Waits on rdy", "role": "explorer", "after": ["rdy"]},
        {"key": "blk", "title": "Blocked item", "role": "explorer"},
        {"key": "drp", "title": "Dropped item", "role": "explorer"},
        {"key": "fix", "title": "Fix the cache", "role": "implementer"}])
    engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                     author="claude-explorer", item="run")
    engine.block_item("t1", "blk", "no benchmark exists")
    engine.drop_items("t1", ["drp"], "not needed")


def test_ls_lists_what_needs_a_person_first_and_counts_items(run, engine):
    _every_state(engine)
    engine.declare_task(None, title="By hand")
    code, out, err = run("bb", "ls")
    assert code == 0, err
    lines = out.splitlines()
    assert lines[:3] == ["blocked or waiting on a person:",
                         "  t1/approve-fix  waits for an answer           Approve fix: Fix the cache",
                         "  t1/blk          blocked: no benchmark exists  Blocked item"]
    row = next(line for line in lines if line.startswith("t1 "))
    assert "blocked  running 1/7, ready 1/7, waiting 2/7, blocked 1/7, dropped 1/7  $0.00/$5.00" in row
    assert "Pick a cache" in row
    assert any(line.startswith("t2 ") and "draft" in line for line in lines)
    data = {t["label"]: t for t in json.loads(run("bb", "ls", "--json")[1])}
    assert data["t1"]["waiting_on_person"] == ["approve-fix"] and data["t1"]["blocked"] == ["blk"]
    assert data["t1"]["items"]["waiting"] == 2 and data["t1"]["flag"] == "blocked" and "items" not in data["t2"]
    assert data["t1"]["run"] == "running"  # derived: the stored run setting is unchanged


def test_ls_items_prints_a_line_per_item_but_not_dropped_ones(run, engine):
    _every_state(engine)
    code, out, err = run("bb", "ls", "--items")
    assert code == 0, err
    lines = out.splitlines()
    i = next(n for n, line in enumerate(lines) if line.startswith("t1 "))
    block = [line for line in lines[i + 1:] if line.startswith("    ")]
    assert any(re.match(r"    running +explorer +run +Running item +\d+s +\$0\.00$", l) for l in block)
    assert any(re.match(r"    blocked +explorer +blk +Blocked item +\$0\.00 +blocked: no benchmark exists$", l) for l in block)
    assert any(re.match(r"    done +planner +planner@t1\.0 +Plan the task +\$0\.00$", l) for l in block)
    assert any(" approve-fix " in l and "waiting" in l for l in block)
    assert not any("Dropped item" in l for l in block) and "Dropped item" not in "\n".join(lines[:i])
    assert "    running" not in run("bb", "ls")[1]
    rows = {r["key"]: r for r in json.loads(run("bb", "ls", "--json")[1])[0]["item_list"]}
    assert "drp" not in rows and rows["run"]["state"] == "running" and rows["run"]["elapsed"] >= 0
    assert rows["blk"]["reason"] == "no benchmark exists" and rows["blk"]["elapsed"] is None
    assert rows["planner@t1.0"]["state"] == "done"


def test_show_prints_the_items_of_a_task(run, engine):
    _every_state(engine)
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert "status blocked\n" in out and "turns used" not in out
    assert "goal: land one" in out
    assert "items (approve writes): spent $0.00 of $5.00" in out
    # `role  state  [key] title`, each item's records under it as `who  label  [id] text`
    assert "  planner      done     [planner@t1.0] Plan the task\n" in out
    assert re.search(r"^ +\[t1\.\d+\] Plan\.$", out, re.M)  # its report
    assert "  explorer     running  [run] Running item\n" in out
    assert "  explorer     ready    [rdy] Ready item\n" in out
    assert "  explorer     waiting  [dep] Waits on rdy  (after rdy)\n" in out
    assert "  explorer     blocked  [blk] Blocked item\n" in out
    assert re.search(r"^ +blocked +\[t1\.\d+\] no benchmark exists", out, re.M)
    assert "  explorer     dropped  [drp] Dropped item\n" in out
    assert "  implementer  staged   [fix] Fix the cache" in out
    assert "  human        waiting  [approve-fix] Approve fix: Fix the cache" in out
    assert "next: running task, items: 1 running, 1 ready, 2 waiting, 1 blocked, 1 dropped. " \
           "Waiting for you: t1/approve-fix (an answer)" in out
    data = json.loads(run("bb", "show", "t1", "--json")[1])["items"]
    assert {i["key"]: i["state"] for i in data["items"]}["approve-fix"] == "waiting" and data["approve"] == "writes"


def test_show_orders_children_under_their_parent_root_with_an_arrow(run, engine):
    _items_task(engine, Item("root", "Root", "explorer"), Item("solo", "Solo", "explorer"))
    engine.add_items("t1", [Item("kid", "Kid", "explorer", parent="root")], roles=ROLES)
    out = run("bb", "show", "t1")[1]
    lines = [l for l in out.splitlines() if re.search(r"\[(root|kid|solo)\]", l)]
    assert [re.search(r"\[(\w+)\]", l).group(1) for l in lines] == ["root", "kid", "solo"]
    assert "↳ Kid" in lines[1] and "↳" not in lines[0] + lines[2]


def test_show_says_held_and_idle(run, engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "A", "role": "explorer"}])
    engine.set_task_settings("t1", {"run": "paused"}, note="Lunch.")
    code, out, _ = run("bb", "show")
    assert "status paused" in out and "held: Lunch. (blast set t1 --run running)" in out and "idle:" not in out
    engine.set_task_settings("t1", {"run": "running"})
    engine.block_item("t1", "a", "dead end")
    code, out, _ = run("bb", "show")
    assert "idle: stuck, blocked a; the scheduler wakes the planner on its next scan" in out
    assert "The task is idle (stuck): the scheduler wakes the planner on its next scan." in out


def test_show_on_a_task_driven_by_hand_without_items(run, engine):
    tid = _declare(run)
    code, out, err = run("bb", "show", tid)
    assert code == 0, err
    assert "turns used" not in out and "items (" not in out


def test_declare_auto_and_show_lists_items(run, engine):
    code, out, err = run("bb", "declare", "Pick a cache", "--goal", "land one", "--running",
                         "--max-cost", "2", "--json")
    assert code == 0, err
    tid = json.loads(out)["task"]
    assert engine.get_blackboard_state(tid)["max_cost_usd"] == 2.0
    code, out, _ = run("bb", "show", tid)
    assert code == 0 and "items (approve none): spent $0.00 of $2.00" in out and "(no items yet)" in out
    assert "next: running task with no items yet" in out


@pytest.mark.parametrize("argv", [
    ("bb", "add", "t1", "Extra work", "--role", "explorer"),
    ("bb", "resolve", "t1", "--summary", "done"),
    ("bb", "drop", "t1", "a"),
])
def test_people_commands_refuse_in_an_item_run(run, engine, argv):
    engine.declare_task(None, title="People only", auto=True)
    code, _, err = run(*argv, item="a")
    assert code == 3 and f"blast bb {argv[1]} is for people" in err and "blast bb report" in err
    assert [e["action"] for e in engine.get_blackboard_state("t1")["entries"]] == ["TASK_CREATED"]


def test_people_commands_work_outside_an_item_run(run, engine):
    engine.declare_task(None, title="People only", auto=True)
    code, _, err = run("bb", "add", "t1", "Extra work", "--role", "explorer")
    assert code == 0, err


def test_add_new_files_a_one_item_task_with_the_planner_on_duty_and_runs_it_with_running(run, engine):
    code, out, err = run("bb", "add", "--new", "Fix typo in README", "--role", "implementer", "--running")
    assert code == 0, err
    t = engine.get_blackboard_state("t1")
    assert t["run"] == "running" and "auto" not in t["tags"] and t["title"] == "Fix typo in README" and t["goal"] == ""
    assert t["director"] != "none"  # the planner is on duty by default
    [item] = [i for i in items_of(t["entries"]).values()]
    assert item.next != "done" and item.role == "implementer"
    assert "task t1: Fix typo in README" in out and "added item fix-typo-in-readme" in out
    code, _, err = run("bb", "add", "--new", "Look around", "--role", "explorer")
    assert code == 0, err
    assert engine.get_blackboard_state("t2")["run"] == "draft"


def test_add_task_flags_need_new(run, engine):
    engine.declare_task(None, title="Open", goal="x")
    before = engine.board_file("t1").read_bytes()
    for flag in ("--running", "--no-worktree"):
        code, _, err = run("bb", "add", "X", "--role", "explorer", flag)
        assert code == 2 and f"{flag} goes with --new" in err, err
    assert engine.board_file("t1").read_bytes() == before
    code, _, err = run("bb", "add", "--new", "X", "--role", "explorer", "--after", "a")
    assert code == 2 and "--after" in err


@pytest.mark.parametrize("flag", [
    ["--via", "x"], ["--auto"], ["--task-goal", "x"], ["--max-cost", "1"], ["--approve", "all"], ["--tag", "x"],
    ["--worktree"], ["--group", "g"], ["--parent", "p"], ["--template", "explorer@1"],
])
def test_add_removed_flags_are_rejected(run, engine, capsys, flag):
    with pytest.raises(SystemExit) as ex:
        run("bb", "add", "--new", "X", "--role", "explorer", *flag)
    assert ex.value.code == 2
    assert f"unrecognized arguments: {flag[0]}" in capsys.readouterr().err


def test_add_new_with_a_refused_item_declares_no_task(run, engine):
    code, _, err = run("bb", "add", "--new", "X", "--role", "explorer", "--next", "nowhere")
    assert code == 3 and "unknown next" in err, err
    assert engine.get_blackboard_state()["tasks"] == {}
    code, out, err = run("bb", "ls", "--all")
    assert code == 0 and "X" not in out, out


def test_add_new_torn_after_its_first_record_leaves_no_task(run, engine, monkeypatch):
    from blast.core.blackboard import mixin as blackboard
    real = blackboard.write_locked_many

    def tear(f, entries):
        real(f, entries[:1])  # TASK_CREATED reaches the disk, then the disk is full
        raise OSError("disk full")

    monkeypatch.setattr(blackboard, "write_locked_many", tear)
    with contextlib.suppress(OSError):
        assert run("bb", "add", "--new", "Torn", "--role", "explorer")[0] != 0
    monkeypatch.undo()  # also restores the agent-run env the autouse fixture cleared
    for name in AGENT_RUN_ENV:
        monkeypatch.delenv(name, raising=False)
    code, out, err = run("bb", "ls", "--all")
    assert code == 0 and "Torn" not in out, out
    assert engine.get_blackboard_state()["tasks"] == {}


def test_add_help_hides_under(run, capsys):
    with pytest.raises(SystemExit):
        run("bb", "add", "--help")
    out = capsys.readouterr().out
    assert "--new" in out and "--under" not in out


def _git_root(path):
    import subprocess
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return path


def test_worktree_flag_needs_a_git_root_and_shows_its_path(run, engine, tmp_path, capsys):
    from blast.setup.projects import init_project
    plain = tmp_path / "plain"
    plain.mkdir()
    init_project(engine.root, "wt", roots=[str(plain)])
    eng = bound_engine(str(engine.root), embedder=FakeEmbedder(), project="wt")

    def cli(*argv):
        code = main(list(argv), engine=eng)
        out = capsys.readouterr()
        return code, out.out, out.err

    _git_root(plain)
    code, out, err = cli("bb", "add", "--new", "Fix it", "--role", "implementer")
    assert code == 0, err
    assert eng.get_blackboard_state("t1")["worktree"] is True
    code, out, err = cli("bb", "show", "t1")
    assert code == 0 and "worktree: .worktrees/t1 (branch blast/t1, made on its first run)" in out


def test_worktree_is_the_default_with_opt_out_and_non_git_fallback(run, engine, tmp_path, capsys):
    from blast.setup.projects import init_project
    plain = tmp_path / "plain2"
    plain.mkdir()
    init_project(engine.root, "wt2", roots=[str(plain)])
    eng = bound_engine(str(engine.root), embedder=FakeEmbedder(), project="wt2")

    def cli(*argv):
        code = main(list(argv), engine=eng)
        out = capsys.readouterr()
        return code, out.out, out.err

    code, _, err = cli("bb", "declare", "A", "--goal", "y")          # non-git, no flag: falls back
    assert code == 0, err
    assert eng.get_blackboard_state("t1")["worktree"] is False
    _git_root(plain)
    code, _, err = cli("bb", "declare", "B", "--goal", "y")          # git, no flag: on
    assert code == 0, err
    assert eng.get_blackboard_state("t2")["worktree"] is True
    code, _, err = cli("bb", "declare", "C", "--goal", "y", "--no-worktree")
    assert code == 0, err
    assert eng.get_blackboard_state("t3")["worktree"] is False
    code, _, err = cli("bb", "add", "--new", "D", "--role", "implementer")
    assert code == 0, err
    assert eng.get_blackboard_state("t4")["worktree"] is True
    code, _, err = cli("bb", "add", "--new", "E", "--role", "implementer", "--no-worktree")
    assert code == 0, err
    assert eng.get_blackboard_state("t5")["worktree"] is False


def test_a_worktree_fallback_warns_on_stderr(run, engine, tmp_path, capsys):
    from blast.setup.projects import init_project
    plain, repo = tmp_path / "plain3", _git_root(tmp_path / "repo3")
    plain.mkdir()
    cases = [  # project, roots, the reason the warning gives (None: a worktree is made)
        ("noroot", [], "there is no project root"),
        ("nogit", [str(plain)], f"project root {plain.resolve()} is not a git work tree"),
        ("git", [str(repo)], None),
    ]
    commands = [("declare", "A", "--goal", "y"), ("add", "--new", "B", "--role", "implementer")]
    for project, roots, why in cases:
        init_project(engine.root, project, roots=roots)
        eng = bound_engine(str(engine.root), embedder=FakeEmbedder(), project=project)
        for command in commands:
            for flag in ((), ("--no-worktree",)):
                argv = ["bb", *command, *flag, "--json"]
                code = main(argv, engine=eng)
                out = capsys.readouterr()
                assert code == 0, (project, argv, out.err)
                tid = json.loads(out.out)["task"]
                assert eng.get_blackboard_state(tid)["worktree"] is (why is None and not flag), (project, argv)
                if why is None or flag:
                    assert "worktree" not in out.err, (project, argv)
                else:
                    assert why in out.err and "runs in the project directory" in out.err, (project, argv)
                    assert "--no-worktree" in out.err, (project, argv)


def test_reply_is_accepted_on_any_open_item_and_takes_fresh(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer", after=("a",)),
                Item("c", "C", "explorer"))
    code, out, err = run("bb", "reply", "t1/b", "--summary", "Mind @a and [[refs/n.md]].")   # waiting
    assert code == 0, err
    rec = _entries(engine)[-1]
    assert rec["action"] == "HUMAN_REPLY" and rec["item"] == "b" and rec["fresh"] is False
    assert rec["refs"] == [{"type": "file", "value": "refs/n.md"}]   # @a stays a mention in the text
    code, _, err = run("bb", "reply", "t1/a", "--summary", "Start over.", "--fresh")   # ready
    assert code == 0, err
    assert _entries(engine)[-1]["fresh"] is True
    run("bb", "report", "--blocked", "x", item="c")
    assert run("bb", "reply", "t1/c", "--summary", "Try again.")[0] == 0   # blocked
    assert _state(engine, "c") == "ready"
    run("bb", "report", "--summary", "ok", "--field", "findings=h", item="c")
    assert run("bb", "reply", "t1/c", "--summary", "One more thing.")[0] == 0   # done
    assert _state(engine, "c") == "ready"
    engine.drop_items("t1", ["b"], "no")
    code, _, err = run("bb", "reply", "t1/b", "--summary", "Hi.")
    assert code == 3 and "dropped" in err


def test_a_person_s_words_typed_by_a_claude_session_record_who_typed_them(run, engine, monkeypatch):
    """Inside an interactive Claude Code session a reply or a task written as a person records via="claude";
    --via names someone else or nobody; an agent run (BLAST_AUTHOR) writes as itself and gets none."""
    _items_task(engine, Item("a", "A", "explorer"), Item("b", "B", "explorer"))
    code, out, err = run("bb", "declare", "From a plain terminal", "--json")
    assert code == 0, err
    created = next(e for e in engine.get_blackboard_state(json.loads(out)["task"])["entries"]
                   if e.get("action") == "TASK_CREATED")
    assert (created["author"], "via" in created) == ("human", False)
    assert run("bb", "reply", "t1/a", "--summary", "Plain.")[0] == 0
    assert "via" not in _entries(engine)[-1]
    monkeypatch.setenv("CLAUDECODE", "1")
    assert run("bb", "reply", "t1/a", "--summary", "Typed for me.")[0] == 0
    rec = _entries(engine)[-1]
    assert (rec["author"], rec["via"]) == ("human", "claude")
    assert run("bb", "reply", "t1/b", "--summary", "From the phone.", "--via", "copilot")[0] == 0
    assert _entries(engine)[-1]["via"] == "copilot"
    assert run("bb", "reply", "t1/b", "--summary", "I typed this.", "--via", "")[0] == 0
    assert "via" not in _entries(engine)[-1]
    code, out, err = run("bb", "declare", "Deploy bots", "--author", "Chuan", "--json")
    assert code == 0, err
    tid = json.loads(out)["task"]
    created = next(e for e in engine.get_blackboard_state(tid)["entries"] if e.get("action") == "TASK_CREATED")
    assert (created["author"], created["via"]) == ("Chuan", "claude")
    code, out, err = run("bb", "declare", "Goal typed in the session", "--json")   # no author: the person's goal
    assert code == 0, err
    tid2 = json.loads(out)["task"]
    created = next(e for e in engine.get_blackboard_state(tid2)["entries"] if e.get("action") == "TASK_CREATED")
    assert (created["author"], created["via"]) == ("human", "claude")
    code, out, err = run("bb", "declare", "Agent's own task", "--author", "agent", "--json")
    assert code == 0, err
    tid3 = json.loads(out)["task"]
    created = next(e for e in engine.get_blackboard_state(tid3)["entries"] if e.get("action") == "TASK_CREATED")
    assert (created["author"], "via" in created) == ("agent", False)
    monkeypatch.setenv("BLAST_AUTHOR", "claude-explorer")
    assert run("bb", "reply", "t1/a", "--summary", "As the agent.", "--author", "human")[0] == 0
    assert "via" not in _entries(engine)[-1]
    code, out, err = run("bb", "declare", "Planner's subtask", "--json")   # an agent run declares as itself
    assert code == 0, err
    created = next(e for e in engine.get_blackboard_state(json.loads(out)["task"])["entries"]
                   if e.get("action") == "TASK_CREATED")
    assert (created["author"], "via" in created) == ("claude-explorer", False)


def test_reply_takes_the_planner_item_and_refuses_a_closed_task(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    code, _, err = run("bb", "reply", f"t1/{PLANNER_KEY}", "--summary", "Hi.")
    assert code == 0, err  # a message to the director (interactive-planner.md §3.2)
    engine.resolve_task("t1", "over")
    code, _, err = run("bb", "reply", "t1/a", "--summary", "Hi.")
    assert code != 0 and "closed" in err


def test_report_rejects_removed_flags(run, engine, capsys):
    _items_task(engine, Item("a", "A", "explorer"))
    before = engine.board_file("t1").read_bytes()
    for flag in ("--add", "--ask", "--reason", "--learnings", "--category", "--tag", "--repo"):
        with pytest.raises(SystemExit) as exc:
            run("bb", "report", "--summary", "Done.", flag, "x", item="a")
        assert exc.value.code == 2
        assert f"unrecognized arguments: {flag}" in capsys.readouterr().err
    assert engine.board_file("t1").read_bytes() == before


def test_add_under_hangs_a_question_under_a_message(run, engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "A", "role": "explorer"}])
    msg = next(e["id"] for e in engine.get_blackboard_state("t1")["entries"] if e.get("action") == "ITEM")
    num = msg.split(".")[1]
    code, _, err = run("bb", "add", "t1", "Which size?", "--role", "human", "--key", "q", "--under", num)
    assert code == 0, err
    assert _last(engine, "ITEM")["under"] == msg                # 6 is read as t1.6
    code, _, err = run("bb", "add", "t1", "Other?", "--role", "human", "--key", "r", "--under", "t1.999")
    assert code != 0 and "no message of the task" in err


# -- comment turns and roots (docs/design/question-thread-plan.md) --------------------------------

def test_a_comment_turn_may_not_report_or_use_the_peoples_commands(run, engine, monkeypatch):
    _items_task(engine, Item("a", "Pick", "explorer"))
    engine.yield_items("t1", "a", [Item("q", "A or B?", "human")], roles=ROLES)
    monkeypatch.setenv("BLAST_TURN", "comment")
    before = len(_entries(engine))
    for argv in (("bb", "report", "--summary", "Done."), ("bb", "ask", "Again?"),
                 ("bb", "report", "--blocked", "no")):
        code, _, err = run(*argv, item="a")
        assert code == 3 and "comment turn" in err
    for argv in (("bb", "reply", "t1/a", "--summary", "x"), ("bb", "drop", "t1", "a", "--summary", "x")):
        code, _, err = run(*argv)                                     # even without $BLAST_ITEM
        assert code == 3 and "comment turn" in err
    assert len(_entries(engine)) == before
    code, out, err = run("bb", "show", "t1", "--item", "a")
    assert code == 0, err


def test_report_decline_closes_a_human_item_as_declined(run, engine):
    _items_task(engine, Item("a", "A", "explorer"), Item("q", "Which one?", "human"),
                Item("r", "And this?", "human"))
    before = len(_entries(engine))
    code, _, err = run("bb", "report", "t1", "--item", "a", "--decline")
    assert code == 3 and "may be declined" in err
    code, _, err = run("bb", "report", "t1", "--item", "q", "--decline", item="a")  # an item run
    assert code == 3 and "for people" in err
    code, _, err = run("bb", "report", "t1", "--item", "q", "--decline", "--blocked", "no")
    assert code == 2 and "--decline and --blocked" in err
    assert len(_entries(engine)) == before

    code, _, err = run("bb", "report", "t1", "--item", "q", "--decline")
    assert code == 0, err
    rep = [e for e in _entries(engine) if e.get("action") == "REPORT" and e.get("item") == "q"][-1]
    assert rep["declined"] and rep["author"] == "human" and rep["summary"]["title"] == "Declined"
    code, _, err = run("bb", "report", "t1", "--item", "r", "--decline", "--summary", "Not now.")
    assert code == 0, err
    rep = [e for e in _entries(engine) if e.get("action") == "REPORT" and e.get("item") == "r"][-1]
    assert rep["declined"] and rep["summary"]["title"] == "Not now."


def test_bb_settle_is_gone(run, capsys):
    with pytest.raises(SystemExit) as e:
        run("bb", "settle", "t1/q", "--note", "B")
    assert e.value.code == 2


def _start(engine, key, role="explorer"):
    engine.start_run("t1", role, lambda t, ts: {"pid": os.getpid(), "session_id": "s"}, timeout=60,
                     author=f"claude-{role}", item=key)


def _sleeping(monkeypatch, *steps):
    """Replace the poll sleep by ``steps``, one per poll; after the last, the supervisor stops watching."""
    script = iter(steps)

    def sleep(_):
        try:
            next(script)()
        except StopIteration:
            raise KeyboardInterrupt

    monkeypatch.setattr("blast.cli.time.sleep", sleep)


def _two_items(engine):
    _gated(engine, approve="none", items=[{"key": "a", "title": "Measure A", "role": "explorer"},
                                          {"key": "b", "title": "Measure B", "role": "explorer"}])


def test_watch_follows_items_open_running_done_blocked(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: _start(engine, "a"),
              lambda: engine.report_item("t1", "a", "A uses 12 MB.", roles=ROLES, form={"findings": "12 MB"}),
              lambda: _start(engine, "b"),
              lambda: engine.block_item("t1", "b", "no benchmark exists"))
    code, out, err = run("bb", "watch", "--interval", "0")
    assert code == 0, err
    lines = out.splitlines()
    assert lines[:2] == ["t1/a explorer new->ready $0.00", "t1/b explorer new->ready $0.00"]
    assert "t1/a explorer ready->running $0.00" in lines
    i = next(n for n, l in enumerate(lines) if l.startswith("t1/a explorer running->done"))
    assert lines[i + 1].startswith("t1/a report ") and lines[i + 1].endswith(": A uses 12 MB.")
    j = next(n for n, l in enumerate(lines) if l.startswith("t1/b explorer running->blocked"))
    assert lines[j + 1] == "t1/b blocked: no benchmark exists"
    assert len(lines) == len(set(lines))  # nothing printed twice


def test_watch_until_idle_exits_4_when_an_item_is_blocked(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: _start(engine, "a"), lambda: _start(engine, "b"),
              lambda: engine.report_item("t1", "a", "A uses 12 MB.", roles=ROLES, form={"findings": "12 MB"}),
              lambda: engine.block_item("t1", "b", "no benchmark exists"))
    code, out, err = run("bb", "watch", "--until-idle", "--interval", "0")
    assert code == 4 and "t1/b" in err, (out, err)
    assert "t1/b blocked: no benchmark exists" in out.splitlines()


def test_watch_until_idle_exits_0_when_all_done_and_stays_quiet_meanwhile(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: _start(engine, "a"), lambda: None,
              lambda: engine.report_item("t1", "a", "A.", roles=ROLES, form={"findings": "A ok"}),
              lambda: engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"},
                                       timeout=60, author="claude-explorer", item="b"),
              lambda: engine.report_item("t1", "b", "B.", roles=ROLES, form={"findings": "B ok"}))
    code, out, err = run("bb", "watch", "t1", "--until-idle", "--interval", "0")
    assert code == 0, (out, err)
    assert out.splitlines().count("t1/a explorer ready->running $0.00") == 1
    assert run("bb", "watch", "--until-idle")[1] == ""  # all done on first sight: quiet, exits 0


def test_watch_waiting_for_a_person_exits_4_and_json_lines(run, engine):
    _gated(engine, approve="writes", items=[{"key": "fix", "title": "Fix the cache", "role": "implementer"}])
    code, out, err = run("bb", "watch", "--json", "--until-idle", "--interval", "0")
    assert code == 4 and "t1/approve-fix" in err, (out, err)
    events = [json.loads(l) for l in out.splitlines()]
    assert {"event": "waiting", "task": "t1", "key": "approve-fix", "for": "an answer",
                                                          "title": "Approve fix: Fix the cache"} in events
    assert any(e["event"] == "state" and e["key"] == "approve-fix" and e["to"] == "waiting" for e in events)


def test_watch_reports_a_resolved_task(run, engine, monkeypatch):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: engine.resolve_task("t1", "All measured."))
    code, out, err = run("bb", "watch", "--interval", "0")
    assert code == 0, err
    assert out.splitlines()[-1] == "t1 RESOLVED"


def test_watch_until_idle_does_not_wait_for_the_ready_items_of_a_draft(run, engine, monkeypatch):
    engine.declare_task(None, title="Pick a cache", goal="land one")
    engine.add_items("t1", [Item("a", "Measure A", "explorer")], roles=ROLES)
    assert _state(engine, "a") == "ready"
    monkeypatch.setattr("blast.cli.time.sleep", lambda _: pytest.fail("watch kept polling a draft"))
    code, out, err = run("bb", "watch", "t1", "--until-idle")
    assert code == 0, (out, err)


@pytest.mark.parametrize("as_json", [False, True])
def test_watch_announces_a_dropped_item(run, engine, monkeypatch, as_json):
    _two_items(engine)
    _sleeping(monkeypatch, lambda: engine.drop_items("t1", ["a"], "Not needed."))
    code, out, err = run("bb", "watch", "--interval", "0", *(["--json"] if as_json else []))
    assert code == 0, err
    if as_json:
        assert {"event": "state", "task": "t1", "key": "a", "role": "explorer", "from": "ready", "to": "dropped",
                "cost_usd": 0.0} in [json.loads(l) for l in out.splitlines()]
    else:
        assert out.splitlines().count("t1/a explorer ready->dropped $0.00") == 1


def test_watch_until_idle_ignores_the_blocked_items_of_a_closed_task(run, engine):
    _two_items(engine)
    _start(engine, "b")
    engine.block_item("t1", "b", "no benchmark exists")
    engine.resolve_task("t1", "Dropped it.", outcome="ABANDONED")
    code, out, err = run("bb", "watch", "t1", "--until-idle", "--interval", "0")
    assert code == 0, (out, err)


def test_watch_rejects_a_negative_interval_before_any_output(run, engine, capsys):
    _two_items(engine)
    with pytest.raises(SystemExit) as e:
        run("bb", "watch", "--interval", "-1")
    assert e.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "--interval" in captured.err


# -- liveness: no server will run an auto task -------------------------------------------------

def test_liveness_no_server_file(tmp_path):
    from blast.core import liveness
    msg = liveness.problem(tmp_path)
    assert "start blast-server" in msg


def test_liveness_dead_pid(tmp_path):
    import time
    from blast.core import liveness
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    liveness.path(tmp_path).write_text(json.dumps(
        {"pid": child.pid, "started": time.time(), "heartbeat": time.time(), "agents": True}))
    assert "start blast-server" in liveness.problem(tmp_path)


def test_liveness_old_heartbeat_and_no_agents(tmp_path):
    import time
    from blast.core import liveness
    now = time.time()
    base = {"pid": os.getpid(), "started": now, "heartbeat": now, "agents": True}
    liveness.path(tmp_path).write_text(json.dumps(base | {"heartbeat": now - 600}))
    assert "restart blast-server" in liveness.problem(tmp_path)
    liveness.path(tmp_path).write_text(json.dumps(base | {"agents": False}))
    assert "restart blast-server" in liveness.problem(tmp_path)


def test_liveness_stale_code(tmp_path):
    import time
    from blast.core import liveness
    now = time.time()
    liveness.path(tmp_path).write_text(json.dumps(
        {"pid": os.getpid(), "started": liveness.source_mtime() - 100, "heartbeat": now, "agents": True}))
    assert "older code" in liveness.problem(tmp_path) and "restart blast-server" in liveness.problem(tmp_path)


def test_liveness_healthy_and_beat(tmp_path):
    import time
    from blast.core import liveness
    liveness.write(tmp_path, agents=True, started=time.time() + 1)
    assert liveness.problem(tmp_path) is None
    old = json.loads(liveness.path(tmp_path).read_text())
    time.sleep(0.01)
    liveness.beat(tmp_path)
    assert json.loads(liveness.path(tmp_path).read_text())["heartbeat"] > old["heartbeat"]
    liveness.clear(tmp_path)
    assert not liveness.path(tmp_path).exists()


def test_cli_replaces_scheduler_hint_with_server_warning(engine, capsys, monkeypatch):
    from blast.core import liveness
    monkeypatch.undo()  # the real server check, not the autouse stub
    for name in AGENT_RUN_ENV:
        monkeypatch.delenv(name, raising=False)

    def go(*argv):
        capsys.readouterr()
        assert main(list(argv), engine=engine) == 0
        return capsys.readouterr().out

    go("bb", "declare", "Audit", "--goal", "x", "--running")
    out = go("bb", "add", "t1", "go", "--role", "explorer")
    assert "start blast-server" in out and "on its next scan" not in out
    assert "warning: no blast-server is running" in go("bb", "ls")
    assert "warning: no blast-server is running" in go("bb", "show", "t1")
    liveness.write(Path(engine.root), agents=True, started=liveness.source_mtime() + 1000)
    assert "warning" not in go("bb", "ls")
    assert "The scheduler starts go on its next scan." in go("bb", "show", "t1")


def test_next_step_on_a_resolved_worktree_task_depends_on_the_merge_record():
    from blast.cli import next_step
    t = {"id": "t9", "task": "t9", "run": "closed", "outcome": "RESOLVED", "worktree": True, "kind": "auto", "merge": None, "entries": []}
    hint = next_step(t)
    assert "git log HEAD..blast/t9" in hint and "git -C .worktrees/t9 status" in hint and "blast bb merge t9" in hint
    hint = next_step({**t, "merge": {"commit": "abcdef1234567890", "base": "main", "branch": "blast/t9"}})
    assert "merged as abcdef1234" in hint and "remove the worktree" in hint
    assert "uncommitted" not in hint and "commit there" not in hint


# -- forms: report --field, yield, ask, reply --mode (docs/design/work-item-forms.md) ---------

def _form_task(engine, *items):
    engine.declare_task(None, title="Forms", auto=True)
    engine.add_items("t1", list(items), roles=ROLES)
    return "t1"


def test_report_fills_the_form_with_fields_and_json_and_takes_next(run, engine):
    _form_task(engine, Item("rev", "Review", "reviewer", template="reviewer", next={"pass": "merge", "fail": None}),
               Item("merge", "Merge", "explorer", staged=True, next="done"))
    code, _, err = run("bb", "report", "--summary", "Fine.", "--field", "verdict=pass",
                       "--form-json", '{"findings": "none"}', item="rev")
    assert code == 0, err
    assert _state(engine, "merge") == "ready"
    rep = [e for e in _entries(engine) if e.get("action") == "REPORT"][-1]
    assert rep["form"]["verdict"] == "pass" and rep["form"]["findings"] == "none"


def test_a_worker_report_takes_no_next_and_no_add(run, engine):
    _form_task(engine, Item("rev", "Review", "reviewer", template="reviewer", next={"pass": "merge", "fail": None}),
               Item("merge", "Merge", "explorer", staged=True, next="done"))
    argv = ("bb", "report", "--summary", "Needs a fix.", "--field", "verdict=fail")
    code, _, err = run(*argv, "--next", "merge", item="rev")
    assert code == 3 and "does not direct" in err, err
    with pytest.raises(SystemExit):
        run(*argv, "--add", "[]", item="rev")
    assert _state(engine, "rev") == "ready"


def test_report_warns_when_the_summary_repeats_the_title(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--summary", "Measure the cache", "--field", "findings=12 MB", item="a")
    assert code == 0 and "warning" in err and "repeats" in err
    assert _state(engine, "a") == "done"


def test_add_and_director_items_enforce_forms_and_accept_form_fields(run, engine):
    _items_task(engine)
    # director --items accepts goal, form (creator inputs), next, staged and auto-pins templates
    batch = json.dumps([
        {"key": "impl", "role": "implementer", "title": "Implement cap",
         "goal": "Cap LRU at 10k entries.",
         "form": {"files": ["blast/cache.py"]}, "next": "rev"},
        {"key": "rev", "role": "reviewer", "title": "Review cap", "after": ["impl"], "staged": True,
         "next": {"pass": "done", "fail": None}},
    ])
    code, _, err = run("bb", "report", "--summary", "Implement then review.", "--items", batch, item=PLANNER_KEY)
    assert code == 0, err
    by_key = items_of(_entries(engine))
    assert by_key["impl"].template == "implementer@3" and by_key["impl"].form == {"files": ["blast/cache.py"], "lang": "en"}
    assert by_key["rev"].template == "reviewer@1" and by_key["rev"].staged is True
    assert _state(engine, "impl") == "ready" and _state(engine, "rev") == "staged"
    # blast bb add supports --goal, --field, --next, --staged and auto-pins template
    code, _, err = run("bb", "add", "t1", "Extra check", "--role", "explorer", "--key", "extra",
                       "--goal", "Extra check\nCheck edge cases.", "--next", "done")
    assert code == 0, err
    assert items_of(_entries(engine))["extra"].template == "explorer@1"
    assert items_of(_entries(engine))["extra"].next == "done"
    # missing required field rejects on report; legacy --verdict flag is gone
    code, _, err = run("bb", "report", "--summary", "Done.", item="extra")
    assert code == 3 and "findings: required, missing" in err
    with pytest.raises(SystemExit):
        run("bb", "report", "--summary", "Ok.", "--verdict", "ENDORSE", item="rev")


@pytest.mark.parametrize("value", ["tester", "role:tester"])
def test_new_implementers_reject_the_legacy_tdd_field(run, engine, value):
    _items_task(engine)
    code, _, err = run("bb", "add", "t1", "Write code", "--role", "implementer",
                       "--key", "impl", "--field", f"tdd={value}")
    assert code != 0 and "tdd" in err


def test_yield_hands_children_to_the_harness_and_ask_is_a_human_child(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    code, out, err = run("bb", "yield", "--items", json.dumps([{"key": "c", "title": "Try B", "role": "explorer"}]), item="w")
    assert code == 0, err
    assert "yielded: c" in out and _state(engine, "c") == "ready" and _state(engine, "w") == "waiting"
    code, out, err = run("bb", "ask", "Which port?", item="w")
    assert code == 0, err
    [q] = [k for k, v in items_of(_entries(engine)).items() if v.role == "human"]
    assert items_of(_entries(engine))[q].parent == "w" and items_of(_entries(engine))[q].next == "done"
    code, _, err = run("bb", "ask", item="w")
    assert code == 2 and "needs the question" in err


def test_reply_mode_comment_discusses_and_reject_blocks(run, engine):
    _form_task(engine, Item("q", "Which one?", "human"))
    code, _, err = run("bb", "reply", "t1/q", "--mode", "comment", "--summary", "why?")
    assert code == 0, err
    rec = _entries(engine)[-1]
    assert rec["mode"] == "comment" and rec["open"] and _state(engine, "q") != "blocked"
    code, _, err = run("bb", "reply", "t1/q", "--mode", "reject", "--summary", "no")
    assert code == 0, err
    assert _state(engine, "q") == "blocked"


def test_report_has_no_handoff_flag_and_an_old_handoff_ref_still_shows(run, engine):
    """--handoff is gone (docs/design/step-outputs-and-diff.md): argparse refuses it and writes nothing;
    an old record's handoff ref still shows."""
    _items_task(engine, Item("a", "Measure A", "explorer"), Item("b", "Use A", "explorer", after=("a",)))
    before = engine.board_file("t1").read_bytes()
    with pytest.raises(SystemExit):
        run("bb", "report", "--summary", "A.", "--field", "findings=x", "--handoff", "notes", item="a")
    assert engine.board_file("t1").read_bytes() == before
    engine.report_item("t1", "a", "A.", roles=ROLES, form={"findings": "x", "lang": "en", "output_lang": "en"},
                       before_write=lambda eid: [{"type": "file", "value": f"refs/t1/{eid}-handoff.md"}])
    rep = _entries(engine)[-1]
    code, out, err = run("bb", "show", item="b")
    assert code == 0 and f"    handoff: refs/t1/{rep['id']}-handoff.md" in out, err


def test_show_prints_each_steps_diff_and_the_task_total(run, engine):
    """`blast bb show` uses the shared formatter: a step's `diff:` line under its summary, and the task's
    change total (from the steps' recorded summaries, no git) on the task and on an item."""
    _items_task(engine, Item("a", "Change A", "explorer"), Item("b", "Use A", "explorer", after=("a",)))
    sid = engine.start_run("t1", "explorer", lambda started, active: {"pid": 0}, timeout=60, item="a")["id"]
    engine.finish_run("t1", sid, "ok", data={"git": {"files": [{"path": "a.py", "status": "modified", "added": 5, "deleted": 2}],
                                                    "added": 5, "deleted": 2, "diff_ref": "refs/t1/a.diff"}})
    run("bb", "report", "--item", "a", "--summary", "A is faster.", "--field", "findings=2x")
    code, out, err = run("bb", "show", item="b")
    assert code == 0, err
    assert "    A is faster.\n    diff: refs/t1/a.diff (1 file, +5/-2)\n" in out
    assert "task changes: 1 file, +5/-2 across 1 step" in out
    code, out, err = run("bb", "show", "t1")
    assert code == 0 and "task changes: 1 file, +5/-2 across 1 step" in out, err
    assert "diff: refs/t1/a.diff (1 file, +5/-2)" in out
    code, out, _ = run("bb", "show", "t1", "--json")
    assert json.loads(out)["total"] == {"files": ["a.py"], "added": 5, "deleted": 2, "steps": 1}


def test_report_refuses_record_fields_in_the_form(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer"))
    for flag, val in (("--form-json", '{"summary": "x"}'), ("--field", "refs=a.md"), ("--field", "input_prompt=g")):
        code, _, err = run("bb", "report", "--summary", "Done.", flag, val, item="a")
        assert code == 3 and "reserved record field" in err, err
    assert not [e for e in _entries(engine) if e["action"] == "REPORT"]
    code, _, err = run("bb", "report", "--summary", "Done.", "--field", "findings=f", item="a")
    assert code == 0, err
    rep = next(e for e in _entries(engine) if e["action"] == "REPORT")
    assert rep["summary"]["title"] == "Done." and rep["form"] == {"lang": "en", "output_lang": "en", "findings": "f"}
    code, _, err = run("bb", "report", "--form-json", '{"findings": "f"}', item="a")
    assert code != 0 and "--summary" in err


def _auto_task(engine):
    engine.declare_task(None, title="T", goal="x", auto=True)
    return "t1"


def test_set_run_closed_is_refused_by_the_cli_and_resolve_closes(engine, run):
    tid = _auto_task(engine)
    code, out, err = run("set", tid, "--run", "closed")
    assert code != 0 and "resolv" in (out + err)
    code, out, err = run("bb", "resolve", tid, "--outcome", "ABANDONED", "--summary", "Nope.")
    assert code == 0, err
    code, out, err = run("bb", "ls", "--all")
    assert "ABANDONED" in out
    code, out, err = run("set", tid, "--run", "running")
    assert code == 0, err
    assert engine.get_blackboard_state(tid)["outcome"] is None


def test_ask_questions_builds_a_card_with_background_options_and_other(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    qs = [{"id": "env", "text": "Does project env override the shell?", "background": "runner inherits os.environ (runner.py:12)",
           "options": [{"value": "fill_gaps", "note": "keep the shell's values"}, "override"], "recommended": "fill_gaps"}]
    code, out, err = run("bb", "ask", "Env semantics", "--questions", json.dumps(qs), item="w")
    assert code == 0, err
    [q] = [v for v in items_of(_entries(engine)).values() if v.role == "human"]
    [fld] = q.output_form["fields"]
    assert fld["background"].startswith("runner inherits") and fld["options"] == ["fill_gaps", "override"]
    assert fld["option_notes"] == {"fill_gaps": "keep the shell's values"} and fld["allow_other"] is True
    assert fld["recommended"] == "fill_gaps" and fld.get("fill", "output") == "output" and fld["required"] is True


def test_ask_questions_refuses_a_question_without_background_options_or_recommendation(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    good = {"id": "q", "text": "T?", "background": "b", "options": ["a", "b"], "recommended": "a"}
    for bad, msg in (({"background": ""}, "background is required"), ({"options": ["a"]}, "at least two options"),
                     ({"recommended": "z"}, "recommended must be one of"), ({"text": ""}, "text is required"),
                     ({"nope": 1}, "unknown attributes")):
        code, _, err = run("bb", "ask", "Card", "--questions", json.dumps([{**good, **bad}]), item="w")
        assert code == 2 and msg in err, (bad, err)
    code, _, err = run("bb", "ask", "Card", "--questions", "not json", item="w")
    assert code == 2 and "not valid JSON" in err


def test_the_card_can_be_answered_with_an_option_or_other_text(run, engine):
    _form_task(engine, Item("w", "Work", "explorer", next="done"))
    qs = [{"id": "q", "text": "T?", "background": "b", "options": ["a", "b"], "recommended": "a"}]
    run("bb", "ask", "Card", "--questions", json.dumps(qs), item="w")
    [key] = [k for k, v in items_of(_entries(engine)).items() if v.role == "human"]
    code, _, err = run("bb", "report", "--item", key, "--summary", "q: my own", "--form-json", '{"q": "my own"}')
    assert code == 0, err
    assert _state(engine, key) == "done"


def _fields(data):
    return {f["name"]: f for f in data["fields"]}


def test_show_item_shorthand_matches_item_option(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer", goal="g", constraints=("c1",)))
    _, short, err = run("bb", "show", "t1/a")
    assert err == ""
    _, long, _ = run("bb", "show", "t1", "--item", "a")
    assert short == long and short.startswith("# t1 item a: Measure A")
    _, js, _ = run("bb", "show", "t1/a", "--json")
    assert json.loads(js)["item"] == "a"
    _, planner, _ = run("bb", "show", "t1/" + PLANNER_KEY)
    assert planner.startswith(f"# t1 item {PLANNER_KEY}")
    code, _, err = run("bb", "show", "t1/zz")
    assert code == 2 and "has no item 'zz'" in err


def test_show_explorer_item_fields(run, engine):
    _items_task(engine, Item("a", "Measure A", "explorer", goal="find it", constraints=("a table", "cite"),
                             refs=({"type": "file", "value": "x.py"},)))
    _, out, _ = run("bb", "show", "t1/a")
    assert "Input Prompt:\nMeasure A\n\nfind it\n\n- a table\n- cite" in out
    assert "Output Form:\n  findings (output, " in out and "(unset)" in out
    _, js, _ = run("bb", "show", "t1/a", "--json")
    d = json.loads(js)
    assert d["headline"] == "Measure A" and d["input_prompt"] == "Measure A\n\nfind it\n\n- a table\n- cite"
    assert d["refs"][0]["value"] == "x.py" and d["state"] == "ready" and "work" in d
    f = _fields(d)["findings"]
    assert f["kind"] == "output" and isinstance(f["required"], bool) and f["value"] is None
    run("bb", "report", "--summary", "Done.", "--point", "Measured 12 MB.", "--field", "findings=12 MB", item="a")
    _, out, _ = run("bb", "show", "t1/a")
    assert "Report skeleton" not in out and "Form outputs" not in out
    assert "prompt (" not in out and "\nprompt:\n" not in out
    assert "Output Form:\n  findings (output, " in out and "12 MB" in out
    assert "activity:\n" in out and "REPORT" in out and "Done." in out and "- Measured 12 MB." in out
    run("bb", "reply", "t1/a", "--summary", "Double check peak memory.")
    _, out, _ = run("bb", "show", "t1/a")
    assert "HUMAN_REPLY" in out and "Double check peak memory." in out
    _, js, _ = run("bb", "show", "t1/a", "--json")
    d = json.loads(js)
    assert _fields(d)["findings"]["value"] == "12 MB"
    assert [r["action"] for r in d["records"]] == ["REPORT", "HUMAN_REPLY"]
    assert d["prompt"] is None and d["prompt_ref"] is None
    # when a run recorded its verbatim prompt, show prints it verbatim
    rel = "refs/t1/a-1-prompt.md"
    p = engine.resolve_ref_path(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("Verbatim prompt sent at run time.\n", encoding="utf-8")
    started = engine.start_run("t1", "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s", "prompt_ref": rel},
                               timeout=60, author="claude-explorer", item="a")
    engine.finish_run("t1", started["id"], "ok", session_id="s")
    _, out, _ = run("bb", "show", "t1/a")
    assert f"prompt ({started['id']}, {rel}):\nVerbatim prompt sent at run time." in out
    _, js, _ = run("bb", "show", "t1/a", "--json")
    d = json.loads(js)
    assert d["prompt_ref"] == rel and d["prompt"] == "Verbatim prompt sent at run time."


@pytest.mark.parametrize("role", ["implementer", "reviewer"])
def test_show_role_items_list_required_and_optional(run, engine, role):
    _items_task(engine, Item("w", "Work", role, goal="do it", constraints=("ok",)))
    _, out, _ = run("bb", "show", "t1/w")
    assert "Output Form:\n" in out and ("(output, required" in out or "(output, optional" in out)
    _, js, _ = run("bb", "show", "t1/w", "--json")
    fields = json.loads(js)["fields"]
    assert fields and all(f["kind"] in ("input", "output") and isinstance(f["required"], bool) for f in fields)
    assert any(f["kind"] == "output" for f in fields)
    if role == "implementer":
        assert "pr" not in _fields(json.loads(js))
        assert "tdd" not in _fields(json.loads(js))
    assert "Input Prompt:\nWork\n\ndo it" in out


def test_show_planner_item_declaration_and_fields(run, engine):
    _items_task(engine)
    _, out, _ = run("bb", "show", "t1/" + PLANNER_KEY)
    assert out.startswith(f"# t1 item {PLANNER_KEY}: Plan the task")
    _, js, _ = run("bb", "show", "t1/" + PLANNER_KEY, "--json")
    d = json.loads(js)
    for k in ("headline", "input_prompt", "input_form", "output_form", "refs", "fields", "directs", "work"):
        assert k in d
    assert d["headline"] == "Plan the task"


def test_a_harness_blocked_planner_shows_its_error_report_and_flags_the_task_blocked(run, engine):
    engine.declare_task(None, title="Gateway down", auto=True)
    why = {"kind": "start", "blocked": [], "basis_id": "t1.0"}
    engine.add_items("t1", [Item("planner@init", "Plan the task", "planner", why=why)],
                     roles=ROLES, author="blast", from_handler=True)
    err = "API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>"
    engine.block_item("t1", "planner@init", f"{err}\nRetries exhausted after 3 attempts\nlast run output:\n{err}. "
                      "This is a server-side issue.", author="blast")
    code, out, e = run("bb", "show", "t1/planner@init")
    assert code == 0, e
    lines = out.splitlines()
    head = next(i for i, ln in enumerate(lines) if ln.startswith("blocked ("))
    assert lines[head].endswith(f", by blast): {err}")
    assert lines[head + 1:head + 4] == ["  - Retries exhausted after 3 attempts", "  - last run output:",
                                        f"  - {err}. This is a server-side issue."]
    _, show, _ = run("bb", "show", "t1")
    assert "status blocked" in show
    _, ls, _ = run("bb", "ls")  # the task stays open, so it is listed, and flagged blocked
    assert ls.splitlines()[0] == "blocked or waiting on a person:"
    assert "t1/planner@init  blocked: API Error: 502 blast learn proxy: upstream: <urlopen erro..." in ls
    assert any(ln.startswith("t1  blocked ") for ln in ls.splitlines())
    [t1] = json.loads(run("bb", "ls", "--json")[1])
    assert t1["flag"] == "blocked" and t1["run"] != "closed" and t1["blocked"] == ["planner@init"]
    engine.retry_item("t1", "planner@init", author="person")  # a RETRY clears the derived flag
    assert json.loads(run("bb", "ls", "--json")[1])[0]["flag"] != "blocked"
def test_declare_drafts_by_default_and_auto_aliases_running(run, engine):
    def settings(task):
        t = engine.get_blackboard_state()["tasks"][task]
        assert "auto" not in t
        return t["run"]
    code, out, err = run("bb", "declare", "Draft")
    assert code == 0, err
    assert "task t1: Draft" in out and "next:" not in out and settings("t1") == "draft"
    code, out, err = run("bb", "declare", "Started", "--running", "--json")
    assert code == 0, err
    assert json.loads(out)["next"] and settings("t2") == "running"
    with pytest.raises(SystemExit):  # --idle is gone: a draft is the default
        run("bb", "declare", "Old", "--idle", "--json")


def test_set_director_none_and_no_auto_option(run, engine):
    run("bb", "declare", "Plain", "--json")
    code, out, err = run("set", "t1", "--director", "none")
    assert code == 0, err
    assert engine.get_blackboard_state()["tasks"]["t1"]["director"] == "none" and "none (a person)" in out
    code, out, _ = run("set", "t1", "--director", "planner")
    assert code == 0 and engine.get_blackboard_state()["tasks"]["t1"]["director"] == "planner"
    with pytest.raises(SystemExit):
        run("set", "t1", "--auto", "on")


def test_bb_msg_makes_the_planner_and_messages_it(run, engine):
    run("bb", "declare", "Plain", "--json")
    code, out, err = run("bb", "msg", "t1", "Plan the cache.", "--ref", "t1#1")
    assert code == 0, err
    entries = engine.get_blackboard_state()["tasks"]["t1"]["entries"]
    reply = next(e for e in entries if e["action"] == "ITEM")
    assert (reply["key"], reply["input_prompt"], reply["why"]["fresh"]) == ("planner@1", "Plan the cache.", False)
    assert "recorded" in out and "planner@1" in out and "next:" in out
    code, out, err = run("bb", "msg", "t1", "Start over", "--fresh", "--via", "proxy", "--json")
    assert code == 0, err
    second = json.loads(out)["record"]
    assert second["key"] == "planner@2" and second["why"]["fresh"] is True and second["why"]["via"] == "proxy"
    code, out, err = run("bb", "show", "t1", "--json")
    assert code == 0, err
    turns = json.loads(out)["items"]["items"]
    assert [turn["state"] for turn in turns] == ["ready", "waiting"]
    assert turns[1]["queued"] and not turns[1]["after"]


def test_bb_msg_decision_flag_is_stored_and_shown_in_bb_show(run, engine):
    run("bb", "declare", "Plain", "--json")
    code, out, err = run("bb", "msg", "t1", "Pick the cache.", "--decision", "--json")
    assert code == 0, err
    assert json.loads(out)["record"]["why"] == {"kind": "message", "fresh": False, "decision": True}
    code, out, err = run("bb", "msg", "t1", "Plain note.", "--json")
    assert code == 0, err
    assert "decision" not in json.loads(out)["record"]["why"]
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert out.count("[决策]") == 1, out
    run("bb", "declare", "Plain only", "--json")
    assert run("bb", "msg", "t2", "Plain note.")[0] == 0
    code, out, err = run("bb", "show", "t2")
    assert code == 0, err
    assert "[决策]" not in out, out


def test_bb_director_reply_alias_and_numbered_turn_preserve_markdown(run, engine):
    run("bb", "declare", "Plain")
    prompt = "# Topic\n\n- Detail\n" + "x" * 1700
    for i, target in enumerate(("planner", "planner@1"), 1):
        code, out, err = run("bb", "reply", f"t1/{target}", "--summary", prompt, "--point", "Last", "--json")
        assert code == 0, err
        record = json.loads(out)["record"]
        assert record["key"] == f"planner@{i}" and record["input_prompt"] == prompt + "\n- Last"
    assert all(r["action"] != "HUMAN_REPLY" for r in engine.get_blackboard_state("t1")["entries"])


def test_bb_msg_and_run_running_start_a_draft(run, engine):
    def settings(task):
        return engine.get_blackboard_state()["tasks"][task]["run"]
    run("bb", "declare", "Msg", "--json")
    run("bb", "declare", "Run", "--json")
    assert settings("t1") == settings("t2") == "draft"
    assert run("bb", "msg", "t1", "Plan it.")[0] == 0 and settings("t1") == "running"
    assert run("set", "t2", "--run", "running")[0] == 0 and settings("t2") == "running"
    run("bb", "declare", "Idle word", "--json")
    assert run("set", "t3", "--run", "running")[0] == 0 and settings("t3") == "running"
    assert run("set", "t3", "--run", "draft")[0] == 0 and settings("t3") == "draft"


def test_bb_msg_refuses_a_paused_task_and_empty_text(run, engine):
    run("bb", "declare", "Plain", "--json")
    assert run("bb", "msg", "t1", "")[0] == 2
    run("set", "t1", "--run", "paused")
    code, _, err = run("bb", "msg", "t1", "hello")
    assert code == 2 and "paused" in err


def test_show_and_ls_hint_what_a_person_can_do_on_an_interactive_task(run, engine):
    run("bb", "declare", "Plain", "--json")
    run("bb", "msg", "t1", "Plan it.")
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert code == 0 and "Plan it." in out  # the planner's turn is inline
    nxt = out.split("next:")[1]
    assert 'blast bb msg t1' in nxt and "--director none" in nxt and "blast bb resolve t1" in nxt
    run("set", "t1", "--director", "none")
    assert "--director planner" in run("bb", "show", "t1")[1].split("next:")[1]


def test_ls_surfaces_a_drained_interactive_task_as_waiting_on_you(run, engine):
    engine.declare_task(None, title="Pick a cache", goal="land one", run="running", director="none")
    engine.message_planner("t1", {"title": "Plan it", "points": []})  # puts the planner on duty
    engine.add_items("t1", [Item("a", "A", "explorer")], roles=ROLES, author="planner")
    engine.report_item("t1", "planner@1", "planned", roles=ROLES)
    engine.report_item("t1", "a", "done a", roles=ROLES, form={"findings": "x"})
    engine.set_task_settings("t1", {"director": "none"})  # the person takes the chair back
    code, out, _ = run("bb", "ls")
    assert code == 0 and "waiting on you" in out and "done 1/1" in out  # the planner item is not counted
    engine.set_task_settings("t1", {"director": "planner"})
    assert "waiting on you" not in run("bb", "ls")[1]
    assert json.loads(run("bb", "ls", "--json")[1])[0]["drained_waiting"] is False


def _field_args(*pairs):
    return build_parser().parse_args(["bb", "report", "--summary", "s", *[a for p in pairs for a in ("--field", p)]])


def test_field_values_are_text_or_json():
    from blast.cli import _form_arg
    assert _form_arg(_field_args("n=3", "xs=[1, 2]", "t=plain", "at=@")) == {"n": 3, "xs": [1, 2], "t": "plain",
                                                                           "at": "@"}


@pytest.mark.parametrize("value, old", [("-", "NAME=-"), ("@/tmp/f.md", "NAME=@FILE")])
def test_field_stdin_and_file_values_explain_the_document(value, old):
    from blast.cli import CliError, _form_arg
    with pytest.raises(CliError) as e:
        _form_arg(_field_args(f"findings={value}"))
    message = str(e.value)
    assert f"--field {old} is gone" in message
    assert "blast bb report --form - <<'EOF'\n<summary>" in message and "<findings>\n<TEXT>\n</findings>\nEOF" in message


def test_add_refuses_a_file_value_with_a_form_json_example(run, engine):
    _declare(run)
    code, _, err = run("bb", "add", "t1", "A", "--role", "explorer", "--field", "notes=@/tmp/f.md")
    assert code == 2 and "--field NAME=@FILE is gone" in err and "--form-json - <<'EOF'" in err, err


@pytest.mark.parametrize("flag", ["--form-json", "--field"])
def test_report_saves_text_over_300_chars_from_any_flag(run, engine, flag):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    long = _HEAD + "x" * 301
    arg = json.dumps({"findings": long}) if flag == "--form-json" else "findings=" + long
    code, _, err = run("bb", "report", "--summary", "One.", flag, arg, item="a")
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"]["chars"] == len(long)


def test_report_keeps_300_chars_of_findings_inline(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=" + "x" * 300, item="a")
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"] == "x" * 300


def test_a_long_value_never_overwrites_a_different_copy(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    earlier = engine.resolve_ref_path("refs/t1/a-1-findings.md")
    earlier.parent.mkdir(parents=True, exist_ok=True)
    earlier.write_text("attempt one\n", encoding="utf-8")
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=" + _HEAD + _LONG, item="a")
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"]["value"] == "refs/t1/a-1-findings-2.md"
    assert earlier.read_text(encoding="utf-8") == "attempt one\n"


@pytest.mark.parametrize("via", ["field", "document"])
def test_report_refuses_a_long_agent_text_without_a_header(run, engine, via):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    if via == "field":
        args, stdin = ("--field", f"findings={_LONG}"), None
    else:
        args, stdin = ("--form", "-"), _doc(findings=_LONG.rstrip("\n"))
    code, _, err = run("bb", "report", "--summary", "One.", *args, item="a", stdin=stdin)
    assert code != 0, err
    assert "title" in err and "description" in err, err  # say to add the header, as a skill does
    assert not engine.resolve_ref_path("refs/t1/a-1-findings.md").exists()
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT" and e.get("item") == "a"]


def test_report_saves_a_long_agent_text_with_a_header_as_written(run, engine):
    from blast.core.ref_header import document
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    doc = document("Cache trace", "LRU misses fall after warm-up", _LONG.rstrip("\n"))
    code, _, err = run("bb", "report", "--summary", "One.", "--form", "-", item="a", stdin=_doc(findings=doc))
    assert code == 0, err
    value = _last_report(engine)["form"]["findings"]["value"]
    assert value == "refs/t1/a-1-findings.md"
    assert engine.resolve_ref_path(value).read_text(encoding="utf-8") == doc


def test_a_header_does_not_count_toward_the_300_chars_of_findings(run, engine):
    from blast.core.ref_header import document
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    doc = document("Cache trace", "LRU misses fall after warm-up", "x" * 300)
    code, _, err = run("bb", "report", "--summary", "One.", "--form", "-", item="a",
                       stdin=_doc(findings=doc))
    assert code == 0, err
    assert _last_report(engine)["form"]["findings"] == doc  # stays inline: only the body is measured


# --- long content: auto-saved fields, stdin, the 300-char agent REPORT summary ------------------

def _last_report(engine):
    return [e for e in _entries(engine) if e.get("action") == "REPORT"][-1]


_HEAD = "---\ntitle: Cache trace\ndescription: LRU misses fall after warm-up\n---\n\n"  # a long agent text starts with a header
_LONG = "## Findings\n- `x.py:1` costs $5\n" + "y" * 300 + "\n"


@pytest.mark.parametrize("via", ["inline", "document"])
def test_report_saves_long_findings_as_a_ref(run, engine, monkeypatch, via):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    monkeypatch.setattr("sys.stdin", io.StringIO(_HEAD + _LONG))
    args = ("--field", f"findings={_HEAD + _LONG}")
    if via == "document":
        monkeypatch.setattr("sys.stdin", io.StringIO(_doc(findings=(_HEAD + _LONG).rstrip("\n"))))
        args = ("--form", "-")
    code, _, err = run("bb", "report", "--summary", "One.", *args, item="a")
    assert code == 0, err
    long = _HEAD + (_LONG if via == "inline" else _LONG.rstrip("\n"))
    value = _last_report(engine)["form"]["findings"]
    assert (value["value"], value["chars"]) == ("refs/t1/a-1-findings.md", len(long))
    assert engine.resolve_ref_path(value["value"]).read_text(encoding="utf-8") == long
    code, out, err = run("bb", "show", "t1", "--item", "a")
    assert code == 0 and "refs/t1/a-1-findings.md" in out, err
    assert f"({len(long)} chars)" in out and "Cache trace — LRU misses fall after warm-up" in out  # the header as preview


def _doc(**sections):
    return "".join(f"<{k}>\n{v}\n</{k}>\n" for k, v in sections.items())


def test_report_takes_a_document_as_written(run, engine):
    _items_task(engine, Item("a", "Review the cache", "reviewer"))
    body = "## Findings\n\n- a < b && c &lt; d\n- List<str>, $HOME\n[1, 2]"
    code, _, err = run("bb", "report", "--form", "-", item="a",
                       stdin=_doc(summary="One.\ntwo", findings=body, verdict="pass"))
    assert code == 0, err
    rep = _last_report(engine)
    assert rep["summary"] == {"title": "One.", "points": ["two"]}
    assert rep["form"]["findings"] == body and rep["form"]["verdict"] == "pass"


def test_document_then_form_json_then_field_and_summary_flag(run, engine):
    _items_task(engine, Item("a", "Review the cache", "reviewer"))
    code, _, err = run("bb", "report", "--form", "-", "--form-json", '{"findings": "json", "notes": "json"}',
                       "--field", "notes=field", "--summary", "Flag.", item="a",
                       stdin=_doc(summary="Doc.", findings="doc", notes="doc", verdict=" fail "))
    assert code == 0, err
    rep = _last_report(engine)
    assert rep["summary"]["title"] == "Flag."
    assert (rep["form"]["findings"], rep["form"]["notes"], rep["form"]["verdict"]) == ("json", "field", "fail")


def test_document_sections_take_the_field_type(run, engine):
    schema = {"fields": [{"name": "n", "type": "number"}, {"name": "ok", "type": "boolean"},
                         {"name": "xs", "type": "text", "multi": True}, {"name": "ns", "type": "number", "multi": True},
                         {"name": "t", "type": "text"}]}
    _form_task(engine, Item("a", "Work", "explorer", form=schema, next="done"))
    code, _, err = run("bb", "report", "--form", "-", item="a", stdin=_doc(summary="One.", n="many", ok="yes"))
    assert code == 3 and "n: expected a number" in err and "ok: expected a boolean" in err, err
    code, _, err = run("bb", "report", "--form", "-", item="a",
                       stdin=_doc(summary="One.", n=" 2.5 ", ok="False", xs="a b\n\nc", ns="1\n2", t="true"))
    assert code == 0, err
    form = _last_report(engine)["form"]
    assert {k: form[k] for k in ("n", "ok", "xs", "ns", "t")} == {
        "n": 2.5, "ok": False, "xs": ["a b", "c"], "ns": [1, 2], "t": "true"}


def test_a_planner_writes_long_text_as_the_notes_field(run, engine):
    engine.declare_task(None, title="Pick a cache", goal="land one", run="running")
    engine.message_planner("t1", {"title": "Plan it", "points": []})
    code, _, err = run("bb", "report", "--summary", "Planned.", "--field", "notes=" + _HEAD + _LONG, item="planner@1")
    assert code == 0, err
    assert _last_report(engine)["form"]["notes"]["value"] == "refs/t1/planner@1-1-notes.md"


@pytest.mark.parametrize("doc, message", [
    ("<summary>\nOne.\n</summary>\n<note>\nx\n</note>\n", "unknown tag <note>"),
    ("<summary>\nOne.\n</summary>\n<findings>\nx\n", "no closing </findings>"),
    ("<findings>\nx\n</findings>\n<findings>\ny\n</findings>\n", "written twice"),
    ("", "no field section"),
])
def test_report_refuses_a_bad_document(run, engine, doc, message):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--form", "-", item="a", stdin=doc)
    assert code == 2 and message in err, err
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT"]


@pytest.mark.parametrize("args, message", [
    (("--attach", "-"), "--attach is gone"),
    (("--attach", "@/tmp/x.log"), "--attach is gone"),
    (("--attach",), "--attach is gone"),
    (("--field", "notes=-"), "--field NAME=- is gone"),
    (("--field", "notes=@/tmp/x.md"), "--field NAME=@FILE is gone"),
    (("--form", "x.md"), "pass --form -"),
])
def test_report_explains_the_removed_arguments(run, engine, args, message):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=ok", *args, item="a")
    assert code == 2 and message in err, err
    if message != "pass --form -":
        assert "blast bb report --form - <<'EOF'" in err
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT"]


def test_report_reads_stdin_once_and_not_at_all_without_a_dash(run, engine, monkeypatch):
    class Stdin(io.StringIO):
        reads = 0

        def read(self, *a):
            self.reads += 1
            return super().read(*a)

    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    stdin = Stdin(_doc(summary="One.", findings="x"))
    monkeypatch.setattr("sys.stdin", stdin)
    code, _, err = run("bb", "report", "--form", "-", "--summary", "-", item="a")
    assert code == 2 and "only one argument" in err and stdin.reads == 1
    stdin = Stdin("unread")
    monkeypatch.setattr("sys.stdin", stdin)
    code, _, err = run("bb", "report", "--summary", "One.", "--field", "findings=ok", item="a")
    assert code == 0 and stdin.reads == 0, err


@pytest.mark.parametrize("n", [300, 301])
def test_resolve_takes_a_document(run, engine, n):
    _declare(run)
    code, _, err = run("bb", "resolve", "t1", "--form", "-",
                       stdin=_doc(summary="Done.\n" + "p" * 300 + "\n" + "q" * 300, notes="n" * n))
    assert code == 0, err
    res = [e for e in _entries(engine) if e.get("action") == "RESOLVE_TASK"][-1]
    assert res["summary"]["title"] == "Done." and len(res["summary"]["points"]) == 2
    if n == 300:
        assert res["notes"] == "n" * n and not res["refs"]
    else:
        rel = f"refs/t1/{res['id']}-notes.md"
        assert "notes" not in res and res["refs"] == [{"type": "file", "value": rel}]
        assert engine.resolve_ref_path(rel).read_text(encoding="utf-8") == "n" * n


def test_resolve_refuses_attach_an_unknown_section_and_a_long_summary(run, engine):
    _declare(run)
    code, _, err = run("bb", "resolve", "t1", "--summary", "Done.", "--attach", "x")
    assert code == 2 and "--attach is gone" in err and "blast bb resolve --form - <<'EOF'" in err
    code, _, err = run("bb", "resolve", "t1", "--form", "-", stdin=_doc(summary="Done.", findings="x"))
    assert code == 2 and "unknown tag <findings>" in err
    long = "Done.\n" + "\n".join(["p" * 300] * 5)
    code, _, err = run("bb", "resolve", "t1", "--form", "-", stdin=_doc(summary=long))
    assert code == 2 and "1500" in err, err
    assert not [e for e in _entries(engine) if e.get("action") == "RESOLVE_TASK"]


def test_agent_report_summary_is_at_most_300_chars(run, engine):
    _items_task(engine, Item("a", "Review the cache", "reviewer"))
    points = ["--point", "p" * 150, "--point", "q" * 147]  # with "One." 301 chars
    code, _, err = run("bb", "report", "--summary", "One.", *points, "--field", "verdict=pass",
                       "--field", "findings=" + _HEAD + _LONG, item="a")
    assert code == 3 and "301 chars (max 300)" in err and "--form -" in err
    code, _, both = run("bb", "report", "--summary", "One.", *points, "--field", "verdict=maybe", item="a")
    assert code == 3 and "301 chars (max 300)" in both and "verdict:" in both
    assert not [e for e in _entries(engine) if e.get("action") == "REPORT"]
    assert not list(engine.refs_dir("t1").glob("*.md"))  # a refused report leaves no copies
    code, _, err = run("bb", "checkpoint", "t1", "--summary", "One.", *points)
    assert code == 0, err
    code, _, err = run("bb", "report", "--summary", "One.", "--point", "p" * 150, "--point", "q" * 146,
                       "--field", "verdict=pass", "--field", "findings=ok", item="a")
    assert code == 0, err
    code, _, err = run("bb", "resolve", "t1", "--summary", "One.", *points)
    assert code == 0, err


def test_a_persons_card_answer_may_exceed_300_chars(run, engine):
    _items_task(engine, Item("q", "Which port?", "human"))
    code, _, err = run("bb", "report", "t1", "--item", "q", "--summary", "One.", "--point", "p" * 300,
                       "--point", "q" * 300)
    assert code == 0, err


def test_cli_help_runs_without_name_error(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    for args in (["--help"], ["set", "--help"], ["bb", "declare", "--help"], ["bb", "add", "--help"]):
        result = subprocess.run([sys.executable, "-m", "blast.cli", *args], cwd=tmp_path, env=env,
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
        assert "NameError" not in result.stderr


def test_field_true_false_is_a_bool_only_for_boolean_fields(run, engine):
    from blast.cli import _form_arg
    assert _form_arg(_field_args("flag=true")) == {"flag": "true"}  # no known type: text
    schema = {"fields": [{"name": "flag", "type": "boolean", "required": True, "equals": True},
                         {"name": "note", "type": "text"}]}
    _form_task(engine, Item("a", "Work", "explorer", next="done", form=schema))
    code, _, err = run("bb", "report", "--summary", "No.", "--field", "flag=FALSE", item="a")
    assert code == 3 and "flag: must be True, got False" in err
    code, _, err = run("bb", "report", "--summary", "Yes.", "--field", "flag=True", "--field", "note=true", item="a")
    assert code == 0, err
    report = next(e for e in _entries(engine) if e.get("action") == "REPORT")
    assert report["form"]["flag"] is True and report["form"]["note"] == "true"


def test_add_field_prefills_a_boolean(run, engine):
    _form_task(engine, Item("a", "Work", "explorer", next="done"))
    form = json.dumps({"fields": [{"name": "flag", "type": "boolean", "fill": "creator"}]})
    code, _, err = run("bb", "add", "t1", "Gate", "--role", "explorer", "--key", "gate",
                       "--form-json", form, "--field", "flag=false")
    assert code == 0, err
    assert items_of(_entries(engine))["gate"].input_form["values"]["flag"] is False


@pytest.mark.parametrize("word", ["start", "resume", "pause", "hold", "idle", "stop"])
def test_set_refuses_the_old_run_aliases(run, engine, word):
    run("bb", "declare", "Plain", "--json")
    before = engine.board_file("t1").read_bytes()
    with pytest.raises(SystemExit) as exc:
        run("set", "t1", "--run", word)
    assert exc.value.code == 2 and engine.board_file("t1").read_bytes() == before


def test_set_refuses_a_reason_with_nothing_to_change(run, engine):
    run("bb", "declare", "Plain", "--json")
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("set", "t1", "--reason", "why")
    assert code == 2 and "--reason" in err and engine.board_file("t1").read_bytes() == before


def test_bb_set_is_gone(run, engine):
    run("bb", "declare", "Plain", "--json")
    with pytest.raises(SystemExit) as exc:
        run("bb", "set", "t1", "--tag", "x")
    assert exc.value.code == 2


@pytest.mark.parametrize("flags", [
    ("--max-cost", "999"), ("--max-attempts", "9"), ("--tag", "x"), ("--untag", "x"), ("--director", "none"),
    ("--run", "paused"), ("--test-cmd", "echo pwned"), ("--unset-test-cmd",), ("--env", "FOO=bar"),
    ("--unset-env", "FOO"), ("--max-running", "50"), ("--unset-max-running",), ("--lang", "en"), ("--unset-lang",),
    ("--model", "implementer=opus"), ("--effort", "implementer=high"), ("--fleet", "coding"), ("--unset-fleet",),
])
def test_set_writes_are_refused_in_an_item_run(run, engine, flags):
    run("bb", "declare", "Plain", "--json")
    project = run("set", "--project", "--json")[1]
    before = engine.board_file("t1").read_bytes()
    settings = run("set", "t1", "--json")[1]
    code, _, err = run("set", *flags, item="impl")
    assert code == 2 and "$BLAST_ITEM" in err
    assert engine.board_file("t1").read_bytes() == before
    assert run("set", "t1", "--json")[1] == settings and run("set", "--project", "--json")[1] == project


def test_set_reads_in_an_item_run_and_a_person_still_writes(run, engine):
    run("bb", "declare", "Plain", "--json")
    for argv in (("set",), ("set", "t1"), ("set", "--task", "t1"), ("set", "--project"), ("set", "--show-env")):
        code, _, err = run(*argv, item="impl")
        assert code == 0, err
    assert run("set", "--lang", "en")[0] == 0
    assert run("set", "t1", "--max-cost", "7", "--tag", "mine")[0] == 0
    view = json.loads(run("set", "t1", "--json")[1])["settings"]
    assert view["max_cost_usd"] == 7 and view["tags"] == ["mine"]


def test_add_canonical_io_show_and_report(run, engine):
    engine.declare_task("t1", title="Task")
    prompt = "# Check summary\n\nRead the release notes."
    inputs = {"fields": [{"name": "goal", "type": "text"}], "values": {"goal": "Check spelling"}}
    outputs = {"fields": [{"name": "title", "type": "text", "required": True}]}
    code, _, err = run("bb", "add", "t1", "--input-prompt", "-", "--role", "explorer",
                       "--input-form", json.dumps(inputs), "--output-form", json.dumps(outputs), stdin=prompt)
    assert code == 0, err
    item = _last(engine, "ITEM")
    assert item["key"] == "check-summary" and item["input_prompt"] == prompt
    assert not set(item) & {"title", "goal", "constraints", "form"}
    code, _, err = run("bb", "report", "--summary", "Reviewed.", "--field", "title=Launch", item="check-summary")
    assert code == 0, err
    code, out, err = run("bb", "show", "t1/check-summary")
    assert code == 0, err
    assert out.index("Input Prompt:") < out.index("Input Form:") < out.index("Output Form:")
    assert "Check spelling" in out and "Launch" in out
    code, out, err = run("bb", "show", "t1/check-summary", "--json")
    assert code == 0, err
    view = json.loads(out)
    assert view["headline"] == "Check summary" and view["input_prompt"] == prompt
    assert view["input_form"]["values"] == {"goal": "Check spelling"}
    assert view["output_form"]["values"] == {"title": "Launch"}
    assert view["output"]["title"] == "Reviewed." and not view["output"]["declined"]


def test_add_new_uses_prompt_headline_without_changing_task_schema(run, engine):
    code, _, err = run("bb", "add", "--new", "--input-prompt", "x" * 4001, "--role", "explorer")
    assert code == 2 and "4000" in err
    assert engine.get_blackboard_state()["tasks"] == {}
    prompt = "## Check spelling\n\nRead all docs."
    code, _, err = run("bb", "add", "--new", "--input-prompt", prompt, "--role", "explorer", "--no-worktree")
    assert code == 0, err
    assert _last(engine, "TASK_CREATED")["title"] == "Check spelling"
    assert _last(engine, "ITEM")["input_prompt"] == prompt


def test_add_rejects_mixed_instructions_and_malformed_sections(run, engine):
    engine.declare_task("t1", title="Task")
    for args, hint in [(["--goal", "legacy"], "--goal"), (["--input-form", "1"], "JSON object"),
                       (["--output-form", "{"], "not valid JSON")]:
        code, _, err = run("bb", "add", "t1", "--input-prompt", "A", "--role", "explorer", *args)
        assert code == 2 and hint in err
    assert not items_of(_entries(engine))


def test_director_and_child_json_accept_canonical_inputs(run, engine):
    _items_task(engine)
    items = [{"key": "inspect", "role": "explorer", "input_prompt": "Inspect", "input_form": {"values": {"lang": "en"}}}]
    code, _, err = run("bb", "report", "--summary", "Inspect it.", "--items", json.dumps(items), item=PLANNER_KEY)
    assert code == 0, err
    child = {"key": "inspect/confirm", "role": "human", "input_prompt": "Confirm?",
             "output_form": {"fields": [{"name": "approved", "type": "boolean"}]}}
    code, _, err = run("bb", "yield", "--items", json.dumps([child]), item="inspect")
    assert code == 0, err
    assert _last(engine, "ITEM")["output_form"]["fields"][0]["name"] == "approved"


def test_refs_run_context_counts_only_cli_reads(run, engine, monkeypatch):
    _items_task(engine, Item("a", "Read", "explorer"))
    root = engine.refs_dir("t1")
    root.mkdir(exist_ok=True)
    (root / "plan.md").write_text("计划\n")
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    monkeypatch.delenv("BLAST_RUN_ID", raising=False)
    sid = engine.claim_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60, item="a",
                           validate=lambda t: True)["id"]
    before = engine.board_file("t1").read_bytes()
    assert run("bb", "refs", "plan.md")[0] == 0  # manual
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    assert run("bb", "refs", item="a")[0] == 0
    assert run("bb", "refs", "--json", item="a")[0] == 0
    assert run("bb", "refs", "plan.md", item="a")[:2] == (0, "计划\n")
    assert run("bb", "ref", "refs/t1/plan.md", "--json", item="a")[0] == 0
    assert run("bb", "refs", "missing", item="a")[0] == 2
    assert run("bb", "ref", "t1", item="a")[0] == 0
    assert engine.board_file("t1").read_bytes() == before
    fid = engine.finish_run("t1", sid, "timeout", data={"seconds": 60})
    assert engine.resolve_ref(fid)["record"]["data"] == {
        "seconds": 60, "context": {"refs_listed": 2, "refs_read": [
            {"path": "refs/t1/plan.md", "reads": 2, "chars": 3, "shas": [fingerprint("计划\n")]}]}}
    retry = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60, item="a")["id"]
    assert run("bb", "refs", "plan.md", item="a")[0] == 0  # stale run
    monkeypatch.setenv("BLAST_RUN_ID", retry)
    assert run("bb", "refs", item="a")[0] == 0
    end = engine.finish_run("t1", retry, "ok")
    assert engine.resolve_ref(end)["record"]["data"]["context"] == {"refs_listed": 1, "refs_read": []}
    assert not list(root.parent.glob(".context-*"))


def test_audit_and_show_report_run_health(run, engine, monkeypatch):
    _items_task(engine, Item("a", "Read", "explorer"))
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60, item="a")["id"]
    engine.finish_run("t1", sid, "ok", cost_usd=0.5, data={"last_ctx_tokens": 10**6})
    monkeypatch.delenv("BLAST_TASK", raising=False)
    monkeypatch.delenv("BLAST_RUN_ID", raising=False)
    code, out, _ = run("bb", "audit", "t1")
    assert code == 0 and "$0.50 over 1 finished runs" in out and "session_snowball x1" in out
    assert "first_call_in in 1 of 1 runs" in out
    code, out, _ = run("bb", "audit", "t1", "--json")
    assert json.loads(out)["attribution"]["first"] == {"runs": 1, "cost_usd": 0.5}
    assert "warnings: session_snowball x1" in run("bb", "show", "t1")[1]
    assert json.loads(run("bb", "show", "t1", "--json")[1])["items"]["warnings"] == {"session_snowball": 1}


def test_refs_run_context_tolerates_damaged_log(run, engine, monkeypatch):
    _declare(run)
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60)["id"]
    journal = engine.task_dir("t1") / f".context-{sid}.jsonl"
    journal.write_bytes(b'broken\n')
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    assert run("bb", "refs", "--json")[:2] == (0, "[]\n")
    end = engine.finish_run("t1", sid, "abandoned")
    assert engine.resolve_ref(end)["record"]["data"]["context"] == {
        "refs_listed": 1, "refs_read": [], "incomplete": True}
    assert not journal.exists()


def test_refs_unavailable_journal_does_not_break_reads_or_finish(run, engine, monkeypatch):
    _declare(run)
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0}, timeout=60)["id"]
    journal = engine.task_dir("t1") / f".context-{sid}.jsonl"
    journal.unlink()
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    assert run("bb", "refs", "--json")[:2] == (0, "[]\n")
    assert not journal.exists()
    end = engine.finish_run("t1", sid, "error", data={"returncode": 7})
    assert engine.resolve_ref(end)["record"]["data"] == {"returncode": 7}


@pytest.mark.parametrize("comment", [False, True])
def test_scheduled_sandbox_policy(run, engine, monkeypatch, comment):
    from blast.policy import PermissionSnapshot

    _items_task(engine, Item("a", "Read", "explorer"))
    engine.declare_task(None, title="Another task", goal="unrelated")
    monkeypatch.setenv("BLAST_PROJECT", engine.project_id)
    role = engine.fleet().roles["explorer"]
    policy = run_policy(role, mode="comment" if comment else "normal").snapshot()
    sid = engine.start_run("t1", "explorer", lambda *_: {"pid": 0, "sandbox_policy": policy},
                           timeout=60, item="a")["id"]
    monkeypatch.setenv("BLAST_TASK", "t1")
    monkeypatch.setenv("BLAST_RUN_ID", sid)
    before = engine.board_file("t1").read_bytes()
    assert run("bb", "refs", item="a")[0] == 0
    code, _, err = run("bb", "report", "t2", "--summary", "Wrong task", item="a")
    assert code == 3 and "run's task" in err
    for cmd in (("bb", "commit"), ("bb", "merge"), ("bb", "test", "run", "--cmd", "refs"),
                ("bb", "checkpoint", "--summary", "unexpected"), ("mem", "retire", "e_unknown")):
        code, _, err = run(*cmd, item="a")
        assert code == 3 and "sandbox policy" in err, err
    assert engine.board_file("t1").read_bytes() == before
    # bb ref is a read, but --attach writes: it stays in the run's task and is no comment turn's
    source = engine.board_file("t1").parent / "shot.png"
    source.write_bytes(b"png")
    code, _, err = run("bb", "ref", "--attach", str(source), "--task", "t2", item="a")
    assert code == 3 and "run's task" in err, err
    monkeypatch.setenv("BLAST_TURN", "comment")
    code, _, err = run("bb", "ref", "--attach", str(source), "--task", "t1", item="a")
    assert code == 3 and "comment turn" in err, err
    monkeypatch.delenv("BLAST_TURN")
    assert not (engine.refs_dir("t2") / "shot.png").exists() and not (engine.refs_dir("t1") / "shot.png").exists()
    with monkeypatch.context() as sandboxed:
        sandboxed.setenv("BLAST_GATEWAY_SOCKET", "/nonexistent")
        sandboxed.setenv("BLAST_ITEM", "a")
        code, _, err = run("bb", "ref", "--attach", str(source), item="a")
        assert code == 3 and "sandboxed run" in err, err
    code, _, err = run("bb", "report", "--summary", "Done.", "--field", "findings=done", item="a")
    if comment:
        assert code == 3 and "sandbox policy" in err
        assert engine.board_file("t1").read_bytes() == before
    else:
        assert code == 0, err
    engine.finish_run("t1", sid, "ok")
    assert run("bb", "commit", item="a")[0] == 3


def test_bb_ref_takes_a_ref_or_attach_not_both(run, engine, tmp_path, capsys):
    _items_task(engine, Item("a", "Read", "explorer"))
    engine.refs_dir("t1").mkdir(exist_ok=True)
    (engine.refs_dir("t1") / "note.md").write_text("note")
    source = tmp_path / "shot.png"
    source.write_bytes(b"png")
    before = sorted(engine.refs_dir("t1").iterdir())
    for argv in (["refs/t1/note.md", "--attach", str(source)], ["--attach", str(source), "refs/t1/note.md"]):
        with pytest.raises(SystemExit) as exc:
            run("bb", "ref", *argv, "--task", "t1")
        assert exc.value.code != 0, argv
        assert "not allowed with" in capsys.readouterr().err, argv
        assert sorted(engine.refs_dir("t1").iterdir()) == before, argv


def test_bb_diff_boundaries_scoped_reports_and_recorded_file_previews(run, engine):
    _items_task(engine, Item("build", "Build", "explorer"), Item("other", "Other", "explorer"))
    start = _entries(engine)[-1]["id"]
    engine.report_item("t1", "other", "Different branch", roles=ROLES, form={"findings": "OK"})
    root = engine.refs_dir("t1")
    root.mkdir(exist_ok=True)
    (root / "log.md").write_text("current log")
    report = engine.report_item("t1", "build", "Review results", roles=ROLES,
                                form={"findings": "---\ntitle: previous evidence\ndescription: earlier run\n---\n\n" + "previous evidence " * 50},
                                refs=[{"type": "file", "value": "refs/t1/log.md"}])
    end = engine.reply_task("t1", "Recheck the cache", item="build")
    engine.reply_task("t1", "Later reply", item="build")
    spec = f"{start}..{end}"
    code, out, err = run("bb", "diff", spec, "--scope", "build", "--json")
    assert code == 0, err
    data = json.loads(out)
    assert [r["id"] for r in data["messages"]] == [report, end]
    recorded, live = data["messages"][0]["refs"]
    assert recorded["source"] == "record" and "previous evidence" in recorded["summary"]
    assert live["source"] == "current" and live["summary"] == "current log"
    (root / Path(recorded["path"]).name).write_text("overwritten")
    text = run("bb", "diff", spec)[1]
    assert "previous evidence" in text and "overwritten" not in text
    assert "Different branch" in text and "Recheck the cache" in text and "Later reply" not in text
    assert json.loads(run("bb", "diff", f"{end}..{end}", "--json")[1])["messages"] == []
    for invalid in ("t1.1..t2.1", "t1.1..t1.999", "t1#1..t1.2", f"{end}..{start}"):
        assert run("bb", "diff", invalid)[0] == 2
    assert run("bb", "diff", spec, "--scope", "missing")[0] == 2


# -- Phase 3a: blast bb report --flow JSON|FILE|- (docs/design/declarative-flows.md §3.1) ---------------
# The director's REPORT carries a declarative flow, written through the engine's internal flow path. Each
# case runs the CLI on a fresh board and reads the folded state; none may write when a rule is broken.

from blast.core.items import folded  # noqa: E402

CHAIN_FLOW = {"type": "seq", "steps": [
    {"type": "step", "key": "A", "role": "explorer", "input_prompt": "Measure A."},
    {"type": "step", "key": "B", "role": "implementer", "input_prompt": "Use A."}]}
REVIEWED_FLOW = {"type": "seq", "steps": [
    {"type": "step", "key": "A", "role": "explorer", "input_prompt": "Measure A."},
    {"type": "review", "work": {"type": "step", "key": "B", "role": "implementer", "input_prompt": "Use A."}}]}


def _flow_view(st):
    """{item key: (state, review_state)} of the folded task: what the engine advanced to."""
    return {k: (item_state(st, k), v.get("review_state")) for k, v in folded(st).items()}


def _start_run(engine, tid, key):
    """The live run of item ``key``: an agent reports while its run is open, as the scheduler runs it."""
    return engine.start_run(tid, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": "s"},
                            timeout=60, item=key)["id"]


def _finish_run(engine, tid, key, run_id, *, diff=True):
    """The run ends and the harness records what it changed (its diff) on the run."""
    data = None
    if diff:
        name = key.replace("/", "_") + ".diff"
        path = engine.refs_dir(tid)
        path.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("diff\n", encoding="utf-8")
        data = {"git": {"diff_ref": f"refs/{tid}/{name}", "files": [{"path": "b.py"}], "added": 1, "deleted": 0}}
    engine.finish_run(tid, run_id, "ok", data=data)


@pytest.mark.parametrize("source", ["json", "file", "stdin"])
def test_report_flow_takes_inline_json_a_file_or_stdin(run, engine, tmp_path, source):
    _items_task(engine)
    spec = json.dumps(CHAIN_FLOW)
    if source == "json":
        code, out, err = run("bb", "report", "--summary", "Plan.", "--flow", spec, item=PLANNER_KEY)
    elif source == "file":
        f = tmp_path / "flow.json"
        f.write_text(spec)
        code, out, err = run("bb", "report", "--summary", "Plan.", "--flow", str(f), item=PLANNER_KEY)
    else:
        code, out, err = run("bb", "report", "--summary", "Plan.", "--flow", "-", stdin=spec, item=PLANNER_KEY)
    assert code == 0, err
    flows = [e for e in _entries(engine) if e.get("action") == "FLOW"]
    assert len(flows) == 1, source
    assert _state(engine, "A") == "ready" and _state(engine, "B") == "staged", source
    assert _state(engine, PLANNER_KEY) == "done", source


@pytest.mark.parametrize("args, message", [
    (["--flow", '{"type": "seq", "steps": ['], "--flow is not valid JSON"),
    (["--flow", "nope.json"], "--flow: no such file"),
])
def test_report_flow_bad_source_is_refused_and_writes_nothing(run, engine, args, message):
    _items_task(engine)
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", *args, item=PLANNER_KEY)
    assert code == 2 and message in err, err
    assert engine.board_file("t1").read_bytes() == before
    assert not engine.refs_dir("t1").exists() or not any(engine.refs_dir("t1").glob("*"))


@pytest.mark.parametrize("extra", [
    ["--items", '[{"key": "x", "title": "X", "role": "explorer"}]'],
    ["--close", "resolved"],
])
def test_report_flow_is_exclusive_with_items_and_close(run, engine, extra):
    _items_task(engine)
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", "--flow", json.dumps(CHAIN_FLOW), *extra,
                       item=PLANNER_KEY)
    assert code in (2, 3) and "combined" in err, err  # a usage error, or the engine's refusal
    assert engine.board_file("t1").read_bytes() == before


def test_report_flow_combines_with_retry_and_drop(run, engine):
    _items_task(engine, Item("old", "Old", "explorer"), Item("spare", "Spare", "explorer"))
    engine.block_item("t1", "old", "flaky run")
    code, out, err = run("bb", "report", "--summary", "Replan.", "--flow", json.dumps(CHAIN_FLOW),
                         "--retry", "old", "--drop", "spare", item=PLANNER_KEY)
    assert code == 0, err
    assert "retried: old" in out and "dropped: spare" in out
    assert _state(engine, "old") == "ready" and _state(engine, "spare") == "dropped"
    assert _state(engine, "A") == "ready" and _state(engine, "B") == "staged"


def test_report_flow_from_a_worker_exits_3_and_writes_nothing(run, engine):
    _items_task(engine, Item("a", "A", "explorer"))
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Done.", "--flow", json.dumps(CHAIN_FLOW), item="a")
    assert code == 3 and "director" in err and "nothing was written" in err, err
    assert engine.board_file("t1").read_bytes() == before
    assert _state(engine, "a") == "ready"


@pytest.mark.parametrize("flow, label", [
    ({"type": "seq", "steps": [{"type": "step", "key": "A", "role": "wizard", "input_prompt": "x"}]}, "unknown role"),
    ({"type": "seq", "steps": [{"type": "step", "key": "old", "role": "explorer", "input_prompt": "x"}]}, "key clash"),
    ({"type": "review", "key": "g", "work": {"type": "step", "key": "A", "role": "explorer", "input_prompt": "x"},
      "on_fail": "human"}, "on_fail human"),
])
def test_refused_report_flow_writes_nothing(run, engine, flow, label):
    _items_task(engine, Item("old", "Old", "explorer"))
    before = engine.board_file("t1").read_bytes()
    code, _, err = run("bb", "report", "--summary", "Plan.", "--flow", json.dumps(flow), item=PLANNER_KEY)
    assert code == 3 and "nothing was written" in err, (label, err)
    assert engine.board_file("t1").read_bytes() == before, label
    assert _state(engine, PLANNER_KEY) == "ready", label


def test_report_flow_end_to_end_matches_the_internal_entry(run, engine, tmp_path):
    """seq(A, review(B)) sent through the CLI advances to the review, releases it on a pass, and ends in the
    same states as the same flow sent through the engine's internal entry."""
    _items_task(engine)
    code, _, err = run("bb", "report", "--summary", "Plan.", "--flow", json.dumps(REVIEWED_FLOW), item=PLANNER_KEY)
    assert code == 0, err
    assert _state(engine, "A") == "ready" and _state(engine, "B") == "staged"

    run_a = _start_run(engine, "t1", "A")
    code, _, err = run("bb", "report", "--summary", "A done.", "--field", "findings=A done.", item="A")
    assert code == 0, err
    _finish_run(engine, "t1", "A", run_a)
    assert _state(engine, "B") == "ready"

    run_b = _start_run(engine, "t1", "B")
    code, _, err = run("bb", "report", "--summary", "B done.", "--field", "tests=B done.", item="B")
    assert code == 0, err
    _finish_run(engine, "t1", "B", run_b)
    assert _state(engine, "B/review") == "ready"

    run_r = _start_run(engine, "t1", "B/review")
    code, _, err = run("bb", "report", "--summary", "Pass.", "--field", "verdict=pass",
                       "--field", "findings=None.", item="B/review")
    assert code == 0, err
    _finish_run(engine, "t1", "B/review", run_r, diff=False)
    via_cli = _flow_view(engine.get_blackboard_state("t1"))
    assert via_cli["B/review"][0] == "done"

    internal = bound_engine(str(tmp_path / "internal"), embedder=FakeEmbedder())
    _items_task(internal)
    internal.report_item("t1", PLANNER_KEY, "Plan.", roles=ROLES, author="claude-planner",
                         flow=REVIEWED_FLOW)
    run_a = _start_run(internal, "t1", "A")
    internal.report_item("t1", "A", "A done.", roles=ROLES, author="agent", form={"findings": "A done."},
                         agent_run={"item": "A"})
    _finish_run(internal, "t1", "A", run_a)
    run_b = _start_run(internal, "t1", "B")
    internal.report_item("t1", "B", "B done.", roles=ROLES, author="agent", form={"tests": "B done."},
                         agent_run={"item": "B"})
    _finish_run(internal, "t1", "B", run_b)
    run_r = _start_run(internal, "t1", "B/review")
    internal.report_item("t1", "B/review", "Pass.", roles=ROLES, author="agent",
                         form={"verdict": "pass", "findings": "None."}, agent_run={"item": "B/review"})
    _finish_run(internal, "t1", "B/review", run_r, diff=False)
    assert via_cli == _flow_view(internal.get_blackboard_state("t1"))
