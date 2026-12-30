"""One projection for the CLI, fresh runs and resumed sessions."""
import os
import shutil
import time
from pathlib import Path

import pytest

from blast.agents.context import context_lines, format_context, task_context
from blast.agents.runner import RunContext
from blast.core.common import summary_of
from blast.core.items import Item, RoleTraits, items_of
from fakes import TEST_PROJECT

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


@pytest.fixture
def history(engine):
    engine.declare_task("t1", title="Task")
    engine.checkpoint_task("t1", summary_of("Earlier decision"))
    state = engine.get_blackboard_state("t1")
    root = engine.refs_dir("t1")
    root.mkdir(exist_ok=True, parents=True)
    (root / "old.txt").write_text("Historic material")
    os.utime(root / "old.txt", (10, 10))
    baseline = time.time()
    (root / "run.md").write_text("Never replay this prompt")
    (root / "current.md").write_text("---\ntitle: Design\ndescription: Current material\n---\nPrivate body")
    state["entries"].extend([
        dict(id="t1#2", action="AGENT_STARTED", timestamp=baseline, session_id="s", prompt_ref="refs/t1/run.md"),
        dict(id="t1.2", action="REPORT", kind="msg", item="a", summary=summary_of("During run")),
        dict(id="t1#3", action="AGENT_FINISHED", started="t1#2", outcome="ok"),
        dict(id="t1.3", action="PROGRESS", kind="msg", summary=summary_of("Tool chatter")),
    ])
    return RunContext(engine.root, TEST_PROJECT, "t1", "explorer", "agent", ".", {}, "s", False,
                      board_state=state)


def test_fresh_context_is_the_cli_index_without_bodies(engine, history):
    data = task_context(engine, "t1", state=history.board_state)
    text = format_context(data)
    assert text == "\n".join(context_lines(history, {}))
    for value in ("Earlier decision", "During run", "Historic material", "Current material"):
        assert value in text
    for value in ("Tool chatter", "Never replay", "Private body"):
        assert value not in text


def test_resume_catches_up_from_last_successful_start(history):
    history.resume = True
    text = "\n".join(context_lines(history, {}))
    assert "During run" in text and "Current material" in text
    assert "Earlier decision" not in text and "Historic material" not in text
    history.board_state["entries"][-2]["outcome"] = "error"
    assert "Earlier decision" in "\n".join(context_lines(history, {}))


def test_covered_materials_are_not_sent_twice(history):
    history.disclosed.append({"ref": "refs/t1/current.md", "level": "line"})
    text = "\n".join(context_lines(history, {"reply": {"reply": "t1.2"}}))
    assert "Current material" not in text and "During run" not in text
    assert "Earlier decision" in text and "Historic material" in text


def test_context_stays_inside_task(engine, history, tmp_path):
    root = engine.refs_dir("t1")
    (root / "link").symlink_to(tmp_path)
    (tmp_path / "outside.txt").write_text("Outside")
    data = task_context(engine, "t1", state=history.board_state)
    assert "Outside" not in format_context(data)
    with pytest.raises(ValueError):
        task_context(engine, "t2", state=history.board_state)


def test_resume_includes_copied_refs_with_preserved_mtime(engine, history):
    history.resume = True
    root = engine.refs_dir("t1")
    shutil.copy2(root / "old.txt", root / "copy.txt")
    text = "\n".join(context_lines(history, {}))
    assert "copy.txt" in text and "old.txt" not in text


def test_card_role_state_and_task_goal(engine):
    engine.declare_task("t1", title="Task", goal="Review design", constraints=["Offline"], auto=True)
    roles = {"explorer": RoleTraits()}
    engine.add_items("t1", [Item("up", "Investigate", "explorer")], roles=roles, author="human")
    engine.report_item("t1", "up", "Done", roles=roles, form={"findings": "Body"})
    data = task_context(engine, "t1", cards_only=True)
    assert data["cards"][-1]["role"] == "explorer"
    assert data["cards"][-1]["state"] == "done"
    text = format_context(data)
    assert "Review design" in text and "Offline" in text and "Body" not in text


