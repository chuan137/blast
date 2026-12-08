"""Backend role metadata comes from the task's fleet, not from role names written into the code.

A custom fleet whose director is ``lead`` (no ``planner``, ``chair`` or ``reviewer``) must run the
whole task path: create the task, dispatch steps, wake its director, and close. The built-in
``coding`` fleet must keep its step roles, tier presets and director behaviour unchanged.
"""
import inspect
import textwrap
from pathlib import Path

import pytest

from blast.agents import PLANNER
from blast.agents.prompting import director_prompt
from blast.agents.runner import RunContext
from blast.agents.roles import planner_system
from blast.agents.traits import fleet_role_traits
from blast.core import items as core_items
from blast.core.engine import BlastEngine
from blast.core.fleet import builtin_coding_fleet, clear_cache, load_fleet
from blast.core.items import DEFAULT_STEP_ROLES, Item
from blast.core.settings import expand_tier
from blast.core.projects import init_project
from blast.harness import handlers


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def _make_lead_fleet(home: Path):
    """A non-coding fleet: ``lead`` directs; ``scout`` reads, ``builder`` writes. No planner anywhere."""
    fdir = home / "fleets" / "lead-fleet"
    _write(fdir / "fleet.yaml", """
        schema: fleet.blast/v1
        name: lead-fleet
        description: Director-led fleet with no planner, chair or reviewer.
        director: lead
        roles:
          include: [lead, scout, builder]
        """)
    _write(fdir / "roles" / "lead" / "role.yaml", """
        schema: role.blast/v1
        name: lead
        kind: director
        capabilities: director
        description: Leads the task; reads the reports and decides the next steps.
        prompt:
          path: prompt.md
        """)
    _write(fdir / "roles" / "lead" / "prompt.md", "You lead this task. Read the reports and decide the next step.")
    _write(fdir / "roles" / "scout" / "role.yaml", """
        schema: role.blast/v1
        name: scout
        kind: worker
        capabilities: read-only
        description: Reads the code and reports what it finds.
        models: [haiku, sonnet]
        prompt:
          path: prompt.md
        """)
    _write(fdir / "roles" / "scout" / "prompt.md", "Find out what the item asks and report the facts.")
    _write(fdir / "roles" / "builder" / "role.yaml", """
        schema: role.blast/v1
        name: builder
        kind: worker
        capabilities: workspace-write
        description: Changes the working tree and reports what it changed.
        models: [sonnet, opus]
        prompt:
          path: prompt.md
        """)
    _write(fdir / "roles" / "builder" / "prompt.md", "Make the change the item asks for and report it.")
    return fdir


@pytest.fixture
def lead(tmp_path):
    clear_cache()
    _make_lead_fleet(tmp_path)
    return load_fleet("lead-fleet", tmp_path)


def _ctx(tmp_path, role, item, work=None):
    return RunContext(home=tmp_path, project="p", task="t1", role=role, author="a", cwd=str(tmp_path),
                      work=work if work is not None else {"item": item, "task": {"title": "T"}, "items": []},
                      session_id=None, resume=False, item=item)


# -- built-in coding fleet: metadata unchanged -------------------------------------------------

def test_builtin_coding_step_roles_equal_the_legacy_default_step_roles():
    fleet = builtin_coding_fleet()
    assert fleet.step_roles() == DEFAULT_STEP_ROLES
    assert set(fleet.step_roles()) == {"explorer", "implementer", "tester", "reviewer", "chair", "discussant"}


def test_builtin_coding_director_roles_keep_planner_and_chair():
    assert builtin_coding_fleet().director_roles() == ("planner", "chair")


def test_historical_planner_and_chair_items_are_still_directors_in_coding_fleet():
    fleet = builtin_coding_fleet()
    dirs = fleet.director_roles()
    assert core_items.is_director_item({"key": "planner", "role": "planner"}, dirs)
    assert core_items.is_director_item({"key": "chair", "role": "chair"}, dirs)
    assert not core_items.is_director_item({"key": "impl", "role": "implementer"}, dirs)


def test_coding_tier_presets_expand_as_before():
    coding = builtin_coding_fleet()
    dirs = coding.director_roles()
    assert expand_tier("standard", director_roles=dirs, fleet=coding) == {"director": "planner", "models": {}}
    assert expand_tier("complex", director_roles=dirs, fleet=coding) == {
        "director": "planner", "models": {"explorer": "opus"}}
    assert expand_tier("trivial", director_roles=dirs, fleet=coding) == {
        "director": "none", "models": {"implementer": "sonnet"}}


# -- custom fleet: director, steps and payload come from the fleet -----------------------------

def test_custom_fleet_director_and_step_roles_come_from_its_definition(lead):
    assert lead.director == "lead"
    assert lead.director_roles() == ("lead",)
    assert set(lead.step_roles()) == {"scout", "builder"}
    assert lead.step_roles()["builder"].writes is True and lead.step_roles()["scout"].writes is False


