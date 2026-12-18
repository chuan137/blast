"""P2b red: the policy module ``blast.policy`` owns profiles, ``resolve``, ``resolve_isolation`` and
``PermissionSnapshot``; ``fleet.py`` and ``sandbox.py`` only call it.

- C1: ``blast.policy`` exposes the public names, imports nothing from agents, harness or cli, and
  ``resolve`` takes no runtime.
- C2: ``blast.core.sandbox.resolve`` is ``blast.policy.resolve``; ``fleet.py`` no longer defines
  ``Profile`` or ``load_profile``, and it imports from ``blast.policy``.
- C3: ``effective()`` snapshots for the built-in roles still equal the p2a hand-written baseline, for
  the Claude and Codex runtimes. The baseline helper is reused from ``test_sandbox_policy``.
- C4: a role.yaml that declares ``tools`` or ``allowed`` loads with one deprecation warning that names
  the role and the key. The Claude ``--tools``/``--allowed-tools`` lists stay as they are today.
- C5 (no-regression) is covered by running the existing files named in the brief; no assertion here
  changes.

Red today: ``blast.policy`` does not exist (C1, C2) and no deprecation warning is emitted (C4). The C3
and C4 snapshot cases are green guards: they pin today's values, so the move must keep them.
"""
from __future__ import annotations

import ast
import importlib
import inspect
import logging
import textwrap
import warnings
from pathlib import Path

import pytest

import blast
from blast.core.fleet import builtin_coding_fleet, clear_cache, load_fleet
from blast.core.sandbox import effective

# Reused p2a baseline and set normaliser: the hand-written table of runtime-free fields per role and mode.
from test_sandbox_policy import BASELINE, _norm

pytestmark = pytest.mark.unit

BLAST_DIR = Path(blast.__file__).resolve().parent
POLICY_DIR = BLAST_DIR / "policy"
FLEET_PY = BLAST_DIR / "core" / "fleet.py"
FORBIDDEN_FROM_POLICY = ("blast.agents", "blast.harness", "blast.cli")
PUBLIC_NAMES = ("Profile", "load_profile", "PermissionSnapshot", "resolve", "resolve_isolation")


def _policy_module():
    return importlib.import_module("blast.policy")


def _imports_of(path: Path) -> set[str]:
    """Every absolute dotted name ``path`` imports. Relative imports resolve against ``blast/``; for
    ``from X import a`` both ``X`` and ``X.a`` are returned, so ``from .. import agents`` is seen."""
    rel = path.resolve().relative_to(BLAST_DIR).with_suffix("")
    package = rel.parts if path.name == "__init__.py" else rel.parts[:-1]
    prefix = ("blast", *package)
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = prefix[: len(prefix) - (node.level - 1)] if node.level else ()
            target = (*base, *(node.module.split(".") if node.module else ()))
            names.add(".".join(target))
            names.update(".".join((*target, alias.name)) for alias in node.names)
    return names


