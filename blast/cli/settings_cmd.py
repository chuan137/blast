"""blast CLI: settings_cmd commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import json
import os
import textwrap
from typing import Any, Dict, List

from ..agents.sandbox_matrix import project_inputs, project_sandbox_matrix
from ..core import (
    BlastEngine,
)
from ..core import liveness
from ..setup import config
from ..setup.config import default_language
from ..setup.settings import RUN_CLOSED, RUN_DRAFT, RUN_PAUSED, RUN_RUNNING
from ..core.items import (
    run_cost,
)
from ..setup.projects import (
    update_project_settings,
    load_project,
)


from .common import CliError, _author, _resolve_task, _tags, _text
from .views import _emit, _wrote


_RUN_WORDS = {"running": RUN_RUNNING, "paused": RUN_PAUSED, "draft": RUN_DRAFT,
              "closed": RUN_CLOSED}  # closed: accepted here so the engine refuses it with a clear reason


def _settings_view(eng: BlastEngine, tid: str) -> Dict[str, Any]:
    t = eng.get_blackboard_state()["tasks"][tid]
    return {"run": eng.run_state(t), "max_cost_usd": t.get("max_cost_usd"), "spent_usd": round(run_cost(t["entries"]), 4),
            "max_attempts": t.get("max_attempts"), "director": t.get("director"),
            "tags": list(t["tags"])}


def _settings_lines(tid: str, v: Dict[str, Any]) -> List[str]:
    cap = f"${v['max_cost_usd']:.2f}" if v["max_cost_usd"] else "none"
    attempts = v["max_attempts"] or "each item's own"
    return [f"settings of {tid}:",
            f"  run       {v['run']}",
            f"  max-cost  {cap}  (spent ${v['spent_usd']:.2f})",
            f"  attempts  {attempts}",
            f"  director  {'none (a person)' if v.get('director') == 'none' else v.get('director') or 'planner (default)'}",
            f"  tags      {', '.join(v['tags']) or '(none)'}"]


_SANDBOX_WORDS = {"on": "开", "off": "关", "unsupported": "不支持"}


def _sandbox_lines(view: Dict[str, Any], inputs: Dict[str, bool]) -> List[str]:
    """One block per role; the models with the same runtime and verdict share a line."""
    lines = [f"sandbox matrix of fleet {view['fleet']} (role x model):"]
    for row in view["roles"]:
        groups: Dict[tuple, List[str]] = {}
        for cell in row["cells"]:
            key = (cell["runtime"], cell["sandbox"], cell["learning"], cell["reason"])
            groups.setdefault(key, []).append(cell["model"] + ("" if cell["allowed"] else "*"))
        lines.append(row["role"])
        for (runtime, sandbox, learning, reason), models in groups.items():
            lines.append(f"  {runtime:<8}{_SANDBOX_WORDS[sandbox]}  learning: {'产出' if learning else '不产出'}")
            lines.extend(textwrap.wrap(", ".join(models), 96, initial_indent="    ", subsequent_indent="    ",
                                       break_long_words=False, break_on_hyphens=False))
            if reason:
                lines.extend(textwrap.wrap(f"原因: {reason}", 96, initial_indent="    ", subsequent_indent="      "))
    lines += ["", "本项目的 LTM 输入："]
    lines += [f"  {kind}: {'开' if on else '关'}" for kind, on in inputs.items()]
    return lines + ["", "* 该角色未启用此模型。不支持指 SRT 无法运行该组合，与是否声明 isolation 无关。",
                    "隔离启动还需要 macOS 和 SRT，别名模型（如 opus、codex）须写成完整模型 ID。"]


def _refuse_write_in_item_run() -> None:
    item = os.environ.get("BLAST_ITEM")
    if item:
        raise CliError(f"blast set changes settings for people only: an item run ($BLAST_ITEM={item}) can read them")


# Every task and project option of ``blast set``: none of them goes with --server.
_OTHER_SET_OPTIONS = (
    "task", "task_scope", "project_sub", "run", "director", "max_cost", "max_attempts", "tag", "untag", "reason",
    "author", "add_goal", "add_constraint", "model", "effort", "lang", "unset_lang", "env", "unset_env", "show_env",
    "show_sandbox", "max_running", "unset_max_running", "fleet", "unset_fleet", "test_cmd", "unset_test_cmd",
    "sandbox_read", "unset_sandbox_read", "sandbox_kube", "unset_sandbox_kube", "sandbox_kubectl",
    "unset_sandbox_kubectl")


def _set_server(args, eng):
    """blast set --server: the settings the dashboard's settings page edits, with the same checks."""
    if any(getattr(args, name, None) not in (None, False) for name in _OTHER_SET_OPTIONS):
        raise CliError("pass --server settings on their own")
    _refuse_write_in_item_run()
    changes: Dict[str, Any] = {}
    for spec in args.server:
        key, sep, text = spec.partition("=")
        if not sep:
            raise CliError("--server takes KEY=VALUE")
        try:
            changes[key] = json.loads(text) if text else None
        except ValueError:
            changes[key] = text  # a bare word, e.g. a model name
    info = liveness.status(eng.root)["info"]
    try:
        checked = config.check_config_changes(changes, info.get("pinned") or {}, home=eng.root)
    except ValueError as e:
        raise CliError(str(e))
    config.write_config(eng.root, config.merge_config(config.read_config(eng.root), checked, home=eng.root))
    values = config.values(config.read_config(eng.root), home=eng.root)
    shown = {key: values[key] for key in checked}
    _emit(args, {"settings": shown}, [f"{key} = {json.dumps(value)}" for key, value in shown.items()])


