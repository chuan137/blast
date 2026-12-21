"""Declarative SRT capability per runtime (t204 cap-red).

Red now, on purpose: ``blast.policy.runtime_sandbox`` and ``blast/policy/runtimes.yaml`` do not exist yet.
The new module is imported inside each test so the file still collects. The migrated-verdict baseline
(``test_migrated_verdict_*``) runs on the current code and must pass; the rest fail on missing behaviour.

The declaration layout assumed here (``schema`` + a ``runtimes`` mapping of ``srt`` / ``profiles``) is the
one this file pins; the implementation must read the same layout.
"""
from __future__ import annotations

import ast
import dataclasses
import json
from collections.abc import Mapping
from pathlib import Path

import jsonschema
import pytest
import yaml
from jsonschema import Draft202012Validator

from blast.agents.isolation import enforcement
from blast.agents.runtimes import view_for
from blast.core.fleet import FleetError, builtin_coding_fleet, clear_cache, load_fleet
from blast.core.settings import check_role_models
from blast.policy import PolicyError
from policy_helpers import run_policy

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = ROOT / "blast" / "policy" / "runtimes.yaml"
SCHEMA = ROOT / "blast" / "schemas" / "runtime-sandbox.blast-v1.schema.json"
RUNTIMES = ("claude", "codex", "copilot")
ROLES = tuple(builtin_coding_fleet().roles)

# Literal pre-migration verdicts: True = a role may run under SRT on the runtime, False = refused.
# Measured on the current code (planner on codex is refused by enforcement: code_tool), not inferred.
EXPECTED_SRT = {
    "planner":     {"claude": False, "codex": False, "copilot": False},
    "explorer":    {"claude": True,  "codex": True,  "copilot": False},
    "implementer": {"claude": False, "codex": True,  "copilot": False},
    "tester":      {"claude": False, "codex": True,  "copilot": False},
    "reviewer":    {"claude": False, "codex": True,  "copilot": False},
    "chair":       {"claude": False, "codex": True,  "copilot": False},
    "discussant":  {"claude": False, "codex": True,  "copilot": False},
}

VALID_DECLARATION = """\
schema: runtime-sandbox.blast/v1
runtimes:
  claude:
    srt: read-only
    profiles: [explorer]
  codex:
    srt: read-write
  copilot:
    srt: none
  external:
    srt: none
"""


def _field(cap, name):
    """One field of a declared capability, whether the loader returns a mapping or an object."""
    return cap[name] if isinstance(cap, Mapping) else getattr(cap, name)


def _migrated_verdict(role, runtime) -> bool:
    """The pre-migration chain: the adapter supports SRT, then resolve('srt') -> view -> enforcement.
    Any ValueError on the way refuses the role."""
    try:
        policy = run_policy(role, runtime=runtime, isolated=True)  # adapter check, resolve srt, view
        enforcement(policy, runtime)
    except ValueError:
        return False
    return True


def _user_fleet(home, reviewer_body):
    """A user fleet extending the coding fleet, its reviewer overridden by ``reviewer_body`` (YAML)."""
    fdir = home / "fleets" / "mine"
    (fdir / "roles" / "reviewer").mkdir(parents=True, exist_ok=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / "reviewer" / "role.yaml").write_text(f"schema: role.blast/v1\nname: reviewer\n{reviewer_body}")
    clear_cache()
    return load_fleet("mine", home)


def _declaration(tmp_path, body):
    path = tmp_path / "runtimes.yaml"
    path.write_text(body, encoding="utf-8")
    return path


# 1. Equivalence table ------------------------------------------------------------------------------

@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("role_name", ROLES)
def test_migrated_verdict_matches_the_literal_table(role_name, runtime):
    """Baseline on the current code: the chain reproduces EXPECTED_SRT cell by cell. Must be green."""
    got = _migrated_verdict(builtin_coding_fleet().roles[role_name], runtime)
    assert got == EXPECTED_SRT[role_name][runtime], f"{role_name} on {runtime}: chain says {got}"


