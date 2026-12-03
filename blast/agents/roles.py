"""The planner and explorer roles: one isolated ``claude -p`` per run, like the reviewer.

Every child loads none of the caller's Claude Code setup (``ISOLATION``: no MCP servers,
user settings, plugins or hooks; its only skills are the role's, ``skills``), gets an explicit tool list, runs with
``--permission-mode dontAsk`` (anything not allowed is denied, never prompted), and
carries a Stop hook (``python -m blast.agents hook-stop ROLE``) that sends it back once
if it owes the board a write.

    planner   the director of an auto task (docs/design/work-items.md): runs as an item the
              task handler adds when the task is idle, and ends with one REPORT that adds
              items, retries blocked ones, or closes the task. Read-only tools plus
              ``blast bb``, ``blast mem query`` and ``blast code`` (read-only git). opus.
    implementer  does one work item that changes the working tree (Edit, Write, any command) and
              ends it with a REPORT, ``--ask`` or ``--blocked``; one per working tree at a time. Item runs
              only; it does not commit. sonnet.
    explorer  does one work item (investigates, runs experiments) and ends it with a REPORT
              and a handoff, or ``--blocked``; on a task driven by hand, takes one turn of
              the turn loop. Bash is allowed so it can run things; it is told, not
              prevented, not to change tracked files (the implementer writes code).

An item run's first prompt is built from the item (``blast.agents.prompting``).
The reviewer lives in ``blast.reviewer``. Prompts: blast/prompts/<role>/.
"""
from __future__ import annotations

import shlex
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from ..core.fleet import FleetDef, RoleDef
from ..core.forms import BUILTIN_TEMPLATES, SHARED_FIELDS, Field, apply_form_defaults
from ..core.projects import project_form_defaults
from ..core.items import DEFAULT_LIMITS as ITEM_LIMITS
from ..core.items import (DEFAULT_PLAN_LIMITS, DEFAULT_PLANNER_AUTHOR, PlanLimits,
                          limits_for_roles)
from ..reviewer.role import reviewer_env
from . import CHAIR, DISCUSSANT, EXPLORER, IMPLEMENTER, PLANNER
from .prompting import (comment_prompt, comment_system, director_prompt, is_comment_turn, is_item_run,
                        read_prompt, worker_prompt, worker_system, xml_section)
from .runner import RoleSpec, RunContext
from .runtimes import ClaudeRuntime, runtime_for
from .traits import AVAILABLE_ROLES_ENV

EXPLORER_AUTHOR = "claude-explorer"
IMPLEMENTER_AUTHOR = "claude-implementer"
PLANNER_AUTHOR = DEFAULT_PLANNER_AUTHOR

READ_ONLY_TOOLS = "Bash,Read,Grep,Glob"
PLANNER_TOOLS = EXPLORER_TOOLS = READ_ONLY_TOOLS
# The planner reads the board and ends with one REPORT, or yields / asks a person.
PLANNER_ALLOWED = ["Bash(blast bb report:*)", "Bash(blast bb ask:*)", "Bash(blast bb yield:*)",
                   "Bash(blast bb show:*)", "Bash(blast bb ref:*)",
                   "Bash(blast bb ls:*)", "Bash(blast bb commit:*)", "Bash(blast bb merge:*)",
                   "Bash(blast mem query:*)", "Bash(blast code:*)", "Read", "Grep", "Glob"]
EXPLORER_ALLOWED = ["Bash", "Read", "Grep", "Glob"]

# The implementer changes the working tree: file tools and any command (tests, builds).
IMPLEMENTER_TOOLS = "Bash,Read,Grep,Glob,Edit,Write"
IMPLEMENTER_ALLOWED = ["Bash", "Read", "Grep", "Glob", "Edit", "Write"]

REVIEWER_ALLOWED = ["Bash(blast bb:*)", "Bash(blast mem query:*)", "Read", "Grep", "Glob"]