def cmd_set(args, eng):
    if args.server:
        return _set_server(args, eng)
    task = args.task
    if args.task_scope is not None:
        if task and args.task_scope:
            raise CliError("pass the task ID once")
        task = args.task_scope or task
    task_scope = bool(task) or args.task_scope is not None
    task_flags = (args.run, args.director, args.max_cost, args.max_attempts,
                  args.tag, args.untag, args.reason, args.author, args.add_goal, args.add_constraint)
    project_scope = args.project_sub == "" or args.show_env or args.show_sandbox
    project_write = (args.model or args.effort or args.lang is not None or args.unset_lang or args.env or args.unset_env
                     or args.max_running is not None or args.unset_max_running
                     or getattr(args, "fleet", None) is not None or getattr(args, "unset_fleet", False)
                     or getattr(args, "test_cmd", None) is not None or getattr(args, "unset_test_cmd", False)
                     or getattr(args, "sandbox_read", None) or getattr(args, "unset_sandbox_read", None)
                     or getattr(args, "sandbox_kube", None) or getattr(args, "unset_sandbox_kube", None)
                     or getattr(args, "sandbox_kubectl", None) is not None
                     or getattr(args, "unset_sandbox_kubectl", False))
    project_only = project_scope or project_write
    task_only = task_scope or any(value is not None for value in task_flags)
    if task_only and project_only:
        raise CliError("pass either project or task settings in one invocation")
    if task_only:
        args.task = task
        return cmd_task_set(args, eng)

    pid = eng.project_id
    if not pid:
        raise CliError("resolve a project before viewing or updating settings")
    if args.show_sandbox:
        if project_write or args.show_env:
            raise CliError("--show-sandbox only reads: pass it without settings to change or --show-env")
        project = load_project(eng.root, pid)
        view = project_sandbox_matrix(eng.root, project)
        _emit(args, view, _sandbox_lines(view, project_inputs(eng.root, project)))
        return
    if project_write:
        _refuse_write_in_item_run()
        env = {}
        for assignment in args.env or ():
            name, sep, value = assignment.partition("=")
            if not sep:
                raise CliError("--env takes NAME=VALUE")
            env[name] = value
        sandbox_reads: Dict[str, List[str]] = {}
        for spec in getattr(args, "sandbox_read", None) or ():
            cls, sep, path = spec.partition("=")
            if not sep or not path:
                raise CliError("--sandbox-read takes CLASS=PATH")
            sandbox_reads.setdefault(cls, []).append(path)

        sandbox_kube: Dict[str, str] = {}
        for spec in getattr(args, "sandbox_kube", None) or ():
            ctx, sep, target = spec.partition("=")
            if not sep or not target:
                raise CliError("--sandbox-kube takes CONTEXT=NAMESPACE/SERVICEACCOUNT")
            sandbox_kube[ctx] = target

        def role_values(specs, flag, metavar):
            values = {}
            for spec in specs or ():
                role, sep, value = spec.partition("=")
                if not sep:
                    raise CliError(f"{flag} takes ROLE={metavar}")
                values[role] = value or None
            return values

        p = update_project_settings(eng.root, pid, lang=args.lang,
                                    models=role_values(args.model, "--model", "MODEL"),
                                    efforts=role_values(args.effort, "--effort", "LEVEL"),
                                    max_running=args.max_running, unset_max_running=args.unset_max_running,
                                    fleet=getattr(args, "fleet", None),
                                    unset_fleet=bool(getattr(args, "unset_fleet", False)),
                                    unset_lang=args.unset_lang, env=env,
                                    test_cmd=getattr(args, "test_cmd", None),
                                    unset_test_cmd=bool(getattr(args, "unset_test_cmd", False)),
                                    sandbox_reads=sandbox_reads,
                                    unset_sandbox_reads=tuple(getattr(args, "unset_sandbox_read", None) or ()),
                                    sandbox_kube=sandbox_kube,
                                    unset_sandbox_kube=tuple(getattr(args, "unset_sandbox_kube", None) or ()),
                                    sandbox_kubectl=getattr(args, "sandbox_kubectl", None),
                                    unset_sandbox_kubectl=bool(getattr(args, "unset_sandbox_kubectl", False)),
                                    unset_env_names=tuple(args.unset_env or ()))
    else:
        p = load_project(eng.root, pid)
    env_names = sorted(p.env)
    payload = {"project": p.id, "lang": p.lang, "env_names": env_names}
    language = p.lang or f"{default_language(eng.root)} (global default)"
    lines = [f"project settings for {p.id}:", f"  lang      {language}",
             f"  env       {', '.join(env_names) or '(none)'}"]
    if p.test_cmd:
        payload["test_cmd"] = p.test_cmd
        lines.append(f"  test-cmd  {p.test_cmd}")
    for cls, paths in sorted(p.sandbox.get("reads", {}).items()):
        payload.setdefault("sandbox_reads", {})[cls] = list(paths)
        lines.append(f"  sandbox read {cls}  {', '.join(paths)}")
    kube = p.sandbox.get("kube", {})
    for ctx, target in sorted(kube.get("contexts", {}).items()):
        payload.setdefault("sandbox_kube", {})[ctx] = target
        lines.append(f"  sandbox kube {ctx}  {target}")
    if kube.get("kubectl"):
        payload["sandbox_kubectl"] = kube["kubectl"]
        lines.append(f"  sandbox kubectl  {kube['kubectl']}")
    if p.fleet:
        payload["fleet"] = p.fleet
        lines.append(f"  fleet     {p.fleet}")
    if p.models:
        payload["models"] = dict(p.models)
        lines.extend(f"  {role} model  {model}" for role, model in sorted(p.models.items()))
    if p.max_running is not None:
        payload["max_running"] = p.max_running
        lines.append(f"  max running  {p.max_running}")
    if p.efforts:
        payload["efforts"] = dict(p.efforts)
        lines.extend(f"  {role} effort  {level}" for role, level in sorted(p.efforts.items()))
    if args.show_env:
        payload["env"] = dict(p.env)
        lines.extend(f"    {name}={p.env[name]}" for name in env_names)
    if not project_only:
        try:
            tid = _resolve_task(eng, None)
        except CliError:
            pass
        else:
            view = _settings_view(eng, tid)
            payload.update(task=tid, settings=view)
            lines += ["", *_settings_lines(tid, view)]
    _emit(args, payload, lines)


