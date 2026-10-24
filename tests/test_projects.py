"""Projects: one blackboard per project, shared long-term memory."""
import json

import pytest

from blast import BlastEngine
from blast.cli import main
from blast.projects import (
    NoProjectError,
    ProjectError,
    ProjectExistsError,
    UnknownProjectError,
    add_root,
    init_project,
    list_projects,
    migrate_legacy,
    project_for_path,
    resolve_project,
)
from fakes import FakeEmbedder


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("BLAST_PROJECT", "BLAST_HOME", "BLAST_TOPIC", "BLAST_AUTHOR", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


def eng(home, pid=None):
    return BlastEngine(str(home), embedder=FakeEmbedder(), project=pid)


def _turn(e, tid, title="T"):
    e.declare_topic(tid, title=title)
    e.record_turn(tid, "PROPOSE", "idea")
    e.decide_turn(tid, "STOP", "done")


# ---------------------------------------------------------------- registry & resolution

def test_init_validates_ids_and_root_ownership(home, tmp_path):
    for bad in ("", "Blast", "-x", "a/b", "x" * 65, ".."):
        with pytest.raises(ProjectError):
            init_project(home, bad)
    init_project(home, "a", roots=[tmp_path / "repo"])
    with pytest.raises(ProjectExistsError):
        init_project(home, "a")
    with pytest.raises(ProjectExistsError, match="already belongs to project 'a'"):
        init_project(home, "b", roots=[tmp_path / "repo"])
    p = init_project(home, "b", roots=[tmp_path / "repo" / "sub"])  # nested roots are fine
    assert (p.dir / "blackboard.jsonl").exists() and (p.dir / "tasks.jsonl").exists() and p.refs_dir.is_dir()
    assert [x.id for x in list_projects(home)] == ["a", "b"]


def test_deepest_root_wins(home, tmp_path):
    repo = tmp_path / "repo"
    (repo / "sub" / "deep").mkdir(parents=True)
    init_project(home, "outer", roots=[repo])
    init_project(home, "inner", roots=[repo / "sub"])
    assert project_for_path(home, repo).id == "outer"
    assert project_for_path(home, repo / "sub" / "deep").id == "inner"
    assert project_for_path(home, tmp_path) is None
    assert project_for_path(home, tmp_path / "repo2") is None  # prefix of a name is not a parent


def test_resolution_order_flag_env_cwd(home, tmp_path):
    init_project(home, "a", roots=[tmp_path / "ra"])
    init_project(home, "b", roots=[tmp_path / "rb"])
    assert resolve_project(home, cwd=tmp_path / "ra", env={})[0].id == "a"
    assert resolve_project(home, cwd=tmp_path / "ra", env={"BLAST_PROJECT": "b"}) == (
        resolve_project(home, explicit="b", env={})[0], "$BLAST_PROJECT")
    assert resolve_project(home, explicit="a", cwd=tmp_path / "rb", env={"BLAST_PROJECT": "b"})[1] == "--project"
    with pytest.raises(UnknownProjectError):
        resolve_project(home, explicit="zzz", env={})
    with pytest.raises(NoProjectError, match="blast project init"):
        resolve_project(home, cwd=tmp_path, env={})


def test_unbound_engine_serves_ltm_but_refuses_board_and_tasks(home):
    e = eng(home)
    assert e.project is None
    eid = e.push_event("shared fact")
    assert e.resolve_ref(eid)["record"]["summary"] == "shared fact"
    assert e.resolve_ref("MEMORY.md")["type"] == "file"
    with pytest.raises(NoProjectError):
        e.resolve_ref("events.jsonl")  # relative file refs require a bound project
    with pytest.raises(NoProjectError):
        e.declare_topic("t_1", title="x")
    with pytest.raises(NoProjectError):
        e.register_task("k", "x")
    assert not (home / "blackboard.jsonl").exists()  # nothing at the home root any more


def test_engine_reads_blast_project_env(home, monkeypatch):
    init_project(home, "a")
    monkeypatch.setenv("BLAST_PROJECT", "a")
    assert eng(home).project_id == "a"
    assert BlastEngine(str(home), project="").project is None  # "" = explicitly unbound


# ---------------------------------------------------------------- isolation

def test_boards_tasks_and_refs_are_isolated(home):
    init_project(home, "a")
    init_project(home, "b")
    a, b = eng(home, "a"), eng(home, "b")
    a.declare_topic("t_same", title="in a")
    b.declare_topic("t_same", title="in b")  # same id, different board: no TopicExistsError
    assert a.get_blackboard_state("t_same")["title"] == "in a"
    assert b.get_blackboard_state("t_same")["title"] == "in b"

    a.register_task("k1", "work")
    assert b.claim_task("w") is None
    assert a.claim_task("w")["task_id"] == "k1"

    (a.refs_dir / "x.md").write_text("only in a")
    assert a.resolve_ref("refs/x.md")["content"] == "only in a"
    assert b.resolve_ref("refs/x.md") is None
    with pytest.raises(ValueError, match="path traversal"):
        b.resolve_ref("../a/refs/x.md")


def test_cross_project_refs(home):
    init_project(home, "a")
    init_project(home, "b")
    a, b = eng(home, "a"), eng(home, "b")
    eid = a.declare_topic("t_1", title="x")
    (a.refs_dir / "n.md").write_text("note")
    assert b.resolve_ref(eid) is None
    res = b.resolve_ref(f"a:{eid}")
    assert res["type"] == "blackboard_entry" and res["project"] == "a" and res["record"]["entry_id"] == eid
    assert b.resolve_ref("a:refs/n.md")["content"] == "note"
    assert b.resolve_ref(f"b:a:{eid}") is None  # chained project prefixes are rejected
    assert b.resolve_ref("nope:b_123") is None
    assert b.resolve_ref("MEMORY.md")["type"] == "file"  # shared view, from any project
    assert "project" not in b.resolve_ref("a:MEMORY.md")


def test_learnings_are_scoped_to_the_project_and_do_not_collide(home):
    init_project(home, "a", repo="ra")
    init_project(home, "b", repo="rb")
    a, b = eng(home, "a"), eng(home, "b")
    for e, text in ((a, "a learned this"), (b, "b learned that")):
        _turn(e, "t_same")  # same topic id in both projects
        e.resolve_topic("t_same", "done", learnings=[{"summary": text}])
    la = a.get_blackboard_state("t_same")["learning_ids"]
    lb = b.get_blackboard_state("t_same")["learning_ids"]
    assert la != lb  # before projects were seeded in, b's learning id equalled a's and was dropped
    ra, rb = a.resolve_ref(la[0])["record"], a.resolve_ref(lb[0])["record"]
    assert (ra["summary"], ra["repo"], ra["project_id"]) == ("a learned this", "ra", "a")
    assert (rb["summary"], rb["repo"], rb["project_id"]) == ("b learned that", "rb", "b")


def test_explicit_learning_scope_wins(home):
    init_project(home, "a", repo="ra")
    a = eng(home, "a")
    _turn(a, "t_1")
    a.resolve_topic("t_1", "done", learnings=[{"summary": "elsewhere", "repo": "other"}])
    rec = a.resolve_ref(a.get_blackboard_state("t_1")["learning_ids"][0])["record"]
    assert rec["repo"] == "other"


def test_task_learnings_scoped_too(home):
    init_project(home, "a", repo="ra")
    a = eng(home, "a")
    a.register_task("k", "x")
    a.claim_task("w")
    assert a.complete_task("k", "w", {}, learnings=[{"summary": "task fact"}])
    done = [json.loads(l) for l in open(a.tasks_file) if '"COMPLETED"' in l][-1]
    lid = done["learning_ids"][0]
    assert a.resolve_ref(lid)["record"]["repo"] == "ra"


# ---------------------------------------------------------------- migration

def _legacy_home(home):
    board = [
        {"entry_id": "b_aaaa0001", "topic": "t_old", "action": "DECLARE_TOPIC", "title": "Old",
         "budget_max_turns": 3, "status": "EXPLORING", "refs": ["refs/b_aaaa0001.md"]},
    ]
    (home / "blackboard.jsonl").write_text("".join(json.dumps(r) + "\n" for r in board))
    (home / "tasks.jsonl").write_text(json.dumps({"task_id": "k", "status": "PENDING", "dependencies": [],
                                                  "lease_until": 0, "assigned_to": None}) + "\n")
    (home / "refs").mkdir()
    (home / "refs" / "b_aaaa0001.md").write_text("legacy note")
    (home / "events.jsonl").write_text("")
    return (home / "blackboard.jsonl").read_bytes()


def test_migrate_moves_files_byte_for_byte(home, tmp_path):
    board_bytes = _legacy_home(home)
    with pytest.raises(NoProjectError, match="blast project migrate"):
        resolve_project(home, cwd=tmp_path, env={})
    res = migrate_legacy(home, "old", roots=[tmp_path / "repo"])
    assert sorted(res["moved"]) == ["blackboard.jsonl", "refs/b_aaaa0001.md", "tasks.jsonl"]
    assert not (home / "blackboard.jsonl").exists() and not (home / "tasks.jsonl").exists()
    assert not (home / "refs").exists()
    e = eng(home, "old")
    assert e.blackboard_file.read_bytes() == board_bytes
    assert e.resolve_ref("refs/b_aaaa0001.md")["content"] == "legacy note"  # refs moved with the board
    assert e.get_blackboard_state("t_old")["title"] == "Old"
    assert e.claim_task("w")["task_id"] == "k"
    assert project_for_path(home, tmp_path / "repo").id == "old"


def test_migrate_refuses_to_merge_into_a_busy_project(home, tmp_path):
    _legacy_home(home)
    init_project(home, "busy")
    eng(home, "busy").declare_topic("t_x", title="x")
    with pytest.raises(ProjectExistsError, match="already has data"):
        migrate_legacy(home, "busy", roots=[tmp_path / "repo"])
    assert (home / "blackboard.jsonl").exists()  # nothing moved
    assert project_for_path(home, tmp_path / "repo") is None  # failed migration did not mutate busy's roots
    with pytest.raises(ProjectError, match="nothing to migrate"):
        migrate_legacy(eng(home, "busy").root.parent / "empty_home_does_not_exist", "x")


def test_add_root(home, tmp_path):
    init_project(home, "a")
    init_project(home, "b", roots=[tmp_path / "rb"])
    add_root(home, "a", tmp_path / "ra")
    add_root(home, "a", tmp_path / "ra")  # idempotent
    assert project_for_path(home, tmp_path / "ra").roots == [str((tmp_path / "ra").resolve())]
    with pytest.raises(ProjectExistsError):
        add_root(home, "a", tmp_path / "rb")


# ---------------------------------------------------------------- CLI

@pytest.fixture
def cli(home, capsys, monkeypatch):
    import blast.core
    monkeypatch.setattr(blast.core, "default_embedder", FakeEmbedder)  # engines the CLI builds

    def run(*argv, stdin=None, cwd=None):
        if cwd is not None:
            monkeypatch.chdir(cwd)
        if stdin is not None:
            import io
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(["--home", str(home), *argv])
        out = capsys.readouterr()
        return code, out.out, out.err
    return run


def test_cli_refuses_bb_outside_a_project(cli, tmp_path):
    code, _, err = cli("bb", "ls", cwd=tmp_path)
    assert code == 2 and "no blast project" in err and "blast project init" in err


def test_cli_project_lifecycle(cli, home, tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / ".git").mkdir()
    code, out, _ = cli("project", "init", "demo", cwd=repo / "pkg")
    assert code == 0 and "project demo registered" in out
    code, out, _ = cli("project", "show", "--json", cwd=repo / "pkg")
    shown = json.loads(out)
    assert shown["resolved_by"] == "cwd" and shown["project"]["roots"] == [str(repo.resolve())]
    assert shown["project"]["repo"] == "repo"  # defaults to the root's dir name

    code, out, _ = cli("bb", "declare", "Cache policy", "--json", cwd=repo / "pkg")
    tid = json.loads(out)["topic"]
    assert code == 0 and tid in eng(home, "demo").get_blackboard_state()["topics"]

    code, out, _ = cli("project", "ls", cwd=repo)
    assert code == 0 and out.startswith("* demo") and "1 open" in out

    # from elsewhere: --project before or after the subcommand
    code, out, _ = cli("--project", "demo", "bb", "ls", cwd=tmp_path)
    assert code == 0 and tid in out
    code, out, _ = cli("bb", "show", tid, "--project", "demo", cwd=tmp_path)
    assert code == 0 and "Cache policy" in out
    code, _, err = cli("bb", "ls", "--project", "nope", cwd=repo)
    assert code == 2 and "unknown project 'nope'" in err


def test_cli_mem_query_defaults_to_project_scope(cli, home, tmp_path):
    init_project(home, "a", roots=[tmp_path / "ra"], repo="ra")
    (tmp_path / "ra").mkdir()
    e = eng(home)
    e.push_event("cache eviction policy for ra", repo="ra")
    e.push_event("cache eviction policy for rb", repo="rb")
    _, out, _ = cli("mem", "query", "cache eviction policy", cwd=tmp_path / "ra")
    assert "for ra" in out and "for rb" not in out
    _, out, _ = cli("mem", "query", "cache eviction policy", "--scope", "all", cwd=tmp_path / "ra")
    assert "for ra" in out and "for rb" in out
    _, out, _ = cli("mem", "query", "cache eviction policy", cwd=tmp_path)  # no project: everything
    assert "for rb" in out


def test_cli_migrate(cli, home, tmp_path):
    _legacy_home(home)
    (tmp_path / "repo").mkdir()
    code, out, _ = cli("project", "ls", cwd=tmp_path)
    assert "pre-project board" in out
    code, out, _ = cli("project", "migrate", "old", "--root", str(tmp_path / "repo"))
    assert code == 0 and "moved 3 item(s)" in out
    code, out, _ = cli("bb", "ls", "--all", cwd=tmp_path / "repo")
    assert code == 0 and "t_old" in out


def test_cli_project_init_resolves_dot_root(cli, home, tmp_path):
    repo = tmp_path / "my-repo"
    repo.mkdir()
    code, _, _ = cli("project", "init", "demo", "--root", ".", cwd=repo)
    assert code == 0
    assert project_for_path(home, repo).repo == "my-repo"


def test_session_start_lists_only_this_projects_topics(cli, home, tmp_path, monkeypatch):
    for pid in ("a", "b"):
        init_project(home, pid, roots=[tmp_path / pid])
        (tmp_path / pid).mkdir()
        eng(home, pid).declare_topic(f"t_{pid}", title=f"topic {pid}")
    _, out, _ = cli("hook", "session-start", stdin=json.dumps({"cwd": str(tmp_path / "a")}))
    assert "blast project a" in out and "t_a" in out and "t_b" not in out
    monkeypatch.setenv("BLAST_PROJECT", "stale-deleted-project")
    _, out, _ = cli("hook", "session-start", stdin=json.dumps({"cwd": str(tmp_path / "a")}))
    assert "blast project a" in out and "t_a" in out  # falls back to cwd when $BLAST_PROJECT is unknown
    monkeypatch.delenv("BLAST_PROJECT")
    _, out, _ = cli("hook", "session-start", stdin=json.dumps({"cwd": str(tmp_path)}))
    assert out == ""  # no project here: stay silent


def test_session_start_points_at_migration_for_a_legacy_home(cli, home, tmp_path):
    _legacy_home(home)
    _, out, _ = cli("hook", "session-start", stdin=json.dumps({"cwd": str(tmp_path)}))
    assert "blast project migrate" in out


def test_copilot_session_start_uses_session_cwd_and_json(cli, home, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    init_project(home, "copilot", roots=[repo])
    eng(home, "copilot").declare_topic("t_copilot", title="Copilot topic")
    _, out, err = cli("hook", "copilot-session-start", stdin=json.dumps({"cwd": str(repo)}), cwd=tmp_path)
    assert not err
    assert "t_copilot" in json.loads(out)["additionalContext"]
    _, out, _ = cli("hook", "copilot-session-start", stdin=json.dumps({"cwd": str(tmp_path)}))
    assert out == ""


def test_stop_hook_checks_every_project(cli, home, tmp_path):
    init_project(home, "a", roots=[tmp_path / "a"])
    init_project(home, "b")
    b = eng(home, "b")
    b.declare_topic("t_b", title="x")
    pending = b.record_turn("t_b", "PROPOSE", "idea")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(f"recorded {pending}  T1 PROPOSE\n")
    (tmp_path / "a").mkdir()
    _, out, _ = cli("hook", "stop", stdin=json.dumps({"transcript_path": str(transcript),
                                                       "cwd": str(tmp_path / "a")}))
    reason = json.loads(out)["reason"]
    assert "b:t_b" in reason and "--project b" in reason


def test_multi_repo_workdir_ltm_scope(cli, home, tmp_path):
    workdir = tmp_path / "work" / "auth-v2"
    workdir.mkdir(parents=True)
    code, _, _ = cli("project", "init", "auth-v2", "--repo", "api-gateway", "--repo", "user-svc", cwd=workdir)
    assert code == 0
    code, out, _ = cli("project", "add-repo", "auth-v2", "billing-svc", cwd=workdir)
    assert code == 0 and "api-gateway, user-svc, billing-svc" in out
    p = project_for_path(home, workdir)
    assert p.repo == "api-gateway" and p.repos == ["api-gateway", "user-svc", "billing-svc"]

    e = eng(home)
    e.push_event("auth token policy in api-gateway", repo="api-gateway")
    e.push_event("auth token policy in user-svc", repo="user-svc")
    e.push_event("auth token policy in billing-svc", repo="billing-svc")
    e.push_event("auth token policy in frontend-web", repo="frontend-web")

    _, out, _ = cli("mem", "query", "auth token policy", cwd=workdir)
    assert "api-gateway" in out and "user-svc" in out and "billing-svc" in out
    assert "frontend-web" not in out

    _, out, _ = cli("mem", "query", "auth token policy", "--repo", "user-svc", cwd=workdir)
    assert "user-svc" in out and "api-gateway" not in out

    eng(home, "auth-v2").declare_topic("t_auth", title="Auth", target="auth token policy")
    _, out, _ = cli("bb", "show", "t_auth", "--ltm", cwd=workdir)
    assert "in api-gateway" in out and "in user-svc" in out and "in billing-svc" in out
    assert "in frontend-web" not in out


def test_setup_claude_pins_project_and_warns_when_unregistered(home, tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert main(["setup", "claude", "--dir", str(repo), "--blast-home", str(home)]) == 0
    assert "no blast project" in capsys.readouterr().out
    assert main(["setup", "claude", "--dir", str(repo), "--blast-home", str(home), "--project", "nope"]) == 2
    init_project(home, "demo")
    assert main(["setup", "claude", "--dir", str(repo), "--blast-home", str(home), "--project", "demo"]) == 0
    local = json.loads((repo / ".claude" / "settings.local.json").read_text())
    assert local["env"] == {"BLAST_HOME": str(home.resolve()), "BLAST_PROJECT": "demo"}

    workdir = tmp_path / "auth-v2"
    workdir.mkdir()
    init_project(home, "auth-v2", roots=[workdir])
    assert main(["setup", "claude", "--dir", str(workdir), "--blast-home", str(home)]) == 0
    local_wd = json.loads((workdir / ".claude" / "settings.local.json").read_text())
    assert local_wd["env"] == {"BLAST_HOME": str(home.resolve()), "BLAST_PROJECT": "auth-v2"}
