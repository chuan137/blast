"""Static inlining under the materials list: what gets a body, what the ledger and the read statistics make
of it, and the planner that is over budget."""
from pathlib import Path

import pytest

from blast.agents import EXPLORER, PLANNER, ledger, manifest
from blast.agents.prompting import director_prompt, item_work, worker_prompt
from blast.agents.runner import RunAssignment, RunContext
from blast.core import run_context, telemetry
from blast.core.items import Item, RoleTraits, items_of
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), PLANNER: RoleTraits(directs="planned")}
FINDINGS = "FINDING " * 60


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task("t1", title="Inline", auto=True)
    eng.add_items("t1", [Item("up", "Up", EXPLORER), Item("work", "Work", EXPLORER, after=("up",))], roles=ROLES)
    eng.report_item("t1", "up", "Upstream done.", roles=ROLES, form={"findings": "the upstream finding"})
    eng.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (eng.refs_dir("t1") / "review.md").write_text(FINDINGS + "\n")
    return eng


def _ctx(e, work, role=EXPLORER, resume=False, seen=None, item="work"):
    work = RunAssignment(task="t1", cwd="/c", work=work, item=item).work
    return RunContext(home=Path(e.root), project=TEST_PROJECT, task="t1", role=role, author="a", cwd="/c",
                      work=work, session_id="s", resume=resume, item=item, seen=seen)


def _work(e, **extra):
    t = e.get_blackboard_state("t1")
    return {**item_work(items_of(t["entries"])["work"], t), **extra}


def _failed_handoff():
    return {"check": {"summary": {"title": "Fail."}, "refs": [], "form": {
        "verdict": "fail", "findings": {"type": "file", "value": "refs/t1/review.md", "preview": "F", "chars": 480}}}}


def _full(ctx):
    return {r["ref"]: r for r in ctx.disclosed if r.get("level") == "full"}


def test_new_material_is_inlined_and_counts_as_read_in_full(e):
    ctx = _ctx(e, _work(e))
    out = worker_prompt(ctx)
    row = next(l for l in out.splitlines() if l.startswith("- `up` REPORT"))
    assert row.endswith("| full text below (`refs/t1/up.report.md`)") and "    findings: the upstream finding" in out
    sent = _full(ctx)["refs/t1/up.report.md"]
    done = [{"id": "t1#1", "action": "AGENT_STARTED", "session_id": "s", "disclosed": ctx.disclosed},
            {"id": "t1#1f", "action": "AGENT_FINISHED", "started": "t1#1", "outcome": "ok", "session_id": "s"}]
    assert (sent["ref"], sent["sha"]) in ledger.seen(done, "s")
    again = worker_prompt(_ctx(e, _work(e), resume=True, seen=ledger.seen(done, "s")))
    assert "read in full earlier in this session" in again and "the upstream finding" not in again


def test_failed_findings_are_inlined_first_and_the_rest_stays_a_row(e, monkeypatch):
    monkeypatch.setattr(manifest, "INLINE_CHARS", len(FINDINGS) + 10)
    for resume in (False, True):
        ctx = _ctx(e, _work(e, handoff=_failed_handoff()), resume=resume)
        out = worker_prompt(ctx)
        assert set(_full(ctx)) == {"refs/t1/review.md"} and FINDINGS.strip() in out, resume
        assert "`blast bb ref refs/t1/up.report.md`" in out, resume
    # a resumed rework with nothing it waits for still gets them
    ctx = _ctx(e, _work(e, handoff=_failed_handoff(), after=[]), resume=True)
    assert FINDINGS.strip() in worker_prompt(ctx)


def test_a_body_over_the_budget_is_not_cut(e, monkeypatch):
    monkeypatch.setattr(manifest, "INLINE_CHARS", 20)
    ctx = _ctx(e, _work(e, handoff=_failed_handoff()))
    out = worker_prompt(ctx)
    assert not _full(ctx) and "full text below" not in out and "Bodies are not included here" in out


