"""The agent roles: one isolated ``claude -p`` per run.

Every child loads none of the caller's Claude Code setup (``ISOLATION``: none of their MCP servers,
user settings, plugins or hooks; its only skills are the role's, ``skills``), gets an explicit tool list (a role
without a shell has no ``Bash``: the scoped MCP tools of ``tools_mcp.py`` stand for Blast's commands), runs with
``--permission-mode dontAsk`` (anything not allowed is denied, never prompted), and
carries a Stop hook (``python -m blast.agents hook-stop ROLE``) that sends it back once
if it owes the board a write.

    planner   the director of an auto task (docs/design/work-items.md): runs as an item the
              task handler adds when the task is idle, and ends with one REPORT that adds
              items, retries blocked ones, or closes the task. Read-only tools plus
              ``blast bb``, ``blast mem query`` and ``blast code`` (read-only git). opus.
    implementer  does one work item that changes the working tree (Edit, Write, any command) and
              ends it with a REPORT, ``bb ask`` or ``--blocked``; one per working tree at a time. Item runs
              only; it does not commit. sonnet.
    explorer  does one work item (investigates, runs experiments) and ends it with a REPORT
              and a handoff, or ``--blocked``; on a task driven by hand, takes one turn of
              the turn loop. Bash is allowed so it can run things; it is told, not
              prevented, not to change tracked files (the implementer writes code).

An item run's first prompt is built from the item (``blast.agents.prompting``).
All roles are built from their fleet ``RoleDef`` by ``spec_from_role``.
Built-in role settings and instructions: blast/fleets/coding/roles/.
"""
from __future__ import annotations

import os
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from ..policy import CAPABILITY_PRESETS, PermissionSnapshot
from ..core.fleet import FleetDef, RoleDef, builtin_coding_fleet
from ..core.forms import BUILTIN_TEMPLATES, SHARED_FIELDS, Field, apply_form_defaults
from ..core.projects import project_env, project_form_defaults
from ..core.items import TURN_ENV
from ..core.items import DEFAULT_LIMITS as ITEM_LIMITS
from ..core.runs import RUN_ID_ENV, turn_of
from ..policy import resolve, role_profile_name
from .prompting import (comment_prompt, comment_system, director_prompt, is_comment_turn, is_item_run,
                        read_prompt, worker_prompt, worker_system, xml_section)
from .runner import RoleSpec, RunContext
from .runtimes import CLAUDE, ClaudeRuntime, claude_tool_lists, runtime_for
from .skills import role_skills
from .traits import AVAILABLE_ROLES_ENV


def _claude_policy(role_def, mode: str, plugin: bool) -> PermissionSnapshot:
    """A Claude run's permissions: ``resolve`` and the Claude adapter's view of it."""
    if role_def.isolation == "srt":
        raise ValueError("SRT isolation is unavailable for claude")
    return CLAUDE.view(role_def, resolve(role_def, role_profile_name(role_def), mode, "none"), plugin)


def _claude_tools(policy: PermissionSnapshot) -> Tuple[str, List[str]]:
    tools, allowed = claude_tool_lists(policy)
    return ",".join(tools), allowed


# Compatibility names for callers that inspect the built-in Claude presets.
CAPABILITY_TOOLS = {name: _claude_tools(PermissionSnapshot.preset(name)) for name in CAPABILITY_PRESETS}
PLANNER_TOOLS, PLANNER_ALLOWED = CAPABILITY_TOOLS["director"]
EXPLORER_TOOLS, EXPLORER_ALLOWED = CAPABILITY_TOOLS["read-only"]
IMPLEMENTER_TOOLS, IMPLEMENTER_ALLOWED = CAPABILITY_TOOLS["workspace-write"]
READ_ONLY_TOOLS, REVIEWER_ALLOWED = CAPABILITY_TOOLS["reviewer"]
_, COMMENT_ALLOWED = _claude_tools(PermissionSnapshot.comment())
COMMENT_BUDGET_USD = 1.00

ROLE_NOTES = {
    "explorer": "investigates and runs experiments (reads code, runs commands, benchmarks); never changes "
                "tracked files. Fills `findings` with checkable evidence.",
    "implementer": "changes code and verifies it with tests and builds. The harness commits reported changes "
                   "on the isolated task branch. One writing item runs at a time on a task.",
    "tester": "turns the acceptance criteria of the item it serves into failing tests before the implementer starts; "
              "writes test files only, never the implementation.",
    "chair": "chairs a meeting: yields rounds of discussant items, reads their forms and reports the decision; "
             "never changes files.",
    "discussant": "takes part in one round of a meeting and fills its stance form; never changes files.",
    "reviewer": "verifies earlier items' recorded diffs and claims against their acceptance criteria; never changes "
                "files. Put it `after` the items to review.",
}