def _is_under(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")


# -- C1: module boundary and public names ----------------------------------------------------------

def test_blast_policy_exposes_the_public_names():
    policy = _policy_module()
    missing = [name for name in PUBLIC_NAMES if not hasattr(policy, name)]
    assert not missing, f"blast.policy is missing {missing}"


def test_blast_policy_files_import_no_agents_harness_or_cli():
    assert POLICY_DIR.is_dir(), f"blast/policy is missing (P2b): expected a package at {POLICY_DIR}"
    files = sorted(POLICY_DIR.rglob("*.py"))
    assert files, f"blast/policy has no Python files under {POLICY_DIR}"
    for path in files:
        for name in _imports_of(path):
            for package in FORBIDDEN_FROM_POLICY:
                assert not _is_under(name, package), f"{path.relative_to(BLAST_DIR)} imports {name}"


def test_policy_resolve_takes_no_runtime_argument():
    resolve = getattr(_policy_module(), "resolve", None)
    assert resolve is not None, "blast.policy.resolve is missing (P2b)"
    assert tuple(inspect.signature(resolve).parameters) == ("role", "profile", "mode", "isolation")


# -- C2: one implementation ------------------------------------------------------------------------

def test_sandbox_resolve_is_the_policy_resolve():
    sandbox = importlib.import_module("blast.core.sandbox")
    policy = _policy_module()
    assert sandbox.resolve is policy.resolve, "blast.core.sandbox.resolve must be blast.policy.resolve"


def test_fleet_no_longer_defines_profile_or_load_profile():
    tree = ast.parse(FLEET_PY.read_text(encoding="utf-8"), filename=str(FLEET_PY))
    classes = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
    functions = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "Profile" not in classes, "blast/core/fleet.py still defines class Profile (move it to blast.policy)"
    assert "load_profile" not in functions, "blast/core/fleet.py still defines load_profile (move it to blast.policy)"


def test_fleet_takes_profiles_from_blast_policy():
    tree = ast.parse(FLEET_PY.read_text(encoding="utf-8"), filename=str(FLEET_PY))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = ("blast", "core")[: 2 - (node.level - 1)] if node.level else ()
            target = ".".join((*base, *(node.module.split(".") if node.module else ())))
            if _is_under(target, "blast.policy"):
                imported.update(alias.name for alias in node.names)
    assert imported & {"Profile", "load_profile"}, "blast/core/fleet.py must import Profile or load_profile from blast.policy"


# -- C3: effective() snapshots equal the p2a baseline, for Claude and Codex ------------------------

# Codex without a general shell drops the planner's git board verbs in effective() today. The baseline
# is runtime-free, so this one runtime difference is written out here, not hidden.
CODEX_PLANNER_DROPS = {"board_ops": BASELINE[("planner", "normal")]["board_ops"] - {"commit", "merge"}}
CASES = [(runtime, role, mode) for runtime in ("claude", "codex") for role, mode in BASELINE]


@pytest.mark.parametrize("runtime, role, mode", CASES)
def test_effective_snapshot_matches_the_p2a_baseline(runtime, role, mode):
    want = dict(BASELINE[(role, mode)])
    if runtime == "codex" and (role, mode) == ("planner", "normal"):
        want.update(CODEX_PLANNER_DROPS)
    policy = effective(builtin_coding_fleet().roles[role], mode, runtime=runtime)
    for field, value in want.items():
        assert _norm(getattr(policy, field)) == _norm(value), f"{runtime}/{role}/{mode}: {field}"


# -- C4: tools/allowed are deprecated, with one warning, and keep their Claude lists -----------------

def _load_explorer(tmp_path, body, caplog):
    fdir = tmp_path / "fleets" / "mine"
    (fdir / "roles" / "explorer").mkdir(parents=True, exist_ok=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / "explorer" / "role.yaml").write_text(
        textwrap.dedent(f"schema: role.blast/v1\nname: explorer\n{body}"))
    clear_cache()
    caplog.set_level(logging.DEBUG)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        role = load_fleet("mine", tmp_path).roles["explorer"]
    messages = [str(w.message) for w in caught] + [r.getMessage() for r in caplog.records]
    return role, messages


@pytest.mark.parametrize("key, body", [
    ("tools", "tools: [Bash, Read, Grep]\n"),
    ("allowed", "allowed: [Bash, Read, Grep]\n"),
])
def test_declaring_tools_or_allowed_warns_once_naming_the_role_and_key(tmp_path, caplog, key, body):
    _, messages = _load_explorer(tmp_path, body, caplog)
    hits = [m for m in messages if "explorer" in m and key in m and ("deprecat" in m.lower() or "弃用" in m)]
    assert len(hits) == 1, f"want exactly one deprecation warning naming explorer and {key!r}, got {messages!r}"


def test_a_role_without_tools_or_allowed_loads_without_a_deprecation_warning(tmp_path, caplog):
    _, messages = _load_explorer(tmp_path, "", caplog)
    hits = [m for m in messages if "explorer" in m and ("deprecat" in m.lower() or "弃用" in m)]
    assert not hits, f"no tools/allowed declared, yet got {hits!r}"


@pytest.mark.parametrize("body, want_tools, want_allowed", [
    # tools declared: its list is the Claude --tools; allowed is inherited from the built-in explorer.
    ("tools: [Bash, Read, Grep]\n", ("Bash", "Read", "Grep"), ("Bash", "Read", "Grep", "Glob")),
    # allowed declared: its list is the Claude --allowed-tools; tools is inherited from the built-in explorer.
    ("allowed: [Bash, Read, Grep]\n", ("Bash", "Read", "Grep", "Glob"), ("Bash", "Read", "Grep")),
])
def test_tools_and_allowed_snapshot_lists_are_unchanged(tmp_path, caplog, body, want_tools, want_allowed):
    role, _ = _load_explorer(tmp_path, body, caplog)
    policy = effective(role, "normal", runtime="claude")
    assert policy.claude_tools == want_tools
    assert policy.claude_allowed == want_allowed