# Semantic capability presets translated into Claude tool flags (Codex uses its sandbox).
CAPABILITY_TOOLS: Dict[str, Tuple[str, List[str]]] = {
    "director": (PLANNER_TOOLS, list(PLANNER_ALLOWED)),
    "reviewer": (READ_ONLY_TOOLS, list(REVIEWER_ALLOWED)),
    "read-only": (EXPLORER_TOOLS, list(EXPLORER_ALLOWED)),
    "workspace-write": (IMPLEMENTER_TOOLS, list(IMPLEMENTER_ALLOWED)),
    "custom": (READ_ONLY_TOOLS, list(EXPLORER_ALLOWED)),
}

# A comment turn (a person's reply on a question) reads and answers once and never changes the
# board: read-only board commands, no ``blast bb report``.
COMMENT_ALLOWED = ["Bash(blast bb show:*)", "Bash(blast bb ref:*)", "Bash(blast bb ls:*)",
                   "Bash(blast mem query:*)", "Read", "Grep", "Glob"]
COMMENT_BUDGET_USD = 1.00

PLANNER_TIMEOUT = 600.0
# The planner resumes its last session on a task only while the prompt cache is likely warm; an older
# session starts fresh and re-reads the board. The CLI's cache lives 1 hour (measured on the proxy's
# exchanges: reads stay high across 5-60 minute gaps and fall to the shared prefix beyond 60).
PLANNER_RESUME_WITHIN = 3600.0
EXPLORER_TIMEOUT = 900.0
PLANNER_MODEL = "opus"
EXPLORER_MODEL = "sonnet"
IMPLEMENTER_TIMEOUT = 1800.0
IMPLEMENTER_MODEL = "sonnet"

ROLE_NOTES = {
    "explorer": "investigates and runs experiments (reads code, runs commands, benchmarks); never changes "
                "tracked files. Fills `findings` (and optional `recommendation`) with checkable evidence.",
    "implementer": "changes code in the working tree and runs tests/builds to verify; leaves changes uncommitted "
                   "(the harness records the diff). One writing item runs at a time on a task.",
    "chair": "chairs a meeting: yields rounds of discussant items, reads their forms and reports the decision; "
             "never changes files.",
    "discussant": "takes part in one round of a meeting and fills its stance form; never changes files.",
    "reviewer": "verifies earlier items' recorded diffs and claims against their acceptance criteria; never changes "
                "files. Put it `after` the items to review.",
}


def role_env(ctx: RunContext) -> Dict[str, str]:
    """The child's environment: the caller's minus Claude Code's own session variables,
    plus BLAST_HOME / BLAST_PROJECT / BLAST_TASK / BLAST_AUTHOR (and BLAST_ITEM for an item run)
    and the blast bin dir."""
    return reviewer_env(ctx)


def hook_settings(role: str) -> Dict[str, object]:
    return ClaudeRuntime.stop_hook(f"{shlex.quote(sys.executable)} -m blast.agents hook-stop {role}")


def claude_command(ctx: RunContext, *, role: str, prompt: str, system: str, tools: str,
                   allowed: List[str], model: Optional[str], claude_bin: str = "claude",
                   hook: Optional[Dict[str, object]] = None,
                   max_budget_usd: Optional[float] = None) -> List[str]:
    """The ``claude -p`` command of one run (``ClaudeRuntime.build_command``)."""
    return runtime_for(model).build_command(ctx, prompt=prompt, system=system, tools=tools, allowed=allowed,
                                            hook=hook or hook_settings(role), model=model, bin=claude_bin,
                                            max_budget_usd=max_budget_usd)


