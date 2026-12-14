"""The disclosure ledger: what a run records as sent, what a session has read, and when a prompt is shortened."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from blast.agents import EXPLORER, ledger, review
from blast.agents import runner as agent_runner
from blast.agents.prompting import expanded_lines, item_work, worker_prompt
from blast.agents.runner import RoleSpec, RunAssignment, RunContext
from blast.core import gittree
from blast.core.items import Item, RoleTraits, items_of
from blast.core.projects import add_root
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), "reviewer": RoleTraits()}
OMITTED = "read in full earlier in this session"


def _run(n, session, outcome="ok", rows=(), reads=()):
    start = {"id": f"t1#{n}", "action": "AGENT_STARTED", "item": "work", "session_id": session,
             "disclosed": list(rows)}
    done = {"id": f"t1#{n}f", "action": "AGENT_FINISHED", "started": f"t1#{n}", "outcome": outcome,
            "session_id": session,
            "data": {"context": {"refs_read": [{"path": p, "chars": c, "reads": 1} for p, c in reads]}}}
    return [start] if outcome is None else [start, done]


def _row(name, level="line", **extra):
    return {"ref": f"refs/t1/{name}", "sha": name, "chars": 10, "level": level, **extra}


def test_only_what_an_ok_run_of_the_session_read_in_full_is_seen():
    entries = [
        *_run(1, "s", rows=[_row("read", report="t1.1"), _row("listed"), _row("inline", "full"),
                            _row("l1", "summary"), _row("rewritten"), {"item": "x", "level": "summary"}],
              reads=[("refs/t1/read", 10), ("refs/t1/rewritten", 11)]),
        *_run(2, "s", "error", rows=[_row("failed", "full")]),
        *_run(3, "s", "stopped", rows=[_row("interrupted", "full")]),
        *_run(4, "s", None, rows=[_row("unfinished", "full")]),
        *_run(5, "other", rows=[_row("elsewhere", "full")]),
    ]
    got = ledger.seen(entries, "s")
    assert got["materials"] == {("refs/t1/read", "read"), ("refs/t1/inline", "inline")}
    assert got["reports"] == {"t1.1": "refs/t1/read"}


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
    eng.report_item("t1", "up", "Upstream done.", roles=ROLES, form={"findings": "the finding"})
    eng.refs_dir("t1").mkdir(parents=True, exist_ok=True)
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
    seen = {"materials": {(r["ref"], r["sha"]) for r in first.disclosed if "ref" in r}, "reports": {}}
    out = worker_prompt(_ctx(eng, resume=True, seen=seen))
    row = next(l for l in out.splitlines() if l.startswith("- `up` REPORT"))
    assert row.split(" | ")[1:] == [OMITTED, "`blast bb ref refs/t1/up.report.md`"]
    for resume, known in ((False, seen), (False, None), (True, None)):
        assert OMITTED not in worker_prompt(_ctx(eng, resume=resume, seen=known)), (resume, known)
    changed = [{**_work(eng)["after"][0], "summary": {"title": "Upstream changed."}}]
    assert "Upstream changed." in worker_prompt(_ctx(eng, resume=True, seen=seen, after=changed))


def test_an_inlined_report_is_recorded_and_pointed_at_once_read(board):
    eng, _ = board
    expanded = [{"ref": "@up", "item": "up", "report": "t1.9", "summary": {"title": "Inline body."}}]
    ctx = _ctx(eng, resume=True, seen={"materials": set(), "reports": {}})
    assert "Inline body." in "\n".join(expanded_lines(expanded, ctx))
    assert ctx.disclosed == [{"item": "up", "report": "t1.9", "level": "summary"}]
    ctx.seen["reports"]["t1.9"] = "refs/t1/up.report.md"
    out = "\n".join(expanded_lines(expanded, ctx))
    assert "Inline body." not in out and "`blast bb ref refs/t1/up.report.md`" in out
    ctx.resume = False
    assert "Inline body." in "\n".join(expanded_lines(expanded, ctx))


# The agent: a resume fails when ``lose`` exists; else it reads the upstream report as the agent would.
AGENT = """
import contextlib, io, json, os, sys
from blast.cli import main
if sys.argv[2] == "1" and os.path.exists(sys.argv[3]):
    sys.exit("Error: No conversation found with session ID: " + sys.argv[1])
with contextlib.redirect_stdout(io.StringIO()):
    main(["bb", "ref", "refs/t1/up.report.md"])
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
                                RunAssignment(task="t1", cwd=str(root), work=_work(eng, yielded={}), item="work"), spec)

    assert run()["outcome"] == "ok"
    started = [e for e in eng.get_blackboard_state("t1")["entries"] if e["action"] == "AGENT_STARTED"][-1]
    up = next(r for r in started["disclosed"] if r["ref"] == "refs/t1/up.report.md")
    assert up["level"] == "line" and up["item"] == "up" and up["report"].startswith("t1.") and up["sha"]

    assert run()["resumed"] is True
    assert OMITTED in seen[-1][1]

    lose.write_text("")
    assert run()["subtype"] == "resume_failed"
    out = run()
    ctx, prompt = seen[-1]
    assert out["outcome"] == "ok" and out["resumed"] is False and ctx.rebuild and ctx.seen is None
    assert OMITTED not in prompt and "Upstream done." in prompt and "your own tests" in prompt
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
