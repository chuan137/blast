"""The disclosure ledger: what a run records as sent, what a session has read, and when a prompt is shortened."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from blast.agents import EXPLORER, ledger, manifest, review
from blast.agents import runner as agent_runner
from blast.agents.prompting import expanded_lines, item_work, worker_prompt
from blast.agents.runner import RoleSpec, RunAssignment, RunContext
from blast.core import gittree, run_context
from blast.core.items import Item, RoleTraits, items_of
from blast.setup.projects import add_root
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), "reviewer": RoleTraits()}
OMITTED = "read in full earlier in this session"


def _run(n, session, outcome="ok", rows=(), reads=()):
    start = {"id": f"t1#{n}", "action": "AGENT_STARTED", "item": "work", "session_id": session,
             "disclosed": list(rows)}
    done = {"id": f"t1#{n}f", "action": "AGENT_FINISHED", "started": f"t1#{n}", "outcome": outcome,
            "session_id": session,
            "data": {"context": {"refs_read": [{"path": p, "shas": [h], "reads": 1} for p, h in reads]}}}
    return [start] if outcome is None else [start, done]


def _row(name, level="line", **extra):
    return {"ref": f"refs/t1/{name}", "sha": name, "level": level, **extra}


def test_only_what_an_ok_run_of_the_session_read_in_full_is_seen():
    entries = [
        *_run(1, "s", rows=[_row("read"), _row("listed"), _row("inline", "full"),
                            _row("l1", "summary"), _row("rewritten"), {"item": "x", "level": "summary"}],
              reads=[("refs/t1/read", "read"), ("refs/t1/rewritten", "other")]),
        *_run(2, "s", "error", rows=[_row("failed", "full")]),
        *_run(3, "s", "stopped", rows=[_row("interrupted", "full")]),
        *_run(4, "s", None, rows=[_row("unfinished", "full")]),
        *_run(5, "other", rows=[_row("elsewhere", "full")]),
    ]
    assert ledger.seen(entries, "s") == {("refs/t1/read", "read"), ("refs/t1/inline", "inline")}


@pytest.fixture(autouse=True)
def list_only(monkeypatch):
    """These cases are about the list rows; inlined bodies have their own cases (test_inline.py)."""
    monkeypatch.setattr(manifest, "INLINE_CHARS", 0)


@pytest.fixture
def board(tmp_path):
    """Items ``up`` (reported) and ``work`` after it, which left a test result of its own."""
    root = tmp_path / "root"
    root.mkdir()
    eng = bound_engine(str(tmp_path / "home"), embedder=FakeEmbedder())
    add_root(tmp_path / "home", TEST_PROJECT, str(root))
    eng.declare_task("t1", title="Ledger", auto=True)
    eng.add_items("t1", [Item("up", "Up", EXPLORER), Item("work", "Work", EXPLORER, after=("up",))],
                  roles=ROLES, author="human")
    eng.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (eng.refs_dir("t1") / "design.md").write_text(
        "---\ntitle: Design\ndescription: Check the expiry policy.\n---\nDetailed measurements")
    eng.report_item("t1", "up", "Upstream done.", roles=ROLES, form={"findings": "the finding"},
                    refs=[{"type": "file", "value": "refs/t1/design.md"}])
    (eng.refs_dir("t1") / "work.tests.json").write_text('{"cmd": "make", "exit_code": 0}')
    return eng, root


def _work(eng, **extra):
    t = eng.get_blackboard_state("t1")
    return {**item_work(items_of(t["entries"])["work"], t), **extra}


def _ctx(eng, *, resume, seen=None, **extra):
    work = RunAssignment(task="t1", cwd="/c", work=_work(eng, yielded={}, **extra), item="work").work
    return RunContext(home=Path(eng.root), project=TEST_PROJECT, task="t1", role=EXPLORER, author="a", cwd="/c",
                      work=work, session_id="s", resume=resume, item="work", seen=seen)


def test_only_a_resumed_prompt_shortens_what_the_session_read(board):
    eng, _ = board
    first = _ctx(eng, resume=False)
    worker_prompt(first)
    seen = {(r["ref"], r["sha"]) for r in first.disclosed if "ref" in r}
    out = worker_prompt(_ctx(eng, resume=True, seen=seen))
    row = next(l for l in out.splitlines() if l.startswith("- `up` REPORT"))
    assert row.split(" | ")[1:] == [OMITTED, "`blast bb ref refs/t1/up.report.md`"]
    for resume, known in ((False, seen), (False, None), (True, None)):
        assert OMITTED not in worker_prompt(_ctx(eng, resume=resume, seen=known)), (resume, known)
    changed = [{**_work(eng)["after"][0], "summary": {"title": "Upstream changed."}}]
    assert "Upstream changed." in worker_prompt(_ctx(eng, resume=True, seen=seen, after=changed))


def test_a_read_of_other_content_of_the_same_length_is_not_seen(board, monkeypatch):
    eng, _ = board
    first = _ctx(eng, resume=False)
    worker_prompt(first)
    row = next(r for r in first.disclosed if r.get("ref") == "refs/t1/up.report.md")
    path = eng.refs_dir("t1") / "up.report.md"
    listed = path.read_text()
    path.write_text(listed.replace("Upstream done.", "Upstream gone."))
    sid = eng.start_run("t1", EXPLORER, lambda *_: {"pid": 0, "session_id": "s", "disclosed": [row]}, timeout=60,
                        item="work")["id"]
    for name, value in (("BLAST_TASK", "t1"), ("BLAST_PROJECT", eng.project_id), ("BLAST_RUN_ID", sid)):
        monkeypatch.setenv(name, value)
    run_context.record(eng, row["ref"], path.read_text())
    eng.finish_run("t1", sid, "ok", session_id="s")
    path.write_text(listed)
    assert not ledger.seen(eng.get_blackboard_state("t1")["entries"], "s")


def test_what_a_reply_points_at_stays_expanded_in_a_resumed_prompt(board):
    eng, _ = board
    expanded = [{"ref": "@up", "item": "up", "report": "t1.9", "summary": {"title": "Inline body."}}]
    ctx = _ctx(eng, resume=True, seen={("refs/t1/up.report.md", "any")})
    assert "Inline body." in "\n".join(expanded_lines(expanded, ctx))
    assert ctx.disclosed == [{"item": "up", "report": "t1.9", "level": "summary"}]


# The agent: a resume fails when ``lose`` exists; else it reads the upstream report as the agent would.
AGENT = """
import contextlib, io, json, os, sys
from blast.cli import main
if sys.argv[2] == "1" and os.path.exists(sys.argv[3]):
    sys.exit("Error: No conversation found with session ID: " + sys.argv[1])
