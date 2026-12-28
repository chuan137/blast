"""One materials list per prompt (t187 U3, spec §4 P3 and §5 behaviors 1-6, decision t187.10).

The list is ``<materials>``: catch-up changes, the task's decisions (workers) or task index (other
readers), reports and attached files share one row budget, and each material is listed once.
Cases go through the real prompt builders: ``director_prompt`` and ``worker_prompt``."""
import re
from pathlib import Path

import pytest

from blast.agents import EXPLORER, PLANNER, manifest
from blast.agents.context import format_context, task_context
from blast.agents.prompting import director_prompt, item_work, worker_prompt
from blast.agents.runner import RunAssignment, RunContext
from blast.core.common import summary_of
from blast.core.items import Item, RoleTraits, items_of
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine
from handoff_checks import note_path, record_id

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), PLANNER: RoleTraits(directs="planned")}
BODY = "---\ntitle: Evidence\ndescription: Sized for the list.\n---\n" + "evidence line\n" * 3


@pytest.fixture
def e(tmp_path):
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task("t1", title="Unify", auto=True)
    eng.add_items("t1", [Item("up", "Up", EXPLORER), Item("work", "Work", "implementer", after=("up",)),
                         Item("more", "More", EXPLORER), Item("later", "Later", "implementer", after=("more",))],
                  roles=ROLES)
    eng.refs_dir("t1").mkdir(parents=True, exist_ok=True)
    (eng.refs_dir("t1") / "a.md").write_text(BODY)
    eng.report_item("t1", "up", "Upstream done.", roles=ROLES, form={"findings": "ok"},
                    refs=[{"type": "file", "value": "refs/t1/a.md"}])
    eng.reply_task("t1", "Keep isolation", item="work")
    return eng


def _worker(e, work=None, item="work", resume=False):
    state = e.get_blackboard_state("t1")
    base = item_work(items_of(state["entries"])[item], state)
    assignment = RunAssignment(task="t1", cwd="/c", work={**base, **(work or {})}, item=item).work
    ctx = RunContext(home=Path(e.root), project=TEST_PROJECT, task="t1", role="implementer", author="a", cwd="/c",
                     work=assignment, session_id="s", resume=resume, item=item, board_state=state)
    return worker_prompt(ctx)


def _director(e, item, resume=False):
    state = e.get_blackboard_state("t1")
    work = RunAssignment(task="t1", cwd="/c", work=item_work(items_of(state["entries"])[item], state),
                         item=item).work
    ctx = RunContext(home=Path(e.root), project=TEST_PROJECT, task="t1", role="planner", author="a", cwd="/c",
                     work=work, session_id="s", resume=resume, item=item, board_state=state)
    return director_prompt(ctx)


def _materials(out):
    """The text of the single ``<materials>`` block, '' when there is none."""
    if "<materials" not in out:
        return ""
    return out[out.index("<materials"):out.index("</materials>") + len("</materials>")]


def _rows(out):
    """List rows in every list block: a line starting ``- `` or ``### `` inside a ``<materials>`` or
    ``<changes>`` block."""
    count = 0
    for tag in ("materials", "changes"):
        for body in re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", out, re.S):
            count += sum(1 for line in body.splitlines() if line.startswith(("- ", "### ")))
    return count


def _catch_up(n, summary="Catch-up {}"):
    # Ids start at t1.20: the fixture's real board records (t1.1 to about t1.12) must not collide with these.
    return {"from": "t1.1", "to": f"t1.{n + 20}", "scope": None,
            "messages": [{"id": f"t1.{i + 20}", "item": "up", "action": "REPORT", "summary": summary.format(i),
                          "refs": []} for i in range(n)]}


# Case 1: one list block, and no separate changes, task index or decisions blocks.

def test_a_worker_gets_one_materials_block_with_catch_up_upstream_and_decisions(e):
    out = _worker(e, {"transfer": {"owner": "implementer", "changes": _catch_up(1, "Catch-up landed.")}})
    assert out.count("<materials") == 1 and out.count("</materials>") == 1
    for tag in ("changes", "task_index", "decisions"):
        assert f"<{tag}" not in out, tag
    assert "Catch-up landed." in _materials(out) and "Upstream done." in _materials(out)


