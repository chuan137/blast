from pathlib import Path

import pytest

from blast.agents.prompting import worker_prompt
from blast.agents.runner import RunContext
from blast.core.items import Item, items_of
from blast.core.items.view import item_work
from tests.test_flow_review import ROLES, _flow_task, _submit, _work, _gate, _ROUTE, step, seq


@pytest.mark.parametrize("flow", [True, False])
def test_review_prompt_has_acceptance_text_and_constraints_without_board_lookup(engine, flow, monkeypatch):
    tid = _flow_task(engine)
    if flow:
        _submit(engine, tid, _gate(seq({**step("A"), "output_form": _ROUTE},
                                      {"type": "branch", "from": "A", "on": {
                                          "proceed": step("B"), "stop": step("Unused")}})))
        engine.report_item(tid, "A", "Proceed.", roles=ROLES, author="agent", form={"route": "proceed"})
        key = "g/review"
    else:
        engine.add_items(tid, [Item("A", "A brief", "explorer"), Item("B", "B brief", "explorer"),
                               Item("check", "Review", "reviewer", after=("A", "B"))], roles=ROLES)
        _work(engine, tid, "A")
        key = "check"
    _work(engine, tid, "B")
    state = dict(engine.get_blackboard_state(tid), constraints=["Preserve ordering."])
    work = item_work(items_of(state["entries"])[key], state)
    assert [b["key"] for b in work["reviewed_briefs"]] == ["A", "B"]
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: pytest.fail("unexpected board lookup"))
    prompt = worker_prompt(RunContext(home=Path("/h"), project="p", task=tid, role="reviewer", author="a",
                                      cwd="/c", work=work, session_id="sid", resume=False, item=key))
    assert "Unused brief" not in prompt
    section = prompt.split("<reviewed_briefs>")[1].split("</reviewed_briefs>")[0]
    assert "Preserve ordering." in prompt.split("<constraints>")[1].split("</constraints>")[0]
    assert prompt.count("Preserve ordering.") == 1
    for expected in ["A brief", "B brief", "explorer"]:
        assert expected in section
