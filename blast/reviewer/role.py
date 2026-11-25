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
from ..agents.prompting import is_comment_turn, is_item_run, read_prompt, worker_prompt
from ..agents.runner import RoleSpec, RunContext
from ..core.projects import project_env
from ..core.items import COMMENT, TURN_ENV

ROLE_INSTRUCTIONS = Path(__file__).resolve().parent.parent / "prompts" / "reviewer" / "ROLE.md"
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
    # one merge point: os.environ, then the project's env, then the BLAST_* system variables last
    env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV and k not in RUN_ENV}
    env.update(project_env(Path(ctx.home), ctx.project))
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
    """The review procedure: review the items the item waits for, then report."""
    return (f"You are {ctx.author}, the reviewer for blast task {ctx.task}. You run headless: "
            f"nobody answers in this session, so a question goes to a person with `blast bb ask`.\n\n"
            f"{ROLE_INSTRUCTIONS.read_text(encoding='utf-8').rstrip()}\n\n"
            f"{read_prompt('WORKER.md')}\n\n{read_prompt('PROTOCOL.md')}")


def reviewer_prompt(ctx: RunContext) -> str:
    """The first prompt, built from the item (title, goal, constraints, the reports of the items under review)."""
    if not is_item_run(ctx):
        raise ValueError("the reviewer runs work items only")
    return worker_prompt(ctx)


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
                  claude_bin: str = "claude", comment_budget: float = 1.0, **limits) -> RoleSpec:
    """The reviewer as a RoleSpec for the scheduler and agent runner."""
    model = model or DEFAULT_MODEL
    def command(ctx: RunContext) -> List[str]:
        if is_comment_turn(ctx):
            from ..agents.roles import comment_command  # roles imports this module

            return comment_command(ctx, role=REVIEWER, model=ctx.model or model, claude_bin=claude_bin,
                                   budget=comment_budget)
        return build_command(ctx, model, claude_bin)

    return RoleSpec(name=REVIEWER, author=REVIEWER_AUTHOR, timeout=timeout, env=reviewer_env, model=model,
                    command=command, **limits)