# Set when the caller is itself a Claude Code session; the child must not inherit them.
PARENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")
# Set per run, never inherited: a run started from inside another run gets its own item (or none).
# The second name is a retired variable, stripped only so a stale one in the caller's environment
# is never passed on to a child.
RUN_ENV = ("BLAST_ITEM", "BLAST_STEP", TURN_ENV, RUN_ID_ENV)


def _blast_bin_dir() -> Optional[str]:
    """Directory holding the `blast` script, so the child's Bash finds the same install."""
    here = Path(sys.executable).parent
    if (here / "blast").exists():
        return str(here)
    found = shutil.which("blast")
    return str(Path(found).resolve().parent) if found else None


def role_env(ctx: RunContext) -> Dict[str, str]:
    """The child's environment: the caller's minus Claude Code's own session variables,
    plus BLAST_HOME / BLAST_PROJECT / BLAST_TASK / BLAST_AUTHOR (and BLAST_ITEM for an item run)
    and the blast bin dir."""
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
    if turn_of(ctx.work):
        env[TURN_ENV] = turn_of(ctx.work)  # a comment turn: the CLI refuses writes, the Stop hook owes nothing
    bindir = _blast_bin_dir()
    if bindir:
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
    return env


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


def _has_skills(ctx: RunContext) -> bool:
    return bool(role_skills(ctx.home, ctx.project, ctx.role, ctx.skill_dirs))


def comment_command(ctx: RunContext, *, role: str, model: Optional[str], claude_bin: str = "claude",
                    budget: float = COMMENT_BUDGET_USD) -> List[str]:
    """The command of a comment turn (``ctx.work["kind"] == "comment"``) for any role whose item can
    ask a question: ``claude -p`` resuming (or, fresh, starting) the asker's session, read-only
    tools, only read-only board commands allowed (no REPORT), a cost cap, and a system prompt that
    makes the final message the comment. The role's Stop hook is carried; it owes nothing here
    (``item_owed`` lets a ``human`` item stop). On Codex (``model`` ``codex`` / ``codex:<model>``) the
    same call builds a ``codex exec`` turn without a shell, in the read-only sandbox, with the scoped
    board and repository tools (``ctx.policy``): ``tools``/``allowed`` have no Codex
    equivalent and are ignored. Neither has the cost cap ``budget`` (COMMENT_BUDGET_USD): Codex has no
    budget flag and its cost is only known, as a token-priced estimate, once the turn has finished (the
    runner records it and it counts toward the task's ``max_cost_usd``). Claude's cap acts inside the turn
    and no pre-turn check exists to mirror, so a Codex comment turn is bounded by its tools, the sandbox
    and the role's timeout, and its estimated spend shows in the task's cost after it."""
    tools, allowed = _claude_tools(ctx.policy or PermissionSnapshot.comment())
    return claude_command(ctx, role=role, prompt=comment_prompt(ctx), system=comment_system(ctx),
                          tools=tools, allowed=allowed, model=model, claude_bin=claude_bin,
                          max_budget_usd=budget)


# -- planner ----------------------------------------------------------------------------

def _field_tag(f: Field) -> str:
    tag = f.name
    if f.options:
        tag += f"({'/'.join(f.options)})"
    if f.fill == "input":
        tag += "[input]"
    elif f.required:
        tag += "*"
    return tag


def _role_form_note(name: str, templates: Optional[Mapping[str, Any]] = None,
                    shared: Iterable[Field] = SHARED_FIELDS) -> str:
    t = (templates if templates is not None else BUILTIN_TEMPLATES).get(name)
    if t is None:
        return ""
    common = tuple(shared)  # listed once for all roles; a role's own redefinition stays
    extra = [f for f in t.fields if f not in common]
    tags = ", ".join(_field_tag(f) for f in extra)
    descriptions = "".join(f"\n- {f.name} ({f.label or f.name})\n{f.instructions()}" for f in extra)
    return f" Form `{t.id}`: {tags}.{descriptions}" if extra else f" Form `{t.id}`."


def _shared_summary(shared: Iterable[Field], defaults: Optional[Mapping[str, Any]]) -> str:
    """``Shared form fields (all roles): name[input] (default: v), name*``; "" without shared fields."""
    fields = apply_form_defaults(tuple(shared), defaults)
    tags = [_field_tag(f) + (f" (default: {f.value})" if f.value not in (None, "", []) else "") for f in fields]
    descriptions = "".join(f"\n- {f.name} ({f.label or f.name})\n{f.instructions(defaults=defaults)}" for f in fields)
    return f"Shared form fields (all roles): {', '.join(tags)}{descriptions}" if tags else ""


