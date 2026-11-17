"""The reviewer role: one minimal ``claude -p`` process per review turn.

The child loads none of the caller's Claude Code setup: no MCP servers
(``--strict-mcp-config``), no user settings, plugins, hooks or CLAUDE.md
(``--setting-sources project``: only the reviewed project's own), and no skills
(``--disable-slash-commands``). The task prompt and review procedure are in
``blast/prompts/reviewer/``; the procedure is appended to the system prompt and
the Stop hook is passed with ``--settings``.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..agents import REVIEWER, REVIEWER_AUTHOR
from ..agents.prompting import is_item_run, worker_prompt
from ..agents.runner import RoleSpec, RunContext
from ..core.items import COMMENT, TURN_ENV

INSTRUCTIONS = Path(__file__).resolve().parent.parent / "prompts" / "reviewer" / "review_turn.md"
STEP_INSTRUCTIONS = Path(__file__).resolve().parent.parent / "prompts" / "reviewer" / "review_step.md"
REVIEW_PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "reviewer" / "review_task.md"
FINISH_PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "reviewer" / "finish_task.md"
TOOLS = "Bash,Read,Grep,Glob"
ALLOWED = ["Bash(blast bb:*)", "Bash(blast mem query:*)", "Read", "Grep", "Glob"]
ISOLATION = ["--strict-mcp-config", "--setting-sources", "project", "--disable-slash-commands"]
# Set when the caller is itself a Claude Code session; the child must not inherit them.
PARENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")
# Set per run, never inherited: a run started from inside another run gets its own item (or none).
# The second name is a retired variable, stripped only so a stale one in the caller's environment
# is never passed on to a child.
RUN_ENV = ("BLAST_ITEM", "BLAST_STEP", TURN_ENV)
DEFAULT_TIMEOUT = 600.0
DEFAULT_MODEL = "opus"


def _blast_bin_dir() -> Optional[str]:
    """Directory holding the `blast` script, so the reviewer's Bash finds the same install."""
    here = Path(sys.executable).parent
    if (here / "blast").exists():
        return str(here)
    found = shutil.which("blast")
    return str(Path(found).resolve().parent) if found else None


def reviewer_env(ctx: RunContext) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV and k not in RUN_ENV}
    env.update(
        BLAST_HOME=str(Path(ctx.home).resolve()),
        BLAST_PROJECT=ctx.project,
        BLAST_TASK=ctx.task,
        BLAST_AUTHOR=ctx.author,
    )
    if ctx.item:
        env["BLAST_ITEM"] = ctx.item
    if (ctx.work or {}).get("kind") == COMMENT:
        env[TURN_ENV] = COMMENT  # a comment turn: the CLI refuses writes, the Stop hook owes nothing
    bindir = _blast_bin_dir()
    if bindir:
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
    return env


def hook_settings() -> Dict[str, Any]:
    """--settings for the child: the Stop hook, run by this same python."""
    cmd = f"{shlex.quote(sys.executable)} -m blast.reviewer hook-stop"
    return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 30}]}]}}


def system_prompt(ctx: RunContext) -> str:
    """The review procedure: a work item's (review the items it waits for, then report), or
    the turn loop's (review one entry, then decide)."""
    procedure = STEP_INSTRUCTIONS if is_item_run(ctx) else INSTRUCTIONS
    return (f"You are {ctx.author}, the reviewer for blast task {ctx.task}. You run headless: "
            f"nobody will answer questions. Never modify files.\n\n{procedure.read_text(encoding='utf-8')}")


def reviewer_prompt(ctx: RunContext) -> str:
    """An item run's first prompt is built from the item (title, payload, the reports of the
    items under review); a turn on a task driven by hand names the entry to review."""
    if is_item_run(ctx):
        return worker_prompt(ctx)
    entry = ctx.work.get("entry") or {}
    if ctx.work.get("kind") == "finish":
        template = FINISH_PROMPT
    else:
        template = REVIEW_PROMPT
    return template.read_text(encoding="utf-8").rstrip("\n").format(
        task=ctx.task,
        action=entry.get("action"),
        id=entry.get("id"),
        turn=entry.get("turn"),
    )


def build_command(ctx: RunContext, model: Optional[str] = None, claude_bin: str = "claude") -> List[str]:
    cmd = [
        claude_bin, "-p", reviewer_prompt(ctx),
        "--output-format", "json",
        *ISOLATION,
        "--settings", json.dumps(hook_settings()),
        "--tools", TOOLS,
        "--allowed-tools", *ALLOWED,
        "--permission-mode", "dontAsk",  # anything not allowed is denied, never prompted
        "--append-system-prompt", system_prompt(ctx),
    ]
    cmd += ["--resume", ctx.session_id] if ctx.resume else ["--session-id", ctx.session_id]
    model = ctx.model or model  # an item may name the reviewer's model
    if model:
        cmd += ["--model", model]
    return cmd


def reviewer_spec(*, model: Optional[str] = DEFAULT_MODEL, timeout: float = DEFAULT_TIMEOUT,
                  claude_bin: str = "claude", **limits) -> RoleSpec:
    """The reviewer as a RoleSpec for the scheduler and agent runner."""
    model = model or DEFAULT_MODEL
    return RoleSpec(name=REVIEWER, author=REVIEWER_AUTHOR, timeout=timeout, env=reviewer_env, model=model,
                    command=lambda ctx: build_command(ctx, model, claude_bin), **limits)