def test_expected_table_covers_every_shipped_role():
    assert set(EXPECTED_SRT) == set(ROLES)


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("role_name", ROLES)
def test_srt_refusal_matches_the_migrated_table(role_name, runtime):
    """RED: srt_refusal does not exist yet. Refusal is None exactly where the table allows, else a reason."""
    from blast.policy.runtime_sandbox import srt_refusal

    refusal = srt_refusal(builtin_coding_fleet().roles[role_name], runtime)
    assert (refusal is None) == EXPECTED_SRT[role_name][runtime], f"{role_name} on {runtime}: {refusal!r}"
    if refusal is not None:
        assert isinstance(refusal, str) and refusal.strip(), f"{role_name} on {runtime}: empty reason"


def test_srt_refusal_is_pure_and_ignores_the_role_isolation_field():
    """RED: srt_refusal reads the role's profile and the declaration, never role.isolation."""
    from blast.policy.runtime_sandbox import srt_refusal

    roles = builtin_coding_fleet().roles
    assert srt_refusal(dataclasses.replace(roles["explorer"], isolation="none"), "claude") is None
    assert srt_refusal(dataclasses.replace(roles["explorer"], isolation="srt"), "claude") is None
    assert srt_refusal(dataclasses.replace(roles["implementer"], isolation="srt"), "claude") is not None
    assert srt_refusal(dataclasses.replace(roles["implementer"], isolation="none"), "claude") is not None


def test_srt_refusal_refuses_every_role_on_external():
    """RED: external declares srt none, so no role may run under SRT on it."""
    from blast.policy.runtime_sandbox import srt_refusal

    for role in builtin_coding_fleet().roles.values():
        assert srt_refusal(role, "external"), role.name


# 2. Adapter support follows the declaration -----------------------------------------------------------

@pytest.mark.parametrize("runtime", ["claude", "codex", "copilot", "external"])
def test_adapter_supports_srt_equals_declared_not_none(runtime):
    """RED: the declaration loader does not exist yet."""
    from blast.policy.runtime_sandbox import load_runtime_sandbox

    declared = _field(load_runtime_sandbox()[runtime], "srt")
    assert view_for(runtime).supports_srt == (declared != "none"), f"{runtime} declares {declared!r}"


def test_shipped_declaration_states_each_runtime():
    """RED: blast/policy/runtimes.yaml does not exist yet."""
    from blast.policy.runtime_sandbox import load_runtime_sandbox

    caps = load_runtime_sandbox()
    assert {name: _field(cap, "srt") for name, cap in caps.items()} == {
        "claude": "read-only", "codex": "read-write", "copilot": "none", "external": "none"}
    assert tuple(_field(caps["claude"], "profiles")) == ("explorer",)


