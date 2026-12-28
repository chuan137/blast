"""P6b (t193.220): a role's permissions come from its ``profile:`` alone. The deprecated ``tools``,
``allowed``, ``capabilities`` and ``writes`` keys are refused at load with the equivalent profile form; no
narrow Claude rule is widened into a shell; a pinned snapshot that held those keys never widens.

Guards (G3, G4) stay green. Red now: G1, G2, G5 (the widening row), G6."""
from __future__ import annotations

import json
import re
from importlib.resources import files
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

import blast
from blast.agents.runtimes import codex_launch
from blast.setup.fleet import (
    FleetError,
    builtin_coding_fleet,
    clear_cache,
    fleet_from_snapshot,
    load_fleet,
    make_fleet_snapshot,
    make_fleet_snapshot_data_digest,
)
from blast.policy import resolve, role_profile_name
from blast.policy.config import legacy_profile

REPO = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "fixtures" / "role_policy_baseline.json"
SCHEMA = Path(str(files("blast_data"))) / "schemas" / "role.blast-v1.schema.json"


def _reviewer_override(home: Path, body: str):
    """Load the coding fleet with a ``reviewer`` role.yaml holding ``body`` (the loader path)."""
    fdir = home / "fleets" / "mine"
    (fdir / "roles" / "reviewer").mkdir(parents=True, exist_ok=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n", encoding="utf-8")
    (fdir / "roles" / "reviewer" / "role.yaml").write_text(
        f"schema: role.blast/v1\nname: reviewer\n{body}", encoding="utf-8")
    clear_cache()
    return load_fleet("mine", home).roles["reviewer"]


# -- G1: the legacy keys are refused at load, and the message names the key and its equivalent ------

@pytest.mark.unit
@pytest.mark.parametrize("key, body, equivalent", [
    ("tools", "tools: [Bash]\n", "shell: true"),
    ("allowed", "allowed: ['Bash(blast bb show:*)']\n", "board_ops"),
    ("writes", "writes: true\n", "rw"),
    ("capabilities", "capabilities: workspace-write\n", "profile"),
])
def test_a_legacy_policy_key_is_refused_with_its_profile_equivalent(tmp_path, key, body, equivalent):
    with pytest.raises(FleetError) as exc:
        _reviewer_override(tmp_path, body)
    message = str(exc.value)
    assert re.search(rf"\b{key}\b", message), message
    assert equivalent in message, message


@pytest.mark.unit
def test_a_legacy_key_beside_a_profile_is_still_refused(tmp_path):
    with pytest.raises(FleetError, match=r"\btools\b"):
        _reviewer_override(tmp_path, "profile: reviewer\ntools: [Read]\n")


# -- G2: a narrow Bash or path rule has no profile equivalent: refuse, never widen to shell:true -------

@pytest.mark.unit
@pytest.mark.parametrize("key, body", [
    ("allowed", "allowed: ['Bash(git log *)']\n"),
    ("allowed", "allowed: ['Read(src/**)']\n"),
    ("tools", "tools: ['Read(src/**)']\n"),
])
def test_a_narrow_rule_is_refused_with_no_equivalent_field(tmp_path, key, body):
    with pytest.raises(FleetError, match=r"无等价字段|no equivalent") as exc:
        _reviewer_override(tmp_path, body)
    assert re.search(rf"\b{key}\b", str(exc.value)), str(exc.value)


# -- G3: built-in and .blast roles keep the recorded Claude and Codex snapshots (guard) --------------

@pytest.mark.unit
def test_builtin_and_blast_roles_keep_the_recorded_claude_and_codex_snapshots(tmp_path):
    recorded = json.loads(BASELINE.read_text(encoding="utf-8"))
    clear_cache()
    builtin = load_fleet("coding", tmp_path)
    clear_cache()
    overlay = load_fleet("coding", tmp_path, overlay_dirs=[REPO / ".blast"])
    sources = {f"builtin:{name}": role for name, role in builtin.roles.items()}
    sources |= {f"blast:{key.split(':', 1)[1]}": overlay.roles[key.split(':', 1)[1]]
                for key in recorded if key.startswith("blast:")}
    assert set(sources) == set(recorded)
    for key, role in sources.items():
        current = {}
        for mode in ("normal", "comment"):
            snap = resolve(role, role_profile_name(role), mode, "none")
            current[mode] = {"claude": snap.snapshot(), "codex": codex_launch(snap)}
        # Same JSON normalisation as the recording (tuples as lists, sorted keys).
        assert json.loads(json.dumps(current, sort_keys=True, default=str)) == recorded[key], key


# -- G4: a reviewer whose profile has no shell has none on Claude or Codex (guard) -------------------

@pytest.mark.unit
@pytest.mark.parametrize("mode", ["normal", "comment"])
def test_a_reviewer_without_a_profile_shell_has_no_shell_on_either_runtime(mode):
    role = builtin_coding_fleet().roles["reviewer"]
    snap = resolve(role, role_profile_name(role), mode, "none")
    assert snap.general_shell is False
    assert "Bash" not in (snap.claude_tools or ())
    assert not any(rule.startswith("Bash") for rule in (snap.claude_allowed or ()))
    assert codex_launch(snap)["shell_tool"] is False


# -- G5: a pinned snapshot holding the legacy keys is refused with a reason, or is not wider -----------

def _pinned(role_name: str, **edits):
    """The fleet snapshot as written before P6b: a built-in role's entry (``capabilities``/``writes``, no
    ``profile_spec``) plus the legacy ``edits`` keys, with the digest recomputed. Synthetic data."""
    snap = make_fleet_snapshot(builtin_coding_fleet())
    snap["fleet"]["roles"][role_name].update(edits)
    snap["digest"] = make_fleet_snapshot_data_digest(snap["fleet"])
    return snap


# The recorded ceiling is what the pinned capabilities/writes give (``legacy_profile``): a restored
# role may keep it or be refused, never exceed it.
@pytest.mark.unit
@pytest.mark.parametrize("role_name, edits, keys", [
    # A pinned reviewer (capabilities: reviewer) that also recorded a Bash list. The list must not add a shell.
    ("reviewer", {"tools": ["Bash"], "allowed": ["Bash(git log *)"]}, ("tools", "allowed")),
    # Pinned snapshots as written, with no legacy list: they must restore to exactly their ceiling.
    ("explorer", {}, ("capabilities", "writes")),
    ("reviewer", {}, ("capabilities", "writes")),
])
def test_a_pinned_snapshot_with_legacy_keys_is_refused_or_not_wider(role_name, edits, keys):
    pinned = _pinned(role_name, **edits)
    entry = pinned["fleet"]["roles"][role_name]
    ceiling = legacy_profile(entry["capabilities"], entry["writes"])
    try:
        fleet, _ = fleet_from_snapshot(pinned)
    except FleetError as exc:
        assert any(re.search(rf"\b{key}\b", str(exc)) for key in keys), str(exc)
        return
    role = fleet.roles[role_name]
    for mode in ("normal", "comment"):
        snapshot = resolve(role, role_profile_name(role), mode, "none")
        assert not snapshot.general_shell or ceiling.shell, f"{mode}: shell beyond the recorded ceiling"
        assert not snapshot.workspace_write or ceiling.workspace == "rw", f"{mode}: write beyond the ceiling"
        assert not snapshot.claude_tools or "Bash" not in snapshot.claude_tools or ceiling.shell, mode
        assert not codex_launch(snapshot)["shell_tool"] or ceiling.shell, mode


# -- G6: the role schema no longer declares or accepts the legacy keys ---------------------------------

@pytest.mark.unit
def test_the_role_schema_no_longer_declares_the_legacy_keys():
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    legacy = {"tools", "allowed", "capabilities", "writes"} & set(schema["properties"])
    assert not legacy, sorted(legacy)


@pytest.mark.unit
@pytest.mark.parametrize("key, value", [
    ("tools", ["Bash"]),
    ("allowed", ["Bash(git log *)"]),
    ("capabilities", "read-only"),
    ("writes", False),
])
def test_the_role_schema_rejects_a_legacy_key(key, value):
    validator = Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    errors = list(validator.iter_errors({"schema": "role.blast/v1", "name": "x", key: value}))
    assert errors, f"schema accepted the legacy key {key!r}"