def comment_command(ctx: RunContext, *, role: str, model: Optional[str], claude_bin: str = "claude",
                    budget: float = COMMENT_BUDGET_USD) -> List[str]:
    """The command of a comment turn (``ctx.work["kind"] == "comment"``) for any role whose item can
    ask a question: ``claude -p`` resuming (or, fresh, starting) the asker's session, read-only
    tools, only read-only board commands allowed (no REPORT), a cost cap, and a system prompt that
    makes the final message the comment. The role's Stop hook is carried; it owes nothing here
    (``item_owed`` lets a ``human`` item stop). On Codex (``model`` ``codex`` / ``codex:<model>``) the
    same call builds a ``codex exec`` turn in the read-only sandbox: ``tools``/``allowed`` have no Codex
    equivalent and are ignored. Neither has the cost cap ``budget`` (COMMENT_BUDGET_USD): Codex has no
    budget flag and its cost is only known, as a token-priced estimate, once the turn has finished (the
    runner records it and it counts toward the task's ``max_cost_usd``). Claude's cap acts inside the turn
    and no pre-turn check exists to mirror, so a Codex comment turn is bounded by the sandbox, the denylist
    and the role's timeout, and its estimated spend shows in the task's cost after it."""
    return claude_command(ctx, role=role, prompt=comment_prompt(ctx), system=comment_system(ctx),
                          tools=READ_ONLY_TOOLS, allowed=COMMENT_ALLOWED, model=model, claude_bin=claude_bin,
                          max_budget_usd=budget)


# -- planner ----------------------------------------------------------------------------

def _field_tag(f: Field) -> str:
    tag = f.name
    if f.options:
        tag += f"({'/'.join(f.options)})"
    if f.fill == "creator":
        tag += "[creator]"
    elif f.required:
        tag += "*"
    return tag


def _role_form_note(name: str, templates: Optional[Mapping[str, Any]] = None,
                    shared: Iterable[Field] = SHARED_FIELDS) -> str:
    t = (templates if templates is not None else BUILTIN_TEMPLATES).get(name)
    if t is None:
        return ""
    common = tuple(shared)  # listed once for all roles; a role's own redefinition stays
    extra = [_field_tag(f) for f in t.fields if f not in common]
    return f" Form `{t.id}`: {', '.join(extra)}." if extra else f" Form `{t.id}`."


def _shared_summary(shared: Iterable[Field], defaults: Optional[Mapping[str, Any]]) -> str:
    """``Shared form fields (all roles): name[creator] (default: v), name*``; "" without shared fields."""
    fields = apply_form_defaults(tuple(shared), defaults)
    tags = [_field_tag(f) + (f" (default: {f.value})" if f.value not in (None, "", []) else "") for f in fields]
    return f"Shared form fields (all roles): {', '.join(tags)}" if tags else ""


def plan_rules(limits: PlanLimits = DEFAULT_PLAN_LIMITS, *, fleet: Optional[FleetDef] = None,
               form_defaults: Optional[Mapping[str, Any]] = None) -> str:
    """The rules the board enforces on the planner's REPORT, as its system prompt states them:
    the worker roles that run here (``limits.roles``), the item limits ``add`` enforces, and any
    fleet-level ``routing_hints``, so it never writes a REPORT that is bound to be refused."""
    notes = fleet.role_notes() if fleet is not None else ROLE_NOTES
    templates = fleet.templates() if fleet is not None else BUILTIN_TEMPLATES
    shared = fleet.shared_fields if fleet is not None else SHARED_FIELDS
    roles = "\n".join(
        f"- `{name}` (models: {', '.join(spec.models)}; {'writes files' if spec.writes else 'read-only'}): "
        f"{notes.get(name, ROLE_NOTES.get(name, ''))}{_role_form_note(name, templates, shared)}".rstrip()
        for name, spec in limits.roles.items())
    if not roles:
        roles = ("- none: no worker role runs on this server, so an agent item would never start. "
                 "You can only close the task, or ask a person with `blast bb ask`.")
    out = (f"Item roles (* = required output field, [creator] = creator-prefilled input field):\n{roles}\n\n"
           f"Limits: at most {ITEM_LIMITS.items} items per task and {ITEM_LIMITS.directors} planner items; "
           f"one item with a writing role runs at a time.")
    common = _shared_summary(shared, form_defaults)
    if common:
        out += f"\n\n{common}"
    hints = (fleet.routing_hints or "").strip() if fleet is not None else ""
    if hints:
        out += f"\n\nFleet routing hints:\n{hints}"
    return out


