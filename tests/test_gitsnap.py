import subprocess

import pytest

from blast.agents import gitsnap
from blast.agents import runner


def g(root, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    g(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("one\n")
    (tmp_path / ".gitignore").write_text("*.log\n")
    g(tmp_path, "add", "-A")
    g(tmp_path, "commit", "-qm", "init")
    return tmp_path


def test_sequential_uncommitted_steps_are_isolated(repo):
    t0 = gitsnap.tree(str(repo))
    (repo / "a.txt").write_text("one\ntwo\n")
    s1, d1 = gitsnap.snapshot(str(repo), t0)
    assert [f["path"] for f in s1["files"]] == ["a.txt"] and "+two" in d1
    (repo / "b.txt").write_text("bee\n")  # untracked
    (repo / "x.log").write_text("ignored\n")
    s2, d2 = gitsnap.snapshot(str(repo), s1["tree"])
    assert [(f["path"], f["status"], f["added"]) for f in s2["files"]] == [("b.txt", "added", 1)]
    assert "+two" not in d2 and "x.log" not in d2 and s2["base_tree"] == s1["tree"]
    assert s2["added"] == 1 and "b.txt" in s2["stat"]


def test_clean_tree_has_no_files(repo):
    t0 = gitsnap.tree(str(repo))
    s, d = gitsnap.snapshot(str(repo), t0)
    assert s["files"] == [] and d == "" and "diff_ref" not in s


def test_non_repo_returns_none(tmp_path):
    assert gitsnap.tree(str(tmp_path)) is None
    assert gitsnap.snapshot(str(tmp_path), "abc") is None


def test_real_index_head_and_branch_untouched(repo):
    (repo / "a.txt").write_text("changed\n")
    (repo / "n.txt").write_text("new\n")
    before = (g(repo, "rev-parse", "HEAD"), g(repo, "status", "--porcelain"), g(repo, "branch", "--show-current"),
              g(repo, "ls-files", "-s"))
    t0 = gitsnap.tree(str(repo))
    gitsnap.snapshot(str(repo), t0)
    assert before == (g(repo, "rev-parse", "HEAD"), g(repo, "status", "--porcelain"),
                      g(repo, "branch", "--show-current"), g(repo, "ls-files", "-s"))


def test_pin_refs_sanitises_keys(repo):
    t0 = gitsnap.tree(str(repo))
    (repo / "a.txt").write_text("z\n")
    s, _ = gitsnap.snapshot(str(repo), t0)
    assert gitsnap.pin_refs(str(repo), "t1", "impl/a@b", t0, s["tree"])
    assert g(repo, "rev-parse", "refs/blast/t1/impl_a_b/pre") == t0
    assert g(repo, "rev-parse", "refs/blast/t1/impl_a_b/post") == s["tree"]


def test_shared_when_runs_overlap():
    a = runner._track("/w")
    b = runner._track("/w")
    c = runner._track("/other")
    assert runner._shared(a) and runner._shared(b) and not runner._shared(c)
    for t in (a, b, c):
        runner._untrack(t)
    d = runner._track("/w")  # sequential: the earlier runs are gone
    assert not runner._shared(d)
    runner._untrack(d)


def test_read_only_overlap_is_not_shared_but_concurrent_writers_are():
    w = runner._track("/w", writes=True)
    r = runner._track("/w", writes=False)  # a reviewer starts on the writer's worktree
    assert not runner._shared(w) and not runner._shared(r)
    w2 = runner._track("/w", writes=True)
    assert runner._shared(w) and runner._shared(w2) and not runner._shared(r)
    for t in (w, r, w2):
        runner._untrack(t)


def test_merge_snapshots_sums_stats_by_path_and_concatenates_turn_patches():
    prev = {"base_tree": "t0", "tree": "t1", "files": [{"path": "a", "status": "added", "added": 2, "deleted": 0}]}
    cur = {"base_tree": "t1x", "tree": "t2", "files": [{"path": "a", "status": "modified", "added": 1, "deleted": 1},
                                                     {"path": "c", "status": "added", "added": 3, "deleted": 0}]}
    summary, diff = gitsnap.merge_snapshots(prev, "diff a\n", cur, "diff c")
    assert summary["base_tree"] == "t0" and summary["tree"] == "t2"
    assert summary["files"] == [{"path": "a", "status": "added", "added": 3, "deleted": 1},
                                {"path": "c", "status": "added", "added": 3, "deleted": 0}]
    assert (summary["added"], summary["deleted"]) == (6, 1) and "2 files changed" in summary["stat"]
    assert diff == "diff a\ndiff c\n"
    assert gitsnap.merge_snapshots({"base_tree": "t0", "files": []}, "", cur, "d")[1] == "d\n"
