"""Install the skill and repository-local Copilot CLI hooks."""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import List, Optional

from .setup_common import blast_executable, install_skill, project_root, save_settings

HOOKS = {"sessionStart": "copilot-session-start", "agentStop": "stop", "subagentStop": "stop"}


def setup_copilot(project_dir: Optional[str] = None, blast_home: Optional[str] = None,
                  project: Optional[str] = None) -> List[str]:
    root = Path(project_dir).expanduser().resolve() if project_dir else project_root()
    path = root / ".github" / "hooks" / "blast.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(settings, dict) or settings.get("version", 1) != 1:
        raise ValueError(f"{path}: expected a version 1 hook configuration object")
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path}: hooks must be an object")
    for event in HOOKS:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise ValueError(f"{path}: hooks.{event} must be a list of objects")

    command = blast_executable()
    if blast_home:
        command += f" --home {shlex.quote(str(Path(blast_home).expanduser().resolve()))}"
    if project:
        command += f" --project {shlex.quote(project)}"
    for event, sub in HOOKS.items():
        entries = hooks[event]
        entries[:] = [
            entry for entry in entries
            if not ("blast" in str(entry.get("bash", "")) and
                    any(f" hook {handler}" in str(entry.get("bash", "")) for handler in HOOKS.values()))
        ]
        entries.append({
            "type": "command",
            "bash": f'{command} hook {sub} 2>> "$HOME/.blast-hook.log"',
            "timeoutSec": 30,
        })
    settings["version"] = 1
    done = [install_skill(root / ".agents")]
    save_settings(path, settings)
    done.append(f"hooks    {path}  (sessionStart, agentStop, subagentStop)")
    return done
