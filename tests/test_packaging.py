"""The distribution lists every package; a regular install holds nothing else."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_every_blast_subpackage_is_listed_in_pyproject():
    line = re.search(r"^packages = \[(.*)\]$", (ROOT / "pyproject.toml").read_text(), re.M)  # 3.10 has no tomllib
    listed = set(re.findall(r'"([^"]+)"', line.group(1)))
    found = {".".join(p.parent.relative_to(ROOT).parts) for p in (ROOT / "blast").rglob("__init__.py")}
    assert not found - listed, sorted(found - listed)
