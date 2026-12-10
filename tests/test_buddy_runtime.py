"""Buddy runtime (docs/design/buddy-ui-plan.md Phase 2): the claude command of a turn, snapshot then delta,
<buddy_actions>, the read-only Bash guard, the thread file and the digest watcher. No model is run."""
import json
import os
import subprocess
import threading

import pytest

from blast import BlastEngine
from blast.agents import buddy
from blast.agents.buddy_guard import bash_allowed
from blast.agents.traits import default_role_traits
from blast.core.projects import init_project, load_project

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
    assert "<board_snapshot" in prompt and "CHECKPOINT-MARK" in prompt and "LRU-RESULT-MARK" in prompt

    _item(eng, "next")
    eng.report_item("t1", "next", "SECOND-MARK", roles=_roles(), form={"findings": "y"})
    second = runner.chat(project, "t1", "And now?")
    cmd = fake.calls[1][0]
    assert cmd[cmd.index("--resume") + 1] == first["session_id"]
    prompt = fake.prompt()
    assert "<board_delta" in prompt and "<board_snapshot" not in prompt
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
    assert buddy.parse_actions("x\n<buddy_actions>nope</buddy_actions>") == ("x", [])


@pytest.mark.parametrize("command", [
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


def test_a_first_milestone_survives_a_restart_before_its_digest(setup):
    eng, _, _, project, fake, runner = setup
    watcher = _watch(runner)
    eng.declare_task("t2", title="New", goal="g")
    eng.checkpoint_task("t2", "FIRST-MARK", author="human")
    watcher.tick(10)  # seen, still inside the debounce when the server stops
    assert fake.calls == [] and buddy.buddy_turns(project, "t2") == []
    eng.checkpoint_task("t1", "WHILE-DOWN-MARK", author="human")  # t1 had no thread either
    watcher = _watch(buddy.BuddyRunner(runner.home, run=fake))
    watcher.tick(2)
    prompts = "".join(fake.prompt(i) for i in range(len(fake.calls)))
    assert len(fake.calls) == 2 and "FIRST-MARK" in prompts and "WHILE-DOWN-MARK" in prompts


def test_a_running_task_first_seen_at_startup_is_digested(setup):
    eng, home, _, project, fake, runner = setup
    from blast.dashboard import task_config
    task_config(project, "t1", state="start")
    watcher = _watch(runner)
    watcher.tick(2)
    assert len(fake.calls) == 1 and "LRU-RESULT-MARK" in fake.prompt()


def test_a_restarted_watcher_digests_what_came_while_it_was_down(setup):
    eng, _, _, project, fake, runner = setup
    runner.chat(project, "t1", "before")
    _item(eng, "next")
    eng.report_item("t1", "next", "WHILE-DOWN-MARK", roles=_roles(), form={"findings": "y"})
    watcher = _watch(runner)
    watcher.tick(2)
    assert len(fake.calls) == 2 and "WHILE-DOWN-MARK" in fake.prompt()
    _settle(watcher, 10)
    watcher = _watch(runner)  # again: nothing is summed up twice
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


def _watch(runner):
    watcher = buddy.BuddyDigestWatcher(runner, debounce=1.5, spawn=lambda fn: fn())
    watcher.tick(0)
    return watcher


def _settle(watcher, at):
    watcher.tick(at)
    watcher.tick(at + 2)


def test_watcher_digests_each_milestone_once_and_never_writes_the_board(setup):
    eng, _, _, project, fake, runner = setup
    watcher = _watch(runner)
    _settle(watcher, 10)
    assert fake.calls == []  # what was there before is not summed up

    eng.upsert_human_todos("t1", "Steps", [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}], roles=_roles())
    key = next(r["key"] for r in buddy._records(project, "t1") if r.get("action") == "ITEM" and r.get("role") == "human")
    eng.check_human_item("t1", key, {"a": True}, roles=_roles())
    _settle(watcher, 20)
    assert fake.calls == []  # a new to-do and a half-ticked list are no milestone

    _item(eng, "next")
    eng.report_item("t1", "next", "DONE-MARK", roles=_roles(), form={"findings": "y"})
    board = _board(project)
    watcher.tick(30)
    watcher.tick(31)
    assert fake.calls == []  # still inside the debounce
    watcher.tick(32)
    _settle(watcher, 40)
    assert len(fake.calls) == 1 and "<digest_request" in fake.prompt()
    assert [t["kind"] for t in buddy.buddy_turns(project, "t1")] == ["digest"]
    assert _board(project) == board
    assert runner.digest(project, "t1") == "none"

    eng.check_human_item("t1", key, {"b": True}, roles=_roles())  # the list settles: its REPORT counts
    _settle(watcher, 50)
    assert len(fake.calls) == 2 and "<board_delta" in fake.prompt()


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
