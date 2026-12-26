"""blast CLI: project commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional

from ..core import (
    BlastEngine,
)
from ..setup.projects import (
    NoProjectError,
    Project,
    add_repo,
    add_root,
    init_project,
    list_projects,
    resolve_project,
)


from .common import CliError, _home, _is_open, _project_arg, _split_ids
from .views import _emit


def _default_root() -> str:
    from .setup_claude import project_root
    return str(project_root())


def _resolve_roots(args) -> List[str]:
    if args.no_root:
        return []
    if args.root:
        return [str(Path(r).expanduser().resolve()) for r in args.root]
    return [_default_root()]


def _project_line(p: Project, open_count: Optional[int] = None, current: bool = False) -> str:
    repos_str = ", ".join(p.repos) if p.repos else (p.repo or "-")
    n = "" if open_count is None else f"  {open_count} open"
    roots = ", ".join(p.roots) or "(no roots: --project / $BLAST_PROJECT only)"
    lang = f"  lang {p.lang}" if p.lang else ""
    return f"{'*' if current else ' '} {p.id:<20} repo {repos_str}{n}{lang}  roots {roots}"


def _open_count(home: Path, p: Project) -> int:
    eng = BlastEngine(str(home), project=p.id)
    return sum(1 for t in eng.get_blackboard_state()["tasks"].values() if _is_open(t))


def _default_repos(args, roots: List[str]) -> List[str]:
    given = _split_ids(args.repo if isinstance(args.repo, list) else ([args.repo] if args.repo else []))
    if given:
        return given
    from_roots = [Path(r).name for r in roots if Path(r).name]
    return from_roots or [args.id]


def cmd_project_init(args) -> None:
    home = _home(args)
    roots = _resolve_roots(args)
    repos = _default_repos(args, roots)
    p = init_project(home, args.id, roots=roots, name=args.name, repos=repos, fleet=getattr(args, "fleet", None))
    lines = [f"project {p.id} registered at {p.dir}", _project_line(p)]
    _emit(args, {"project": p.to_dict(), "dir": str(p.dir)}, lines)


def cmd_project_add_root(args) -> None:
    p = add_root(_home(args), args.id, str(Path(args.dir).expanduser()) if args.dir else _default_root())
    _emit(args, {"project": p.to_dict()}, [_project_line(p)])


def cmd_project_add_repo(args) -> None:
    repos = _split_ids(args.repos)
    if not repos:
        raise CliError("pass at least one repo name")
    p = add_repo(_home(args), args.id, repos)
    _emit(args, {"project": p.to_dict()}, [_project_line(p)])


def cmd_project_ls(args) -> None:
    home = _home(args)
    try:
        current = resolve_project(home, explicit=_project_arg(args))[0].id
    except (NoProjectError, ValueError):
        current = None
    projects = list_projects(home)
    if args.json:
        print(json.dumps([p.to_dict() | {"dir": str(p.dir), "open_tasks": _open_count(home, p),
                                         "current": p.id == current} for p in projects], indent=2))
        return
    lines = [_project_line(p, _open_count(home, p), p.id == current) for p in projects]
    if not projects:
        lines = [f"no projects in {home} (blast project init <id>)"]
    print("\n".join(lines))


def cmd_project_show(args) -> None:
    home = _home(args)
    p, how = resolve_project(home, explicit=_project_arg(args))
    repos_str = ", ".join(p.repos) if p.repos else (p.repo or "-")
    _emit(args, {"project": p.to_dict(), "dir": str(p.dir), "resolved_by": how},
          [f"{p.id} (from {how})", f"dir       {p.dir}",
           f"repo      {repos_str}", f"roots     {', '.join(p.roots) or '-'}",
           f"lang      {p.lang or '-'}"])