def test_a_planner_gets_one_materials_block_with_its_task_index(e):
    e.message_planner("t1", "Start.")
    state = e.get_blackboard_state("t1")
    planner = next(k for k in items_of(state["entries"]) if k.startswith("planner@"))
    out = _director(e, planner)
    assert out.count("<materials") == 1
    for tag in ("changes", "task_index", "decisions"):
        assert f"<{tag}" not in out, tag


# Case 2: one material appears once in the whole prompt.

def test_a_report_that_is_catch_up_and_upstream_is_listed_once(e):
    e.message_planner("t1", "Start.")
    s0 = e.start_run("t1", "planner", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60, item="planner@1")
    e.report_item("t1", "planner@1", "Filed.", roles=ROLES)
    e.finish_run("t1", s0["id"], "ok")
    e.report_item("t1", "more", "Upstream once more.", roles=ROLES, form={"findings": "ok"})
    e.message_planner("t1", "Ready?")
    out = _director(e, "planner@2", resume=True)
    assert out.count("Upstream once more.") == 1, out
    assert out.count("Filed.") == 1, out


# Case 3: each reader's partition.

def test_a_worker_decision_sits_inside_the_materials_block(e):
    e.reply_task("t1", "Other item decision", item="more")
    out = _worker(e)
    assert out.count("Other item decision") == 1, out
    assert "Other item decision" in _materials(out), out


# U3 red: a worker's own pending reply (its brief) is shown once, in <person_reply>, not in <materials>.

def _person_reply(out):
    """The text of the ``<person_reply>`` block, '' when there is none."""
    if "<person_reply" not in out:
        return ""
    return out[out.index("<person_reply"):out.index("</person_reply>") + len("</person_reply>")]


def test_a_worker_own_pending_reply_appears_once_in_person_reply(e):
    out = _worker(e)
    assert out.count("Keep isolation") == 1, out
    assert "Keep isolation" in _person_reply(out), out
    assert "Keep isolation" not in _materials(out), out


def test_a_worker_own_pending_reply_is_not_repeated_in_changes_on_catch_up(e):
    reply = next(m for m in e.get_blackboard_state("t1")["entries"] if m.get("action") == "HUMAN_REPLY")
    changes = {"from": "t1.1", "to": reply["id"], "scope": None,
               "messages": [{"id": reply["id"], "item": "work", "action": "HUMAN_REPLY",
                             "summary": "Keep isolation", "refs": []}]}
    out = _worker(e, {"transfer": {"owner": "implementer", "changes": changes}})
    assert out.count("Keep isolation") == 1, out
    assert "Keep isolation" in _person_reply(out), out


def test_a_worker_never_sees_the_task_index_or_history(e):
    e.checkpoint_task("t1", summary_of("Earlier decision"))
    out = _worker(e)
    assert "Earlier decision" not in out


def test_a_planner_sees_the_task_index_inside_the_materials_block(e):
    e.checkpoint_task("t1", summary_of("Earlier decision"))
    e.message_planner("t1", "Start.")
    state = e.get_blackboard_state("t1")
    planner = next(k for k in items_of(state["entries"]) if k.startswith("planner@"))
    assert "Earlier decision" in _materials(_director(e, planner))


# Case 4: one budget across catch-up, shelf and reports; overflow names the full-text command.

def _shelf(n):
    return [{"item": "up", "report": f"t1.{100 + i}", "summary": {"title": f"History {i}"}} for i in range(n)]


def test_the_row_budget_counts_catch_up_rows_and_cuts_shelf_first(e, monkeypatch):
    monkeypatch.setattr(manifest, "MANIFEST_ROWS", 24)
    out = _worker(e, {"transfer": {"owner": "implementer", "changes": _catch_up(12), "shelf": _shelf(30)}})
    assert _rows(out) <= 24, out
    for i in range(12):
        assert f"Catch-up {i}" in out, i


