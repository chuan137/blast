"""P6a red (t193.220: legacy=remove): the compatibility layer is gone.

- H1: ``blast.core.sandbox`` cannot be imported; ``blast.policy`` has no ``SandboxPolicy`` and
  ``PermissionSnapshot`` has no ``for_role``/``preset``; ``blast.agents.roles`` has no ``CAPABILITY_TOOLS``
  and no ``*_TOOLS``/``*_ALLOWED`` alias; no module under ``blast/`` imports ``core.sandbox`` (checked on the
  AST, so comments and docstrings do not count).
- H2 (green guard): a policy/loader error is still an ``FleetError``, so ``except FleetError`` catches it.

Red today: H1 fails because the module, the aliases and the re-exports still exist.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import blast

pytestmark = pytest.mark.unit

BLAST_DIR = Path(blast.__file__).resolve().parent
REPO_DIR = BLAST_DIR.parent
REMOVED_ROLE_ALIASES = (
    "CAPABILITY_TOOLS", "PLANNER_TOOLS", "PLANNER_ALLOWED", "EXPLORER_TOOLS", "EXPLORER_ALLOWED",
    "IMPLEMENTER_TOOLS", "IMPLEMENTER_ALLOWED", "READ_ONLY_TOOLS", "REVIEWER_ALLOWED",
)


# -- H1: the module and the names are removed ------------------------------------------------------

def test_blast_core_sandbox_cannot_be_imported():
    # A fresh interpreter: this process may already hold the module from an earlier import.
    proc = subprocess.run([sys.executable, "-c", "import blast.core.sandbox"], cwd=REPO_DIR,
                          capture_output=True, text=True)
    assert proc.returncode != 0, "blast.core.sandbox still imports (P6a removes it)"
    assert "ModuleNotFoundError" in proc.stderr or "ImportError" in proc.stderr, proc.stderr


def test_policy_has_no_sandbox_policy_name():
    import blast.policy as policy
    assert not hasattr(policy, "SandboxPolicy"), "blast.policy still exports the SandboxPolicy alias"


def test_permission_snapshot_has_no_for_role_or_preset():
    from blast.policy import PermissionSnapshot
    assert not hasattr(PermissionSnapshot, "for_role"), "PermissionSnapshot.for_role is the compat path (P6a)"
    assert not hasattr(PermissionSnapshot, "preset"), "PermissionSnapshot.preset is the compat path (P6a)"


def test_roles_has_no_capability_or_list_aliases():
    from blast.agents import roles
    present = [name for name in REMOVED_ROLE_ALIASES if hasattr(roles, name)]
    assert not present, f"blast/agents/roles.py still defines the compat aliases: {present}"
    exported = set(getattr(roles, "__all__", ()))
    assert not exported & set(REMOVED_ROLE_ALIASES), f"__all__ still lists {sorted(exported & set(REMOVED_ROLE_ALIASES))}"


def _package_of(path: Path) -> list:
    """The package a module under ``blast/`` belongs to, as dotted parts (``blast.core`` for core/x.py)."""
    rel = path.resolve().relative_to(BLAST_DIR.parent).with_suffix("")
    return list(rel.parts[:-1])  # core/x.py and core/__init__.py both belong to blast.core


def _imported_modules(tree: ast.AST, package: list):
    """Yield (lineno, absolute dotted name) for every import, with relative imports resolved."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
                module = ".".join([*base, *(node.module.split(".") if node.module else [])])
            else:
                module = node.module or ""
            yield node.lineno, module
            for alias in node.names:  # ``from blast.core import sandbox`` names the module too
                yield node.lineno, f"{module}.{alias.name}"


def test_no_module_under_blast_imports_core_sandbox():
    offenders = []
    for path in sorted(BLAST_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, name in _imported_modules(tree, _package_of(path)):
            if name == "blast.core.sandbox" or name.startswith("blast.core.sandbox."):
                offenders.append(f"{path.relative_to(REPO_DIR)}:{lineno} imports {name}")
    assert not offenders, "modules still import core.sandbox:\n" + "\n".join(offenders)


# -- H2: the loader's error class is unchanged -----------------------------------------------------

def test_a_bad_profile_is_still_a_fleet_error(tmp_path):
    from blast.setup.fleet import FleetError, parse_role_markdown
    from blast.policy import load_profile

    with pytest.raises(FleetError, match="unknown profile"):
        load_profile("no-such-profile-p6a")
    text = "---\nname: explorer\nprofile: no-such-profile-p6a\n---\nBody.\n"
    with pytest.raises(FleetError, match="no-such-profile-p6a"):
        parse_role_markdown(text, default_name="explorer", source=str(tmp_path / "role.md"))
