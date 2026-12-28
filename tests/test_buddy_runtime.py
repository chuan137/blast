"""Buddy runtime (docs/design/buddy-ui-plan.md Phase 2): the claude command of a turn, snapshot then delta,
<buddy_actions>, the read-only Bash guard, the thread file and the pipeline watcher. No model is run."""
import json
import os
import subprocess
import sys
import threading

import pytest

from blast import BlastEngine
from blast.agents import buddy
from blast.agents.buddy_guard import bash_allowed
from blast.agents.buddy_pipeline import BuddyPipeline, BuddyPipelineWatcher, RulesBuddyGate
from blast.agents.runner import RoleSpec, RunAssignment
from blast.agents.runner import run as run_agent
from blast.agents.traits import default_role_traits
from blast.setup.projects import init_project, load_project
from blast.core.worktree_lock import cwd_tree_lock, is_cwd_exclusively_locked
from blast.harness.calls import Effect
from blast.harness import gitstate
from blast.harness.gitstate import commit_task, merge_task
from blast.harness.scheduler import Scheduler
from test_scheduler import FakeRunner

ACTIONS = [{"type": "dispatch", "label": "Do it", "message": "Fix store.py"},
           {"type": "todos", "title": "Release", "items": [{"id": "push", "text": "Push", "cmd": "git push"}]}]


class FakeClaude:
    def __init__(self, answer="ANSWER"):
        self.answer = answer
        self.calls = []  # (cmd, cwd, env)
        self.fail_resume = False

    def __call__(self, cmd, cwd, env, timeout, cancel):
        self.calls.append((cmd, cwd, env))
        if self.fail_resume and "--resume" in cmd:
            return "", "no conversation found", 1
        sid = cmd[cmd.index("--resume" if "--resume" in cmd else "--session-id") + 1]
        return json.dumps({"result": self.answer, "session_id": sid, "total_cost_usd": 0.01 * len(self.calls)}), "", 0

    def prompt(self, i=-1):
        cmd = self.calls[i][0]
        return cmd[cmd.index("-p") + 1]


def _roles():
    return default_role_traits()


@pytest.fixture
def setup(tmp_path):
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(home, project="p")
    eng.declare_task("t1", title="Pick a cache", goal="Land one cache layer.")
    _item(eng, "impl")
    eng.report_item("t1", "impl", "LRU-RESULT-MARK", roles=_roles(), form={"findings": "x"})
    fake = FakeClaude()
    return eng, home, repo, load_project(home, "p"), fake, buddy.BuddyRunner(home, run=fake)


