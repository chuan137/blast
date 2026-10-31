"""The planner, manager and explorer roles: one isolated ``claude -p`` per run, like the reviewer.

Every child loads none of the caller's Claude Code setup (``ISOLATION``: no MCP servers,
user settings, plugins, hooks or skills), gets an explicit tool list, runs with
``--permission-mode dontAsk`` (anything not allowed is denied, never prompted), and
carries a Stop hook (``python -m blast.agents hook-stop ROLE``) that sends it back once
if it owes the board a write.

    planner   the one role that moves an auto task forward (docs/design/planner.md): plans,
              judges results, finishes or gives up. Read-only tools plus ``blast bb`` and
              ``blast mem query``. Always a fresh session: what it knows comes from the
              board and its own planner notes. opus.
    manager   called when every step of a stage reported and the plan goes on: checks
              each report against its step's success criterion, then writes ``next`` or
              ``escalate`` (to the planner). Cannot change the plan. Fresh session, haiku.
    explorer  does one plan step (investigates, runs experiments) and ends it with a
              REPORT and a handoff; on a task driven by hand, takes one turn of the turn
              loop. Bash is allowed so it can run things; it is told, not prevented, not to
              change tracked files (the implementer is the role that writes code).

The reviewer lives in ``blast.reviewer``. Prompts: blast/prompts/<role>/.
"""
from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from ..core import headline
from ..core.plans import (
    DEFAULT_LIMITS,
    DEFAULT_MANAGER_AUTHOR,
    DEFAULT_PLANNER_AUTHOR,
    PLAN_ROLES_ENV,
    PlanLimits,
    limits_for_roles,
)
from ..reviewer.role import ISOLATION, reviewer_env
from .policy import EXPLORER, MANAGER, PLANNER
from .runner import RoleSpec, RunContext

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
EXPLORER_AUTHOR = "claude-explorer"
PLANNER_AUTHOR = DEFAULT_PLANNER_AUTHOR
MANAGER_AUTHOR = DEFAULT_MANAGER_AUTHOR

READ_ONLY_TOOLS = "Bash,Read,Grep,Glob"
BOARD_ALLOWED = ["Bash(blast bb:*)", "Bash(blast mem query:*)", "Read", "Grep", "Glob"]
PLANNER_TOOLS = MANAGER_TOOLS = EXPLORER_TOOLS = READ_ONLY_TOOLS
PLANNER_ALLOWED = MANAGER_ALLOWED = BOARD_ALLOWED
EXPLORER_ALLOWED = ["Bash", "Read", "Grep", "Glob"]

PLANNER_TIMEOUT = 600.0
MANAGER_TIMEOUT = 300.0
EXPLORER_TIMEOUT = 900.0
PLANNER_MODEL = "opus"
MANAGER_MODEL = "haiku"
EXPLORER_MODEL = "sonnet"

# Why the planner was started (policy.coordinator_due kinds), as the first line of its task prompt.
PLANNER_REASONS = {
    "plan": "it has no plan running. Read the task and write a PLAN.",
    "stage_done": "every step of the plan's current stage reported, and nothing in the plan comes after it "
                  "(or the manager is not available). Judge the reports against the task's target: write done, "
                  "a new plan, or next if the plan goes on.",
    "failed": "step task(s) {failed} used up their retries without a report. Close them ABANDONED, then decide "
              "what comes next: a new plan, or give up.",
    "escalated": "the manager handed the stage to you: {why}. Read the reports and decide.",
    "reply": "a person answered your question. Read the HUMAN_REPLY and decide what comes next.",
    "finish": "the latest PLAN says {decision} but the task is still open (the manager is not available). "
              "Resolve it.",
    "over_budget": "it has spent its cost cap while steps are still open (the manager is not available). Close "
                   "the open steps ABANDONED, then write done or give_up and resolve the task.",
}

ROLE_NOTES = {
    "explorer": "investigates and runs experiments (reads code, runs commands, benchmarks); never changes "
                "tracked files. Writes what it finds and a handoff.",
    "implementer": "changes code in the working tree. At most one per stage until worktrees exist.",
    "reviewer": "checks earlier steps' results against the code and their claims; never changes files. "
                "Give it the steps to review as inputs, in a later stage.",
}


