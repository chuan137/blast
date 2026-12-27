"""The audit engine: what the `claude -p` child may read, where it runs, what it is told, and how it ends (unit).

Interface: see the header of tests/audit_fakes.py. The child is a fake popen (no model). The repo is a real
temporary git repo, so `git archive HEAD` behaves as in production.
"""
import importlib
import json
import re
import subprocess
from pathlib import Path

import pytest

from audit_fakes import git

pytestmark = pytest.mark.unit


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


def engine_cls():
    return need("blast.memory.audit_engine", "AuditEngine")


def audit_error():
    return need("blast.memory.audit_engine", "AuditError")


class FakeProc:
    """What popen returns: communicate() gives the envelope, or times out, or fails."""

    def __init__(self, owner, out, returncode, timeout_error):
        self.owner = owner
        self.out = out
        self.returncode = returncode
        self.timeout_error = timeout_error
        self.killed = False

    def communicate(self, input=None, timeout=None):
        self.owner.stdin = input
        self.owner.timeout = timeout
        if self.timeout_error and not self.killed:
            raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout or 0)
        return self.out, ""

    def kill(self):
        self.killed = True

    def poll(self):
        return self.returncode


class FakePopen:
    """Records the command, the working directory as it was when the child started, and the input."""

    def __init__(self, behaviour="ok", text="[]", cost=0.04):
        self.behaviour = behaviour
        self.text = text
        self.cost = cost
        self.cmd = None
        self.cwd = None
        self.files_at_start = None
        self.stdin = None
        self.timeout = None
        self.calls = 0

    def __call__(self, cmd, **kw):
        self.calls += 1
        self.cmd = list(cmd)
        self.cwd = Path(kw["cwd"])
        self.files_at_start = {str(p.relative_to(self.cwd)): p.read_text()
                               for p in self.cwd.rglob("*") if p.is_file() and ".git" not in p.parts}
        envelope = {"type": "result", "is_error": False, "result": self.text, "total_cost_usd": self.cost}
        out = json.dumps(envelope)
        if self.behaviour == "bad-envelope":
            out = "not json"
        return FakeProc(self, out, 1 if self.behaviour == "exit1" else 0, self.behaviour == "timeout")


@pytest.fixture
def repo(tmp_path):
    """A repo at HEAD with a.txt committed, a.txt edited and b.txt untracked."""
    r = tmp_path / "repo"
    r.mkdir()
    (r / "a.txt").write_text("committed\n")
    git(r, "init", "-q")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    (r / "a.txt").write_text("uncommitted edit\n")  # modified, not committed
    (r / "b.txt").write_text("untracked\n")         # not tracked
    return r


def flag_value(cmd, flag):
    return cmd[cmd.index(flag) + 1]


# -- what the child may do -------------------------------------------------------------------------

def test_the_child_can_only_read_grep_and_glob(repo):
    fake = FakePopen()
    engine_cls()(popen=fake).review(repo, "prompt")
    tools = set(re.split(r"[\s,]+", flag_value(fake.cmd, "--tools"))) - {""}
    assert tools == {"Read", "Grep", "Glob"}, fake.cmd
    assert "Bash" not in " ".join(fake.cmd) and "Write" not in " ".join(fake.cmd), fake.cmd
    assert "-p" in fake.cmd, "the child runs in print mode"


def test_the_child_runs_in_a_copy_of_head_without_uncommitted_or_untracked_files(repo):
    fake = FakePopen()
    engine_cls()(popen=fake).review(repo, "prompt")
    assert fake.files_at_start.get("a.txt") == "committed\n", fake.files_at_start
    assert "b.txt" not in fake.files_at_start, fake.files_at_start
    assert not fake.cwd.resolve().is_relative_to(repo.resolve()), "the child must not run in the checkout"


# -- model, budget and timeout -----------------------------------------------------------------------

def test_the_model_defaults_to_sonnet_and_a_batch_costs_at_most_fifty_cents(repo):
    fake = FakePopen()
    engine_cls()(popen=fake).review(repo, "prompt")
    assert flag_value(fake.cmd, "--model") == "sonnet", fake.cmd
    assert float(flag_value(fake.cmd, "--max-budget-usd")) == pytest.approx(0.5), fake.cmd