def _item(eng, key):
    eng.add_items("t1", [{"key": key, "title": f"Step {key}", "role": "explorer", "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")


def _board(project):
    return project.board_file("t1").read_bytes()


def test_command_runs_in_the_repo_read_only_and_resumes_with_a_delta(setup):
    eng, _, repo, project, fake, runner = setup
    eng.checkpoint_task("t1", "CHECKPOINT-MARK", author="human")
    root = eng.refs_dir("t1")
    root.mkdir(exist_ok=True)
    (root / "overview.md").write_text("---\ntitle: Policy\ndescription: Check TTL.\n---\nPrivate body")
    before = _board(project)
    first = runner.chat(project, "t1", "Why?")
    cmd, cwd, env = fake.calls[0]
    assert cwd == str(repo.resolve())
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--tools") + 1].split(",")[:4] == ["Read", "Grep", "Glob", "Bash"]
    allowed = cmd[cmd.index("--allowed-tools") + 1:cmd.index("--permission-mode")]
    assert "Bash(blast bb show:*)" in allowed and "Bash(git -C * log:*)" in allowed
    assert not [a for a in allowed if a.startswith(("Edit", "Write", "Bash(blast bb report"))]
    assert "buddy_guard.py" in cmd[cmd.index("--settings") + 1]
    assert env["BLAST_TURN"] == "comment" and "--resume" not in cmd
    prompt = fake.prompt()
    assert "Bash(blast bb context:*)" in allowed
    assert "Check TTL." in prompt and "Private body" not in prompt
    assert "<board_snapshot" in prompt and "CHECKPOINT-MARK" in prompt and "LRU-RESULT-MARK" in prompt

    _item(eng, "next")
    eng.report_item("t1", "next", "SECOND-MARK", roles=_roles(), form={"findings": "y"})
    second = runner.chat(project, "t1", "And now?")
    cmd = fake.calls[1][0]
    assert cmd[cmd.index("--resume") + 1] == first["session_id"]
    prompt = fake.prompt()
    assert "<board_delta" in prompt and "<board_snapshot" not in prompt
    assert "Check TTL." not in prompt
    assert "SECOND-MARK" in prompt and "LRU-RESULT-MARK" not in prompt
    assert second["board_seq"] > first["board_seq"]
    assert second["cost_usd"] == pytest.approx(0.01)
    assert _board(project) != before  # the item added above, nothing of Buddy's:
    assert b"ANSWER" not in _board(project)


def test_worktree_task_runs_in_its_worktree_and_a_failed_resume_starts_over(setup):
    eng, _, repo, project, fake, runner = setup
    eng.declare_task("t2", title="w", goal="g", worktree=True)
    (repo / ".worktrees" / "t2").mkdir(parents=True)
    runner.chat(project, "t2", "one")
    assert fake.calls[0][1] == str((repo / ".worktrees" / "t2").resolve())
    fake.fail_resume = True
    runner.chat(project, "t2", "two")
    assert "--resume" in fake.calls[1][0] and "--session-id" in fake.calls[2][0]
    assert "<board_snapshot" in fake.prompt() and "Q: one" in fake.prompt()


def test_actions_become_proposals_and_leave_the_answer(setup):
    _, _, _, project, fake, runner = setup
    fake.answer = f"Here.\n<buddy_actions>{json.dumps(ACTIONS + [{'type': 'dispatch'}])}</buddy_actions>\n"
    turn = runner.chat(project, "t1", "?")
    assert turn["answer"] == "Here." and turn["proposals"] == ACTIONS
    assert buddy.parse_buddy_output("x\n<buddy_actions>nope</buddy_actions>") == ("x", None, [])


@pytest.mark.parametrize("command", [
    "blast bb context t1 --cards", "blast bb diff t1.1..t1.2", "blast bb refs", "blast bb refs t1 plan.md",
    "blast bb show t1", "blast bb ref t1.2", "blast mem query 'a; b'", "blast code log -n 3",
    "git status", "git -C /a/b log --oneline -5", "git diff HEAD -- a.py", "git show HEAD:a.py",
    "git worktree list --porcelain", "git branch -a -v", "git branch --contains abc", "git branch --list 'blast/*'",
])
def test_guard_allows_reads(command):
    assert bash_allowed(command)


@pytest.mark.parametrize("command", [
    "blast bb report x", "blast bb check t1/a b", "git commit -m 'log'", "git -C /r commit -m 'fix log x'",
    "git -c core.pager=x log", "git diff --output=f", "git log --outp f", "git log > f", "git status; rm x",
    "git status && rm x", "git log | sh", "git log $(rm x)", 'git log "`rm x`"', "git worktree add w",
    "git branch new", "git branch -D x", "git log {--output=f,}", "rm -rf /", "git status\nrm x",
])
def test_guard_denies_writes(command):
    assert not bash_allowed(command)


def _git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def test_a_turns_git_leaves_the_repository_untouched(setup, tmp_path, monkeypatch):
    _, _, repo, project, fake, runner = setup
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "i")
    ran = tmp_path / "ran"
    program = tmp_path / "program.sh"
    program.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    program.chmod(0o755)
    _git(repo, "config", "core.fsmonitor", str(program))
    os.utime(repo / "a.txt", (1, 1))  # a stale stat: a plain status would rewrite the index
    runner.chat(project, "t1", "?")
    env = fake.calls[0][2]
    index = (repo / ".git" / "index").read_bytes()
    monkeypatch.chdir(repo)
    assert bash_allowed("git status") and bash_allowed(f"git -C {repo} diff")
    for read in ("status", "diff"):
        _git(repo, read, env=env)
        assert (repo / ".git" / "index").read_bytes() == index and not ran.exists(), read
    _git(repo, "config", "--unset", "core.fsmonitor")
    _git(repo, "diff")  # the control: without the environment a plain diff does rewrite the index
    assert (repo / ".git" / "index").read_bytes() != index

    for key in ("filter.x.clean", "diff.x.textconv", "diff.external"):
        _git(repo, "config", key, str(program))
        for command in ("git status", "git log -p", f"git -C {repo} diff", "blast code diff"):
            assert not bash_allowed(command), (key, command)
        _git(repo, "config", "--unset", key)


def test_a_long_delta_is_cut_between_records_and_the_rest_follows(setup, monkeypatch):
    eng, _, _, project, fake, runner = setup
    runner.chat(project, "t1", "start")
    for n in range(4):
        eng.checkpoint_task("t1", f"MARK-{n} " + "x" * 100, author="human")
    monkeypatch.setattr(buddy, "PROMPT_MAX_CHARS", 300)
    seen = ""
    for _ in range(4):
        turn = runner.chat(project, "t1", "more")
        seen += fake.prompt()
        if turn["board_seq"] == len(buddy._records(project, "t1")):
            break
        assert "newer records are not shown yet" in fake.prompt()
    assert all(seen.count(f"MARK-{n} ") == 1 for n in range(4))


def test_each_batch_of_a_long_digest_names_a_milestone_it_holds(setup, monkeypatch):
    eng, _, _, project, fake, runner = setup
    runner.chat(project, "t1", "start")
    ids = [eng.checkpoint_task("t1", f"MARK-{n} " + "x" * 100, author="human") for n in range(4)]
    monkeypatch.setattr(buddy, "PROMPT_MAX_CHARS", 300)
    while runner.digest(project, "t1") == "done":
        pass
    digests = [t for t in buddy.buddy_turns(project, "t1") if t["kind"] == "digest"]
    assert len(digests) > 1 and digests[-1]["basis_id"] == ids[-1]
    for turn, call in zip(digests, range(1, len(fake.calls))):
        prompt = fake.prompt(call)
        assert f'basis="{turn["basis_id"]}"' in prompt
        assert f"CHECKPOINT {turn['basis_id']} " in prompt  # the record itself is in this batch


def test_a_first_block_survives_a_restart_before_its_turn(setup):
    eng, _, _, project, fake, runner = setup
    watcher = _watch(runner)
    eng.declare_task("t2", title="New", goal="g")
    _blocked(eng, "first", "FIRST-MARK", task="t2")
    watcher.tick(10)  # seen, still inside the debounce when the server stops
    assert fake.calls == [] and buddy.buddy_turns(project, "t2") == []
    _blocked(eng, "down", "WHILE-DOWN-MARK")  # t1 had no thread either
    watcher = _watch(buddy.BuddyRunner(runner.home, run=fake))
    watcher.tick(2)
    prompts = "".join(fake.prompt(i) for i in range(len(fake.calls)))
    assert len(fake.calls) == 2 and "FIRST-MARK" in prompts and "WHILE-DOWN-MARK" in prompts


def test_a_running_task_first_seen_at_startup_is_inspected(setup):
    eng, home, _, project, fake, runner = setup
    from blast.dashboard import task_config
    _blocked(eng, "stuck", "STUCK-MARK")
    task_config(project, "t1", state="start")
    watcher = _watch(runner)
    watcher.tick(2)
    assert len(fake.calls) == 1 and "STUCK-MARK" in fake.prompt()


def test_a_restarted_watcher_inspects_what_came_while_it_was_down(setup):
    eng, _, _, project, fake, runner = setup
    runner.chat(project, "t1", "before")
    _blocked(eng, "next", "WHILE-DOWN-MARK")
    watcher = _watch(runner)
    watcher.tick(2)
    assert len(fake.calls) == 2 and "WHILE-DOWN-MARK" in fake.prompt()
    _settle(watcher, 10)
    watcher = _watch(runner)  # again: nothing is inspected twice
    watcher.tick(2)
    assert len(fake.calls) == 2


def test_legacy_side_thread_is_read_and_carried_over(setup):
    _, _, _, project, _, runner = setup
    old = project.task_dir("t1") / "sidetasks.jsonl"
    old.write_text(json.dumps({"question": "OLD-Q", "answer": "OLD-A", "target": {"kind": "task"}}) + "\n")
    assert [t["question"] for t in buddy.buddy_turns(project, "t1")] == ["OLD-Q"]
    runner.chat(project, "t1", "new")
    assert [t["question"] for t in buddy.buddy_turns(project, "t1")] == ["OLD-Q", "new"]
    runner.clear(project, "t1")
    assert buddy.buddy_turns(project, "t1") == []


def _git_task(repo):
    """A git repository with branch ``blast/t2`` and no worktree yet: where its worktree would be."""
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "commit", "-qm", "i", "--allow-empty")
    _git(repo, "branch", "blast/t2")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text(".worktrees/\n")
    return repo.resolve() / ".worktrees" / "t2"


