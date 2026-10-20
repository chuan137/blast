"""`blast setup agent`: install the blast-blackboard skill for general agents.

    blast setup agent                       # this project: <git root>/.agents/
    blast setup agent --dir ~/src/other     # another project
    blast setup agent --user                # ~/.agents/ (every project)
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from .setup_common import install_skill, project_root


def setup_agent(project_dir: Optional[str] = None, user: bool = False) -> List[str]:
    if user:
        base = Path.home() / ".agents"
    else:
        root = Path(project_dir).expanduser().resolve() if project_dir else project_root()
        base = root / ".agents"

    return [install_skill(base)]