def _materials(out):
    return out[out.index("<materials"):out.index("</materials>")] if "<materials" in out else ""


@pytest.mark.parametrize("role", ["explorer", "implementer", "tester", "reviewer", "planner", "comment"])
def test_only_planner_and_comment_receive_the_task_index(engine, history, role):
    from blast.agents.prompting import comment_prompt, director_prompt, worker_prompt

    history.role = role
    history.item = "next"
    history.work = {"item": "next", "input_prompt": "Check the plan", "task": history.board_state}
    if role == "planner":
        history.work["why"] = {"kind": "start"}
        render = director_prompt
    elif role == "comment":
        history.work.update(kind="comment", reply={"reply": "t1.4", "text": "Is this current?"})
        render = comment_prompt
    else:
        render = worker_prompt
    out = render(history)
    indexed = role in ("planner", "comment")
    assert out.count("Earlier decision") == int(indexed)
    assert out.count("Current material") == int(indexed)
    assert "<input_refs>" not in out
    assert "Private body" not in out


def test_attached_header_is_shown_once_even_when_the_report_is_in_materials(engine):
    from blast.agents.prompting import item_work, preview_context

    engine.declare_task("t1", title="Task", goal="Review design", auto=True)
    roles = {"explorer": RoleTraits()}
    engine.add_items("t1", [Item("up", "Investigate", "explorer"),
                            Item("next", "Verify", "explorer", after=("up",))], roles=roles)
    doc = "---\ntitle: Policy\ndescription: Check TTL.\n---\n" + "Private evidence " * 30
    engine.report_item("t1", "up", "Done", roles=roles, form={"findings": doc})
    state = engine.get_blackboard_state("t1")
    work = item_work(items_of(state["entries"])["next"], state)
    out = preview_context(Path(engine.root), TEST_PROJECT, "t1", work, state=state)
    assert out.count("Policy — Check TTL.") == 1
    assert "Private evidence" not in out
    assert "Review design" not in out


def test_worker_keeps_human_input_and_explicit_refs_once(engine, history):
    from blast.agents.prompting import worker_prompt

    history.item = "map"
    history.board_state["entries"].extend([
        dict(id="t1.4", action="REPORT", kind="msg", item="a", summary=summary_of("Latest finding")),
        dict(id="t1.5", action="HUMAN_REPLY", kind="msg", item="a", author="human",
             summary=summary_of("Keep isolation"), prompt="Never downgrade"),
    ])
    history.work = {
        "item": "map", "input_prompt": "Map permissions",
        "task": {"title": "Sandbox", "goal": "Later implementation", "constraints": ["Offline"]},
        "items": [{"key": "a", "role": "planner", "state": "done", "title": "Plan the task",
                   "result": "Latest finding"}],
        "refs": [{"type": "file", "value": "refs/t1/current.md", "relation": "baseline"}],
        "transfer": {"owner": "explorer"},
    }
    out = worker_prompt(history)
    assert "<task>" not in out and "<constraints>" not in out and "Sandbox" not in out and "Offline" not in out
    assert "Later implementation" not in out and "What to read for this run" not in out
    assert "During run" not in out and "Plan the task" not in out
    assert "Latest finding" not in out and "t1.4" not in out
    assert "Keep isolation" in out and "Never downgrade" in out
    assert "<input_refs>\n- refs/t1/current.md (baseline) — Design — Current material\n</input_refs>" in out
    assert "baseline" in out and "Private body" not in out
    assert "References (read on demand)" not in out and "old.txt" not in out


