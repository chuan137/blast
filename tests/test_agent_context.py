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


@pytest.mark.parametrize("role", ["explorer", "implementer", "tester", "reviewer", "planner", "comment"])
def test_each_prompt_shares_the_task_index(engine, history, role):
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
    assert out.count("Earlier decision") == 1
    assert out.count("Current material") == 1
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
    assert "Review design" in out