def director_system(ctx: RunContext, role_def: RoleDef, limits: PlanLimits,
                    fleet: Optional[FleetDef] = None) -> str:
    """The system prompt of any director role (built-in ``planner`` or custom fleet director)."""
    ident = (f"You are {ctx.author}, the {role_def.name} for blast task {ctx.task}. You run headless: nobody will "
             f"answer questions except a person, through `blast bb ask \"...\"`. Never modify files.")
    return "\n\n".join([
        xml_section("identity", ident),
        xml_section("role_instructions", role_def.prompt, role=role_def.name),
        xml_section("board_protocol", read_prompt("PROTOCOL.md")),
        xml_section("board_rules", plan_rules(limits, fleet=fleet,
                                              form_defaults=project_form_defaults(Path(ctx.home), ctx.project))),
    ])


def planner_system(ctx: RunContext, limits: PlanLimits = DEFAULT_PLAN_LIMITS,
                   fleet: Optional[FleetDef] = None) -> str:
    ident = (f"You are {ctx.author}, the planner for blast task {ctx.task}. You run headless: nobody will "
             f"answer questions except a person, through `blast bb ask \"...\"`. Never modify files.")
    return "\n\n".join([
        xml_section("identity", ident),
        xml_section("role_instructions", read_prompt("planner", "ROLE.md"), role="planner"),
        xml_section("board_protocol", read_prompt("PROTOCOL.md")),
        xml_section("board_rules", plan_rules(limits, fleet=fleet,
                                              form_defaults=project_form_defaults(Path(ctx.home), ctx.project))),
    ])


def planner_prompt(ctx: RunContext) -> str:
    """The planner item's first prompt: why it was started, the task's items, the spend, and
    what its REPORT must contain (``blast.agents.prompting.director_prompt``)."""
    return director_prompt(ctx)


def planner_spec(*, model: Optional[str] = PLANNER_MODEL, timeout: float = PLANNER_TIMEOUT,
                 claude_bin: str = "claude", limits: PlanLimits = DEFAULT_PLAN_LIMITS,
                 step_roles: Optional[Iterable[str]] = None, comment_budget: float = COMMENT_BUDGET_USD,
                 **kw) -> RoleSpec:
    """``step_roles``: the worker roles that will actually run (the server passes the ones
    it subscribed). The planner is told only about those, and its ``blast bb report`` refuses
    items of any other (``$BLAST_PLAN_ROLES``), so it never adds an item nobody picks up."""
    limits = limits_for_roles(step_roles, limits)

    def command(ctx: RunContext) -> List[str]:
        if is_comment_turn(ctx):
            return comment_command(ctx, role=PLANNER, model=ctx.model or model, claude_bin=claude_bin,
                                   budget=comment_budget)
        return claude_command(ctx, role=PLANNER, prompt=planner_prompt(ctx), system=planner_system(ctx, limits),
                              tools=PLANNER_TOOLS, allowed=PLANNER_ALLOWED, model=ctx.model or model,
                              claude_bin=claude_bin)

    def env(ctx: RunContext) -> Dict[str, str]:
        return {**role_env(ctx), AVAILABLE_ROLES_ENV: ",".join(limits.roles)}

    kw.setdefault("resume", True)
    kw.setdefault("resume_within", PLANNER_RESUME_WITHIN)
    kw.setdefault("directs", "planned")
    return RoleSpec(name=PLANNER, author=PLANNER_AUTHOR, command=command, env=env, timeout=timeout,
                    model=model, **kw)


def _item_prompt(ctx: RunContext, role: str) -> str:
    if not is_item_run(ctx):
        raise ValueError(f"the {role} runs work items only")
    return worker_prompt(ctx)


# -- explorer ---------------------------------------------------------------------------

def explorer_system(ctx: RunContext) -> str:
    return worker_system(ctx, EXPLORER)


