"""P6a red (t193.220: legacy=remove): the ``codex-srt`` spelling is no longer a configuration entry.

- H3: ``codex-srt[:m]`` written as a role's ``models``, the global ``roles.<role>.model`` setting, or an item's
  model is refused before anything starts. The message names the equivalent: ``codex:m`` with ``isolation: srt``.
- H4 (green guard): a task whose earlier run was isolated (model ``codex-srt``) is not retried as trusted.
  It either runs under srt again or is refused with a reason.
- H5: the dashboard takes a Codex run as isolated from its recorded ``isolation: srt``, not from its model name.
- H6 (green guard): pricing still reads the old ``codex-srt`` name as ``codex`` (``codex_name``/``codex_rates``).

Red today: H3 (no refusal, or a refusal without the equivalent) and H5 (the model name still decides).
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from blast.agents import REVIEWER
from blast.setup import config
from blast.setup.fleet import FleetError, builtin_coding_fleet, parse_role_markdown
from blast.core.items import Item, ItemRejected
from blast.core.items.validate import validate_add
from blast.setup.projects import ProjectError, init_project, update_project_settings
from blast.setup.settings import check_role_models
from blast.dashboard import replay_blackboard
from test_dashboard import DECLARE, P, event, write_board
from test_scheduler import DEAD, FakeRunner, _eng, _item, _item_task, _spec, _wait, home  # noqa: F401  (fixture)

from blast.harness.scheduler import Scheduler

pytestmark = pytest.mark.unit

SRT_MODELS = ("codex-srt:m", "codex-srt:gpt-6.2-sol")


def _names_the_equivalent(message: str, model: str) -> None:
    """The refusal gives the spelling to use instead: ``codex:<m>`` and ``isolation: srt``."""
    suffix = model.partition(":")[2]
    assert f"codex:{suffix}" in message, message
    assert "isolation: srt" in message, message


# -- H3: refused before start, with the equivalent --------------------------------------------------

@pytest.mark.parametrize("role", ["reviewer", "explorer"])
@pytest.mark.parametrize("model", SRT_MODELS)
def test_a_role_file_with_codex_srt_models_is_refused_with_the_equivalent(role, model):
    text = f"---\nname: {role}\nmodels: [haiku, {model}]\n---\nBody.\n"
    with pytest.raises(FleetError) as caught:
        parse_role_markdown(text, default_name=role, source="role.md")
    _names_the_equivalent(str(caught.value), model)


@pytest.mark.parametrize("model", SRT_MODELS)
def test_role_models_setting_with_codex_srt_is_refused_with_the_equivalent(model):
    with pytest.raises(ValueError) as caught:
        check_role_models({"reviewer": model}, builtin_coding_fleet())
    _names_the_equivalent(str(caught.value), model)


@pytest.mark.parametrize("model", SRT_MODELS)
def test_global_role_model_with_codex_srt_is_refused_with_the_equivalent(model):
    with pytest.raises(ValueError) as caught:
        config.check_config_changes({"roles.reviewer.model": model})
    _names_the_equivalent(str(caught.value), model)


@pytest.mark.parametrize("model", SRT_MODELS)
def test_project_models_with_codex_srt_are_refused_before_anything_is_saved(tmp_path, model):
    root = tmp_path / "repo"
    root.mkdir()
    init_project(tmp_path, "alpha", roots=[str(root)])
    with pytest.raises((ProjectError, ValueError)) as caught:
        update_project_settings(tmp_path, "alpha", models={REVIEWER: model})
    _names_the_equivalent(str(caught.value), model)


@pytest.mark.parametrize("model", SRT_MODELS)
def test_item_model_with_codex_srt_is_refused_with_the_equivalent(model):
    roles = builtin_coding_fleet().role_traits()
    item = replace(Item("review", "Review", REVIEWER), model=model)
    with pytest.raises(ItemRejected) as caught:
        validate_add({"entries": []}, [item], roles=roles)
    _names_the_equivalent(str(caught.value), model)


# -- H4: an old isolated run is not retried as trusted ----------------------------------------------

def _old_failed_run(eng, task, model):
    """A run as the codex-srt era wrote it: the model it ran on, an isolated policy, and a failure."""
    started = eng.claim_run(
        task, REVIEWER,
        lambda task_state, tasks: {"pid": 1, "session_id": "old", "model": model,
                                   "sandbox_policy": {"isolation": "srt", "blast_home": {"mode": "isolated"}}},
        timeout=30, author="claude-reviewer", validate=lambda state: True, model=model, item="review")
    eng.finish_run(task, started["id"], "error", session_id="old")


@pytest.mark.parametrize("old_model", ["codex-srt:gpt-6.2-sol", "codex:gpt-6.2-sol"])
def test_an_earlier_isolated_run_is_retried_isolated_or_refused_never_trusted(home, old_model):  # noqa: F811
    eng = _eng(home, "alpha")
    task = _item_task(eng, None, _item("review", REVIEWER))
    _old_failed_run(eng, task, old_model)
    retry = FakeRunner()
    retry.release.set()
    scheduler = Scheduler(home, runner=retry, alive=DEAD).subscribe(_spec(REVIEWER))
    refused = False
    try:
        try:
            scheduler.scan()
        except ValueError as exc:  # an explicit refusal, with its reason
            refused = True
            assert "srt" in str(exc) or "isolation" in str(exc), str(exc)
        assert _wait(lambda: not scheduler.running())
    finally:
        scheduler.stop()
    isolations = [call[4].isolation for call in retry.calls]
    if not isolations:
        assert refused, "the retry started nothing and gave no refusal"
    assert all(i == "srt" for i in isolations), f"retry dropped to {isolations}"


# -- H5: the dashboard reads the recorded isolation ------------------------------------------------

def test_the_dashboard_isolates_a_codex_run_by_its_recorded_srt_not_its_model_name(tmp_path):
    project = init_project(tmp_path, "demo")
    write_board(project, "t1", json.dumps(DECLARE) + "\n")
    entries = [
        event(2, "AGENT_STARTED", role="explorer", session_id="isolated", model="codex:gpt-6.2-sol",
              sandbox_policy={"isolation": "srt"}),
        event(3, "AGENT_FINISHED", started="t1#2", outcome="ok", session_id="isolated"),
        event(4, "AGENT_STARTED", role="explorer", session_id="plain", model="codex:gpt-6.2-sol",
              sandbox_policy={"isolation": "none"}),
        event(5, "AGENT_FINISHED", started="t1#4", outcome="ok", session_id="plain"),
    ]
    with open(project.board_file("t1"), "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in entries)
    task = replay_blackboard(P(project.dir))["tasks"][0]
    starts = [e for e in task["events"] if e["action"] == "AGENT_STARTED"]
    isolated, plain = starts
    assert "codex_home" not in isolated, "a codex run recorded as srt is shown as an ordinary Codex run"
    assert "codex_home" in plain, "an ordinary codex run lost its session home"


# -- H6: pricing still reads the old name ----------------------------------------------------------

def test_codex_srt_names_still_price_as_codex():
    from blast.agents.runtimes import codex_name, codex_rates

    assert codex_name("codex-srt:gpt-6.2-sol") == "codex:gpt-6.2-sol"
    assert codex_rates("codex-srt:gpt-6.2-sol") == codex_rates("codex:gpt-6.2-sol")
    assert codex_rates("codex-srt:gpt-6.2-sol", {"input": 2.0}) == codex_rates("codex:gpt-6.2-sol", {"input": 2.0})
