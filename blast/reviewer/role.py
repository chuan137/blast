"""The reviewer role: ``claude -p`` with the bundled plugin, one process per review turn."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional

from ..agents.policy import REVIEWER, REVIEWER_AUTHOR
from ..agents.runner import RoleSpec, RunContext

PLUGIN_DIR = Path(__file__).resolve().parent / "plugin"
TOOLS = "Bash,Read,Grep,Glob,Skill"
ALLOWED = ["Bash(blast bb:*)", "Bash(blast mem query:*)", "Read", "Grep", "Glob", "Skill"]
# Set when the caller is itself a Claude Code session; the child must not inherit them.
PARENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")
DEFAULT_TIMEOUT = 600.0


def default_plugin_dir() -> Path:
    """$BLAST_REVIEWER_PLUGIN (a built dir or .zip), else the plugin shipped in this package."""
    env = os.environ.get("BLAST_REVIEWER_PLUGIN")
    return Path(env).expanduser().resolve() if env else PLUGIN_DIR


def _blast_bin_dir() -> Optional[str]:
    """Directory holding the `blast` script, so the reviewer's Bash finds the same install."""
    here = Path(sys.executable).parent
    if (here / "blast").exists():
        return str(here)
    found = shutil.which("blast")
    return str(Path(found).resolve().parent) if found else None


def reviewer_env(ctx: RunContext) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV}
    env.update(
        BLAST_HOME=str(Path(ctx.home).resolve()),
        BLAST_PROJECT=ctx.project,
        BLAST_TOPIC=ctx.topic,
        BLAST_AUTHOR=ctx.author,
        BLAST_REVIEWER_PY=sys.executable,  # the plugin's Stop hook runs this python
    )
    bindir = _blast_bin_dir()
    if bindir:
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
    return env


def reviewer_prompt(ctx: RunContext) -> str:
    entry = ctx.work.get("entry") or {}
    if ctx.work.get("kind") == "finish":
        return (f"Finish your open reviewer turn on blast topic {ctx.topic}: {entry.get('action')} "
                f"{entry.get('entry_id')} is on the board but the turn is not closed. Run the decider "
                f"(and resolve on STOP) with the review-turn skill.")
    return (f"Take one reviewer turn on blast topic {ctx.topic}: review {entry.get('action')} "
            f"{entry.get('entry_id')} (turn {entry.get('turn')}) with the review-turn skill.")


def build_command(ctx: RunContext, plugin: Path, model: Optional[str] = None,
                  claude_bin: str = "claude") -> List[str]:
    cmd = [
        claude_bin, "-p", reviewer_prompt(ctx),
        "--output-format", "json",
        "--plugin-dir", str(plugin),
        "--tools", TOOLS,
        "--allowed-tools", *ALLOWED,
        "--permission-mode", "dontAsk",  # anything not allowed is denied, never prompted
        "--append-system-prompt",
        f"You are {ctx.author}, the reviewer for blast topic {ctx.topic}. You run headless: "
        "nobody will answer questions. Never modify files.",
    ]
    cmd += ["--resume", ctx.session_id] if ctx.resume else ["--session-id", ctx.session_id]
    if model:
        cmd += ["--model", model]
    return cmd


def reviewer_spec(*, plugin: Optional[Path] = None, model: Optional[str] = None,
                  timeout: float = DEFAULT_TIMEOUT, claude_bin: str = "claude", **limits) -> RoleSpec:
    """The reviewer as a RoleSpec for ``blast.agents.run_round`` and the dispatcher."""
    # absolute: claude runs in the project root, where a relative plugin path would not resolve
    plugin_path = Path(plugin).expanduser().resolve() if plugin else default_plugin_dir()
    return RoleSpec(name=REVIEWER, author=REVIEWER_AUTHOR, timeout=timeout, env=reviewer_env,
                    command=lambda ctx: build_command(ctx, plugin_path, model, claude_bin), **limits)