with contextlib.redirect_stdout(io.StringIO()):
    main(["bb", "ref", "refs/t1/up.report.md"])
    main(["bb", "ref", "refs/t1/design.md"])
print(json.dumps({"session_id": sys.argv[1]}))
"""


def test_a_session_that_cannot_be_resumed_is_rebuilt_in_full(board, tmp_path):
    eng, root = board
    lose, seen = tmp_path / "lose", []

    def command(ctx):
        seen.append((ctx, worker_prompt(ctx)))
        return [sys.executable, "-c", AGENT, ctx.session_id, "1" if ctx.resume else "0", str(lose)]

    def env(ctx):
        return {**os.environ, "BLAST_HOME": str(ctx.home), "BLAST_PROJECT": ctx.project, "BLAST_TASK": ctx.task,
                "BLAST_ITEM": ctx.item}

    spec = RoleSpec(name=EXPLORER, author="claude-explorer", timeout=30.0, env=env, command=command)

    def run():
        return agent_runner.run(Path(eng.root), TEST_PROJECT,
                                RunAssignment(task="t1", cwd=str(root), work=_work(eng), item="work"), spec)

    assert run()["outcome"] == "ok"
    assert seen[-1][1].count("Check the expiry policy.") == 1
    assert "Detailed measurements" not in seen[-1][1]
    started = [e for e in eng.get_blackboard_state("t1")["entries"] if e["action"] == "AGENT_STARTED"][-1]
    up = next(r for r in started["disclosed"] if r["ref"] == "refs/t1/up.report.md")
    from blast.core.ref_header import ref_header
    assert ref_header(eng.resolve_ref(up["ref"])["content"]) == f"REPORT {up['report']} — Upstream done."
    assert up["level"] == "line" and up["item"] == "up" and up["report"].startswith("t1.") and up["sha"]

    eng.yield_items("t1", "work", [Item("try", "Try", EXPLORER)], roles=ROLES, author="claude-explorer")
    eng.report_item("t1", "try", "The child's answer.", roles=ROLES, form={"findings": "a"})
    assert run()["resumed"] is True
    for ref in ("up.report.md", "design.md"):
        assert f"{OMITTED} | `blast bb ref refs/t1/{ref}`" in seen[-1][1]
    assert "Check the expiry policy." not in seen[-1][1]
    eng.yield_items("t1", "work", [Item("again", "Again", EXPLORER)], roles=ROLES, author="claude-explorer")
    eng.report_item("t1", "again", "The second answer.", roles=ROLES, form={"findings": "b"})

    lose.write_text("")
    assert run()["subtype"] == "resume_failed"
    out = run()
    ctx, prompt = seen[-1]
    assert out["outcome"] == "ok" and out["resumed"] is False and ctx.rebuild and ctx.seen is None
    assert prompt.count("Check the expiry policy.") == 1
    assert "Detailed measurements" not in prompt
    assert OMITTED not in prompt and "Upstream done." in prompt and "your own tests" in prompt
    assert "The second answer." in prompt  # the return the lost resume was given
    assert "`blast bb ref refs/t1/up.report.md`" in prompt


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                   capture_output=True)


def test_a_review_increment_covers_every_round_since_the_last_review(board):
    """Two reviews with several implementer rounds between them; a middle round brings in a regression."""
    eng, repo = board
    _git(repo, "init", "-q")
    for name in ("a.py", "b.py"):
        (repo / name).write_text("ok\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    entries, n = [], 0

    def ran(item, outcome="ok", files=(), report=False, **start):
        nonlocal n
        n += 1
        entries.append({"id": f"t1#{n}", "action": "AGENT_STARTED", "item": item, **start})
        if report:
            entries.append({"id": f"t1.{n}", "action": "REPORT", "item": item})
        entries.append({"id": f"t1#{n}f", "action": "AGENT_FINISHED", "started": f"t1#{n}", "outcome": outcome,
                        "data": {"git": {"files": [{"path": p} for p in files]}}})

    ran("impl", files=["a.py"])
    ran("check", report=True, base_tree=gittree.tree(str(repo)))
    (repo / "b.py").write_text("ok\nREGRESSION\n")
    ran("impl", files=["b.py"])
    ran("check", "error", base_tree=gittree.tree(str(repo)))  # a failed review is no baseline
    (repo / "a.py").write_text("ok\nlater fix\n")
    ran("impl", files=["a.py"])

    got = review.increment(eng, {"entries": entries, "run_id": "t1#99"}, str(repo), "t1", "check",
                           gittree.tree(str(repo)), ["impl"])
    ctx = _ctx(eng, resume=True, seen={"materials": set(), "reports": {}})
    ctx.increment = got
    assert f"`blast bb ref {got['ref']}`" in worker_prompt(ctx)
    text = eng.resolve_ref(got["ref"])["content"]
    assert "+REGRESSION" in text and "+later fix" in text
    assert next(r for r in ctx.disclosed if r["ref"] == got["ref"])["base"] == got["base"]