def cmd_task_set(args, eng):
    """blast set: one place for how a task runs. Settings go to the task's file (core/settings.py) and
    one TASK_UPDATED line to the thread; tags are board metadata (TASK_UPDATED). No option: show them."""
    tid = _resolve_task(eng, args.task)
    author = _author(args, "human")
    changes: Dict[str, Any] = {}
    if args.run:
        changes["run"] = _RUN_WORDS[args.run]
    if args.director:
        changes["director"] = args.director
    if args.max_cost is not None:
        changes["max_cost_usd"] = args.max_cost
    if args.max_attempts is not None:
        if args.max_attempts.lower() in ("each", "none", "item", "default"):
            changes["max_attempts"] = None
        else:
            try:
                changes["max_attempts"] = int(args.max_attempts)
            except ValueError:
                raise CliError("--max-attempts takes a whole number, or 'each' for each item's own")
    add, remove = _tags(args.tag), _tags(args.untag)
    brief = args.add_goal is not None or args.add_constraint
    if brief and (changes or add or remove):
        raise CliError("update the task brief separately from settings and tags")
    if not (changes or add or remove or brief):
        if args.reason is not None:
            raise CliError("--reason explains a change: pass a setting or tag to change with it")
        view = _settings_view(eng, tid)
        _emit(args, {"task": tid, "settings": view}, _settings_lines(tid, view))
        return
    _refuse_write_in_item_run()
    ids: List[str] = []
    try:
        if brief:
            eid = eng.extend_task_brief(tid, goal=_text(args.add_goal) or "", constraints=args.add_constraint,
                                        author=author, reason=_text(args.reason) or "")
            ids += [eid] if eid else []
        if changes:
            eid = eng.change_with_budget_resume(
                tid, lambda resume: eng.set_task_settings(
                    tid, {**changes, "run": RUN_RUNNING} if resume else changes,
                    author=author, note=(_text(args.reason) or "").strip()),
                run=changes.get("run"), max_cost_usd=changes.get("max_cost_usd"), author=author)
            ids += [eid] if eid else []
        if add or remove:
            eid = eng.tag_task(tid, add=add, remove=remove, summary=_text(args.reason) or "", author=author)
            ids += [eid] if eid else []
    except ValueError as e:  # a refused value: nothing of it was written
        raise CliError(str(e))
    view = _settings_view(eng, tid)
    if not ids:
        _emit(args, {"id": None, "task": tid, "settings": view}, ["no change: " + _settings_lines(tid, view)[0]] + _settings_lines(tid, view)[1:])
        return
    _wrote(args, eng, tid, ids[-1], _settings_lines(tid, view), {"settings": view}, show_next=False)