def plan_rules(roles: Optional[Mapping[str, Any]] = None, *, fleet: Optional[FleetDef] = None,
               form_defaults: Optional[Mapping[str, Any]] = None) -> str:
    """Describe the available worker roles, form fields, and board limits to the planner."""
    role_map = roles if roles is not None else (fleet or builtin_coding_fleet()).worker_roles()
    notes = fleet.role_notes() if fleet is not None else ROLE_NOTES
    templates = fleet.templates() if fleet is not None else BUILTIN_TEMPLATES
    shared = fleet.shared_fields if fleet is not None else SHARED_FIELDS
    role_lines = "\n".join(
        f"- `{name}` (models: {', '.join(spec.models or ())}; {'writes files' if spec.writes else 'read-only'}): "
        f"{notes.get(name, ROLE_NOTES.get(name, ''))}{_role_form_note(name, templates, shared)}".rstrip()
        for name, spec in role_map.items())
    if not role_lines:
        role_lines = ("- none: no worker role runs on this server, so an agent item would never start. "
                      "You can only close the task, or ask a person with `blast bb ask`.")
    out = (f"Item roles (* = required output field, [input] = input field):\n{role_lines}\n\n"
           f"Limits: at most {ITEM_LIMITS.items} items per task excluding top-level director turns, "
           f"{ITEM_LIMITS.directors} consecutive automatic wakes per director, "
           "one item with a writing role runs at a time.\n"
           "Answer only your assigned turn. If queued instructions prevent closing, report without closing "
           "and wait for a new close request. A final budget turn still must close.")
    common = _shared_summary(shared, form_defaults)
    if common:
        out += f"\n\n{common}"
    return out


def director_system(ctx: RunContext, role_def: RoleDef, roles: Mapping[str, Any],
                    fleet: Optional[FleetDef] = None) -> str:
    """The system prompt of any director role (built-in ``planner`` or custom fleet director)."""
    ident = (f"You are {ctx.author}, the {role_def.name} for blast task {ctx.task}. You run headless: nobody will "
             f"answer questions except a person, through `blast bb ask \"...\"`. Never modify files.")
    return "\n\n".join([
        xml_section("identity", ident),
        xml_section("role_instructions", role_def.prompt, role=role_def.name),
        xml_section("board_protocol", read_prompt("PROTOCOL.md")),
        xml_section("board_rules", plan_rules(roles, fleet=fleet,
                                              form_defaults=project_form_defaults(Path(ctx.home), ctx.project))),
    ])


def planner_system(ctx: RunContext, roles: Optional[Mapping[str, Any]] = None,
                   fleet: Optional[FleetDef] = None) -> str:
    role_name = ctx.role or "director"
    ident = (f"You are {ctx.author}, the {role_name} for blast task {ctx.task}. You run headless: nobody will "
             f"answer questions except a person, through `blast bb ask \"...\"`. Never modify files.")
    return "\n\n".join([
        xml_section("identity", ident),
        xml_section("role_instructions", read_prompt("planner", "ROLE.md"), role="planner"),
        xml_section("board_protocol", read_prompt("PROTOCOL.md")),
        xml_section("board_rules", plan_rules(roles, fleet=fleet,
                                              form_defaults=project_form_defaults(Path(ctx.home), ctx.project))),
    ])


def planner_prompt(ctx: RunContext) -> str:
    """The planner item's first prompt: why it was started, the task's items, the spend, and
    what its REPORT must contain (``blast.agents.prompting.director_prompt``)."""
    return director_prompt(ctx)