def role_env(ctx: RunContext) -> Dict[str, str]:
    """The child's environment: the caller's minus Claude Code's own session variables,
    plus BLAST_HOME / BLAST_PROJECT / BLAST_TASK / BLAST_AUTHOR and the blast bin dir."""
    return reviewer_env(ctx)


def hook_settings(role: str) -> Dict[str, object]:
    cmd = f"{shlex.quote(sys.executable)} -m blast.agents hook-stop {role}"
    return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 30}]}]}}


def claude_command(ctx: RunContext, *, role: str, prompt: str, system: str, tools: str,
                   allowed: List[str], model: Optional[str], claude_bin: str = "claude",
                   hook: Optional[Dict[str, object]] = None) -> List[str]:
    cmd = [
        claude_bin, "-p", prompt,
        "--output-format", "json",
        *ISOLATION,
        "--settings", json.dumps(hook or hook_settings(role)),
        "--tools", tools,
        "--allowed-tools", *allowed,
        "--permission-mode", "dontAsk",
        "--append-system-prompt", system,
    ]
    cmd += ["--resume", ctx.session_id] if ctx.resume else ["--session-id", ctx.session_id]
    if model:
        cmd += ["--model", model]
    return cmd


def read_prompt(*parts: str) -> str:
    return (PROMPTS.joinpath(*parts)).read_text(encoding="utf-8").rstrip("\n")


def step_prompt(ctx: RunContext) -> str:
    """The task prompt of a plan step's run, whatever its role."""
    return read_prompt("step_task.md").format(task=ctx.task, role=ctx.role)


# -- planner ----------------------------------------------------------------------------

def plan_rules(limits: PlanLimits = DEFAULT_LIMITS) -> str:
    """The plan rules as the planner's system prompt states them, from the same limits
    the engine enforces, so it never proposes a plan that is bound to be refused."""
    roles = "\n".join(
        f"- `{name}` (models: {', '.join(spec.models)}; {'writes files' if spec.writes else 'read-only'}): "
        f"{ROLE_NOTES.get(name, '')}".rstrip()
        for name, spec in limits.roles.items())
    if not roles:
        roles = ("- none: no worker role runs on this server, so a plan step would never start. "
                 "You can only ask, write done or give_up.")
    return (f"Step roles:\n{roles}\n\n"
            f"Limits: at most {limits.max_stages} stages per plan, {limits.max_steps_per_stage} steps per stage, "
            f"{limits.max_writes_per_stage} writing step per stage, {limits.max_plans} plans per task.")


def planner_system(ctx: RunContext, limits: PlanLimits = DEFAULT_LIMITS) -> str:
    return (f"You are {ctx.author}, the planner for blast task {ctx.task}. You run headless: nobody will "
            f"answer questions except through a PLAN with --decision ask. Never modify files.\n\n"
            f"{read_prompt('planner', 'plan_turn.md')}\n\n## Rules the board enforces\n\n{plan_rules(limits)}")


def planner_prompt(ctx: RunContext) -> str:
    work = ctx.work or {}
    kind = work.get("kind", "plan")
    latest = work.get("entry") or {}
    reason = PLANNER_REASONS.get(kind, PLANNER_REASONS["plan"]).format(
        failed=", ".join(work.get("failed") or []) or "?", decision=latest.get("decision"),
        why=headline(latest.get("summary") or "") or "see its PLAN")
    return read_prompt("planner", "plan_task.md").format(task=ctx.task, kind=kind, reason=reason)


def planner_spec(*, model: Optional[str] = PLANNER_MODEL, timeout: float = PLANNER_TIMEOUT,
                 claude_bin: str = "claude", limits: PlanLimits = DEFAULT_LIMITS,
                 step_roles: Optional[Iterable[str]] = None, **kw) -> RoleSpec:
    """``step_roles``: the worker roles that will actually run (the server passes the ones
    it subscribed). The planner is told only about those, and its ``blast bb plan`` refuses
    any other (``$BLAST_PLAN_ROLES``), so it never plans a step nobody picks up."""
    limits = limits_for_roles(step_roles, limits)

    def command(ctx: RunContext) -> List[str]:
        return claude_command(ctx, role=PLANNER, prompt=planner_prompt(ctx), system=planner_system(ctx, limits),
                              tools=PLANNER_TOOLS, allowed=PLANNER_ALLOWED, model=model, claude_bin=claude_bin)

    def env(ctx: RunContext) -> Dict[str, str]:
        return {**role_env(ctx), PLAN_ROLES_ENV: ",".join(limits.roles)}

    kw.setdefault("resume", False)
    return RoleSpec(name=PLANNER, author=PLANNER_AUTHOR, command=command, env=env, timeout=timeout,
                    model=model, **kw)


