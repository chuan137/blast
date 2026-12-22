"""Self-contained role directories (roles/<role>/role.yaml + prompt.md + skills/<name>/SKILL.md):
the coding fleet's layout, loading, skill discovery, extends, cache invalidation and snapshots.

Calls that need the new signatures pass ``skill_dirs=`` to ``role_skills`` / ``role_plugin``, the
role's ``RoleDef.skill_dirs``. Existing flat-layout tests live in test_fleet.py / test_skills.py."""
from __future__ import annotations

import subprocess
import textwrap
import tomllib
from pathlib import Path

import pytest
import yaml

import blast
from blast.agents.skills import SkillError, role_plugin, role_skills
from blast.core.fleet import (
    FleetError,
    builtin_coding_fleet,
    clear_cache,
    fleet_from_snapshot,
    load_fleet,
    make_fleet_snapshot,
    make_fleet_snapshot_data_digest,
)

PKG = Path(blast.__file__).resolve().parent
ROOT = PKG.parent
CODING = PKG / "fleets" / "coding"
ROLES = ("planner", "explorer", "implementer", "tester", "reviewer", "chair", "discussant")
# Skills every coding role gets from roles/_shared/skills (on top of its own skills/).
SHARED_SKILLS = ["bro", "unslop"]
EXPECTED_SKILLS = {
    "planner": ["close-summary", "design", "guide-answer", "plan-dag", "recovery"],
    "explorer": ["clear-findings", "probe", "why"],
    "implementer": ["prove-it-works"],
    "tester": [],
    "reviewer": ["find-counterexamples", "write-findings"],
    "chair": [],
    "discussant": [],
}
# The last commit with the flat layout (roles/<role>.yaml + roles/prompts/<role>.md).
PRE_MIGRATION = "e3d819e"


@pytest.fixture(autouse=True)
def fresh_cache():
    clear_cache()
    yield
    clear_cache()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def _skill(skills_dir: Path, name: str, body: str = "body", extra: str = "") -> Path:
    d = skills_dir / name
    _write(d / "SKILL.md", f"---\nname: {name}\ndescription: d\n{extra}---\n{body}\n")
    return d