def spec_from_role(
    role_def: RoleDef,
    *,
    fleet: Optional[FleetDef] = None,
    model: Optional[str] = None,
    timeout: Optional[float] = None,
    effort: Optional[str] = None,
    max_running: Optional[int] = None,
    max_per_cwd: Optional[int] = None,
    warm_start: Optional[bool] = None,
    resume_within: Any = ...,
    claude_bin: str = "claude",
    comment_budget: float = COMMENT_BUDGET_USD,
    step_roles: Optional[Iterable[str]] = None,
    roles: Optional[Mapping[str, Any]] = None,
    **kw: Any,
) -> RoleSpec:
    """Build a ``RoleSpec`` for any declarative ``RoleDef`` (worker or director)."""
    eff_model = role_def.default_model if model is None else model
    eff_timeout = role_def.timeout if timeout is None else float(timeout)
    eff_effort = role_def.effort if effort is None else effort
    eff_max_running = role_def.max_running if max_running is None else int(max_running)
    eff_max_per_cwd = role_def.max_per_cwd if max_per_cwd is None else int(max_per_cwd)
    eff_warm_start = role_def.warm_start if warm_start is None else bool(warm_start)
    eff_resume_within = role_def.resume_within if resume_within is ... else resume_within

    def resolve(ctx: RunContext) -> None:
        # The run's recorded policy; a Claude command built outside the runner resolves the same way.
        if ctx.policy is None and runtime_for(ctx.model or eff_model) is CLAUDE:
            ctx.policy = _claude_policy(role_def, "comment" if is_comment_turn(ctx) else "normal", _has_skills(ctx))

    def tool_lists(ctx: RunContext) -> Tuple[str, List[str]]:
        return _claude_tools(ctx.policy or _claude_policy(role_def, "normal", _has_skills(ctx)))

    if role_def.kind == "director":
        base_roles = roles if roles is not None else (fleet or builtin_coding_fleet()).worker_roles()
        if step_roles is not None:
            wanted = {n.strip() for n in step_roles if n and n.strip()}
            eff_roles = {k: v for k, v in base_roles.items() if k in wanted}
        else:
            eff_roles = dict(base_roles)

        def command(ctx: RunContext) -> List[str]:
            resolve(ctx)
            if is_comment_turn(ctx):
                return comment_command(ctx, role=role_def.name, model=ctx.model or eff_model,
                                       claude_bin=claude_bin, budget=comment_budget)
            tools, allowed = tool_lists(ctx)
            return claude_command(ctx, role=role_def.name, prompt=director_prompt(ctx),
                                  system=director_system(ctx, role_def, eff_roles, fleet=fleet),
                                  tools=tools, allowed=allowed, model=ctx.model or eff_model,
                                  claude_bin=claude_bin)

        def env(ctx: RunContext) -> Dict[str, str]:
            return {**role_env(ctx), AVAILABLE_ROLES_ENV: ",".join(eff_roles)}

        kw.setdefault("directs", role_def.directs or "planned")
        return RoleSpec(
            name=role_def.name, author=role_def.author, command=command, env=env,
            timeout=eff_timeout, max_running=eff_max_running, max_per_cwd=eff_max_per_cwd,
            warm_start=eff_warm_start, resume_within=eff_resume_within, model=eff_model,
            writes=False, effort=eff_effort, skill_dirs=role_def.skill_dirs, **kw,
        )

    def worker_cmd(ctx: RunContext) -> List[str]:
        resolve(ctx)
        if is_comment_turn(ctx):
            return comment_command(ctx, role=role_def.name, model=ctx.model or eff_model,
                                   claude_bin=claude_bin, budget=comment_budget)
        if not is_item_run(ctx):
            raise ValueError(f"the {role_def.name} runs work items only")
        tools, allowed = tool_lists(ctx)
        return claude_command(ctx, role=role_def.name, prompt=worker_prompt(ctx),
                              system=worker_system(ctx, role_def.name, role_instructions=role_def.prompt),
                              tools=tools, allowed=allowed, model=ctx.model or eff_model,
                              claude_bin=claude_bin)

    return RoleSpec(
        name=role_def.name, author=role_def.author, command=worker_cmd, env=role_env,
        timeout=eff_timeout, max_running=eff_max_running, max_per_cwd=eff_max_per_cwd,
        warm_start=eff_warm_start, resume_within=eff_resume_within, model=eff_model,
        writes=role_def.writes, effort=eff_effort, freeze_diff=role_def.freeze_diff, skill_dirs=role_def.skill_dirs, **kw,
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
        # An existing task may have pinned the former one-hour planner default.
        if rw is not None or (rdef.name == "planner" and rdef.resume_within == 3600):
            kw["resume_within"] = rw
        return kw

    specs: List[RoleSpec] = [spec_from_role(r, fleet=fleet, **role_overrides(r)) for r in active_workers]
    if len(active_workers) < len(all_workers):
        specs = [replace(sp, env=_with_roles_env(sp.env, worker_names)) for sp in specs]
    for d in directors:
        specs.append(spec_from_role(d, fleet=fleet, step_roles=plannable_names, **role_overrides(d)))
    return specs


__all__ = ["CAPABILITY_TOOLS", "COMMENT_ALLOWED", "COMMENT_BUDGET_USD", "comment_command", "director_system",
           "REVIEWER_ALLOWED", "plan_rules", "planner_prompt", "planner_system", "role_env", "spec_from_role",
           "specs_for_fleet"]