def test_a_batch_has_a_timeout(repo):
    fake = FakePopen()
    engine_cls()(popen=fake).review(repo, "prompt")
    assert fake.timeout is not None and 0 < fake.timeout <= 600, fake.timeout


def test_the_review_returns_the_text_cost_and_the_commit_it_read(repo):
    fake = FakePopen(text='{"decisions": []}', cost=0.07)
    res = engine_cls()(popen=fake).review(repo, "prompt")
    assert res["text"] == '{"decisions": []}'
    assert res["cost_usd"] == pytest.approx(0.07)
    assert res["commit"] == git(repo, "rev-parse", "HEAD")


def test_the_prompt_goes_to_the_child_on_stdin(repo):
    fake = FakePopen()
    engine_cls()(popen=fake).review(repo, "PROMPT-MARKER candidate text")
    assert "PROMPT-MARKER candidate text" in (fake.stdin or ""), fake.stdin


# -- the copy is removed in every ending ------------------------------------------------------------

@pytest.mark.parametrize("behaviour, fails", [("ok", False), ("exit1", True), ("timeout", True),
                                              ("bad-envelope", True)])
def test_the_copy_is_removed_after_success_and_after_each_failure(behaviour, fails, repo):
    fake = FakePopen(behaviour=behaviour)
    eng = engine_cls()(popen=fake)
    if fails:
        with pytest.raises(audit_error()):
            eng.review(repo, "prompt")
    else:
        eng.review(repo, "prompt")
    assert fake.calls == 1
    assert not fake.cwd.exists(), f"{behaviour}: the copy {fake.cwd} is left behind"


# -- batches: at most ten candidates --------------------------------------------------------------

@pytest.mark.parametrize("n, sizes", [(0, []), (1, [1]), (10, [10]), (11, [10, 1]), (25, [10, 10, 5])])
def test_a_batch_holds_at_most_ten_candidates_and_keeps_their_order(n, sizes):
    items = [f"e_{i}" for i in range(n)]
    batches = engine_cls()().batches(items)
    assert [len(b) for b in batches] == sizes
    assert [i for b in batches for i in b] == items


# -- the input: candidates, nearby memories, outcome, commit and the task's final diff ------------

CANDIDATE = {"id": "e_c1", "category": "constraint", "summary": "Redis runs on port 6380 in this repo.",
             "ended": 1000.0, "excerpt": {"user": "Remember: redis runs on port 6380", "transcript": "USER: x"},
             "source": {"turn_id": "x_c1", "task": "t9", "commit": "b" * 40}}
NEARBY = {"e_old": {"ended": 900.0, "summary": "Redis runs on port 6379 in this repo.", "category": "constraint"}}


def build(diff, outcome="RESOLVED"):
    return need("blast.memory.audit_engine", "build_prompt")([CANDIDATE], NEARBY, outcome, "b" * 40, diff)


def test_the_prompt_has_the_candidate_the_nearby_memory_the_outcome_the_commit_and_the_diff():
    p = build("+PORT = 6380\n")
    assert "Redis runs on port 6380 in this repo." in p
    assert "redis runs on port 6380" in p  # the turn excerpt the quote must come from
    assert "e_old" in p and "Redis runs on port 6379 in this repo." in p
    assert "RESOLVED" in p
    assert "b" * 40 in p
    assert "+PORT = 6380" in p


def test_a_long_diff_is_cut_and_the_prompt_says_so():
    diff = "+added line of code\n" * 60000  # about 1.2 MB
    p = build(diff)
    assert len(p) < len(diff) / 2, len(p)
    assert re.search(r"truncat|cut|trim|裁剪|截断|省略", p, re.I), "the cut must be noted in the prompt"


def test_a_task_without_a_diff_says_there_is_none():
    p = build(None)
    assert re.search(r"no (final )?diff|without a diff|没有.{0,6}diff|无.{0,6}diff", p, re.I), p[:500]