def explorer_spec(*, model: Optional[str] = EXPLORER_MODEL, timeout: float = EXPLORER_TIMEOUT,
                  claude_bin: str = "claude", comment_budget: float = COMMENT_BUDGET_USD, **kw) -> RoleSpec:
    """``model`` is the default; the project can override it for this role."""
    def command(ctx: RunContext) -> List[str]:
        if is_comment_turn(ctx):
            return comment_command(ctx, role=EXPLORER, model=ctx.model or model, claude_bin=claude_bin,
                                   budget=comment_budget)
        return claude_command(ctx, role=EXPLORER, prompt=_item_prompt(ctx, EXPLORER), system=explorer_system(ctx),
                              tools=EXPLORER_TOOLS, allowed=EXPLORER_ALLOWED, model=ctx.model or model,
                              claude_bin=claude_bin)
    kw.setdefault("max_running", 2)
    kw.setdefault("max_per_cwd", 2)
    return RoleSpec(name=EXPLORER, author=EXPLORER_AUTHOR, command=command, env=role_env, timeout=timeout,
                    model=model, **kw)


# -- implementer ------------------------------------------------------------------------

def implementer_system(ctx: RunContext) -> str:
    return worker_system(ctx, IMPLEMENTER)


def implementer_spec(*, model: Optional[str] = IMPLEMENTER_MODEL, timeout: float = IMPLEMENTER_TIMEOUT,
                     claude_bin: str = "claude", comment_budget: float = COMMENT_BUDGET_USD, **kw) -> RoleSpec:
    """Does one work item that changes the working tree, and ends it with a REPORT or
    ``--blocked``. Item runs only. ``writes``: the scheduler runs one writing item per task at a
    time, and (``max_per_cwd``) one implementer per working tree."""
    def command(ctx: RunContext) -> List[str]:
        if is_comment_turn(ctx):
            return comment_command(ctx, role=IMPLEMENTER, model=ctx.model or model, claude_bin=claude_bin,
                                   budget=comment_budget)
        if not is_item_run(ctx):
            raise ValueError("the implementer runs work items only")
        return claude_command(ctx, role=IMPLEMENTER, prompt=worker_prompt(ctx), system=implementer_system(ctx),
                              tools=IMPLEMENTER_TOOLS, allowed=IMPLEMENTER_ALLOWED, model=ctx.model or model,
                              claude_bin=claude_bin)
    kw.setdefault("max_running", 1)
    kw.setdefault("max_per_cwd", 1)
    kw.setdefault("resume", False)
    return RoleSpec(name=IMPLEMENTER, author=IMPLEMENTER_AUTHOR, command=command, env=role_env, timeout=timeout,
                    model=model, writes=True, **kw)


# -- chair and discussant ---------------------------------------------------------------

def _meeting_spec(role: str, model: Optional[str], timeout: float, claude_bin: str,
                  comment_budget: float = COMMENT_BUDGET_USD, **kw) -> RoleSpec:
    def system(ctx: RunContext) -> str:
        return worker_system(ctx, role)

    def command(ctx: RunContext) -> List[str]:
        if is_comment_turn(ctx):
            return comment_command(ctx, role=role, model=ctx.model or model, claude_bin=claude_bin,
                                   budget=comment_budget)
        if not is_item_run(ctx):
            raise ValueError(f"the {role} runs work items only")
        return claude_command(ctx, role=role, prompt=worker_prompt(ctx), system=system(ctx),
                              tools=EXPLORER_TOOLS, allowed=EXPLORER_ALLOWED, model=ctx.model or model,
                              claude_bin=claude_bin)
    kw.setdefault("max_running", 2)
    kw.setdefault("max_per_cwd", 4)
    return RoleSpec(name=role, author=f"claude-{role}", command=command, env=role_env, timeout=timeout,
                    model=model, **kw)