def test_worker_resume_only_adds_uncovered_human_input(history):
    from blast.agents.prompting import worker_prompt

    history.resume = True
    entries = history.board_state["entries"]
    entries.insert(0, dict(id="t1.0", action="HUMAN_REPLY", kind="msg", item="a", summary=summary_of("Old reply")))
    entries.extend([
        dict(id="t1.4", action="HUMAN_REPLY", kind="msg", item="a", summary=summary_of("New decision")),
        dict(id="t1.5", action="HUMAN_REPLY", kind="msg", item="map", summary=summary_of("Current reply")),
    ])
    history.work = {"item": "map", "reply": {"pending": True, "ran": True, "reply": "t1.5", "text": "Current reply"}}
    out = worker_prompt(history)
    assert "Old reply" not in out
    assert "New decision" in _materials(out) and out.count("New decision") == 1
    assert "<person_reply>" in out and out.count("Current reply") == 1


def test_worker_inputs_are_independent_of_directory_contents(history, monkeypatch):
    from blast.agents.prompting import worker_prompt

    monkeypatch.setattr("blast.agents.context.published_files", lambda *args: pytest.fail("scanned refs"))
    commit = {"type": "commit", "value": "250cc16", "relation": "context"}
    history.work = {"input_prompt": "Inspect", "refs": [commit, commit]}
    out = worker_prompt(history)
    assert "<input_refs>\n- 250cc16 (commit, context)\n</input_refs>" in out
    assert out.count("250cc16") == 1 and "Earlier decision" not in out


def test_refs_listing_omits_launch_prompts_but_explicit_reads_still_work(engine, history):
    from blast.cli.misc import task_refs

    entries = history.board_state["entries"]
    rows = task_refs(engine, "t1", None, entries=entries)
    assert rows == task_context(engine, "t1", state=history.board_state)["refs"]
    assert {row["name"] for row in rows} == {"current.md", "old.txt"}
    assert task_refs(engine, "t1", "run.md", entries=entries) == "refs/t1/run.md"


def test_worker_hides_scheduling_and_report_copies_but_keeps_decision(engine, history):
    from blast.agents.prompting import worker_prompt
    from blast.core.ref_header import document

    history.item = "core"
    history.board_state["entries"].extend([
        dict(id="t1.4", kind="msg", action="ITEM", key="planner@2", role="planner",
             input_prompt="Re-plan the task"),
        dict(id="t1.5", kind="msg", action="REPORT", item="planner@2",
             summary={"title": "Schedule work", "points": ["First step", "决策：Keep isolation"]}),
        dict(id="t1.6", kind="msg", action="ITEM", key="unify", role=None, input_prompt="Review group unify"),
        dict(id="t1.7", kind="msg", action="ITEM", key="unify/review", role="reviewer",
             input_prompt="Review core"),
    ])
    history.work = {"item": "core", "input_prompt": "Implement", "items": [
        dict(key="planner@2", role="planner", state="done", title="Re-plan the task", result="Schedule work"),
        dict(key="unify", role=None, state="waiting", title="Review group unify"),
        dict(key="unify/review", role="reviewer", state="staged", title="Review core"),
    ]}
    root = engine.refs_dir("t1")
    (root / "planner@2.report.md").write_text(document("REPORT t1.5", "Schedule work", "Body"))
    (root / "a.report.md").write_text(document("REPORT t1.2", "During run", "Body"))
    (root / "custom.report.md").write_text("Independent report")
    out = worker_prompt(history)
    assert "t1.5 决策：Keep isolation" in _materials(out)
    assert "Independent report" not in out and "During run" not in out and "unify/review" not in out
    for noise in ("planner@2", "Schedule work", "First step", "Review group unify", "a.report.md"):
        assert noise not in out
    history.work["refs"] = [{"type": "file", "value": "refs/t1/a.report.md"}]
    assert worker_prompt(history).count("refs/t1/a.report.md") == 1
    full = format_context(task_context(engine, "t1", state=history.board_state))
    assert "First step" in full and "planner@2.report.md" in full
