"""Phase 1 Fleet plugin tests: declarative roles, fleet inheritance, overlays, hot reload,
project binding, generic RoleSpec factory, dynamic planner rules, Stop hooks, custom halt_on,
custom directors, multi-project Scheduler resolution, and dashboard/CLI integration."""
from __future__ import annotations

import io
import hashlib
import json
import os
import textwrap
import time
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

import blast
from blast.agents.prompting import item_work
from policy_helpers import run_policy
from blast.agents.roles import specs_for_fleet
from blast.agents.runner import RunContext
from blast.core import BlastEngine
from blast.setup import config
from blast.setup.fleet import (
    FleetError,
    _parse_form,
    all_known_roles,
    builtin_coding_fleet,
    clear_cache,
    list_fleets,
    load_fleet,
    load_project_fleet,
    fleet_from_snapshot,
    make_fleet_snapshot,
    make_fleet_snapshot_data_digest,
    parse_role_markdown,
)
from blast.core.forms import BUILTIN_TEMPLATES, SHARED_FIELDS
from blast.core.items import Item, ItemRejected, is_halted, ready
from blast.setup.projects import ProjectError, init_project, load_project, update_project_settings
from blast.setup.settings import check_role_models
from blast.dashboard import fold_blackboard
from blast.harness.hooks import hook_stop
from blast.harness.scheduler import Scheduler


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def _make_saas_fleet(home: Path) -> Path:
    fdir = home / "fleets" / "my-saas"
    _write(
        fdir / "fleet.yaml",
        """
        name: my-saas
        version: 1
        description: Full-stack + security + compliance fleet
        extends: coding
        director: planner
        roles:
          include: [planner, explorer, implementer, reviewer, security-auditor, compliance]
        """,
    )
    _write(
        fdir / "roles/planner/role.yaml",
        """
        schema: role.blast/v1
        name: planner
        extra_instructions: |
          Always schedule `security-auditor` after `implementer` for auth or payment changes.
        """,
    )
    _write(
        fdir / "roles" / "security-auditor.md",
        """
        ---
        name: security-auditor
        extends: reviewer
        description: Audits diffs for OWASP vulnerabilities and secret leaks; never edits files.
        default_model: sonnet
        form:
          version: 1
          fields:
            - name: verdict
              type: choice
              options: [pass, fail]
              required: true
              core: true
              halt_on: [fail]
            - name: findings
              type: text
              required: true
              label: Security findings with file:line and severity.
        ---
        ## Scope and Permissions
        - Audit diffs strictly for security flaws. Never modify files.
        """,
    )
    _write(
        fdir / "roles" / "compliance.md",
        """
        ---
        name: compliance
        kind: worker
        description: Checks GDPR and licensing compliance; read-only.
        profile: read-only
        models: [haiku, sonnet, opus]
        default_model: haiku
        form:
          fields:
            - name: risk
              type: choice
              options: [low, medium, critical]
              required: true
              halt_on: [critical]
            - name: notes
              type: text
              required: true
        ---
        ## Scope
        - Verify license headers and PII handling.
        """,
    )
    return fdir


def _make_yaml_fleet(home: Path) -> Path:
    fdir = home / "fleets" / "yaml"
    _write(
        fdir / "fleet.yaml",
        """
        schema: fleet.blast/v1
        name: yaml
        director: base
        roles:
          include: [base, inherited, override]
        """,
    )
    _write(
        fdir / "roles" / "base.yaml",
        """
        schema: role.blast/v1
        name: base
        kind: director
        profile: planner
        prompt:
          path: prompts/base.md
        """,
    )
    _write(
        fdir / "roles" / "inherited.yaml",
        """
        schema: role.blast/v1
        name: inherited
        extends: base
        """,
    )
    _write(
        fdir / "roles" / "override.yaml",
        """
        schema: role.blast/v1
        name: override
        extends: base
        prompt:
          path: prompts/override.md
        """,
    )
    _write(fdir / "roles" / "prompts" / "base.md", "first prompt")
    _write(fdir / "roles" / "prompts" / "override.md", "replacement prompt")
    return fdir


# -- 1. Built-in coding fleet parity ---------------------------------------------------------

def test_versioned_yaml_roles_resolve_prompts_and_invalidate_cache(tmp_path):
    clear_cache()
    fdir = _make_yaml_fleet(tmp_path)

    fleet = load_fleet("yaml", tmp_path)
    inherited = fleet.roles["inherited"]
    assert inherited.prompt == "first prompt"
    assert inherited.prompt_hash == hashlib.sha256(b"first prompt").hexdigest()
    assert fleet.roles["override"].prompt == "replacement prompt"

    snapshot = make_fleet_snapshot(fleet)
    restored, digest = fleet_from_snapshot(snapshot)
    assert digest == snapshot["digest"]
    assert restored.to_dict() == fleet.to_dict()
    assert restored.roles["inherited"].prompt == inherited.prompt
    assert restored.roles["inherited"].prompt_hash == inherited.prompt_hash

    prompt_path = fdir / "roles" / "prompts" / "base.md"
    prompt_path.write_text("other prompt", encoding="utf-8")
    os.utime(prompt_path, ns=(time.time_ns() + 1_000_000, time.time_ns() + 1_000_000))
    changed = load_fleet("yaml", tmp_path)
    assert changed.roles["inherited"].prompt == "other prompt"
    assert changed.roles["inherited"].prompt_hash != inherited.prompt_hash

    role_file = fdir / "roles" / "base.yaml"
    role_file.write_text(role_file.read_text().replace("prompts/base.md", "prompts/next.md"))
    new_prompt = fdir / "roles" / "prompts" / "next.md"
    new_prompt.write_text("new target")
    assert load_fleet("yaml", tmp_path).roles["inherited"].prompt == "new target"
    new_prompt.write_text("edited new target")
    assert load_fleet("yaml", tmp_path).roles["inherited"].prompt == "edited new target"


