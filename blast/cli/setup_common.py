"""Shared helpers for agent configuration and wrap injection."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, Optional

SKILL_NAME = "blast"
LEGACY_SKILL_NAME = "blast-blackboard"
SKILL_SRC = Path(str(files("blast_data"))) / "skills" / SKILL_NAME / "SKILL.md"


def project_root(start: Optional[Path] = None) -> Path:
    """Find the enclosing git work tree, or use the start directory."""
    start = (start or Path.cwd()).expanduser().resolve()
    for directory in (start, *start.parents):
        if (directory / ".git").exists():
            return directory
    return start


def blast_executable() -> str:
    """Shell-quoted blast command, so hooks work without PATH tweaks."""
    argv0 = Path(sys.argv[0])
    if argv0.name == "blast" and argv0.exists():
        return shlex.quote(str(argv0.resolve()))
    found = shutil.which("blast")
    if found:
        return shlex.quote(str(Path(found).resolve()))
    return f"{shlex.quote(sys.executable)} -m blast.cli"


def load_settings(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as e:
        raise SystemExit(f"{path} is not valid JSON ({e}); fix it and re-run")
    return data if isinstance(data, dict) else {}


def save_settings(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
