"""The materials list of a first prompt, a review's incremental diff, and the test rows of `bb refs`."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from blast.agents import EXPLORER, manifest, review, testrun
from blast.agents.gateway import run_gateway
from blast.agents.prompting import item_work, worker_prompt
from blast.agents.runner import RunAssignment, RunContext
from blast.cli import main
from blast.cli.misc import task_refs
from blast.core import gittree
from blast.core.items import Item, RoleTraits, items_of
from blast.policy import PermissionSnapshot
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine
from policy_helpers import run_policy

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), "reviewer": RoleTraits()}


@pytest.fixture(autouse=True)
def list_only(monkeypatch):
    """These cases are about the list rows; inlined bodies have their own cases (test_inline.py)."""
    monkeypatch.setattr(manifest, "INLINE_CHARS", 0)


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path / "home"), embedder=FakeEmbedder())
    eng.declare_task(None, title="Pick a cache", goal="land one", constraints=["16MB"], auto=True)
    eng.add_items("t1", [Item("impl", "Swap", "implementer"), Item("audit", "Audit", EXPLORER),
                         Item("check", "Check", "reviewer", after=("impl", "audit"))], roles=ROLES)
    eng.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    return eng


def _report(e, key, title):
    form = {"notes": f"{key} notes", **({"tests": "ran"} if key == "impl" else {"findings": "none"})}
    return e.report_item("t1", key, title, roles=ROLES, form=form)


def _prompt(e, key, *, resume=False, increment=None, **extra):
    t = e.get_blackboard_state()["tasks"]["t1"]
    work = {**item_work(items_of(t["entries"])[key], t), **extra}
    work = RunAssignment(task="t1", cwd="/c", work=work, item=key).work
    return worker_prompt(RunContext(home=Path(e.root), project=TEST_PROJECT, task="t1", role="reviewer", author="a",
                                    cwd="/c", work=work, session_id="s", resume=resume, item=key,
                                    increment=increment))


def test_a_first_prompt_lists_every_upstream_item_with_a_command_that_reads_it(e):
    _report(e, "impl", "Swapped to LRU.")
    _report(e, "audit", "Audit is clean.")
    out = _prompt(e, "check")
    assert "<input_prompt>\nCheck\n</input_prompt>" in out and "<task_context" not in out and "impl notes" not in out
    for key in ("impl", "audit"):
        row = next(l for l in out.splitlines() if l.startswith(f"- `{key}` REPORT"))
        source, change, title, size, command = row[2:].split(" | ")
        assert change == "new" and size.endswith(" B")
        ref = re.fullmatch(r"`blast bb ref (refs/t1/\S+)`", command).group(1)
        assert f"{key} notes" in e.resolve_ref(ref)["content"]


def test_a_fresh_continuation_lists_its_own_report_diff_and_tests(e):
    rid = _report(e, "impl", "Swapped to LRU.")
    (e.refs_dir("t1") / "impl.tests.json").write_text(json.dumps(
        {"cmd": "pytest", "cwd": "/c", "tree": "ab" * 20, "exit_code": 0, "passed": 3, "failed": 0, "skipped": 0}))
    own = {"own_git": {"files": ["a.py"], "added": 2, "deleted": 1, "diff_ref": "refs/t1/impl.diff"}}
    out = _prompt(e, "impl", **own)
    assert f"your own REPORT {rid} | your previous turn | Swapped to LRU." in out
    assert "your own diff | your previous turn | 1 files, +2/-1" in out and "`blast bb ref refs/t1/impl.diff`" in out
    assert "3 passed, 0 failed, 0 skipped, exit 0" in out and "`blast bb ref refs/t1/impl.tests.json`" in out
    assert "your own" not in _prompt(e, "impl", resume=True, **own)


def test_a_resumed_review_is_shown_the_new_report_and_the_increment_first(e):
    _report(e, "impl", "Swapped to LRU.")
    _report(e, "audit", "Audit is clean.")
    increment = {"ref": "refs/t1/check.incr.diff", "files": ["a.py"], "added": 1, "deleted": 0}
    out = _prompt(e, "check", resume=True, increment=increment, handoff={"impl": {}}, delegated="impl")
    rows = [l for l in out.splitlines() if l.startswith("- ")]
    assert rows[0].startswith("- cumulative diff | since your last review | 1 files, +1/-0")
    assert "reported again" in out and any(l.startswith("- `impl` REPORT") for l in rows)


def test_listed_commands_work_through_the_gateway(e, monkeypatch, capsys):
    _report(e, "impl", "Swapped to LRU.")
    out = _prompt(e, "check")
    command = re.search(r"`blast (bb ref refs/t1/impl\.report\.md)`", out).group(1)
    policy = run_policy(e.fleet().roles[EXPLORER]).snapshot()
    sid = e.start_run("t1", EXPLORER, lambda t, ts: {"pid": 999999, "session_id": "s", "sandbox_policy": policy},
                      timeout=60, item="audit", author="a")["id"]
    with run_gateway(e, "t1", sid) as env:
        for key, value in dict(env, BLAST_HOME="/nonexistent", BLAST_PROJECT=TEST_PROJECT, BLAST_TASK="t1",
                               BLAST_ITEM="audit", BLAST_RUN_ID=sid).items():
            monkeypatch.setenv(key, value)
        capsys.readouterr()
        assert main(["bb", "diff", "t1.1..t1.4", "--scope", "impl", "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["messages"][-1]["summary"] == "Swapped to LRU."
        assert main(["bb", "diff", "t2.1..t2.2"]) == 3
        assert main(command.split()) == 0
    assert "Swapped to LRU." in capsys.readouterr().out


def test_a_long_agent_text_with_a_header_is_listed_by_its_header_alone(e):
    from blast.core.ref_header import document
    doc = document("Cache trace", "LRU misses fall after warm-up", "BODY-" + "y" * 400)
    e.report_item("t1", "impl", "Swapped to LRU.", roles=ROLES, form={"notes": doc, "tests": "ran"})
    ref = "refs/t1/impl-1-notes.md"
    out = _prompt(e, "check")
    row = next(l for l in out.splitlines() if f"`blast bb ref {ref}`" in l)
    assert "Cache trace — LRU misses fall after warm-up" in row
    assert "BODY-" not in out  # the body is one `blast bb ref` away, not in the prompt
    assert e.resolve_ref(ref)["content"] == doc  # the command returns the whole text


def test_an_inline_budget_never_puts_a_body_in_the_prompt_even_for_failed_findings(e, monkeypatch):
    """Failed-review findings and new upstream reports stay rows, however large INLINE_CHARS is."""
    from blast.core.ref_header import document
    monkeypatch.setattr(manifest, "INLINE_CHARS", 8000)
    _report(e, "audit", "Audit is clean.")
    doc = document("Review findings", "Two checks fail", "BODY-" + "y" * 400)
    (e.refs_dir("t1") / "review.md").write_text(doc)
    handoff = {"impl": {"summary": {"title": "Fail."}, "refs": [], "form": {
        "verdict": "fail", "findings": {"type": "file", "value": "refs/t1/review.md"}}}}
    out = _prompt(e, "check", handoff=handoff)
    row = next((l for l in out.splitlines() if l.startswith("- `impl` findings")), "")
    assert "Review findings — Two checks fail" in row and "`blast bb ref refs/t1/review.md`" in row, row
    assert "`blast bb ref refs/t1/audit.report.md`" in out
    assert "BODY-" not in out and "audit notes" not in out and "full text below" not in out


def test_a_legacy_attached_file_without_a_header_is_listed_by_its_head(e):
    from blast.core.ref_header import document
    (e.refs_dir("t1") / "legacy.md").write_text("legacy body text\n")
    (e.refs_dir("t1") / "header.md").write_text(document("Cache trace", "LRU misses fall", "BODY-" + "y" * 400))
    e.report_item("t1", "impl", "Swapped to LRU.", roles=ROLES, form={"tests": "ran"},
                  refs=[{"type": "file", "value": "refs/t1/header.md"}, {"type": "file", "value": "refs/t1/legacy.md"}])
    out = _prompt(e, "check")
    rows = {ref: next(l for l in out.splitlines() if f"`blast bb ref {ref}`" in l)
            for ref in ("refs/t1/header.md", "refs/t1/legacy.md")}  # every attached ref is listed
    assert "Cache trace — LRU misses fall" in rows["refs/t1/header.md"] and "BODY-" not in out
    assert "| legacy body text |" in rows["refs/t1/legacy.md"]


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                   capture_output=True)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    (path / "a.py").write_text("one\n")
    (path / "other.py").write_text("one\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return path


def _board(base_tree, outcome="ok"):
    """``check`` reviewed ``base_tree`` after ``impl`` changed a.py."""
    start = lambda n, item, **kw: {"id": f"t1#{n}", "action": "AGENT_STARTED", "item": item, **kw}
    done = lambda n, **kw: {"id": f"t1#{n}f", "action": "AGENT_FINISHED", "started": f"t1#{n}", **kw}
    return [start(1, "impl"), done(1, outcome="ok", data={"git": {"files": [{"path": "a.py"}]}}),
            start(2, "check", base_tree=base_tree), {"id": "t1.1", "action": "REPORT", "item": "check"},
            # a reviewer's finish record may carry an older tree: it is not the baseline
            done(2, outcome=outcome, data={"git": {"tree": "0" * 40, "files": []}})]


def test_the_increment_holds_the_reviewed_files_since_the_last_reviewed_tree(e, repo):
    (repo / "a.py").write_text("one\ntwo\n")
    last = gittree.tree(str(repo))
    (repo / "a.py").write_text("one\ntwo\nthree\n")
    (repo / "other.py").write_text("another item\n")
    now = gittree.tree(str(repo))
    t = {"entries": _board(last), "run_id": "t1#9"}
    got = review.increment(e, t, str(repo), "t1", "check", now, ["impl"])
    assert got == {"ref": "refs/t1/check.incr.diff", "base": last, "files": ["a.py"], "added": 1, "deleted": 0}
    text = e.resolve_ref_path(got["ref"]).read_text()
    assert "+three" in text and "+two" not in text and "other.py" not in text
    pinned = subprocess.run(["git", "rev-parse", "refs/blast/t1/check/reviewed/t1_9"], cwd=repo,
                            capture_output=True, text=True).stdout.strip()
    assert pinned == now


@pytest.mark.parametrize("entries", [
    [], _board(None), _board("f" * 40), _board("not a tree"), _board("f" * 40, outcome="error")])
def test_no_increment_without_a_verifiable_baseline_and_a_stale_one_is_removed(e, repo, entries):
    stale = e.refs_dir("t1") / "check.incr.diff"
    stale.write_text("last round")
    now = gittree.tree(str(repo))
    assert review.increment(e, {"entries": entries}, str(repo), "t1", "check", now, ["impl"]) is None
    assert not stale.exists()


def test_refs_summarises_a_test_result_once_per_cache_key(e):
    res = {"cmd": "env -u VIRTUAL_ENV uv run pytest " + "tests/x.py " * 30, "cwd": "/c", "tree": "abcdef1234" * 4,
           "exit_code": 1, "passed": 5, "failed": 2, "skipped": 1}
    entry = f"tests/{testrun.cache_key(res['cwd'], res['tree'], res['cmd'])}.json"
    root = e.refs_dir("t1")
    (root / "tests").mkdir()
    for name in (entry, "impl.tests.json", "audit.tests.json"):
        (root / name).write_text(json.dumps(res, indent=2))
    (root / "lone.tests.json").write_text(json.dumps({**res, "cmd": "make"}))
    rows = {r["name"]: r["summary"] for r in task_refs(e, "t1", None)}
    assert sorted(rows) == ["lone.tests.json", entry]
    assert rows[entry].startswith("5 passed, 2 failed, 1 skipped, exit 1, tree abcdef12, cmd: env -u")
    assert rows[entry].endswith("… (also audit.tests.json, impl.tests.json)")
    assert task_refs(e, "t1", "impl.tests.json") == "refs/t1/impl.tests.json"


def test_a_resumed_review_without_an_increment_still_lists_the_full_diff(e):
    _report(e, "impl", "Swapped to LRU.")
    after = [{"item": "impl", "report": "t1.9", "summary": {"title": "Swapped."},
              "git": {"files": ["a.py"], "added": 1, "deleted": 0, "diff_ref": "refs/t1/impl.diff"}}]
    out = _prompt(e, "check", resume=True, after=after, yielded={}, delegated=None, handoff=None)
    assert "Your yield" in out and "`blast bb ref refs/t1/impl.diff`" in out


def test_a_worker_does_not_list_a_directors_decision_reports(e):
    _report(e, "audit", "Unrelated audit.")
    out = _prompt(e, "impl", materials=[{"item": "audit", "report": "t1.9", "summary": {"title": "Unrelated audit."}}])
    assert "Unrelated audit." not in out


def test_a_ref_symlinked_out_of_the_task_is_never_read_or_written_through(e, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("HOST SECRET")
    root = e.refs_dir("t1")
    for name in ("link.md", "impl.tests.json", "impl.report.md"):
        (root / name).symlink_to(secret)
    e.report_item("t1", "impl", "Done.", roles=ROLES, form={"tests": "ran"},
                  refs=[{"type": "file", "value": "refs/t1/link.md"}])
    out = _prompt(e, "check")
    assert "HOST SECRET" not in out and "link.md |" not in out and "refs/t1/impl.tests.json" not in out
    assert secret.read_text() == "HOST SECRET" and not (root / "impl.report.md").is_symlink()


def test_the_increment_replaces_a_symlink_instead_of_writing_through_it(e, repo, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("HOST SECRET")
    path = e.refs_dir("t1") / "check.incr.diff"
    path.symlink_to(secret)
    last = gittree.tree(str(repo))
    (repo / "a.py").write_text("two\n")
    got = review.increment(e, {"entries": _board(last)}, str(repo), "t1", "check", gittree.tree(str(repo)), ["impl"])
    assert got and not path.is_symlink() and "+two" in path.read_text() and secret.read_text() == "HOST SECRET"


def test_upstream_keys_that_look_alike_keep_their_own_report_and_increment(e, repo):
    keys = ["impl_review", "impl/review", "Impl_review"]
    after = [{"item": k, "report": f"t1.{n}", "summary": {"title": f"Report of {k}."}} for n, k in enumerate(keys)]
    out = _prompt(e, "check", after=after)
    refs = re.findall(r"`blast bb ref (\S+\.report\.md)`", out)
    assert len({r.lower() for r in refs}) == len(keys)
    for key, ref in zip(keys, refs):
        assert f"Report of {key}." in e.resolve_ref(ref)["content"]
    last = gittree.tree(str(repo))
    paths = []
    for key in keys:
        entries = [{**r, "item": key} if r.get("item") == "check" else r for r in _board(last)]
        paths.append(review.increment(e, {"entries": entries}, str(repo), "t1", key, last, ["impl"])["ref"])
    assert len({p.lower() for p in paths}) == len(keys) and all(e.resolve_ref(p) for p in paths)


def test_preview_matches_fresh_review_across_two_changes_without_publishing_refs(e, repo, monkeypatch):
    from blast.agents.prompting import preview_context
    from blast.setup.projects import add_root

    monkeypatch.setattr(manifest, "INLINE_CHARS", 8000)
    add_root(Path(e.root), TEST_PROJECT, str(repo))
    v1 = gittree.tree(str(repo))
    (repo / "a.py").write_text("one\ntwo\n")
    v2 = gittree.tree(str(repo))
    (repo / "a.py").write_text("one\ntwo\nthree\n")
    v3 = gittree.tree(str(repo))
    records = _board(v1) + [
        {"id": "t1#3", "action": "AGENT_STARTED", "item": "impl", "base_tree": v2},
        {"id": "t1#3f", "action": "AGENT_FINISHED", "started": "t1#3", "outcome": "ok"}]
    board = {"entries": records}
    _report(e, "impl", "Swap complete.")
    t = e.get_blackboard_state("t1")
    work = item_work(items_of(t["entries"])["check"], t)
    preview = preview_context(Path(e.root), TEST_PROJECT, "t1", work, role_def=e.fleet().roles["reviewer"], state=board)
    assert "+two" in preview and "+three" in preview
    assert not (e.refs_dir("t1") / "check.incr.diff").exists()
    increment = review.increment(e, board, str(repo), "t1", "check", v3, ["impl", "audit"])
    assert preview == _prompt(e, "check", increment=increment)


def test_explicit_preview_directory_is_final_even_for_worktree_task(e, repo, monkeypatch):
    from blast.agents.prompting import preview_context
    from blast.setup.projects import add_root

    add_root(Path(e.root), TEST_PROJECT, str(repo))
    v1 = gittree.tree(str(repo))
    monkeypatch.setattr(manifest, "INLINE_CHARS", 8000)
    other = repo.parent / "temporary"
    _git(repo, "worktree", "add", "--detach", str(other), "HEAD")
    (other / "a.py").write_text("one\nexplicit checkout\n")
    (repo / "a.py").write_text("one\ndefault checkout\n")
    _report(e, "impl", "Swap complete.")
    t = e.get_blackboard_state("t1")
    work = item_work(items_of(t["entries"])["check"], t)
    state = {"entries": _board(v1), "worktree": True}
    preview = preview_context(Path(e.root), TEST_PROJECT, "t1", work, role_def=e.fleet().roles["reviewer"],
                              state=state, cwd=str(other))
    assert "+explicit checkout" in preview and "+default checkout" not in preview
    assert not gittree.worktree_path(str(repo), "t1").exists()
    increment = review.increment(e, state, str(other), "t1", "check", gittree.tree(str(other)), ["impl", "audit"])
    assert preview == _prompt(e, "check", increment=increment)