def test_the_row_budget_overflow_names_the_full_text_command(e, monkeypatch):
    monkeypatch.setattr(manifest, "MANIFEST_ROWS", 24)
    out = _worker(e, {"transfer": {"owner": "implementer", "changes": _catch_up(12), "shelf": _shelf(30)}})
    overflow = [line for line in _materials(out).splitlines() if "more not listed" in line]
    assert overflow and any("blast bb ref" in line or "blast bb diff" in line for line in overflow), overflow


# Case 5: every agent-written ref is listed, whatever the budget.

def test_every_attached_ref_of_a_report_is_listed_even_over_budget(e, monkeypatch):
    monkeypatch.setattr(manifest, "MANIFEST_ROWS", 3)
    names = [f"refs/t1/f{i}.md" for i in range(4)]
    for name in names:
        (e.refs_dir("t1") / Path(name).name).write_text(BODY)
    e.report_item("t1", "more", "Four files.", roles=ROLES, form={"findings": "ok"},
                  refs=[{"type": "file", "value": n} for n in names])
    out = _materials(_worker(e, item="later"))
    for name in names:
        assert name in out, name


# -- the handoff note in a fresh prompt: first block, one copy of each upstream summary ----------

def _note(out):
    """The text of the single ``<handoff_note>`` block, '' when there is none."""
    if "<handoff_note>" not in out:
        return ""
    return out[out.index("<handoff_note>"):out.index("</handoff_note>")]


def test_a_fresh_downstream_prompt_opens_with_one_note_per_upstream_before_task_and_materials(e):
    e.add_items("t1", [Item("other", "Other", EXPLORER), Item("join", "Join", "implementer", after=("up", "other"))],
                roles=ROLES)
    e.report_item("t1", "other", "Other upstream done.", roles=ROLES, form={"findings": "ok"})
    out = _worker(e, item="join")
    note = _note(out)
    assert note, "a fresh worker gets a <handoff_note> block"
    assert "<task>" in out and "<materials" in out
    first = out.index("<handoff_note>")
    assert all(first < out.index(tag) for tag in ("<task>", "<materials") if tag in out)
    if "<input_form>" in out:
        assert first < out.index("<input_form>")
    state = e.get_blackboard_state("t1")
    assert record_id(state, "REPORT", "up") in note and "Upstream done." in note
    assert record_id(state, "REPORT", "other") in note and "Other upstream done." in note


def test_a_fresh_child_and_a_fresh_yielded_parent_see_the_yield_points_in_their_note(e):
    e.add_items("t1", [Item("split", "Split", "implementer")], roles=ROLES)
    e.yield_items("t1", "split", [Item("split-fix", "Fix", EXPLORER)], roles=ROLES,
                  summary={"title": "Split the work.", "points": ["Lock order is the risk."]})
    state = e.get_blackboard_state("t1")
    yield_id = record_id(state, "YIELD")
    parent = _note(_worker(e, item="split"))
    child = _note(_worker(e, item="split-fix"))
    assert yield_id in parent and "Lock order is the risk." in parent
    assert yield_id in child and "Lock order is the risk." in child


def test_a_resumed_prompt_carries_no_handoff_note(e):
    out = _worker(e, item="work", resume=True)
    assert "<handoff_note>" not in out and "Upstream done." not in _note(out)


def test_an_upstream_summary_appears_once_in_a_fresh_downstream_prompt(e):
    out = _worker(e, item="work")
    assert out.count("Upstream done.") == 1


def test_a_handoff_note_is_not_published_as_a_task_file(e):
    assert note_path(e, "up").is_file()
    state = e.get_blackboard_state("t1")
    data = task_context(e, "t1", state=state)
    assert "handoff-up.md" not in {row["name"] for row in data["refs"]}
    assert "handoff-up.md" not in format_context(data)
    assert "handoff-up.md" not in _materials(_worker(e, item="work"))