def chair_spec(*, model: Optional[str] = "opus", timeout: float = EXPLORER_TIMEOUT,
               claude_bin: str = "claude", comment_budget: float = COMMENT_BUDGET_USD, **kw) -> RoleSpec:
    """Chairs a meeting: yields rounds of ``discussant`` items and resumes with their forms."""
    return _meeting_spec(CHAIR, model, timeout, claude_bin, comment_budget, **kw)


def discussant_spec(*, model: Optional[str] = EXPLORER_MODEL, timeout: float = EXPLORER_TIMEOUT,
                    claude_bin: str = "claude", comment_budget: float = COMMENT_BUDGET_USD, **kw) -> RoleSpec:
    """Takes part in one round of a meeting and fills a stance form."""
    return _meeting_spec(DISCUSSANT, model, timeout, claude_bin, comment_budget, **kw)


def _tools_for_role(role_def: RoleDef) -> Tuple[str, List[str]]:
    preset_tools, preset_allowed = CAPABILITY_TOOLS.get(role_def.capabilities, CAPABILITY_TOOLS["read-only"])
    tools = ",".join(role_def.tools) if role_def.tools is not None else preset_tools
    allowed = list(role_def.allowed) if role_def.allowed is not None else list(preset_allowed)
    return tools, allowed


def spec_from_role(
    role_def: RoleDef,
    *,
    fleet: Optional[FleetDef] = None,
    model: Optional[str] = None,
    timeout: Optional[float] = None,
    effort: Optional[str] = None,
    max_running: Optional[int] = None,
    max_per_cwd: Optional[int] = None,
    resume: Optional[bool] = None,
    resume_within: Any = ...,
    claude_bin: str = "claude",
    comment_budget: float = COMMENT_BUDGET_USD,
    step_roles: Optional[Iterable[str]] = None,
    limits: Optional[PlanLimits] = None,
    **kw: Any,
) -> RoleSpec:
    """Build a ``RoleSpec`` for any declarative ``RoleDef`` (worker or director)."""
    eff_model = role_def.default_model if model is None else model
    eff_timeout = role_def.timeout if timeout is None else float(timeout)
    eff_effort = role_def.effort if effort is None else effort
    eff_max_running = role_def.max_running if max_running is None else int(max_running)
    eff_max_per_cwd = role_def.max_per_cwd if max_per_cwd is None else int(max_per_cwd)
    eff_resume = role_def.resume if resume is None else bool(resume)
    eff_resume_within = role_def.resume_within if resume_within is ... else resume_within
    tools, allowed = _tools_for_role(role_def)

    if role_def.kind == "director":
        base_limits = limits if limits is not None else (
            PlanLimits(roles=fleet.step_roles()) if fleet is not None else DEFAULT_PLAN_LIMITS)
        eff_limits = limits_for_roles(step_roles, base_limits)

        def command(ctx: RunContext) -> List[str]:
            if is_comment_turn(ctx):
                return comment_command(ctx, role=role_def.name, model=ctx.model or eff_model,
                                       claude_bin=claude_bin, budget=comment_budget)
            return claude_command(ctx, role=role_def.name, prompt=director_prompt(ctx),
                                  system=director_system(ctx, role_def, eff_limits, fleet=fleet),
                                  tools=tools, allowed=allowed, model=ctx.model or eff_model,
                                  claude_bin=claude_bin)

        def env(ctx: RunContext) -> Dict[str, str]:
            return {**role_env(ctx), AVAILABLE_ROLES_ENV: ",".join(eff_limits.roles)}

        kw.setdefault("directs", role_def.directs or "planned")
        return RoleSpec(
            name=role_def.name, author=role_def.author, command=command, env=env,
            timeout=eff_timeout, max_running=eff_max_running, max_per_cwd=eff_max_per_cwd,
            resume=eff_resume, resume_within=eff_resume_within, model=eff_model,
            writes=False, effort=eff_effort, **kw,
        )

    def worker_cmd(ctx: RunContext) -> List[str]:
        if is_comment_turn(ctx):
            return comment_command(ctx, role=role_def.name, model=ctx.model or eff_model,
                                   claude_bin=claude_bin, budget=comment_budget)
        if not is_item_run(ctx):
            raise ValueError(f"the {role_def.name} runs work items only")
        return claude_command(ctx, role=role_def.name, prompt=worker_prompt(ctx),
                              system=worker_system(ctx, role_def.name, role_instructions=role_def.prompt),
                              tools=tools, allowed=allowed, model=ctx.model or eff_model,
                              claude_bin=claude_bin)

    return RoleSpec(
        name=role_def.name, author=role_def.author, command=worker_cmd, env=role_env,
        timeout=eff_timeout, max_running=eff_max_running, max_per_cwd=eff_max_per_cwd,
        resume=eff_resume, resume_within=eff_resume_within, model=eff_model,
        writes=role_def.writes, effort=eff_effort, **kw,
    )