# -- manager ----------------------------------------------------------------------------

def manager_system(ctx: RunContext) -> str:
    return (f"You are {ctx.author}, the project manager for blast task {ctx.task}. You run headless: nobody "
            f"will answer questions. Never modify files.\n\n{read_prompt('manager', 'check_stage.md')}")


def manager_prompt(ctx: RunContext) -> str:
    work = ctx.work or {}
    kind = work.get("kind", "check")
    if kind == "failed":
        failed = ", ".join(work.get("failed") or []) or "?"
        return read_prompt("manager", "failed_task.md").format(task=ctx.task, failed=failed)
    if kind == "stage_done":
        return read_prompt("manager", "stage_done_task.md").format(task=ctx.task)
    if kind == "finish":
        return read_prompt("manager", "finish_task.md").format(
            task=ctx.task, decision=(work.get("entry") or {}).get("decision"))
    if kind == "over_budget":
        return read_prompt("manager", "over_budget_task.md").format(task=ctx.task)
    return read_prompt("manager", "check_task.md").format(task=ctx.task)


def manager_spec(*, model: Optional[str] = MANAGER_MODEL, timeout: float = MANAGER_TIMEOUT,
                 claude_bin: str = "claude", **kw) -> RoleSpec:
    def command(ctx: RunContext) -> List[str]:
        return claude_command(ctx, role=MANAGER, prompt=manager_prompt(ctx), system=manager_system(ctx),
                              tools=MANAGER_TOOLS, allowed=MANAGER_ALLOWED, model=model, claude_bin=claude_bin)
    kw.setdefault("resume", False)
    return RoleSpec(name=MANAGER, author=MANAGER_AUTHOR, command=command, env=role_env, timeout=timeout,
                    model=model, **kw)


# -- explorer ---------------------------------------------------------------------------

def explorer_system(ctx: RunContext) -> str:
    step = (ctx.work or {}).get("kind") == "step"
    procedure = read_prompt("explorer", "step.md" if step else "explore_turn.md")
    return (f"You are {ctx.author}, the explorer for blast task {ctx.task}. You run headless: nobody will "
            f"answer questions.\n\n{procedure}")


def explorer_prompt(ctx: RunContext) -> str:
    work = ctx.work or {}
    if work.get("kind") == "step":
        return step_prompt(ctx)
    entry = work.get("entry") or {}
    name = "finish_task.md" if work.get("kind") == "finish" else "work_task.md"
    return read_prompt("explorer", name).format(task=ctx.task, action=entry.get("action"),
                                                entry_id=entry.get("entry_id"), turn=entry.get("turn"))


def explorer_spec(*, model: Optional[str] = EXPLORER_MODEL, timeout: float = EXPLORER_TIMEOUT,
                  claude_bin: str = "claude", **kw) -> RoleSpec:
    """``model`` is the default; a plan step that names a model runs on that one."""
    def command(ctx: RunContext) -> List[str]:
        return claude_command(ctx, role=EXPLORER, prompt=explorer_prompt(ctx), system=explorer_system(ctx),
                              tools=EXPLORER_TOOLS, allowed=EXPLORER_ALLOWED, model=ctx.model or model,
                              claude_bin=claude_bin)
    kw.setdefault("max_running", 2)
    kw.setdefault("max_per_cwd", 2)
    return RoleSpec(name=EXPLORER, author=EXPLORER_AUTHOR, command=command, env=role_env, timeout=timeout,
                    model=model, **kw)


SPECS: Dict[str, Callable[..., RoleSpec]] = {PLANNER: planner_spec, MANAGER: manager_spec, EXPLORER: explorer_spec}

__all__ = ["EXPLORER_AUTHOR", "MANAGER_AUTHOR", "PLANNER_AUTHOR", "SPECS", "explorer_spec", "manager_spec",
           "plan_rules", "planner_spec", "role_env", "step_prompt"]