def test_custom_fleet_payload_for_the_frontend_names_its_own_director_and_roles(lead):
    payload = lead.to_dict()
    assert payload["director"] == "lead"
    assert payload["director_roles"] == ["lead"]
    assert set(payload["roles"]) == {"lead", "scout", "builder"}
    assert payload["roles"]["lead"]["kind"] == "director"
    assert payload["roles"]["lead"]["description"]


def test_custom_fleet_director_item_is_identified_by_its_fleets_director_roles(lead):
    dirs = lead.director_roles()
    assert core_items.is_director_item({"key": "lead", "role": "lead"}, dirs)
    assert not core_items.is_director_item({"key": "planner", "role": "planner"}, dirs)


def test_custom_fleet_tier_presets_use_the_fleets_director_not_planner(lead):
    out = expand_tier("standard", director_roles=lead.director_roles(), fleet=lead)
    assert out["director"] == "lead"
    assert out["models"] == {}


def test_custom_fleet_tier_models_name_only_roles_the_fleet_has(lead):
    out = expand_tier("trivial", director_roles=lead.director_roles(), fleet=lead)
    assert set(out["models"]) <= set(lead.step_roles())


def test_custom_fleet_role_traits_have_no_builtin_planner_entry(lead):
    traits = fleet_role_traits(lead)
    assert PLANNER not in traits and "chair" not in traits
    assert traits["lead"].directs == "planned"
    assert set(traits) >= {"lead", "scout", "builder"}


# -- no role name as a default argument in the backend --------------------------------------------

@pytest.mark.parametrize("fn, param", [
    (core_items.is_director_item, "director_roles"),
    (core_items.dead_ends, "director_roles"),
    (core_items.routes_done, "director_roles"),
    (core_items.drained_waiting, "director_roles"),
    (handlers.on_idle, "director_roles"),
    (handlers.on_idle, "role"),
    (handlers.director_role, "director_roles"),
])
def test_backend_takes_director_names_from_the_caller_not_a_builtin_default(fn, param):
    default = inspect.signature(fn).parameters[param].default
    assert default is inspect.Parameter.empty, f"{fn.__name__}({param}=...) defaults to {default!r}"


# -- director prompt and identity name the run's own role -----------------------------------------

def test_director_prompt_assignment_names_the_run_role_not_planner(tmp_path):
    out = director_prompt(_ctx(tmp_path, "lead", "lead"))
    assert 'role="lead"' in out
    assert 'role="planner"' not in out


def test_planner_system_identity_names_the_run_role_not_planner(tmp_path):
    out = planner_system(_ctx(tmp_path, "lead", "lead"), fleet=None)
    assert "the lead for blast task t1" in out
    assert "the planner for blast task" not in out


# -- end to end: a custom fleet creates a task, dispatches steps, wakes its director, closes ------

def test_custom_fleet_task_runs_end_to_end_without_planner_or_chair(tmp_path, lead):
    repo = tmp_path / "repo"
    repo.mkdir()
    init_project(tmp_path, "lead-app", roots=[str(repo)], fleet="lead-fleet")
    engine = BlastEngine(str(tmp_path), project="lead-app")
    roles = lead.role_traits()
    engine.declare_task("t1", "Lead fleet task", goal="Scout, then build.", run="running")
    engine.message_planner("t1", "Start.", role="lead")
    engine.add_items("t1", [Item("scan", "Scan the code", "scout"),
                            Item("build", "Build the change", "builder", after=("scan",))], roles=roles)
    entries = engine.get_blackboard_state()["tasks"]["t1"]["entries"]
    assert any(e.get("action") == "ITEM" and e.get("key") == "lead" and e.get("role") == "lead" for e in entries)
    assert not any(e.get("role") in ("planner", "chair", "reviewer") for e in entries if e.get("action") == "ITEM")

    engine.report_item("t1", "lead", "Planned the scan and the build.", roles=roles)
    engine.report_item("t1", "scan", "Found the entry point.", roles=roles)
    engine.report_item("t1", "build", "Built the change.", roles=roles)
    task = engine.get_blackboard_state()["tasks"]["t1"]
    assert task["run"] == "running"

    assert engine.wake_director("t1", "lead", {"kind": "drained"}) is not None
    later = engine.get_blackboard_state()["tasks"]["t1"]["entries"]
    assert any(e.get("action") == "WAKE" and e.get("item") == "lead" for e in later)
    assert not any(e.get("action") == "WAKE" and e.get("item") == "planner" for e in later)

    engine.resolve_task("t1", "Scanned and built.", outcome="RESOLVED")
    assert engine.get_blackboard_state()["tasks"]["t1"]["run"] == "closed"