def test_shipped_declaration_validates_against_its_schema():
    """RED: the schema file and the shipped declaration do not exist yet."""
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    doc = yaml.safe_load(SHIPPED.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    validator.validate(doc)
    bad = json.loads(json.dumps(doc))
    bad["runtimes"]["claude"]["srt"] = "maybe"
    with pytest.raises(jsonschema.ValidationError):
        validator.validate(bad)


# 3. Declaration errors ------------------------------------------------------------------------------

def test_valid_declaration_loads_from_an_explicit_path(tmp_path):
    """RED: load_runtime_sandbox does not exist yet. Pins the assumed layout."""
    from blast.policy.runtime_sandbox import load_runtime_sandbox

    caps = load_runtime_sandbox(_declaration(tmp_path, VALID_DECLARATION))
    assert _field(caps["codex"], "srt") == "read-write"


def test_unknown_key_raises_policy_error_with_path_and_field(tmp_path):
    """RED: load_runtime_sandbox does not exist yet."""
    from blast.policy.runtime_sandbox import load_runtime_sandbox

    path = _declaration(tmp_path, VALID_DECLARATION.replace("srt: read-write", "srt: read-write\n    bogus: 1"))
    with pytest.raises(PolicyError) as exc:
        load_runtime_sandbox(path)
    assert str(path) in str(exc.value) and "bogus" in str(exc.value)


def test_invalid_srt_value_raises_policy_error_with_path_and_field(tmp_path):
    """RED: load_runtime_sandbox does not exist yet."""
    from blast.policy.runtime_sandbox import load_runtime_sandbox

    path = _declaration(tmp_path, VALID_DECLARATION.replace("srt: read-write", "srt: maybe"))
    with pytest.raises(PolicyError) as exc:
        load_runtime_sandbox(path)
    assert str(path) in str(exc.value) and "srt" in str(exc.value) and "maybe" in str(exc.value)


def test_missing_runtime_raises_policy_error_with_path_and_name(tmp_path):
    """RED: load_runtime_sandbox does not exist yet."""
    from blast.policy.runtime_sandbox import load_runtime_sandbox

    body = VALID_DECLARATION.replace("  copilot:\n    srt: none\n", "")
    path = _declaration(tmp_path, body)
    with pytest.raises(PolicyError) as exc:
        load_runtime_sandbox(path)
    assert str(path) in str(exc.value) and "copilot" in str(exc.value)


# 4. Role x model configuration check -----------------------------------------------------------------

SRT_REVIEWER = "models: [haiku, opus, codex:gpt-6.2-sol]\ndefault_model: codex:gpt-6.2-sol\nisolation: srt\n"


def test_srt_reviewer_refuses_an_unsupported_model_naming_role_model_and_isolation(tmp_path):
    """RED: check_role_models accepts opus for an isolation: srt role today."""
    fleet = _user_fleet(tmp_path, SRT_REVIEWER)
    with pytest.raises(ValueError) as exc:
        check_role_models({"reviewer": "opus"}, fleet)
    msg = str(exc.value)
    assert "reviewer" in msg and "opus" in msg and "isolation: srt" in msg


def test_srt_reviewer_accepts_a_supported_model(tmp_path):
    """Guard, green now and must stay green: the supported model passes for the srt reviewer."""
    fleet = _user_fleet(tmp_path, SRT_REVIEWER)
    assert check_role_models({"reviewer": "codex:gpt-6.2-sol"}, fleet) == {"reviewer": "codex:gpt-6.2-sol"}


def test_reviewer_without_srt_is_unaffected(tmp_path):
    """Guard, green now and must stay green: a role that does not open srt keeps opus."""
    assert check_role_models({"reviewer": "opus"}) == {"reviewer": "opus"}
    fleet = _user_fleet(tmp_path, "models: [haiku, opus, codex:gpt-6.2-sol]\ndefault_model: opus\n")
    assert check_role_models({"reviewer": "opus"}, fleet) == {"reviewer": "opus"}


# 5. Fleet load with no supported model ----------------------------------------------------------------

def test_srt_role_with_no_supported_model_fails_the_fleet_load(tmp_path):
    """RED: the fleet loads today. Must raise FleetError naming the role and the srt isolation."""
    with pytest.raises(FleetError) as exc:
        _user_fleet(tmp_path, "models: [haiku, opus]\ndefault_model: opus\nisolation: srt\n")
    assert "reviewer" in str(exc.value) and "srt" in str(exc.value)


def test_srt_role_with_a_mixed_model_list_still_loads(tmp_path):
    """Guard, green now and must stay green: one supported model among others is enough to load."""
    fleet = _user_fleet(tmp_path, "models: [haiku, codex:gpt-6.2-sol]\ndefault_model: codex:gpt-6.2-sol\nisolation: srt\n")
    role = fleet.roles["reviewer"]
    assert role.isolation == "srt" and "codex:gpt-6.2-sol" in role.models


# Layering -----------------------------------------------------------------------------------------------

def test_runtime_sandbox_module_imports_no_agents_harness_or_cli():
    """RED: blast/policy/runtime_sandbox.py does not exist yet. blast.policy must not reach upward."""
    path = ROOT / "blast" / "policy" / "runtime_sandbox.py"
    forbidden = ("blast.agents", "blast.harness", "blast.cli")
    violations = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ["blast", "policy"]
            if node.level:
                base = base[: len(base) - (node.level - 1)]
            module = ".".join([*base, *([node.module] if node.module else [])]) if node.level else (node.module or "")
            targets = [module, *(f"{module}.{alias.name}" for alias in node.names)]
        else:
            continue
        violations += [t for t in targets if any(t == f or t.startswith(f + ".") for f in forbidden)]
    assert not violations, violations