def _watch(runner):
    watcher = BuddyPipelineWatcher(BuddyPipeline(runner, RulesBuddyGate()), debounce=1.5, spawn=lambda fn: fn())
    watcher.tick(0)
    return watcher


def _settle(watcher, at):
    watcher.tick(at)
    watcher.tick(at + 2)


def _blocked(eng, key, reason, task="t1"):
    eng.add_items(task, [{"key": key, "title": key, "role": "explorer", "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")
    eng.block_item(task, key, reason, author="human")


def test_watcher_inspects_what_needs_attention_once_and_never_writes_the_board(setup):
    eng, _, _, project, fake, runner = setup
    watcher = _watch(runner)
    _settle(watcher, 10)
    assert fake.calls == []  # what was there before is history

    eng.upsert_human_todos("t1", "Steps", [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}], roles=_roles())
    _item(eng, "next")
    eng.report_item("t1", "next", "DONE-MARK", roles=_roles(), form={"findings": "y"})
    eng.checkpoint_task("t1", "M", author="human")
    _settle(watcher, 20)
    assert fake.calls == []  # a to-do list, a report and a checkpoint need nobody

    _blocked(eng, "stuck", "STUCK-MARK")
    board = _board(project)
    watcher.tick(30)
    watcher.tick(31)
    assert fake.calls == []  # still inside the debounce
    watcher.tick(32)
    _settle(watcher, 40)
    assert len(fake.calls) == 1 and "<patrol_request" in fake.prompt() and "STUCK-MARK" in fake.prompt()
    assert [t["kind"] for t in buddy.buddy_turns(project, "t1")] == ["inspect"]
    assert _board(project) == board
    assert runner.digest(project, "t1") == "none"


def test_a_chat_preempts_a_running_digest_and_takes_over_its_records(setup):
    eng, home, _, project, fake, _ = setup
    started = threading.Event()

    def run(cmd, cwd, env, timeout, cancel):
        if "<digest_request" in cmd[cmd.index("-p") + 1]:
            started.set()
            assert cancel.wait(5)
            return None
        return fake(cmd, cwd, env, timeout, cancel)

    runner = buddy.BuddyRunner(home, run=run)
    outcome = []
    digest = threading.Thread(target=lambda: outcome.append(runner.digest(project, "t1")))
    digest.start()
    assert started.wait(5)
    turn = runner.chat(project, "t1", "now")
    digest.join(5)
    assert outcome == ["busy"]
    assert [t["kind"] for t in buddy.buddy_turns(project, "t1")] == ["chat"]
    assert turn["board_seq"] == len(buddy._records(project, "t1"))
    assert runner.digest(project, "t1") == "none"


# -- the pipeline's primitives (docs/design/buddy-pipeline-plan.md Phase 1) --------------

WRITES = {"roles": default_role_traits()}


def _worktree_task(eng, repo, task="t2", **declare):
    eng.declare_task(task, title="w", goal="g", worktree=True, **declare)
    wt = (repo / ".worktrees" / task).resolve()
    (wt / "docs").mkdir(parents=True)
    return str(wt)


def _writable(cmd):
    tools = cmd[cmd.index("--tools") + 1].split(",")
    assert ("Edit" in tools) == ("Write" in tools)
    return "Write" in tools


def _started(eng, task, cwd, role="implementer", pid=None):
    eng.add_items(task, [{"key": "w", "title": "w", "role": role, "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")
    return eng.claim_run(task, role, lambda *_: {"pid": pid or os.getpid(), "session_id": "s"}, timeout=600,
                         cwd=cwd, item="w", validate=lambda t: True)


def test_an_idle_chat_may_write_documents_and_records_them(setup):
    eng, home, repo, project, fake, runner = setup
    _git(repo, "init", "-q")
    wt = _worktree_task(eng, repo)
    _git(repo, "-C", wt, "init", "-q")
    runner.chat(project, "t2", "one")
    cmd, cwd, env = fake.calls[0]
    assert cwd == wt and _writable(cmd)
    assert cmd[cmd.index("--allowed-tools") + 1:cmd.index("--permission-mode")][-2:] == ["Edit", "Write"]
    assert env["BLAST_BUDDY_CWD"] == wt and env["BLAST_BUDDY_DOC_ROOT"] == os.path.join(wt, "docs")
    assert '"Bash|Write|Edit|MultiEdit|NotebookEdit"' in cmd[cmd.index("--settings") + 1]

    def write(cmd, cwd, env, timeout, cancel):
        assert is_cwd_exclusively_locked(home, cwd)  # held for the whole turn
        with open(os.path.join(cwd, "docs", "a.md"), "w") as f:
            f.write("x\n")
        with open(os.path.join(cwd, "code.py"), "w") as f:
            f.write("x\n")
        return fake(cmd, cwd, env, timeout, cancel)

    turn = buddy.BuddyRunner(home, run=write).chat(project, "t2", "two")
    assert turn["doc_edits"] == [{"path": "docs/a.md", "status": "added", "added": 1, "deleted": 0}]
    assert "--resume" in fake.calls[1][0] and not is_cwd_exclusively_locked(home, wt)


def test_the_main_checkout_and_finished_tasks_are_never_writable(setup):
    eng, home, repo, project, fake, runner = setup
    runner.chat(project, "t1", "no worktree")
    eng.declare_task("t2", title="w", goal="g", worktree=True)  # its directory is not there
    runner.chat(project, "t2", "no directory")
    _worktree_task(eng, repo, "t3")
    eng.record_merge("t3", "abc", base="main", branch="blast/t3", from_sha="def", author="human")
    runner.chat(project, "t3", "merged")
    wt = _worktree_task(eng, repo, "t4")
    eng.resolve_task("t4", "done", author="human")
    runner.chat(project, "t4", "closed")
    assert not any(_writable(c) for c, _, _ in fake.calls)
    assert all("BLAST_BUDDY_CWD" not in env for _, _, env in fake.calls)
    with runner.doc_writes(project, "t4", wt, maintain=True) as allowed:
        assert not allowed


@pytest.mark.parametrize("role,alive,writable", [("implementer", True, False), ("explorer", True, True),
                                                 ("implementer", False, True)])
def test_a_live_writing_run_anywhere_on_the_tree_keeps_buddy_off(setup, tmp_path, role, alive, writable):
    eng, home, repo, project, fake, runner = setup
    wt = _worktree_task(eng, repo)
    link = tmp_path / "link"
    link.symlink_to(wt)
    init_project(home, "q", roots=[str(tmp_path)])
    other = BlastEngine(home, project="q")
    other.declare_task("t1", title="o", goal="g")
    dead = subprocess.Popen(["true"])
    dead.wait()
    _started(other, "t1", str(link), role=role, pid=None if alive else dead.pid)
    runner.chat(project, "t2", "?")
    assert _writable(fake.calls[0][0]) == writable


@pytest.mark.parametrize("state", ["draft", "paused"])
def test_a_waiting_writer_keeps_buddy_off_also_when_paused(setup, state):
    eng, _, repo, project, fake, runner = setup
    wt = _worktree_task(eng, repo)
    run = _started(eng, "t2", wt)
    eng.yield_items("t2", "w", [{"key": "w/sub", "input_prompt": "Inspect the change", "role": "explorer", "parent": "w"}],
                    roles=_roles(), author="claude-implementer", summary="needs investigation")
    eng.finish_run("t2", run["id"], "ok")
    from blast.dashboard import task_config
    if state == "paused":
        task_config(project, "t2", state="start")
        task_config(project, "t2", state="pause")
    from blast.core.items import item_state
    assert item_state(eng.get_blackboard_state("t2"), "w") == "waiting"
    with runner.doc_writes(project, "t2", wt, maintain=True) as allowed:
        assert not allowed
    runner.chat(project, "t2", "?")
    assert not _writable(fake.calls[0][0])


def test_a_chat_on_a_task_with_ready_work_stays_read_only_and_holds_nothing(setup):
    eng, home, repo, project, fake, _ = setup
    wt = _worktree_task(eng, repo)
    eng.add_items("t2", [{"key": "a", "title": "a", "role": "explorer", "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")
    from blast.dashboard import task_config
    task_config(project, "t2", state="start")

    def run(cmd, cwd, env, timeout, cancel):
        assert not is_cwd_exclusively_locked(home, cwd)
        return fake(cmd, cwd, env, timeout, cancel)

    runner = buddy.BuddyRunner(home, run=run)
    runner.chat(project, "t2", "?")
    assert not _writable(fake.calls[0][0])
    with runner.doc_writes(project, "t2", wt, maintain=True) as allowed:
        assert allowed  # a document turn only needs the tree to be free


def test_while_buddy_holds_the_tree_nothing_else_touches_it(setup):
    eng, home, repo, project, _, _ = setup
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "commit", "-qm", "i", "--allow-empty")
    eng.declare_task("t2", title="w", goal="g", worktree=True)
    wt = str(repo / ".worktrees" / "t2")
    _git(repo, "worktree", "add", "-q", "-b", "blast/t2", wt)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text(".worktrees/\n")
    open(os.path.join(wt, "a.md"), "w").write("x\n")
    eng.add_items("t2", [{"key": "a", "title": "a", "role": "explorer", "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")
    roots = list(project.roots)
    spec = RoleSpec(name="explorer", author="claude-explorer", command=lambda ctx: ["true"])
    with cwd_tree_lock(home, wt, exclusive=True):
        out = run_agent(home, "p", RunAssignment(task="t2", cwd=wt, work={"kind": "work"}, item="a"), spec)
        assert out["ran"] is False and out["skipped"] and Effect.from_run(out).outcome == "skipped"
        assert not [e for e in eng.get_blackboard_state("t2")["entries"] if e["action"] == "AGENT_STARTED"]
        with pytest.raises(ValueError, match="in use"):
            commit_task(roots, "t2", True, "m", home=home)
        with pytest.raises(ValueError, match="in use"):
            merge_task(roots, "t2", True, commit_message="m", home=home)
        cli = subprocess.run([sys.executable, "-m", "blast.cli", "bb", "merge"],
                             capture_output=True, text=True,
                             env={**os.environ, "BLAST_HOME": str(home), "BLAST_PROJECT": "p", "BLAST_TASK": "t2", "BLAST_TURN": ""})
        assert cli.returncode == 3 and "in use" in cli.stderr, cli.stderr
        runner = FakeRunner()
        scheduler = Scheduler(home, runner=runner, alive=lambda pid: False).subscribe(spec)
        try:
            from blast.dashboard import task_config
            task_config(project, "t2", state="start")
            effect = scheduler.submit("p", "t2", "explorer", item="a", cwd=wt).result(5)
            assert effect.outcome == "deferred" and "Buddy" in effect.reason and not runner.calls
        finally:
            runner.release.set()
            scheduler.stop()
    assert os.path.isdir(wt)
    # free again: one call commits the dirty worktree and merges it, without locking against itself
    rec = merge_task(roots, "t2", True, commit_message="m", home=home)
    assert rec["committed"] and rec["worktree_removed"] and (repo / "a.md").exists()


def test_a_run_holds_the_tree_shared_until_it_is_finished(setup, monkeypatch):
    eng, home, repo, project, _, runner = setup
    wt = _worktree_task(eng, repo)
    eng.add_items("t2", [{"key": "a", "title": "a", "role": "explorer", "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")
    seen = []

    def probe():
        try:
            with cwd_tree_lock(home, wt, exclusive=True):
                seen.append("free")
        except ValueError:
            seen.append("held")

    def popen(*args, **kw):
        probe()
        return subprocess.Popen(*args, **kw)

    finish = BlastEngine.finish_run

    def finish_run(self, *args, **kw):
        probe()
        return finish(self, *args, **kw)

    monkeypatch.setattr(BlastEngine, "finish_run", finish_run)
    spec = RoleSpec(name="explorer", author="claude-explorer", command=lambda ctx: ["true"])
    out = run_agent(home, "p", RunAssignment(task="t2", cwd=wt, work={"kind": "work"}, item="a"), spec, popen=popen)
    assert out["ran"] and seen == ["held", "held"]
    probe()
    assert seen[-1] == "free"
    with cwd_tree_lock(home, wt, exclusive=False):  # an agent run that has not reached the board
        with runner.doc_writes(project, "t2", wt, maintain=True) as allowed:
            assert not allowed


@pytest.mark.parametrize("linked", ["task", "parent", "docs", "no docs"])
def test_only_a_physical_worktree_with_a_docs_directory_is_writable(setup, tmp_path, linked):
    eng, _, repo, project, fake, runner = setup
    eng.declare_task("t2", title="w", goal="g", worktree=True)
    other = tmp_path / "other"  # say, another project's checkout
    (other / "t2" / "docs").mkdir(parents=True)
    own = repo / ".worktrees" / "t2"
    if linked == "parent":
        (repo / ".worktrees").symlink_to(other)
    else:
        own.parent.mkdir()
        if linked == "task":
            own.symlink_to(other / "t2")
        else:
            own.mkdir()
            if linked == "docs":
                (own / "docs").symlink_to(other / "t2" / "docs")
    runner.chat(project, "t2", "?")
    assert not _writable(fake.calls[0][0])


@pytest.mark.parametrize("change", ["close", "merge"])
def test_a_task_settled_while_the_lock_is_taken_stays_read_only(setup, monkeypatch, change):
    eng, _, repo, project, _, runner = setup
    wt = _worktree_task(eng, repo)
    take = buddy.cwd_tree_lock

    def settle_then_take(*args, **kw):
        if change == "close":
            eng.resolve_task("t2", "done", author="human")
        else:
            eng.record_merge("t2", "abc", base="main", branch="blast/t2", from_sha="def", author="human")
        return take(*args, **kw)

    monkeypatch.setattr(buddy, "cwd_tree_lock", settle_then_take)
    with runner.doc_writes(project, "t2", wt, maintain=True) as allowed:
        assert not allowed


@pytest.mark.parametrize("worktree", [True, False])
def test_a_refused_commit_or_merge_leaves_the_index_alone(setup, worktree):
    _, home, repo, project, _, _ = setup
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "i")
    cwd = repo
    if worktree:
        cwd = repo / ".worktrees" / "t2"
        _git(repo, "worktree", "add", "-q", "-b", "blast/t2", str(cwd))
    index = repo / ".git" / ("worktrees/t2/index" if worktree else "index")
    os.utime(cwd / "a.txt", (1, 1))  # a stale stat: a plain status would rewrite the index
    before = index.read_bytes()
    roots = list(project.roots)
    with cwd_tree_lock(home, str(cwd), exclusive=True):
        with pytest.raises(ValueError, match="in use"):
            commit_task(roots, "t2", worktree, "m", home=home)
        if worktree:
            with pytest.raises(ValueError, match="in use"):
                merge_task(roots, "t2", True, commit_message="m", home=home)
    assert index.read_bytes() == before
    _git(cwd, "status")  # the control
    assert index.read_bytes() != before


@pytest.mark.parametrize("appears", ["_lock_target", "cwd_tree_lock"])  # before or as the lock is taken
@pytest.mark.parametrize("op", ["commit", "merge"])
def test_a_worktree_made_while_locking_is_still_covered_by_the_lock(setup, monkeypatch, appears, op):
    _, home, repo, project, _, _ = setup
    wt = _git_task(repo)
    orig = getattr(gitstate, appears)

    def make_then(*args, **kw):
        result = orig(*args, **kw)
        _git(repo, "worktree", "add", "-q", str(wt), "blast/t2")
        (wt / "a.txt").write_text("x\n")
        return result

    monkeypatch.setattr(gitstate, appears, make_then)
    with cwd_tree_lock(home, str(wt), exclusive=True):  # Buddy's, on the tree to be
        with pytest.raises(ValueError, match="in use"):
            if op == "commit":
                commit_task(list(project.roots), "t2", True, "m", home=home)
            else:
                merge_task(list(project.roots), "t2", True, commit_message="m", home=home)
    assert wt.is_dir() and (wt / "a.txt").exists()


@pytest.mark.parametrize("op", ["commit", "merge"])
def test_a_checkout_other_than_the_locked_one_is_refused(setup, tmp_path, monkeypatch, op):
    _, home, repo, _, _, _ = setup
    _git_task(repo)
    second = tmp_path / "second"
    second.mkdir()
    wt = _git_task(second)
    orig = gitstate._lock_target

    def make_then(*args):
        result = orig(*args)  # the first root: no worktree anywhere yet
        if not wt.is_dir():
            _git(second, "worktree", "add", "-q", str(wt), "blast/t2")
            (wt / "a.txt").write_text("x\n")
            os.utime(wt / "a.txt", (1, 1))
            _git(wt, "add", "a.txt")
            os.utime(wt / "a.txt", (2, 2))  # stale: a plain status would rewrite the index
            before.append(index.read_bytes())
        return result

    index = second / ".git" / "worktrees" / "t2" / "index"
    before = []
    monkeypatch.setattr(gitstate, "_lock_target", make_then)
    roots = [str(repo), str(second)]
    with cwd_tree_lock(home, str(wt), exclusive=True):  # Buddy's, on the other root's tree
        with pytest.raises(ValueError, match="changed"):
            if op == "commit":
                commit_task(roots, "t2", True, "m", home=home)
            else:
                merge_task(roots, "t2", True, commit_message="m", home=home)
        assert index.read_bytes() == before[0]


def test_a_branch_without_a_worktree_still_merges(setup):
    _, home, repo, project, _, _ = setup
    wt = _git_task(repo)
    _git(repo, "worktree", "add", "-q", str(wt), "blast/t2")
    (wt / "a.txt").write_text("x\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "work")
    _git(repo, "worktree", "remove", str(wt))
    merge_task(list(project.roots), "t2", True, home=home)
    assert (repo / "a.txt").exists()


def test_commit_and_merge_work_while_a_run_holds_the_tree(setup):
    eng, home, repo, project, _, _ = setup
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "commit", "-qm", "i", "--allow-empty")
    wt = str(repo / ".worktrees" / "t2")
    _git(repo, "worktree", "add", "-q", "-b", "blast/t2", wt)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text(".worktrees/\n")
    roots = list(project.roots)
    with cwd_tree_lock(home, wt, exclusive=False):  # the agent run that asks for it
        open(os.path.join(wt, "a.md"), "w").write("x\n")
        assert commit_task(roots, "t2", True, "m", home=home)["commit"]
        open(os.path.join(wt, "b.md"), "w").write("x\n")
        rec = merge_task(roots, "t2", True, commit_message="m", home=home)
    assert rec["committed"] and rec["worktree_removed"] and (repo / "b.md").exists()


def test_a_digest_yields_to_another_process_holding_the_task(setup):
    eng, home, _, project, fake, runner = setup
    other = buddy.BuddyRunner(home, run=fake)
    with other._task_lock(project, "t1", wait=False) as mine:
        assert mine and runner.digest(project, "t1") == "busy" and fake.calls == []
    assert runner.digest(project, "t1") == "done"


FINDING = {"severity": "problem", "title": "Two failed reviews"}
TASK = {"type": "task", "label": "New", "title": "Fix docs", "goal": "g", "refs": ["docs/a.md"]}


@pytest.mark.parametrize("order", [("finding", "actions"), ("actions", "finding")])
def test_finding_and_actions_are_parsed_in_either_order(order):
    blocks = {"finding": f"<buddy_finding>{json.dumps(FINDING)}</buddy_finding>",
              "actions": f"<buddy_actions>{json.dumps(ACTIONS + [TASK])}</buddy_actions>"}
    reply = "About <buddy_actions> tags.\n" + "\n".join(blocks[k] for k in order)
    assert buddy.parse_buddy_output(reply) == ("About <buddy_actions> tags.", FINDING, ACTIONS + [TASK])
    assert buddy.parse_buddy_output("x\n" + blocks[order[0]])[0] == "x"


def test_a_closed_task_keeps_only_task_proposals_and_findings_until_dismissed(setup):
    eng, _, _, project, fake, runner = setup
    fake.answer = (f"A\n<buddy_finding>{json.dumps(FINDING)}</buddy_finding>"
                   f"<buddy_actions>{json.dumps(ACTIONS + [TASK])}</buddy_actions>")
    old = runner.chat(project, "t1", "one")
    assert old["proposals"] == ACTIONS + [TASK] and old["finding"] == FINDING
    eng.resolve_task("t1", "done", author="human")
    new = runner.chat(project, "t1", "two")
    assert new["proposals"] == [TASK]
    assert [t["proposals"] for t in buddy.buddy_turns(project, "t1")] == [[TASK], [TASK]]
    assert [f["turn_id"] for f in buddy.open_findings(project, "t1")] == [old["id"], new["id"]]
    assert buddy.dismiss_finding(project, "t1", old["id"])["turn_id"] == old["id"]
    assert buddy.dismiss_finding(project, "t1", old["id"]) is None
    with pytest.raises(ValueError):
        buddy.dismiss_finding(project, "t1", "b99")
    assert [f["turn_id"] for f in buddy.open_findings(project, "t1")] == [new["id"]]
    assert [t["kind"] for t in buddy.buddy_turns(project, "t1")] == ["chat", "chat"]
    prompt = buddy.build_buddy_prompt(project, "t1", None, question="?")[0]
    assert "Q: two" in prompt and "dismiss" not in prompt


def test_turn_numbers_never_repeat_across_appends_and_clear(setup):
    eng, _, _, project, _, runner = setup
    add = lambda n: buddy.append_buddy_turn(project, "t1", {"kind": "chat", "question": n, "answer": "a"})
    threads = [threading.Thread(target=add, args=(n,)) for n in range(15)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(5)
    assert sorted(int(t["id"][1:]) for t in buddy.buddy_turns(project, "t1")) == list(range(1, 16))
    runner.clear(project, "t1")
    runner.clear(project, "t1")
    assert buddy.buddy_turns(project, "t1") == [] and buddy.board_cursor(project, "t1")
    assert add("next")["id"] == "b16"


def test_the_prompt_names_the_other_open_tasks(setup):
    eng, _, _, project, fake, runner = setup
    runner.chat(project, "t1", "alone")
    assert "<project_pulse>" not in fake.prompt()
    eng.declare_task("t2", title="OTHER-TITLE", goal="g")
    runner.chat(project, "t1", "again")
    assert "<project_pulse>\nt2 [draft] OTHER-TITLE\n</project_pulse>" in fake.prompt()


def _state(**extra):
    items = [{"key": "impl", "title": "Step impl"}, {"key": "ask", "title": "Which cache?"}]
    return {"run": "running", "worktree": True, "merge": None, "drained_waiting": False, "blocked": [],
            "waiting_on_person": [], "items": items, "events": [],
            "turns": [{"turn": 1, "entries": [{"id": "t1.5", "action": "REPORT", "seq": 4}]}], **extra}


def test_buddy_sees_review_handoffs_and_clears():
    update = {"action": "ITEM_UPDATED", "item": "unify", "changes": {"review_state": "human"}}
    assert buddy._delta_line(update) == "Item unify review_state=human"
    update["changes"]["review_state"] = None
    assert buddy._delta_line(update) == "Item unify review_state=cleared"


def test_next_hint_falls_back_to_the_board_without_a_model(setup):
    _, _, _, project, fake, _ = setup
    for state, kind, named in (({"blocked": ["impl"], "waiting_on_person": ["ask"]}, "blocked", "Step impl"),
                               ({"waiting_on_person": ["ask"]}, "waiting", "Which cache?"),
                               ({"drained_waiting": True}, "merge", "blast/t1")):
        hint = buddy.next_hint(project, "t1", _state(**state))
        assert (hint["source"], hint["kind"]) == ("fallback", kind) and named in hint["text"], kind
        assert hint["id"] == buddy.next_hint(project, "t1", _state(**state))["id"], kind
    for state in ({}, {"drained_waiting": True, "merge": {"commit": "c"}}, {"drained_waiting": True, "worktree": False},
                  {"run": "closed", "drained_waiting": True}):
        assert buddy.next_hint(project, "t1", _state(**state)) is None, state
    assert fake.calls == []


def test_next_hint_is_the_latest_background_turn_until_dismissed_or_outdated(setup):
    _, _, _, project, _, _ = setup
    turn = {"kind": "inspect", "answer": "Merge it.", "proposals": [TASK, ACTIONS[0]], "board_seq": 5}
    old = buddy.append_buddy_turn(project, "t1", {**turn, "answer": "Old."})
    new = buddy.append_buddy_turn(project, "t1", turn)
    buddy.append_buddy_turn(project, "t1", {"kind": "chat", "answer": "hi", "proposals": [], "board_seq": 5})
    hint = buddy.next_hint(project, "t1", _state())
    assert (hint["turn_id"], hint["text"], hint["proposals"]) == (new["id"], "Merge it.", turn["proposals"])
    closing = {"action": "REPORT", "close": True, "seq": 5}
    assert buddy.next_hint(project, "t1", _state(run="closed", events=[closing]))["proposals"] == [TASK]
    merged = {"action": "TASK_UPDATED", "changes": {"merge": {"commit": "c"}}, "seq": 5}
    assert buddy.next_hint(project, "t1", _state(events=[merged])) is None
    assert buddy.dismiss_finding(project, "t1", new["id"])["turn_id"] == new["id"]
    assert buddy.next_hint(project, "t1", _state()) is None   # the older one stays gone
    assert old["id"] != new["id"]


def test_patrols_at_a_turning_point_are_asked_for_the_next_step(setup):
    _, _, _, project, _, _ = setup
    for facts, asked in (({"subkind": "drained_waiting"}, True), ({"phase": "post_merge"}, True),
                         ({"subkind": "blocked"}, False)):
        signal = {"lane": "inspect", "signals": [{"facts": facts}]}
        prompt = buddy.build_buddy_prompt(project, "t1", None, patrol={"mode": "inspect", "signal": signal})[0]
        assert (buddy.NEXT_STEP_NOTE in prompt) is asked, facts


def test_inline_consultation_handoff_and_session_reset(setup):
    from blast.agents.prompting import director_prompt
    from blast.agents.runner import RunContext
    from blast.core.items import items_of
    from blast.core.items.view import item_work

    eng, home, repo, project, fake, runner = setup
    topic = {"conversation_id": "review-cache", "anchor_item": "impl"}
    before = _board(project)
    first = runner.chat(project, "t1", "Can we reuse this?", {"kind": "item", "item": "impl"}, **topic)
    runner.chat(project, "t1", "Different subject", conversation_id="unrelated")
    again = runner.chat(project, "t1", "Explain", **topic)
    assert again["session_id"] == first["session_id"]
    assert _board(project) == before

    eng.message_planner("t1", "Apply the proposed change", **topic)
    state = eng.get_blackboard_state("t1")
    turn = items_of(state["entries"])["planner@1"]
    ctx = RunContext(home=home, project="p", task="t1", role="planner", author="a", cwd=str(repo),
                     work=item_work(turn, state), session_id="s", resume=True, item=turn.key, board_state=state)
    prompt = director_prompt(ctx)
    assert "Can we reuse this?" in prompt and "Apply the proposed change" in prompt
    assert "Different subject" not in prompt

    reset = runner.chat(project, "t1", "Check the decision", fresh=True, **topic)
    assert reset["session_id"] != first["session_id"]
    assert reset["conversation_id"] == first["conversation_id"]
    assert "Apply the proposed change" in fake.prompt()
    assert "Different subject" not in fake.prompt()


def test_legacy_guidance_and_reply_history_stops_at_worker_completion():
    rows = [
        {"id": "p1", "action": "ITEM", "key": "planner@1",
         "why": {"kind": "guidance", "guides": [{"key": "wire-guide", "parent": "wire"}]}},
        {"id": "p2", "action": "ITEM", "key": "planner@2",
         "why": {"kind": "stuck", "blocked": [{"key": "wire"}]}},
        {"id": "r2", "action": "REPORT", "item": "planner@2"},
        {"id": "p3", "action": "ITEM", "key": "planner@3", "why": {"kind": "message", "reply_to": "r2"}},
        {"id": "done", "action": "REPORT", "item": "wire"},
        {"id": "p4", "action": "ITEM", "key": "planner@4",
         "why": {"kind": "stuck", "blocked": [{"key": "wire"}]}},
    ]
    assert buddy._topic_items(rows) == {"planner@1": "p1", "planner@2": "p1", "planner@3": "p1", "planner@4": "p4"}


# -- Buddy never gets the memory index, whatever the switch says (feature) ---------------------------

@pytest.mark.feature
@pytest.mark.parametrize("on", [False, True])
def test_buddys_command_is_the_same_with_the_index_switch_either_way(setup, on):
    from index_fakes import INDEX_LINE, add_index_memory, set_index_inject
    eng, home, repo, project, fake, runner = setup
    add_index_memory(eng, "p")
    set_index_inject(home, on)
    runner.chat(project, "t1", "Why?")
    cmd = fake.calls[0][0]
    assert INDEX_LINE not in " ".join(cmd)
    assert INDEX_LINE not in fake.prompt()


def test_bash_guard_refuses_bb_ref_attach_in_every_spelling():
    for flag in ("--attach x.png", "--attach=x.png", "--att x.png", "--a=x.png", "'--atta' x.png"):
        assert not bash_allowed(f"blast bb ref {flag}"), flag
    assert bash_allowed("blast bb ref refs/t1/a.md --json")