def test_an_over_budget_planner_gets_titles_and_rows_only(e):
    t = e.get_blackboard_state("t1")
    for kind, inlined in (("drained", True), ("over_budget", False)):
        work = item_work(Item("planner", "Plan", PLANNER, why={"kind": kind}), t)
        ctx = _ctx(e, work, role=PLANNER, item="planner")
        out = director_prompt(ctx)
        assert "Upstream done." in out and "up.report.md" in out, kind
        assert bool(_full(ctx)) is inlined and ("full text below" in out) is inlined, kind


def test_an_over_budget_wake_with_a_pending_reply_inlines_nothing(e):
    t = e.get_blackboard_state("t1")
    for kind, inlined in (("drained", True), ("over_budget", False)):
        work = item_work(Item("planner", "Plan", PLANNER, why={"kind": kind}), t)
        work["reply"] = {"reply": "t1.9", "text": "How far is it?", "pending": True}
        for resume in (False, True):
            ctx = _ctx(e, work, role=PLANNER, item="planner", resume=resume)
            out = director_prompt(ctx)
            assert "How far is it?" in out and "up.report.md" in out, (kind, resume)
            assert ("full text below" in out) is inlined and bool(_full(ctx)) is inlined, (kind, resume)


def _finished(reads, disclosed):
    started = {"id": "t1#1", "action": "AGENT_STARTED", "disclosed": disclosed}
    done = {"id": "t1#1f", "action": "AGENT_FINISHED", "started": "t1#1",
            "data": {"context": {"refs_listed": 0, "refs_read": reads}}}
    return telemetry.run_health([started, done])["t1#1"]["refs_read"]


def test_read_statistics_count_each_version_of_a_path(e, monkeypatch):
    board = e.board_file("t1")
    run_context.start(board, "t1#1")
    for content in ["inlined"] * 10 + ["rewritten!"]:
        run_context.record_run(e, "t1", "t1#1", "refs/t1/a", content)
    reads = run_context.summary(board, "t1#1")["refs_read"]
    assert reads[0]["reads"] == 11
    full = [{"ref": "refs/t1/a", "sha": run_context.fingerprint("inlined"), "level": "full"}]
    row, = _finished(reads, full)
    assert (row["reads"], row["chars"], row["shas"]) == (1, 10, [run_context.fingerprint("rewritten!")])
    # records without fingerprints, or without per-version counts, are not known to be the inlined text
    for old in ({"path": "refs/t1/a", "reads": 3, "chars": 7},
                {"path": "refs/t1/a", "reads": 3, "chars": 7, "shas": [full[0]["sha"], "other"]}):
        assert _finished([old], full) == [old]


def test_read_statistics_skip_what_was_inlined():
    sha, other = run_context.fingerprint("a"), run_context.fingerprint("b")
    reads = [{"path": "refs/t1/a", "reads": 20, "chars": 1, "shas": [sha]},
             {"path": "refs/t1/b", "reads": 1, "chars": 1, "shas": [other]},
             {"path": "refs/t1/c", "reads": 1, "chars": 1, "shas": [other]}]
    started = {"id": "t1#1", "action": "AGENT_STARTED", "disclosed": [
        {"ref": "refs/t1/a", "sha": sha, "level": "full"}, {"ref": "refs/t1/b", "sha": sha, "level": "full"},
        {"ref": "refs/t1/c", "sha": other, "level": "line"}]}
    data = {"context": {"refs_listed": 0, "refs_read": reads}}
    entries = [started, {"id": "t1#1f", "action": "AGENT_FINISHED", "started": "t1#1", "data": data}]
    # a: inlined; b: the file had changed since, so the read is a real one; c: only listed
    assert [r["path"] for r in telemetry.run_health(entries)["t1#1"]["refs_read"]] == ["refs/t1/b", "refs/t1/c"]
    assert "ref_storm" not in telemetry.run_warnings(data, started)
