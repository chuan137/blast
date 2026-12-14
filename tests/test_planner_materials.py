"""The planner's first prompt lists the decision's materials: one row per report, diff and file, each
with a command that reads it; bounded, this task only.
Goes through the real chain: board entries -> item_work -> RunAssignment -> director_prompt."""
from pathlib import Path

from blast.agents import EXPLORER, PLANNER
from blast.agents import manifest
from blast.agents.prompting import director_prompt, item_work
from blast.agents.runner import RunAssignment, RunContext
from blast.core.items import Item, RoleTraits, items_of
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine
import pytest

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), PLANNER: RoleTraits(directs="planned")}
GIT = {"files": ["blast/a.py"], "added": 4, "deleted": 1, "diff_ref": "refs/t1/impl.diff"}


@pytest.fixture(autouse=True)
def list_only(monkeypatch):
    """These cases are about the list rows; inlined bodies have their own cases (test_inline.py)."""
    monkeypatch.setattr(manifest, "INLINE_CHARS", 0)


@pytest.fixture
def e(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _state(e, tid="t1"):
    return dict(e.get_blackboard_state()["tasks"][tid])


def _render(e, work, item="planner", resume=False):
    work = RunAssignment(task="t1", cwd="/c", work=work, item=item).work
    return director_prompt(RunContext(home=Path(e.root), project=TEST_PROJECT, task="t1", role="planner", author="a",
                                      cwd="/c", work=work, session_id="s", resume=resume, item=item))


def _prompt(e, why, extra_entries=()):
    t = _state(e)
    t["entries"] = list(t["entries"]) + list(extra_entries)
    work = item_work(Item("planner", "Plan", PLANNER, why=why), t)
    return _render(e, work), work


def _listed(out):
    return out[out.index("<materials"):out.index("</materials>")]


def _run(n, item, git):
    s = {"id": f"t1#r{n}", "action": "AGENT_STARTED", "kind": "event", "item": item, "author": "a"}
    return [s, {"id": f"t1#f{n}", "action": "AGENT_FINISHED", "kind": "event", "started": s["id"], "outcome": "ok",
                "data": {"git": git}}]


def rep(e, item, summary, **kw):
    if item == "audit":
        kw.setdefault("form", {"findings": "ok"})
    if item == "impl":
        kw.setdefault("form", {"tests": "pytest: ok"})
    return e.report_item("t1", item, summary, roles=ROLES, **kw)


def _two(e):
    e.declare_task(None, title="Pick a cache", auto=True)
    e.add_items("t1", [Item("impl", "Swap", "implementer"), Item("audit", "Audit", EXPLORER)], roles=ROLES)
    e.refs_dir("t1").mkdir(parents=True, exist_ok=True)


def test_empty_board_has_no_materials_section(e):
    e.declare_task(None, title="T", auto=True)
    out, work = _prompt(e, {"kind": "start"})
    assert not work["materials"] and "<materials" not in out


def test_latest_report_wins_and_its_files_and_diff_are_listed_not_inlined(e):
    _two(e)
    e.block_item("t1", "audit", "Old verdict.")   # blocked, then retried: the retry's REPORT is the latest
    e.retry_item("t1", "audit")
    (e.refs_dir("t1") / "audit.md").write_text("# Findings\nthe cache is fine\n")
    rep(e, "audit", "New verdict: keep.", refs=[{"type": "file", "value": "refs/t1/audit.md"}],
        form={"findings": "refs/t1/audit.md"})
    rep(e, "impl", "Swapped.", form={"tests": "pytest: 3 passed"})
    (e.refs_dir("t1") / "impl.diff").write_text("diff --git a/blast/a.py b/blast/a.py\n")
    out, _ = _prompt(e, {"kind": "drained"}, extra_entries=_run(1, "impl", GIT))
    sec = _listed(out)
    assert "New verdict: keep." in sec and "Old verdict." not in sec
    assert "| 1 files, +4/-1 | 37 B | `blast bb ref refs/t1/impl.diff`" in sec
    assert "# Findings the cache is fine" in sec and "`blast bb ref refs/t1/audit.md`" in sec
    assert "pytest: 3 passed" not in sec
    assert "pytest: 3 passed" in (e.refs_dir("t1") / "impl.report.md").read_text()


def test_foreign_task_and_bad_refs_are_not_listed_and_a_missing_file_says_so(e):
    _two(e)
    rep(e, "audit", "Done.",
        refs=[{"type": "file", "value": "refs/t2/secret.md"}, {"type": "file", "value": "refs/t1/gone.md"},
              {"type": "file", "value": "refs/t1/../t2/secret.md"}])
    out, _ = _prompt(e, {"kind": "drained"})
    sec = _listed(out)
    assert "secret.md" not in sec
    assert "(unreadable) | missing | `blast bb ref refs/t1/gone.md`" in sec


def test_the_row_budget_cuts_attached_files_but_never_a_report(e, monkeypatch):
    monkeypatch.setattr(manifest, "MANIFEST_ROWS", 3)
    _two(e)
    names = [f"refs/t1/f{i}.md" for i in range(4)]
    rep(e, "audit", "Audit done.", refs=[{"type": "file", "value": n} for n in names])
    rep(e, "impl", "Swapped.")
    out, _ = _prompt(e, {"kind": "drained"})
    sec = _listed(out)
    assert "Audit done." in sec and "Swapped." in sec
    assert "refs/t1/f0.md" in sec and "refs/t1/f1.md" not in sec
    assert "3 more not listed: see `blast bb refs`." in sec


def test_resume_reply_turn_adds_only_items_changed_since_last_start(e):
    _two(e)
    e.message_planner("t1", "Start.")
    rep(e, "audit", "Audit before the turn.")
    s0 = e.start_run("t1", "planner", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60, item="planner@1")
    e.report_item("t1", "planner@1", "Filed.", roles=ROLES)
    e.finish_run("t1", s0["id"], "ok")
    rep(e, "impl", "Swapped after.")
    e.message_planner("t1", "Ready?")
    t = _state(e)
    sec = _listed(_render(e, item_work(items_of(t["entries"])["planner@2"], t), item="planner@2", resume=True))
    assert "changed since your last run | Swapped after." in sec and "Audit before the turn." not in sec


def _materials(e):
    t = _state(e)
    return item_work(items_of(t["entries"])["planner@2"], t)


def test_failed_planner_run_does_not_advance_the_changed_boundary(e):
    _two(e)
    e.message_planner("t1", "Start.")
    s0 = e.start_run("t1", "planner", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60, item="planner@1")
    e.finish_run("t1", s0["id"], "ok")
    rep(e, "audit", "Audit missed by a failed turn.")
    s1 = e.start_run("t1", "planner", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60, item="planner@1")
    e.finish_run("t1", s1["id"], "error")
    rep(e, "impl", "Swapped later.")
    e.message_planner("t1", "Ready?")
    work = _materials(e)
    assert "audit" in work["changed"] and "impl" in work["changed"]
    assert {m["item"] for m in work["materials"]} >= {"audit", "impl"}


def test_comment_run_does_not_advance_the_changed_boundary(e):
    _two(e)
    e.message_planner("t1", "Start.")
    s0 = e.start_run("t1", "planner", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60, item="planner@1")
    e.finish_run("t1", s0["id"], "ok")
    rep(e, "audit", "Audit after the last real turn.")
    t = _state(e)
    c = {"id": "t1#c1", "action": "AGENT_STARTED", "kind": "event", "item": "planner@1", "author": "a",
         "work": {"kind": "comment"}}
    f = {"id": "t1#c1f", "action": "AGENT_FINISHED", "kind": "event", "started": "t1#c1", "outcome": "ok"}
    t["entries"] = list(t["entries"]) + [c, f]
    work = item_work(items_of(t["entries"])["planner@1"], t)
    assert work["changed"] == ["audit"]
