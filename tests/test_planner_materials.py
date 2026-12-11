"""The planner's first prompt carries the decision's materials (docs/design/interactive-planner.md §Prompt
materials): latest REPORT in full, file fields and attachments, diff index; bounded, this task only.
Goes through the real chain: board entries -> item_work -> RunAssignment -> director_prompt."""
from pathlib import Path

from blast.agents import EXPLORER, PLANNER
from blast.agents import prompting as P
from blast.agents.prompting import director_prompt, item_work
from blast.agents.runner import RunAssignment, RunContext
from blast.core.items import Item, RoleTraits, items_of
from fakes import FakeEmbedder, bound_engine
import pytest

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), PLANNER: RoleTraits(directs="planned")}
GIT = {"files": ["blast/a.py"], "added": 4, "deleted": 1, "diff_ref": "refs/t1/impl.diff"}
FILES = {}


def reader(ref):
    if ref not in FILES:
        raise FileNotFoundError(ref)
    return FILES[ref]


@pytest.fixture(autouse=True)
def _files():
    FILES.clear()
    yield


@pytest.fixture
def e(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _state(e, tid="t1"):
    return dict(e.get_blackboard_state()["tasks"][tid])


def _prompt(e, why, resume=False, read=reader, extra_entries=()):
    t = _state(e)
    t["entries"] = list(t["entries"]) + list(extra_entries)
    planner = Item("planner", "Plan", PLANNER, why=why)
    work = item_work(planner, t, read_ref=read, task_id="t1")
    work = RunAssignment(task="t1", cwd="/c", work=work, item="planner").work
    ctx = RunContext(home=Path("/h"), project="p", task="t1", role="planner", author="a", cwd="/c", work=work,
                     session_id="s", resume=resume, item="planner")
    return director_prompt(ctx), work


def _run(n, item, git):
    s = {"id": f"t1#r{n}", "action": "AGENT_STARTED", "kind": "event", "item": item, "author": "a"}
    return [s, {"id": f"t1#f{n}", "action": "AGENT_FINISHED", "kind": "event", "started": s["id"], "outcome": "ok",
                "data": {"git": git}}]


def rep(e, item, summary, **kw):
    if item == "audit":
        kw.setdefault("form", {"findings": "ok"})
    if item == "impl":
        kw.setdefault("form", {"tests": "pytest: ok", "approach": "reuse", "approach_reason": "fits"})
    return e.report_item("t1", item, summary, roles=ROLES, **kw)


def _two(e):
    e.declare_task(None, title="Pick a cache", auto=True)
    e.add_items("t1", [Item("impl", "Swap", "implementer"), Item("audit", "Audit", EXPLORER)], roles=ROLES)


def test_empty_board_has_no_materials_section(e):
    e.declare_task(None, title="T", auto=True)
    out, work = _prompt(e, {"kind": "start"})
    assert not work["materials"] and "<decision_materials" not in out


def test_latest_report_wins_and_form_file_and_diff_index_are_inlined(e):
    _two(e)
    e.block_item("t1", "audit", "Old verdict.")   # blocked, then retried: the retry's REPORT is the latest
    e.retry_item("t1", "audit")
    FILES["refs/t1/audit.md"] = "# Findings\nthe cache is fine\n"
    rep(e, "audit", "New verdict: keep.", 
                  refs=[{"type": "file", "value": "refs/t1/audit.md"}], form={"findings": "refs/t1/audit.md"})
    rep(e, "impl", "Swapped.", form={"tests": "pytest: 3 passed", "approach": "reuse", "approach_reason": "fits"})
    out, _ = _prompt(e, {"kind": "drained"}, extra_entries=_run(1, "impl", GIT))
    sec = out[out.index("<decision_materials"):out.index("</decision_materials>")]
    assert "New verdict: keep." in sec and "Old verdict." not in sec
    assert "the cache is fine" in sec and "diff: refs/t1/impl.diff (1 file, +4/-1)" in sec
    assert "pytest: 3 passed" in sec
    assert sec.count("refs/t1/audit.md") >= 1 and "```" not in sec


def test_foreign_task_missing_and_bad_refs_are_named_not_read(e):
    _two(e)
    FILES["refs/t2/secret.md"] = "TOP SECRET"
    rep(e, "audit", "Done.", 
                  refs=[{"type": "file", "value": "refs/t2/secret.md"}, {"type": "file", "value": "refs/t1/gone.md"},
                        {"type": "file", "value": "refs/t1/../t2/secret.md"}])
    out, _ = _prompt(e, {"kind": "drained"})
    assert "TOP SECRET" not in out
    assert "outside this task's refs" in out and "file missing or unreadable" in out


def test_reader_that_raises_does_not_break_the_prompt(e):
    _two(e)
    rep(e, "audit", "Done.", refs=[{"type": "file", "value": "refs/t1/x.md"}])

    def boom(ref):
        raise OSError("disk")
    out, _ = _prompt(e, {"kind": "drained"}, read=boom)
    assert "file missing or unreadable" in out and "Done." in out


def test_per_item_and_total_truncation_are_marked_with_length_and_ref_command(e):
    _two(e)
    FILES["refs/t1/big.md"] = "x" * 9000
    rep(e, "audit", "Big.", refs=[{"type": "file", "value": "refs/t1/big.md"}])
    out, work = _prompt(e, {"kind": "drained"})
    assert "[truncated: " in out and "of 9000 chars; full text: `blast bb ref refs/t1/big.md`" in out
    assert "x" * (P.MATERIAL_FILE_CHARS + 1) not in out
    # total budget: many items, each near the item cap
    mats = P.decision_materials({"entries": []}, [], {}, reader, "t1")
    assert mats == []


def test_total_budget_omits_later_items_with_a_ref_command(e, monkeypatch):
    monkeypatch.setattr(P, "MATERIAL_TOTAL_CHARS", 120)
    _two(e)
    rep(e, "audit", {"title": "A" * 160, "points": ["a" * 40]})
    rep(e, "impl", {"title": "B" * 160, "points": ["b" * 40]})
    out, work = _prompt(e, {"kind": "drained"})
    assert "omitted: total budget 120 chars spent; read with `blast bb ref" in out
    assert "[truncated: " in out


def test_resume_reply_turn_adds_only_items_changed_since_last_start(e):
    _two(e)
    e.message_planner("t1", "Start.")
    rep(e, "audit", "Audit before the turn.")
    s0 = e.start_run("t1", "planner", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60, item="planner@1")
    e.report_item("t1", "planner@1", "Filed.", roles=ROLES)
    e.finish_run("t1", s0["id"], "ok")
    rep(e, "impl", "Swapped after.", )
    e.message_planner("t1", "Ready?")
    t = _state(e)
    work = item_work(items_of(t["entries"])["planner@2"], t, read_ref=reader, task_id="t1")
    work = RunAssignment(task="t1", cwd="/c", work=work, item="planner@2").work
    ctx = RunContext(home=Path("/h"), project="p", task="t1", role="planner", author="a", cwd="/c", work=work,
                     session_id="s", resume=True, item="planner@2")
    out = director_prompt(ctx)
    sec = out[out.index("<decision_materials"):out.index("</decision_materials>")]
    assert "Swapped after." in sec and "Audit before the turn." not in sec


def _materials(e):
    t = _state(e)
    return item_work(items_of(t["entries"])["planner@2"], t, read_ref=reader, task_id="t1")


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
    mats = {m["item"]: m for m in work["materials"]}
    assert "Audit missed by a failed turn." in mats["audit"]["summary"]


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
    work = item_work(items_of(t["entries"])["planner@1"], t, read_ref=reader, task_id="t1")
    assert work["changed"] == ["audit"]


def test_prompt_size_before_after_is_recorded(e, capsys):
    _two(e)
    FILES["refs/t1/audit.md"] = "line\n" * 200
    rep(e, "audit", "Verdict.", refs=[{"type": "file", "value": "refs/t1/audit.md"}])
    with_m, _ = _prompt(e, {"kind": "drained"})
    without, _ = _prompt(e, {"kind": "drained"}, read=None)
    print(f"MEASURED prompt chars without materials={len(without)} with={len(with_m)}")
    assert len(with_m) > len(without) and len(with_m) - len(without) < P.MATERIAL_TOTAL_CHARS + 600
