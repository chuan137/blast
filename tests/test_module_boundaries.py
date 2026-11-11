"""Keep board APIs and agent runtime independent of orchestration policy."""
import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("package,forbidden", [
    ("core", ("blast.agents", "blast.harness", "blast.flows")),
    ("agents", ("blast.harness", "blast.flows")),
])
def test_lower_layers_do_not_import_orchestration(package, forbidden):
    violations = []
    for path in (ROOT / "blast" / package).rglob("*.py"):
        if package == "agents" and path.name == "__main__.py":
            continue  # legacy CLI adapter, not runtime
        parts = path.relative_to(ROOT).with_suffix("").parts
        parent = ".".join(parts[:-1])
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), parent) if node.level else node.module
                names = [module or "", *(f"{module}.{alias.name}" for alias in node.names)]
            for name in names:
                if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden):
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name}")
    assert not violations, "\n".join(violations)