def test_task_fleet_snapshot_is_pinned_once_and_replayable(tmp_path):
    clear_cache()
    fdir = _make_yaml_fleet(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    init_project(tmp_path, "app", roots=[str(repo)])
    engine = BlastEngine(str(tmp_path), project="app")
    engine.declare_task("t1", "Snapshot fleet", goal="Pin the resolved fleet", run="running")

    original = load_fleet("yaml", tmp_path)
    pinned, digest = engine.pin_task_fleet("t1", original)
    assert pinned.to_dict() == original.to_dict()
    assert engine.task_fleet_snapshot("t1") == (pinned, digest)

    prompt_path = fdir / "roles" / "prompts" / "base.md"
    prompt_path.write_text("updated prompt", encoding="utf-8")
    os.utime(prompt_path, ns=(time.time_ns() + 1_000_000, time.time_ns() + 1_000_000))
    changed = load_fleet("yaml", tmp_path)
    later, later_digest = engine.pin_task_fleet("t1", changed)
    assert later_digest == digest
    assert later.roles["base"].prompt == "first prompt"


@pytest.mark.parametrize("schema_line", ["schema: fleet.blast/v1\n", ""])
def test_leftover_tiers_key_in_a_manifest_is_ignored(tmp_path, schema_line):
    clear_cache()
    manifest = _make_yaml_fleet(tmp_path) / "fleet.yaml"
    text = "".join(l for l in manifest.read_text(encoding="utf-8").splitlines(True) if not l.startswith("schema:"))
    manifest.write_text(schema_line + text, encoding="utf-8")
    plain = make_fleet_snapshot(load_fleet("yaml", tmp_path))
    clear_cache()
    manifest.write_text(schema_line + text + "tiers:\n  trivial: {director: none, models: {base: sonnet}}\n",
                        encoding="utf-8")
    assert make_fleet_snapshot(load_fleet("yaml", tmp_path)) == plain


def test_leftover_tiers_key_in_an_old_snapshot_is_ignored():
    snap = make_fleet_snapshot(builtin_coding_fleet())
    assert "tiers" not in snap["fleet"]
    old = json.loads(json.dumps(snap))
    old["fleet"]["tiers"] = {"trivial": {"director": "none", "models": {"implementer": "sonnet"}}}
    old["digest"] = make_fleet_snapshot_data_digest(old["fleet"])
    restored, digest = fleet_from_snapshot(old)
    assert digest == old["digest"]
    assert "tiers" not in restored.to_dict()


def test_versioned_yaml_rejects_invalid_schema_references_and_ambiguous_roles(tmp_path):
    clear_cache()
    fdir = _make_yaml_fleet(tmp_path)
    fleet_file = fdir / "fleet.yaml"
    fleet_file.write_text(fleet_file.read_text(encoding="utf-8").replace("fleet.blast/v1", "fleet.blast/v2"),
                          encoding="utf-8")
    with pytest.raises(FleetError, match=r"fleet\.yaml: unsupported schema"):
        load_fleet("yaml", tmp_path)

    clear_cache()
    fdir = _make_yaml_fleet(tmp_path)
    role_file = fdir / "roles" / "base.yaml"
    role_file.write_text(role_file.read_text(encoding="utf-8").replace(
        "profile: planner", "profile: planner\nunknown_option: true"), encoding="utf-8")
    with pytest.raises(FleetError, match="unknown_option"):
        load_fleet("yaml", tmp_path)

    clear_cache()
    fdir = _make_yaml_fleet(tmp_path)
    _write(fdir / "roles" / "base.md", "---\nname: base\n---\nLegacy prompt.\n")
    with pytest.raises(FleetError, match="defined in both"):
        load_fleet("yaml", tmp_path)
    (fdir / "roles" / "base.md").unlink()

    clear_cache()
    fdir = _make_yaml_fleet(tmp_path)
    base_file = fdir / "roles" / "base.yaml"
    base_file.write_text(base_file.read_text(encoding="utf-8").replace("prompts/base.md", "prompts/missing.md"),
                         encoding="utf-8")
    with pytest.raises(FleetError, match="cannot read prompt"):
        load_fleet("yaml", tmp_path)


def test_builtin_coding_fleet_matches_legacy_defaults():
    fleet = builtin_coding_fleet()
    assert fleet.name == "coding"
    assert fleet.director == "planner"
    assert list(fleet.roles) == ["planner", "explorer", "implementer", "tester", "reviewer"]
    assert set(fleet.worker_roles()) == {"explorer", "implementer", "tester", "reviewer"}
    assert fleet.worker_roles()["implementer"].writes and not fleet.worker_roles()["explorer"].writes
    assert set(fleet.templates()) == set(BUILTIN_TEMPLATES)
    assert fleet.director_roles() == ("planner",)
    assert fleet.halt_rules() == {"criteria": ("unclear",), "verdict": ("fail", "redesign")}
    for name, rdef in fleet.roles.items():
        assert rdef.prompt.strip(), f"built-in role {name} must carry a non-empty prompt body"
        assert rdef.description.strip(), f"built-in role {name} must carry a description"


def test_form_fields_are_grouped_and_do_not_repeat_their_direction():
    fleet = builtin_coding_fleet()
    definition = fleet.to_dict()
    assert [f["name"] for f in definition["shared_fields"]["input"]] == ["lang"]
    assert [f["name"] for f in definition["shared_fields"]["output"]] == ["output_lang"]
    fields = definition["roles"]["implementer"]["form"]["fields"]
    assert [f["name"] for f in fields["input"]] == ["files"]
    assert "notes" in {f["name"] for f in fields["output"]}
    assert all("fill" not in f for group in fields.values() for f in group)

    _, parsed = _parse_form({"schema_version": 2, "fields": {
        "input": [{"name": "topic", "type": "text"}],
        "output": [{"name": "answer", "type": "text"}],
    }}, "example", "example.yaml")
    assert [(field.name, field.fill) for field in parsed] == [("topic", "input"), ("answer", "output")]
    with pytest.raises(FleetError, match="must not define fill"):
        _parse_form({"schema_version": 2, "fields": {"input": [{"name": "topic", "fill": "output"}]}},
                    "example", "example.yaml")


# -- 2. Role Markdown parsing & validation ---------------------------------------------------

def test_parse_role_markdown_defaults_and_errors():
    role, ext, rep = parse_role_markdown(
        """---
name: writer
description: Writes documentation.
profile: workspace-write
form:
  - name: doc_path
    type: ref
    kind: file
    required: true
---
Write concise Markdown docs.
""",
        source="writer.md",
    )
    assert role.name == "writer" and role.writes is True and ext is None and rep is False
    assert role.models == ("sonnet", "opus") and role.default_model == "sonnet"
    assert role.warm_start is False and role.timeout == 1800.0
    assert role.to_template().field("doc_path").kind == "file"
    assert role.prompt == "Write concise Markdown docs."

    # Reserved role name rejected
    with pytest.raises(FleetError, match="invalid role name"):
        parse_role_markdown("---\nname: human\n---\nHi")

    # Reserved form field rejected
    with pytest.raises(FleetError, match="reserved"):
        parse_role_markdown("---\nname: bad\nform:\n  - name: summary\n    type: text\n---\nHi")

    # Invalid halt_on value rejected
    with pytest.raises(FleetError, match="halt_on"):
        parse_role_markdown(
            "---\nname: bad\nform:\n  - name: status\n    type: choice\n    options: [ok, err]\n    halt_on: [boom]\n---\nHi"
        )

    # Unclosed frontmatter rejected
    with pytest.raises(FleetError, match="unclosed"):
        parse_role_markdown("---\nname: broken\nno closing fence")

    # Removed prompt_append metadata is rejected rather than silently ignored.
    with pytest.raises(FleetError, match="unknown role metadata keys: prompt_append"):
        parse_role_markdown("---\nname: old\nprompt_append: Extra rule.\n---\n")


# -- 3. Fleet inheritance, role extends, filtering, cycles -----------------------------------

def test_fleet_inheritance_role_extends_and_extra_instructions(tmp_path):
    clear_cache()
    _make_saas_fleet(tmp_path)

    fleets = {f.name: f for f in list_fleets(tmp_path)}
    assert {"coding", "my-saas"} <= set(fleets)

    f = load_fleet("my-saas", tmp_path)
    assert list(f.roles) == ["planner", "explorer", "implementer", "reviewer", "security-auditor", "compliance"]

    # security-auditor inherited reviewer's capabilities/models/timeout via `extends: reviewer`
    sec = f.roles["security-auditor"]
    assert sec.capabilities == "reviewer"
    assert sec.models == f.roles["reviewer"].models  # inherited whole
    assert not any(m.partition(":")[0] == "codex-srt" for m in sec.models)
    assert sec.default_model == "sonnet"
    assert sec.timeout == 600.0
    assert sec.writes is False
    assert sec.halt_rules == {"verdict": ("fail",)}
    assert f.halt_rules()["risk"] == ("critical",)
    assert f.roles["planner"].prompt.startswith(builtin_coding_fleet().roles["planner"].prompt + "\n\n")
    assert "auth or payment changes" in f.roles["planner"].prompt

    # the reviewer's two codex models are plain codex choices; a derived role inherits them, and no srt name
    names = ("codex:gpt-6.2-sol", "codex:gpt-6.2-astra")
    assert set(names) <= set(f.roles["reviewer"].models)
    assert set(names) <= set(f.roles["security-auditor"].models)
    for name in names:
        assert check_role_models({"reviewer": name}, f) == {"reviewer": name}
        assert check_role_models({"security-auditor": name}, f) == {"security-auditor": name}


def test_role_instructions_accumulate_across_project_overlays_and_pin(tmp_path):
    base = _make_saas_fleet(tmp_path)
    root = tmp_path / "repo"
    _write(base / "roles/reviewer/role.yaml",
           "schema: role.blast/v1\nname: reviewer\nextra_instructions: Check the release notes.")
    _write(root / ".blast/roles/reviewer/role.yaml",
           "schema: role.blast/v1\nname: reviewer\nextra_instructions: Check the project changelog.")
    init_project(tmp_path, "sample", roots=[str(root)], fleet="my-saas")
    fleet = load_project_fleet(tmp_path, "sample")
    prompt = (builtin_coding_fleet().roles["reviewer"].prompt
              + "\n\nCheck the release notes.\n\nCheck the project changelog.")
    assert fleet.roles["reviewer"].prompt == prompt
    snapshot = make_fleet_snapshot(fleet)
    restored, _ = fleet_from_snapshot(snapshot)
    assert restored.roles["reviewer"].prompt == prompt
    assert "project changelog" not in restored.roles["planner"].prompt


def test_old_snapshot_preserves_its_director_guidance():
    fleet = builtin_coding_fleet()
    snapshot = make_fleet_snapshot(fleet)
    assert "routing_hints" not in snapshot["fleet"]
    snapshot["fleet"]["routing_hints"] = "Read the pinned project brief."
    snapshot["digest"] = make_fleet_snapshot_data_digest(snapshot["fleet"])
    restored, digest = fleet_from_snapshot(snapshot)
    assert digest == snapshot["digest"]
    assert restored.roles["planner"].prompt == fleet.roles["planner"].prompt + "\n\nRead the pinned project brief."
    assert restored.roles["tester"].prompt == fleet.roles["tester"].prompt


def test_fleet_and_role_extends_cycle_detection(tmp_path):
    clear_cache()
    _write(tmp_path / "fleets" / "a" / "fleet.yaml", "name: a\nextends: b\n")
    _write(tmp_path / "fleets" / "b" / "fleet.yaml", "name: b\nextends: a\n")
    with pytest.raises(FleetError, match="extends cycle"):
        load_fleet("a", tmp_path)

    _write(tmp_path / "fleets" / "rcycle" / "fleet.yaml", "name: rcycle\n")
    _write(tmp_path / "fleets" / "rcycle" / "roles" / "x.md", "---\nname: x\nextends: y\n---\nX\n")
    _write(tmp_path / "fleets" / "rcycle" / "roles" / "y.md", "---\nname: y\nextends: x\n---\nY\n")
    with pytest.raises(FleetError, match="extends cycle"):
        load_fleet("rcycle", tmp_path)


# -- 4. Repo-local .blast/ overlay & mtime hot-reload ----------------------------------------

def test_repo_local_overlay_and_hot_reload(tmp_path):
    clear_cache()
    repo = tmp_path / "repo"
    repo.mkdir()
    init_project(tmp_path, "app", roots=[str(repo)])

    # Initially uses built-in coding fleet
    f1 = load_project_fleet(tmp_path, "app")
    assert f1.roles["reviewer"].default_model == "opus"
    assert "custom-check" not in f1.roles

    # Add a repo-local full prompt override for reviewer + a new role under .blast/roles/
    rev_override = _write(
        repo / ".blast" / "roles" / "reviewer.md",
        """
        ---
        default_model: codex
        ---
        Always check SQL migrations for lock safety.
        """,
    )
    _write(
        repo / ".blast" / "roles" / "custom-check.md",
        """
        ---
        description: Runs custom lint checks.
        ---
        Check code style.
        """,
    )

    f2 = load_project_fleet(tmp_path, "app")
    assert f2.roles["reviewer"].default_model == "codex"
    # Keep the built-in reviewer form while replacing its prompt.
    assert f2.roles["reviewer"].to_template().field("verdict") is not None
    assert f2.roles["reviewer"].prompt == "Always check SQL migrations for lock safety."
    assert "Declaration-bound judging" not in f2.roles["reviewer"].prompt
    assert "custom-check" in f2.roles

    # Edit the file (bump mtime) and confirm hot reload without clear_cache()
    time.sleep(0.01)
    rev_override.write_text("---\ndefault_model: sonnet\n---\nUpdated rule.\n", encoding="utf-8")
    os.utime(rev_override, ns=(time.time_ns() + 1_000_000, time.time_ns() + 1_000_000))
    f3 = load_project_fleet(tmp_path, "app")
    assert f3.roles["reviewer"].default_model == "sonnet"
    assert f3.roles["reviewer"].prompt == "Updated rule."


# -- 5. Project binding & global config dynamic role keys ------------------------------------

def test_project_fleet_binding_and_dynamic_config(tmp_path):
    clear_cache()
    _make_saas_fleet(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()

    with pytest.raises(ProjectError, match="unknown fleet"):
        init_project(tmp_path, "bad", roots=[str(repo)], fleet="nonexistent")

    p = init_project(tmp_path, "saas", roots=[str(repo)], fleet="my-saas")
    assert p.fleet == "my-saas"
    assert load_project(tmp_path, "saas").fleet == "my-saas"

    # Project settings accept models and efforts for custom roles of the bound fleet
    p = update_project_settings(
        tmp_path, "saas",
        models={"security-auditor": "opus", "compliance": "haiku"},
        efforts={"security-auditor": "high"},
    )
    assert p.models["security-auditor"] == "opus"
    assert p.efforts["security-auditor"] == "high"

    # Excluded role (tester) is rejected on this fleet
    with pytest.raises(ValueError, match="unknown role"):
        update_project_settings(tmp_path, "saas", models={"tester": "haiku"})

    # Global config recognizes custom fleet roles
    assert "security-auditor" in all_known_roles(tmp_path)
    cfg_path = config.config_path(tmp_path)
    cfg_path.write_text(json.dumps({
        "roles": {"security-auditor": {"model": "codex", "timeout": 420, "effort": "medium"}}
    }), encoding="utf-8")
    checked = config.checked_config(tmp_path)
    assert checked["roles"]["security-auditor"]["model"] == "codex"
    vals = config.values(checked, home=tmp_path)
    assert vals["roles.security-auditor.model"] == "codex"
    assert vals["roles.security-auditor.timeout"] == 420.0


# -- 6. Generic RoleSpec factory & dynamic planner rules -------------------------------------

def test_spec_from_role_and_dynamic_plan_rules(tmp_path):
    clear_cache()
    _make_saas_fleet(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    init_project(tmp_path, "saas", roots=[str(repo)], fleet="my-saas")
    fleet = load_project_fleet(tmp_path, "saas")

    specs = {s.name: s for s in specs_for_fleet(fleet, home=tmp_path)}
    assert set(specs) == {"planner", "explorer", "implementer", "reviewer", "security-auditor", "compliance"}

    def flag_val(cmd: List[str], flag: str) -> str:
        return cmd[cmd.index(flag) + 1]

    # Planner system prompt dynamically includes custom roles + form notes + role instructions
    p_ctx = RunContext(
        home=tmp_path, project="saas", task="t1", role="planner", author="claude-planner",
        cwd=str(repo), work={"kind": "item", "item": "planner", "title": "Plan", "why": {"kind": "start"}},
        session_id="s1", resume=False, item="planner",
    )
    p_sys = flag_val(specs["planner"].command(p_ctx), "--append-system-prompt")
    assert "`security-auditor`" in p_sys
    assert "verdict(pass/fail)*" in p_sys
    assert "auth or payment changes" in p_sys

    # Worker system prompt wraps custom role instructions + WORKER.md + PROTOCOL.md
    s_ctx = RunContext(
        home=tmp_path, project="saas", task="t1", role="security-auditor", author="claude-security-auditor",
        cwd=str(repo), work={"kind": "item", "item": "sec1", "title": "Audit auth"},
        session_id="s2", resume=False, item="sec1",
    )
    s_cmd = specs["security-auditor"].command(s_ctx)
    s_sys = flag_val(s_cmd, "--append-system-prompt")
    assert '<role_instructions role="security-auditor">' in s_sys
    assert "Audit diffs strictly for security flaws." in s_sys
    assert "<worker_protocol>" in s_sys and "<board_protocol>" in s_sys
    assert "hook-stop security-auditor" in flag_val(s_cmd, "--settings")

    # --no-implementer (exclude_writes=True) omits writing roles
    ro_specs = {s.name: s for s in specs_for_fleet(fleet, home=tmp_path, exclude_writes=True)}
    assert "implementer" not in ro_specs
    assert "security-auditor" in ro_specs
    assert "implementer" not in ro_specs["planner"].env(p_ctx)["BLAST_PLAN_ROLES"]


# -- 7. End-to-end: Blackboard + Stop hook + Custom halt_on + Custom Director + Multi-Project Scheduler + Dashboard

def test_end_to_end_custom_role_hook_halt_and_dashboard(tmp_path):
    clear_cache()
    _make_saas_fleet(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    p = init_project(tmp_path, "saas", roots=[str(repo)], fleet="my-saas")
    eng = BlastEngine(str(tmp_path), project="saas")
    fleet = eng.fleet()
    roles = fleet.role_traits()

    eng.declare_task("t1", "Ship billing", goal="Add Stripe webhook", run="running", director="none")
    eng.add_items("t1", [
        Item(key="comp", title="Compliance check", role="compliance"),
        Item(key="sec", title="Security audit", role="security-auditor", after=("comp",)),
    ], roles=roles)

    state = eng.get_blackboard_state("t1")
    # item_work exposes custom role's form fields
    comp_item = Item.from_record(next(e for e in state["entries"] if e.get("key") == "comp"))
    work = item_work(comp_item, state, templates=fleet.templates())
    assert [f["name"] for f in work["output_form"]["fields"]] == ["risk", "notes", "output_lang"]  # ``lang`` is a creator input

    # Stop hook enforces custom role's required fields
    env = {"BLAST_HOME": str(tmp_path), "BLAST_PROJECT": "saas", "BLAST_TASK": "t1", "BLAST_ITEM": "comp"}
    blocked_json = hook_stop("compliance", io.StringIO("{}"), env)
    assert blocked_json is not None
    reason = json.loads(blocked_json)["reason"]
    assert "<risk>\nlow|medium|critical\n</risk>" in reason
    assert "<notes>" in reason

    # Missing required field is rejected
    with pytest.raises(ItemRejected, match="risk: required"):
        eng.report_item("t1", "comp", "Checked", roles=roles, form={"notes": "ok"})

    # Custom `halt_on: [critical]` halts downstream `after` dependant!
    eng.report_item("t1", "comp", "Found critical GDPR issue", roles=roles,
                    form={"risk": "critical", "notes": "Unencrypted PII export"})
    state = eng.get_blackboard_state("t1")
    from blast.core.items import folded
    assert is_halted(folded(state)["comp"], fleet.halt_rules()) is True
    assert ready(state, (), director_roles=fleet.director_roles(), halt_rules=fleet.halt_rules()) == []

    # Dashboard renders custom form, model_roles, and director_roles cleanly
    tasks, _ = fold_blackboard(p)
    assert len(tasks) == 1
    t_view = tasks[0]
    assert "security-auditor" in t_view["model_roles"]
    comp_view = next(i for i in t_view["items"] if i["key"] == "comp")
    assert comp_view["output_form"]["values"]["risk"] == "critical"

    # Deleting the custom fleet later must NOT crash historical board replay!
    import shutil
    shutil.rmtree(tmp_path / "fleets" / "my-saas")
    clear_cache()
    # Point project back to coding so historical board has an unknown role `compliance`
    update_project_settings(tmp_path, "saas", unset_fleet=True)
    p2 = load_project(tmp_path, "saas")
    tasks_after, _ = fold_blackboard(p2)
    assert len(tasks_after) == 1
    assert any(i["key"] == "comp" for i in tasks_after[0]["items"])


def test_custom_director_and_multi_project_scheduler(tmp_path):
    clear_cache()
    # Custom fleet with a non-planner director role (`chief`) and custom worker (`scribe`)
    fdir = tmp_path / "fleets" / "editorial"
    _write(
        fdir / "fleet.yaml",
        """
        name: editorial
        director: chief
        """,
    )
    _write(
        fdir / "roles" / "chief.md",
        """
        ---
        name: chief
        kind: director
        description: Editorial chief who assigns articles to scribes.
        ---
        Assign writing work to `scribe`.
        """,
    )
    _write(
        fdir / "roles" / "scribe.md",
        """
        ---
        name: scribe
        kind: worker
        description: Drafts articles.
        form:
          fields:
            - name: draft
              type: text
              required: true
        ---
        Write clear prose.
        """,
    )

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    init_project(tmp_path, "proj-code", roots=[str(repo_a)])  # default coding fleet
    init_project(tmp_path, "proj-ed", roots=[str(repo_b)], fleet="editorial")

    eng_a = BlastEngine(str(tmp_path), project="proj-code")
    eng_b = BlastEngine(str(tmp_path), project="proj-ed")
    eng_a.declare_task("t1", "Code task", goal="Explore repo", run="running")
    eng_b.declare_task("t1", "Article task", goal="Write launch post", run="running")

    launched: List[Dict[str, Any]] = []

    def fake_runner(home, project, assignment, spec, **kw):
        launched.append({"project": project, "task": assignment.task, "role": spec.name, "item": assignment.item})
        eng = BlastEngine(str(home), project=project)
        roles = eng.fleet().role_traits()
        if spec.directs:
            child_role = "scribe" if project == "proj-ed" else "explorer"
            eng.report_item(
                assignment.task, assignment.item, "Planned work", roles=roles,
                items=[Item(key="step1", title="First step", role=child_role, next="done")],
            )
        else:
            form = {"draft": "Launch post"} if spec.name == "scribe" else {"findings": "Explored"}
            eng.report_item(assignment.task, assignment.item, "Done", roles=roles, form=form)
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": True, "ok": True,
                "outcome": "ok", "cost_usd": 0.01}

    def resolver(project_id: str, fleet):
        return {s.name: s for s in specs_for_fleet(fleet, home=tmp_path)}

    sched = Scheduler(tmp_path, runner=fake_runner, spec_resolver=resolver)
    try:
        sched.scan()
        deadline = time.monotonic() + 5.0
        while len(launched) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        sched.scan()
        deadline = time.monotonic() + 5.0
        while len(launched) < 4 and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        sched.stop()

    pairs = {(x["project"], x["role"]) for x in launched}
    assert ("proj-code", "planner") in pairs
    assert ("proj-code", "explorer") in pairs
    assert ("proj-ed", "chief") in pairs
    assert ("proj-ed", "scribe") in pairs
    for project, task in (("proj-code", "t1"), ("proj-ed", "t1")):
        snapshot, digest = BlastEngine(str(tmp_path), project=project).task_fleet_snapshot(task)
        assert digest
        assert snapshot.name == ("coding" if project == "proj-code" else "editorial")


def test_cli_project_fleet_and_custom_role_item(tmp_path, monkeypatch, capsys):
    from blast.cli import main as cli_main

    clear_cache()
    _make_saas_fleet(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("BLAST_HOME", str(tmp_path))

    def run(*argv: str):
        capsys.readouterr()
        try:
            cli_main(list(argv))
            code = 0
        except SystemExit as e:
            code = int(e.code) if isinstance(e.code, int) else 1
        out, err = capsys.readouterr()
        return code, out, err

    code, out, err = run("project", "init", "saas", "--root", str(repo), "--fleet", "my-saas", "--json")
    assert code == 0, err
    assert json.loads(out)["project"]["fleet"] == "my-saas"

    monkeypatch.setenv("BLAST_PROJECT", "saas")
    code, out, err = run("set", "--project", "--json")
    assert code == 0 and json.loads(out)["fleet"] == "my-saas"

    code, out, err = run("bb", "add", "--new", "Audit checkout", "--role", "security-auditor", "--key", "sec1")
    assert code == 0, err
    code, out, err = run("bb", "show", "t1", "--item", "sec1", "--json")
    assert code == 0, err
    shown = json.loads(out)
    assert [f["name"] for f in shown["fields"]] == ["verdict", "findings", "lang", "output_lang"]

    code, out, err = run("set", "--project", "--unset-fleet", "--json")
    assert code == 0 and "fleet" not in json.loads(out)



def test_shared_fields_reach_every_agent_role_and_never_human():
    fleet = builtin_coding_fleet()
    assert fleet.shared_fields == SHARED_FIELDS
    templates = fleet.templates()
    for name in fleet.roles:
        assert templates[name].fields[-2:] == SHARED_FIELDS, name
    assert templates["human"].fields == ()
    assert set(templates) == set(BUILTIN_TEMPLATES)


def test_shared_fields_inherit_override_by_role_and_survive_a_snapshot(tmp_path):
    d = tmp_path / "fleets" / "child"
    (d / "roles").mkdir(parents=True)
    (d / "fleet.yaml").write_text("schema: fleet.blast/v1\nname: child\nextends: coding\n"
                                  "shared_fields:\n- {name: checked, type: boolean, required: true, equals: true}\n")
    (d / "roles" / "own.md").write_text("---\nform:\n  fields:\n  - {name: lang, fill: creator, label: mine}\n"
                                        "---\nDo it.")
    fleet = load_fleet("child", tmp_path)
    assert [f.name for f in fleet.shared_fields] == ["lang", "output_lang", "checked"]
    own = fleet.templates()["own"]
    assert [f.name for f in own.fields] == ["lang", "output_lang", "checked"] and own.field("lang").label == "mine"
    snapshot = make_fleet_snapshot(fleet)
    restored, digest = fleet_from_snapshot(snapshot)
    assert restored.shared_fields == fleet.shared_fields and restored.templates() == fleet.templates()
    assert digest == snapshot["digest"]
    legacy = {k: v for k, v in snapshot["fleet"].items() if k != "shared_fields"}
    old, _ = fleet_from_snapshot({**snapshot, "fleet": legacy, "digest": make_fleet_snapshot_data_digest(legacy)})
    assert [f.name for f in old.templates()["explorer"].fields][-1] == "lang"
    (d / "fleet.yaml").write_text("schema: fleet.blast/v1\nname: child\nextends: coding\n"
                                  "shared_fields:\n- {name: x, matches: nope}\n")
    with pytest.raises(FleetError, match="unknown field"):
        load_fleet("child", tmp_path)


# -- warm_start (old name: resume) -----------------------------------------------------------

_WARM_ROLE = "---\nname: w\nkind: worker\nprofile: workspace-write\n{extra}---\nbody\n"


def test_role_yaml_accepts_old_resume_name_as_warm_start_alias():
    old = parse_role_markdown(_WARM_ROLE.format(extra="resume: true\n"), source="w.md")[0]
    new = parse_role_markdown(_WARM_ROLE.format(extra="warm_start: true\n"), source="w.md")[0]
    assert old.warm_start is True and new.warm_start is True
    assert old.to_dict() == new.to_dict()
    # a writing role defaults to a cold start; the old and the new name both override it
    assert parse_role_markdown(_WARM_ROLE.format(extra=""), source="w.md")[0].warm_start is False
    with pytest.raises(FleetError, match="not both"):
        parse_role_markdown(_WARM_ROLE.format(extra="resume: true\nwarm_start: true\n"), source="w.md")


def test_snapshot_writes_warm_start_only_and_loads_old_resume_snapshots():
    fleet = builtin_coding_fleet()
    snap = make_fleet_snapshot(fleet)
    roles = snap["fleet"]["roles"]
    assert all("warm_start" in r and "resume" not in r for r in roles.values())

    old = json.loads(json.dumps(snap))
    for r in old["fleet"]["roles"].values():
        r["resume"] = r.pop("warm_start")
    old["digest"] = make_fleet_snapshot_data_digest(old["fleet"])
    restored, digest = fleet_from_snapshot(old)
    assert digest == old["digest"]  # not migrated or rewritten
    assert all("resume" in r for r in old["fleet"]["roles"].values())
    assert {n: r.warm_start for n, r in restored.roles.items()} == {n: r.warm_start for n, r in fleet.roles.items()}

    both = json.loads(json.dumps(snap))
    for r in both["fleet"]["roles"].values():
        r["resume"] = r["warm_start"]
    both["digest"] = make_fleet_snapshot_data_digest(both["fleet"])
    with pytest.raises(FleetError, match="both warm_start and resume"):
        fleet_from_snapshot(both)


# -- declarative profiles (P1): a `profile:` name must be a known profile ----------------------

def test_an_unknown_profile_name_fails_the_load_and_names_it(tmp_path):
    clear_cache()
    fdir = tmp_path / "fleets" / "mine"
    (fdir / "roles" / "explorer").mkdir(parents=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / "explorer" / "role.yaml").write_text(
        "schema: role.blast/v1\nname: explorer\nprofile: nope\n")
    with pytest.raises(FleetError, match="nope"):
        load_fleet("mine", tmp_path)


# -- P2 red: profiles as YAML files (B1) and legacy capabilities/writes migration (B2) -----------

PROFILE_DIR = Path(str(files("blast_data"))) / "profiles"
PROFILE_FIELDS = {"workspace", "scratch", "shell", "network", "board_ops"}
# Each built-in role's profile, as the YAML file names it, with the values the role has today.
BUILTIN_PROFILE_VALUES = {
    "explorer": {"workspace": "ro", "shell": True},
    "reviewer": {"workspace": "ro", "shell": False},
    "implementer": {"workspace": "rw", "shell": True},
    "tester": {"workspace": "rw", "shell": True},
    "planner": {"workspace": "ro", "shell": False},
}
BUILTIN_ROLE_PROFILE = {"explorer": "explorer", "reviewer": "reviewer", "implementer": "implementer",
                        "tester": "tester", "planner": "planner"}


@pytest.mark.unit
@pytest.mark.parametrize("name", list(BUILTIN_PROFILE_VALUES))
def test_a_builtin_profile_is_a_yaml_file_with_exactly_the_declared_fields(name):
    path = PROFILE_DIR / f"{name}.yaml"
    assert path.is_file(), f"missing built-in profile file {path}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(data) == PROFILE_FIELDS, f"{path.name}: fields {sorted(data)} are not {sorted(PROFILE_FIELDS)}"
    assert data["workspace"] in ("ro", "rw")
    assert isinstance(data["scratch"], bool) and isinstance(data["shell"], bool)
    assert data["network"] is None or isinstance(data["network"], list)
    assert isinstance(data["board_ops"], list)
    for key, value in BUILTIN_PROFILE_VALUES[name].items():
        assert data[key] == value, (name, key)


@pytest.mark.unit
@pytest.mark.parametrize("role", list(BUILTIN_ROLE_PROFILE))
def test_a_builtin_role_resolves_to_the_contents_of_its_profile_file(role):
    data = yaml.safe_load((PROFILE_DIR / f"{BUILTIN_ROLE_PROFILE[role]}.yaml").read_text(encoding="utf-8"))
    policy = run_policy(builtin_coding_fleet().roles[role], "normal", runtime="claude")
    assert policy.workspace_write == (data["workspace"] == "rw")
    assert policy.general_shell == data["shell"]
    assert policy.scratch_write == data["scratch"]
    assert set(policy.board_ops) == set(data["board_ops"])
    assert policy.network == (None if data["network"] is None else tuple(data["network"]))


def _project_with_profile(tmp_path, name, profile_text, role="explorer"):
    """A repository whose ``.blast`` declares profile ``name`` (YAML text) and a role that uses it."""
    repo = tmp_path / "repo"
    _write(repo / ".blast" / "profiles" / f"{name}.yaml", profile_text)
    _write(repo / ".blast" / "roles" / role / "role.yaml",
           f"schema: role.blast/v1\nname: {role}\nprofile: {name}\n")
    init_project(tmp_path, "app", roots=[str(repo)])
    return load_project_fleet(tmp_path, "app").roles[role]


@pytest.mark.unit
def test_a_project_profile_yaml_can_be_referenced_by_a_role(tmp_path):
    board_ops = ["show", "context", "ref", "refs", "diff", "ls", "report"]
    role = _project_with_profile(
        tmp_path, "quiet-reader",
        "workspace: ro\nscratch: true\nshell: true\nnetwork: null\nboard_ops: [" + ", ".join(board_ops) + "]\n")
    policy = run_policy(role)
    assert not policy.workspace_write and policy.general_shell and policy.scratch_write
    assert set(policy.board_ops) == set(board_ops)


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "workspace: ro\nscratch: true\nshell: true\nboard_ops: [show]\n",  # no network
    "workspace: ro\nscratch: true\nshell: true\nnetwork: null\nboard_ops: [show]\nmystery: 1\n",  # unknown key
])
def test_a_profile_yaml_with_a_missing_or_unknown_field_is_refused_by_file_name(tmp_path, text):
    with pytest.raises(FleetError, match=r"thin-reader\.yaml"):
        run_policy(_project_with_profile(tmp_path, "thin-reader", text))


def test_snapshot_skill_dirs_of_the_old_builtin_location_are_mapped_to_the_current_one(tmp_path):
    fleet = builtin_coding_fleet()
    data = make_fleet_snapshot(fleet)["fleet"]
    old_root = "/gone/lib/python3.12/site-packages/blast/fleets"
    current = str(Path(fleet.roles["planner"].skill_dirs[-1]).parents[3])  # <fleets>/coding/roles/planner/skills
    for role in data["roles"].values():
        role["skill_dirs"] = [old_root + d[len(current):] for d in role["skill_dirs"]]
    kept = tmp_path / "blast" / "fleets" / "coding" / "roles" / "planner" / "skills"
    kept.mkdir(parents=True)
    unknown = old_root + "/nope/roles/planner/skills"
    data["roles"]["planner"]["skill_dirs"] += [str(kept), unknown]
    digest = make_fleet_snapshot_data_digest(data)
    snapshot = {**make_fleet_snapshot(fleet), "fleet": data, "digest": digest}
    before = json.dumps(snapshot, sort_keys=True)

    restored, got = fleet_from_snapshot(snapshot)

    for name, role in restored.roles.items():
        expected = fleet.roles[name].skill_dirs
        if name == "planner":
            expected = (*expected, str(kept), unknown)  # an existing or unmappable path is left alone
        assert role.skill_dirs == expected, name
    assert all(Path(d).is_dir() for d in restored.roles["implementer"].skill_dirs)
    assert got == digest and json.dumps(snapshot, sort_keys=True) == before