def _resolved(path: str, base: Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else base / p


def _skill_names(role_def, base: Path) -> list:
    names = []
    for raw in role_def.skill_dirs:
        d = _resolved(raw, base)
        if d.is_dir():
            names += [s.name for s in sorted(d.iterdir()) if (s / "SKILL.md").is_file()]
    return names


def _dirfleet(home: Path) -> Path:
    """A custom fleet in the new layout: lead (director) and helper (worker with one skill)."""
    f = home / "fleets" / "dirfleet"
    _write(f / "fleet.yaml", """
        name: dirfleet
        director: lead
        roles:
          include: [lead, helper]
        """)
    _write(f / "roles" / "lead" / "role.yaml", """
        schema: role.blast/v1
        name: lead
        kind: director
        profile: director
        prompt:
          path: prompt.md
        """)
    _write(f / "roles" / "lead" / "prompt.md", "lead prompt")
    _write(f / "roles" / "helper" / "role.yaml", """
        schema: role.blast/v1
        name: helper
        prompt:
          path: prompt.md
        """)
    _write(f / "roles" / "helper" / "prompt.md", "helper prompt")
    _skill(f / "roles" / "helper" / "skills", "tidy", "tidy body")
    return f


# -- the coding fleet's own layout ------------------------------------------------------------

def test_coding_roles_are_self_contained_directories():
    for role in ROLES:
        d = CODING / "roles" / role
        assert (d / "role.yaml").is_file(), f"{role}: role.yaml missing"
        assert (d / "prompt.md").is_file(), f"{role}: prompt.md missing"
        spec = yaml.safe_load((d / "role.yaml").read_text(encoding="utf-8"))
        assert spec["name"] == role
        assert spec["prompt"] == {"path": "prompt.md"}
    assert not (CODING / "roles" / "prompts").exists(), "roles/prompts must be gone"
    assert not (PKG / "skills" / "roles").exists(), "blast/skills/roles must be moved into the fleet"


def test_coding_skills_live_under_their_role_directory():
    for role, names in EXPECTED_SKILLS.items():
        skills = CODING / "roles" / role / "skills"
        found = sorted(p.name for p in skills.iterdir()) if skills.is_dir() else []
        assert found == sorted(names), role


def test_coding_prompts_are_unchanged_from_the_flat_layout():
    fleet = builtin_coding_fleet()
    for role in ROLES:
        # planner: slimmed, low-frequency sections moved into skills (t110 p4).
        # implementer, tester: prompts changed to run targeted tests while developing (t144).
        # reviewer: stopped duplicating upstream tests/test_stats (t171).
        # explorer: removed duplicate blast bb report block (t172).
        if role in ("planner", "implementer", "tester", "reviewer", "explorer"):
            continue
        old = subprocess.run(["git", "show", f"{PRE_MIGRATION}:blast/fleets/coding/roles/prompts/{role}.md"],
                             cwd=ROOT, capture_output=True, text=True, check=True).stdout
        if role == "chair":
            old = old.replace('"title": "<TITLE>", "goal": "<ANGLE_AND_CONTEXT>", "constraints": ["<CONSTRAINT>"]',
                              r'"input_prompt": "<TITLE>\n\n<ANGLE_AND_CONTEXT>\n\n- <CONSTRAINT>"')
            old = old.replace("each child's `goal`", "each child's `input_prompt`")
        assert fleet.roles[role].prompt.strip() == old.strip(), role


def test_shared_coding_skills_live_in_the_shared_directory():
    shared = CODING / "roles" / "_shared" / "skills"
    assert sorted(p.name for p in shared.iterdir()) == SHARED_SKILLS
    assert not (CODING / "roles" / "explorer" / "skills" / "bro").exists()
    assert not (CODING / "roles" / "explorer" / "skills" / "unslop").exists()


def test_builtin_skill_dirs_list_each_roles_skills():
    fleet = builtin_coding_fleet()
    for role, names in EXPECTED_SKILLS.items():
        rdef = fleet.roles[role]
        assert sorted(_skill_names(rdef, CODING / "roles" / role)) == sorted(SHARED_SKILLS + names), role
        assert all(_resolved(p, CODING / "roles" / role).name == "skills" for p in rdef.skill_dirs), role
        assert _resolved(rdef.skill_dirs[0], CODING / "roles" / role) == CODING / "roles" / "_shared" / "skills", role


def test_shared_skills_reach_every_builtin_role_including_reviewer(tmp_path):
    fleet = builtin_coding_fleet()
    for role in ROLES:
        rdef = fleet.roles[role]
        plugin = role_plugin(tmp_path, "p", "t1", role, skill_dirs=rdef.skill_dirs)
        assert plugin is not None, role
        names = sorted(d.name for d in (plugin / "skills").iterdir())
        assert set(SHARED_SKILLS) <= set(names), role
        assert names == sorted(SHARED_SKILLS + EXPECTED_SKILLS[role]), role


def test_builtin_role_source_points_into_the_role_directory():
    fleet = builtin_coding_fleet()
    assert fleet.roles["planner"].source is not None
    assert Path(fleet.roles["planner"].source).parts[-3:] == ("roles", "planner", "role.yaml")


# -- custom fleets in the new layout ----------------------------------------------------------

def test_role_directory_fleet_loads_prompt_and_skills(tmp_path):
    _dirfleet(tmp_path)
    fleet = load_fleet("dirfleet", tmp_path)
    assert fleet.roles["lead"].prompt == "lead prompt"
    assert fleet.roles["helper"].prompt == "helper prompt"
    assert _skill_names(fleet.roles["helper"], tmp_path / "fleets" / "dirfleet" / "roles" / "helper") == ["tidy"]
    assert fleet.roles["lead"].skill_dirs == ()


def test_role_name_must_match_its_directory(tmp_path):
    f = _dirfleet(tmp_path)
    _write(f / "roles" / "helper" / "role.yaml", """
        schema: role.blast/v1
        name: other
        prompt:
          path: prompt.md
        """)
    with pytest.raises(FleetError, match=r"role\.yaml"):
        load_fleet("dirfleet", tmp_path)


def test_same_role_in_flat_and_directory_layouts_is_refused(tmp_path):
    f = _dirfleet(tmp_path)
    _write(f / "roles" / "helper.yaml", """
        schema: role.blast/v1
        name: helper
        prompt:
          path: helper-flat.md
        """)
    _write(f / "roles" / "helper-flat.md", "flat prompt")
    with pytest.raises(FleetError, match="helper"):
        load_fleet("dirfleet", tmp_path)


def test_flat_legacy_layout_still_loads_next_to_directories(tmp_path):
    f = _dirfleet(tmp_path)
    _write(f / "fleet.yaml", """
        name: dirfleet
        director: lead
        roles:
          include: [lead, helper, legacy]
        """)
    _write(f / "roles" / "legacy.md", """
        ---
        name: legacy
        kind: director
        profile: director
        ---
        legacy prompt
        """)
    fleet = load_fleet("dirfleet", tmp_path)
    assert fleet.roles["legacy"].prompt == "legacy prompt"
    assert fleet.roles["helper"].prompt == "helper prompt"


def test_roles_entries_that_are_not_role_names_are_ignored(tmp_path):
    f = _dirfleet(tmp_path)
    _write(f / "roles" / "_shared" / "skills" / "common" / "SKILL.md", "---\nname: common\n---\nshared\n")
    _write(f / "roles" / "_shared" / "notes.md", "not a role")
    fleet = load_fleet("dirfleet", tmp_path)
    assert "_shared" not in fleet.roles
    assert set(fleet.roles) == {"lead", "helper"}


def test_editing_a_role_prompt_invalidates_the_cache(tmp_path):
    f = _dirfleet(tmp_path)
    assert load_fleet("dirfleet", tmp_path).roles["helper"].prompt == "helper prompt"
    _write(f / "roles" / "helper" / "prompt.md", "helper prompt, second version")
    assert load_fleet("dirfleet", tmp_path).roles["helper"].prompt == "helper prompt, second version"


def test_editing_a_role_skill_invalidates_the_cache(tmp_path):
    f = _dirfleet(tmp_path)
    first = load_fleet("dirfleet", tmp_path)
    _write(f / "roles" / "helper" / "skills" / "tidy" / "SKILL.md",
           "---\nname: tidy\ndescription: d\n---\na much longer tidy body than before\n")
    assert load_fleet("dirfleet", tmp_path) is not first


def test_child_fleet_extending_a_role_keeps_base_skills_and_overrides_by_name(tmp_path):
    child = tmp_path / "fleets" / "mycoding"
    _write(child / "fleet.yaml", """
        name: mycoding
        extends: coding
        director: planner
        """)
    _write(child / "roles" / "planner" / "role.yaml", """
        schema: role.blast/v1
        name: planner
        extends: planner
        prompt:
          path: prompt.md
        """)
    _write(child / "roles" / "planner" / "prompt.md", "child planner")
    _skill(child / "roles" / "planner" / "skills", "design", "child design")

    planner = load_fleet("mycoding", tmp_path).roles["planner"]
    assert planner.prompt == "child planner"
    assert len(planner.skill_dirs) == 3
    assert _resolved(planner.skill_dirs[0], CODING / "roles" / "_shared") == CODING / "roles" / "_shared" / "skills"
    assert _resolved(planner.skill_dirs[1], CODING / "roles" / "planner") == CODING / "roles" / "planner" / "skills"
    assert _resolved(planner.skill_dirs[-1], child / "roles" / "planner") == child / "roles" / "planner" / "skills"

    plugin = role_plugin(tmp_path, "p", "t1", "planner", skill_dirs=planner.skill_dirs)
    assert sorted(d.name for d in (plugin / "skills").iterdir()) == ["bro", "close-summary", "design", "guide-answer", "plan-dag", "recovery", "unslop"]
    assert "child design" in (plugin / "skills" / "design" / "SKILL.md").read_text(encoding="utf-8")


def test_child_fleet_order_is_base_shared_base_role_child_shared_child_role(tmp_path):
    child = tmp_path / "fleets" / "mycoding"
    _write(child / "fleet.yaml", """
        name: mycoding
        extends: coding
        director: planner
        """)
    _write(child / "roles" / "planner" / "role.yaml", """
        schema: role.blast/v1
        name: planner
        extends: planner
        prompt:
          path: prompt.md
        """)
    _write(child / "roles" / "planner" / "prompt.md", "child planner")
    _skill(child / "roles" / "_shared" / "skills", "bro", "child shared bro")
    _skill(child / "roles" / "planner" / "skills", "design", "child design")

    planner = load_fleet("mycoding", tmp_path).roles["planner"]
    assert [_resolved(p, child / "roles" / "planner") for p in planner.skill_dirs] == [
        CODING / "roles" / "_shared" / "skills",
        CODING / "roles" / "planner" / "skills",
        child / "roles" / "_shared" / "skills",
        child / "roles" / "planner" / "skills",
    ]
    plugin = role_plugin(tmp_path, "p", "t1", "planner", skill_dirs=planner.skill_dirs)
    assert "child shared bro" in (plugin / "skills" / "bro" / "SKILL.md").read_text(encoding="utf-8")
    assert "child design" in (plugin / "skills" / "design" / "SKILL.md").read_text(encoding="utf-8")


# -- skill discovery and merging --------------------------------------------------------------

def test_role_plugin_uses_the_role_skill_dirs(tmp_path):
    planner = builtin_coding_fleet().roles["planner"]
    plugin = role_plugin(tmp_path, "p", "t1", "planner", skill_dirs=planner.skill_dirs)
    assert sorted(d.name for d in (plugin / "skills").iterdir()) == ["bro", "close-summary", "design", "guide-answer", "plan-dag", "recovery", "unslop"]


def test_role_without_any_skill_dirs_has_no_plugin(tmp_path):
    _dirfleet(tmp_path)
    lead = load_fleet("dirfleet", tmp_path).roles["lead"]
    assert lead.skill_dirs == ()
    assert role_skills(tmp_path, "p", "lead", skill_dirs=lead.skill_dirs) == {}
    assert role_plugin(tmp_path, "p", "t1", "lead", skill_dirs=lead.skill_dirs) is None


def test_fleet_without_a_shared_directory_keeps_only_the_role_skill_dirs(tmp_path):
    f = _dirfleet(tmp_path)
    fleet = load_fleet("dirfleet", tmp_path)
    assert len(fleet.roles["helper"].skill_dirs) == 1
    assert _resolved(fleet.roles["helper"].skill_dirs[0], f / "roles" / "helper") == f / "roles" / "helper" / "skills"


def test_shared_skill_reaches_a_role_without_skills_of_its_own(tmp_path):
    f = _dirfleet(tmp_path)
    _skill(f / "roles" / "_shared" / "skills", "common", "shared body")
    fleet = load_fleet("dirfleet", tmp_path)
    assert "_shared" not in fleet.roles
    lead = fleet.roles["lead"]
    assert _resolved(lead.skill_dirs[0], f / "roles" / "lead") == f / "roles" / "_shared" / "skills"
    plugin = role_plugin(tmp_path, "p", "t1", "lead", skill_dirs=lead.skill_dirs)
    assert "shared body" in (plugin / "skills" / "common" / "SKILL.md").read_text(encoding="utf-8")


def test_role_skill_overrides_a_shared_skill_of_the_same_name(tmp_path):
    f = _dirfleet(tmp_path)
    _skill(f / "roles" / "_shared" / "skills", "common", "shared body")
    _skill(f / "roles" / "helper" / "skills", "common", "own body")
    helper = load_fleet("dirfleet", tmp_path).roles["helper"]
    plugin = role_plugin(tmp_path, "p", "t1", "helper", skill_dirs=helper.skill_dirs)
    assert sorted(d.name for d in (plugin / "skills").iterdir()) == ["common", "tidy"]
    assert "own body" in (plugin / "skills" / "common" / "SKILL.md").read_text(encoding="utf-8")
    assert "shared body" not in (plugin / "skills" / "common" / "SKILL.md").read_text(encoding="utf-8")


def test_frontmatter_refused_in_a_shared_skill(tmp_path):
    f = _dirfleet(tmp_path)
    _skill(f / "roles" / "_shared" / "skills", "bad", extra="hooks: {}\n")
    helper = load_fleet("dirfleet", tmp_path).roles["helper"]
    with pytest.raises(SkillError, match="not allowed"):
        role_plugin(tmp_path, "p", "t1", "helper", skill_dirs=helper.skill_dirs)


def test_project_override_replaces_the_builtin_directory_of_the_same_name(tmp_path):
    planner = builtin_coding_fleet().roles["planner"]
    override = tmp_path / "projects" / "p" / "skills" / "planner"
    _skill(override, "design", "project design")
    _skill(override, "extra", "extra")
    plugin = role_plugin(tmp_path, "p", "t1", "planner", skill_dirs=planner.skill_dirs)
    assert sorted(d.name for d in (plugin / "skills").iterdir()) == ["bro", "close-summary", "design", "extra", "guide-answer", "plan-dag", "recovery", "unslop"]
    assert sorted(f.name for f in (plugin / "skills" / "design").iterdir()) == ["SKILL.md"]
    assert "project design" in (plugin / "skills" / "design" / "SKILL.md").read_text(encoding="utf-8")


def test_frontmatter_refused_in_a_role_directory_skill(tmp_path):
    bad = tmp_path / "bad-skills" / "bad"
    _skill(tmp_path / "bad-skills", "bad", extra="allowed-tools: Bash\n")
    with pytest.raises(SkillError, match="not allowed"):
        role_plugin(tmp_path, "p", "t1", "helper", skill_dirs=[str(bad.parent)])


@pytest.mark.parametrize("role", ["..", "a/b", "../planner"])
def test_illegal_role_names_return_no_skills(tmp_path, role):
    planner = builtin_coding_fleet().roles["planner"]
    assert role_skills(tmp_path, "p", role, skill_dirs=planner.skill_dirs) == {}


# -- snapshots --------------------------------------------------------------------------------

def test_skill_dirs_survive_a_snapshot_round_trip(tmp_path):
    fleet = builtin_coding_fleet()
    snapshot = make_fleet_snapshot(fleet)
    restored, digest = fleet_from_snapshot(snapshot)
    assert digest == snapshot["digest"]
    for role in ROLES:
        assert restored.roles[role].skill_dirs == fleet.roles[role].skill_dirs, role
    assert restored.roles["reviewer"].skill_dirs, "reviewer gets the shared skills"
    assert restored.to_dict() == fleet.to_dict()


def test_old_snapshot_without_skill_dirs_falls_back_to_the_loaded_role(tmp_path):
    fleet = builtin_coding_fleet()
    snapshot = make_fleet_snapshot(fleet)
    for role in snapshot["fleet"]["roles"].values():
        role.pop("skill_dirs", None)
    snapshot["digest"] = make_fleet_snapshot_data_digest(snapshot["fleet"])
    restored, _ = fleet_from_snapshot(snapshot)
    for name in ROLES:
        assert restored.roles[name].skill_dirs == fleet.roles[name].skill_dirs, name


# -- packaging --------------------------------------------------------------------------------

def test_package_data_ships_role_directories():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = data["tool"]["setuptools"]["package-data"]["blast"]
    for wanted in ("fleets/*/roles/*/role.yaml", "fleets/*/roles/*/prompt.md", "skills/*/SKILL.md",
                   "fleets/*/roles/*/skills/*/SKILL.md", "pipelines/*/*.yaml", "pipelines/*/*.md"):
        assert any(p == wanted for p in patterns), f"{wanted} missing from package-data"
    assert not any("roles/prompts" in p for p in patterns)