def _with_roles_env(env: Callable[[RunContext], Dict[str, str]], roles: List[str]) -> Callable[[RunContext], Dict[str, str]]:
    return lambda ctx: {**env(ctx), AVAILABLE_ROLES_ENV: ",".join(roles)}


def specs_for_fleet(
    fleet: FleetDef,
    *,
    cfg: Optional[Mapping[str, Any]] = None,
    pinned: Optional[Mapping[str, Any]] = None,
    home: Optional[Path] = None,
    exclude_writes: bool = False,
    claude_bin: str = "claude",
) -> List[RoleSpec]:
    """Build every active ``RoleSpec`` of ``fleet``, applying global settings overrides from ``cfg`` / ``pinned``."""
    from ..core import config as cfg_mod

    v = cfg_mod.values(cfg or {}, pinned or {}, home=home)
    budget = float(v.get("comment_budget_usd", COMMENT_BUDGET_USD))
    all_workers = [r for r in fleet.roles.values() if r.kind == "worker"]
    active_workers = [r for r in all_workers if not (exclude_writes and r.writes)]
    worker_names = [r.name for r in active_workers]
    plannable_names = [r.name for r in active_workers if r.plannable]
    directors = [r for r in fleet.roles.values() if r.kind == "director"]

    def role_overrides(rdef: RoleDef) -> Dict[str, Any]:
        kw: Dict[str, Any] = {"comment_budget": budget, "claude_bin": claude_bin}
        m = v.get(f"roles.{rdef.name}.model")
        if m is not None:
            kw["model"] = m
        t = v.get(f"roles.{rdef.name}.timeout")
        if t is not None:
            kw["timeout"] = t
        e = v.get(f"roles.{rdef.name}.effort")
        if e is not None:
            kw["effort"] = e
        mr = v.get(f"roles.{rdef.name}.max_running")
        if mr is not None:
            kw["max_running"] = mr
        rw = v.get(f"roles.{rdef.name}.resume_within")
        if rw is not None:
            kw["resume_within"] = rw
        return kw

    specs: List[RoleSpec] = [spec_from_role(r, fleet=fleet, **role_overrides(r)) for r in active_workers]
    if len(active_workers) < len(all_workers):
        specs = [replace(sp, env=_with_roles_env(sp.env, worker_names)) for sp in specs]
    for d in directors:
        specs.append(spec_from_role(d, fleet=fleet, step_roles=plannable_names, **role_overrides(d)))
    return specs


SPECS: Dict[str, Callable[..., RoleSpec]] = {CHAIR: chair_spec, DISCUSSANT: discussant_spec,
                                             PLANNER: planner_spec, EXPLORER: explorer_spec,
                                             IMPLEMENTER: implementer_spec}

__all__ = ["CAPABILITY_TOOLS", "COMMENT_ALLOWED", "COMMENT_BUDGET_USD", "comment_command", "director_system",
           "EXPLORER_AUTHOR", "IMPLEMENTER_AUTHOR", "PLANNER_AUTHOR", "REVIEWER_ALLOWED", "SPECS",
           "explorer_spec", "chair_spec", "discussant_spec", "implementer_spec", "plan_rules",
           "planner_spec", "role_env", "spec_from_role", "specs_for_fleet"]
