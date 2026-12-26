"""blast CLI: hooks commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from ..core import (
    BlastEngine,
)
from ..setup.projects import (
    ProjectError,
    project_for_path,
    resolve_project,
)


from .common import _flag, _is_open, _label, _project_arg


# --------------------------------------------------------------------------- hooks

def _hook_debug(message: str, **fields: Any) -> None:
    if os.environ.get("BLAST_HOOK_DEBUG") == "1":
        print(f"[blast hook] {message} {json.dumps(fields, default=str)}", file=sys.stderr)


def _read_hook_input() -> Dict[str, Any]:
    _hook_debug("waiting for JSON on stdin")
    try:
        data = json.load(sys.stdin)
        if isinstance(data, dict):
            _hook_debug("received input", keys=sorted(data), cwd=data.get("cwd"),
                        event=data.get("hook_event_name"))
        else:
            _hook_debug("ignoring non-object input", input_type=type(data).__name__)
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError) as error:
        _hook_debug("cannot read hook input", error=str(error))
        return {}


def _hook_project_engine(args, eng: BlastEngine, data: Dict[str, Any]) -> Optional[BlastEngine]:
    """The session's project: the engine's own, else --project / $BLAST_PROJECT / the hook's cwd."""
    if eng.project is not None:
        return eng
    cwd = data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    explicit = _project_arg(args)
    try:
        proj, _ = resolve_project(eng.root, explicit=explicit, cwd=cwd)
    except ProjectError:
        if explicit:
            return None
        proj = project_for_path(eng.root, cwd)
        if proj is None:
            return None
    return eng.for_project(proj.id)


def hook_capture(args, eng) -> None:
    """Claude Code Stop / SessionEnd: publish the session's finished turns from its transcript.
    Opt-in: only a settings file that names this hook runs it. Prints nothing."""
    from ..bus import open_bus
    from ..extract.interactive import STATE_DIR, collect

    data = _read_hook_input()
    peng = _hook_project_engine(args, eng, data)
    sent = collect(data, bus=open_bus(eng.root), state_dir=Path(eng.root) / STATE_DIR,
                   project=(peng.project_id if peng is not None else "") or "")
    _hook_debug("captured", turns=sent)


def hook_session_start(args, eng) -> None:
    """Claude Code SessionStart: stdout becomes context. Lists the open tasks of this
    session's project only; silent when there are none or no project matches."""
    data = _read_hook_input()
    context = _session_context(args, eng, data)
    if context:
        print(context)


def hook_copilot_session_start(args, eng) -> None:
    """Copilot CLI sessionStart consumes JSON additionalContext, not plain text."""
    data = _read_hook_input()
    context = _session_context(args, eng, data)
    if context:
        print(json.dumps({"additionalContext": context}))


def _session_context(args, eng, data: Dict[str, Any]) -> Optional[str]:
    _hook_debug("resolving session project", home=eng.root,
                cwd=data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    peng = _hook_project_engine(args, eng, data)
    if peng is None:
        _hook_debug("no matching project")
        return
    tasks = [t for t in peng.get_blackboard_state()["tasks"].values() if _is_open(t)]
    _hook_debug("project resolved", project=peng.project_id, open_tasks=len(tasks))
    if not tasks:
        _hook_debug("no open tasks; no context emitted")
        return
    lines = [f"blast project {peng.project_id} ({peng.project_dir}): {len(tasks)} open task(s)"]
    for t in tasks:
        lines.append(f"- {_label(t)} \"{t['title']}\" {_flag(t)}")
    lines.append("Work on a task with the blast-blackboard skill; `blast bb show <task>` gives the task and its items.")
    _hook_debug("session context emitted", tasks=[t["task"] for t in tasks])
    return "\n".join(lines)
