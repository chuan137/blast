"""Projects: the blackboard partition inside one BLAST_HOME.

    $BLAST_HOME/
      events.jsonl  events.vecs.f32  MEMORY.md     long-term memory, shared by every project
      projects/<id>/
        project.json                               id, name, repo, repos, roots
        tasks/t<n>/{board.jsonl, settings.json, refs/}   one directory per task: its working memory

A project is registered explicitly (``blast project init``) and is found, in order,
from an explicit id, ``$BLAST_PROJECT``, or the current directory falling under one of
its ``roots`` (the longest matching root wins). Nothing falls back to a default
project: an unresolved write is refused, so two projects never share a board by accident.

A project's ``repos`` is its default long-term-memory scope: learnings it writes are
stamped with its primary ``repo``, and reads default to matching its ``repos``.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
PROJECT_FILE = "project.json"
TASK_DIR_RE = re.compile(r"^t[1-9][0-9]*$")  # the only task id: t<n>, claimed with mkdir


class ProjectError(ValueError):
    pass


def validate_task_dir_name(task: str) -> str:
    """``task`` as a directory name under tasks/: t<n> only, so no id can escape or collide."""
    if not isinstance(task, str) or not TASK_DIR_RE.match(task):
        raise ValueError(f"invalid task id {task!r}: a task id is t<n>, e.g. t12")
    return task


class NoProjectError(ProjectError):
    """No project could be resolved for this call."""


def resolve_task_ref(project: "Project", ref: str) -> Path:
    """``refs/<task>/<rest>`` -> ``<project>/tasks/<task>/refs/<rest>`` (projects.md §4.7). ValueError
    for a ref that does not start ``refs/<task>/`` and for a path that climbs out of the task's refs/."""
    parts = ref.split("/", 2) if isinstance(ref, str) else []
    if len(parts) < 3 or parts[0] != "refs" or not TASK_DIR_RE.match(parts[1]) or not parts[2]:
        raise ValueError(f"a file ref is refs/<task>/<file>; any other path, or one that climbs out of the task's refs, is refused (path traversal): {ref!r}")
    base = project.refs_dir(parts[1]).resolve()
    target = (base / parts[2]).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise ValueError(f"path traversal outside the task's refs directory is forbidden: {ref!r}") from None
    return target


class UnknownProjectError(ProjectError):
    pass


class ProjectExistsError(ProjectError):
    pass


def default_home(override: Optional[str] = None) -> Path:
    """--home, else $BLAST_HOME, else ~/.blast."""
    return Path(override or os.environ.get("BLAST_HOME") or (Path.home() / ".blast")).expanduser()


def projects_dir(home: Path) -> Path:
    return Path(home) / "projects"


def _norm(path: Any) -> str:
    return str(Path(path).expanduser().resolve())


def _norm_repos(repos: Any = None, repo: Any = None) -> List[str]:
    raw: List[str] = []
    for src in (repo, repos):
        items = [src] if isinstance(src, str) else list(src or [])
        for item in items:
            if item:
                raw.extend(x.strip() for x in str(item).split(",") if x.strip())
    return list(dict.fromkeys(raw))


@dataclass
class Project:
    id: str
    dir: Path
    name: str = ""
    repo: Optional[str] = None
    repos: List[str] = field(default_factory=list)
    roots: List[str] = field(default_factory=list)
    created: float = 0.0
    env: Dict[str, str] = field(default_factory=dict)  # inherited by every agent run (never BLAST_*)
    models: Dict[str, str] = field(default_factory=dict)
    lang: Optional[str] = None  # default language of agent output; an item's ``lang`` overrides it
    efforts: Dict[str, str] = field(default_factory=dict)
    fleet: Optional[str] = None  # active fleet plugin name (default: "coding")
    test_cmd: Optional[str] = None  # shell command ``blast bb test run`` executes (optional)
    # What an SRT run may be granted, by class; a profile names the classes (``reads``, ``network: [.., kube]``).
    # Written by ``blast set`` only: ``{"reads": {"<class>": ["<absolute path>", ...]},
    # "kube": {"contexts": {"<ctx>": "<namespace>/<serviceaccount>"}, "kubectl": "<absolute path>"}}``.
    sandbox: Dict[str, Any] = field(default_factory=dict)

    max_running: Optional[int] = None

    def __post_init__(self) -> None:
        self.repos = _norm_repos(self.repos, self.repo)
        self.repo = self.repos[0] if self.repos else None

    @property
    def tasks_dir(self) -> Path:
        return self.dir / "tasks"

    def task_dir(self, task: str) -> Path:
        """``tasks/<task>/``: the task's board, settings and refs (projects.md §3)."""
        validate_task_dir_name(task)
        return self.tasks_dir / task

    def board_file(self, task: str) -> Path:
        return self.task_dir(task) / "board.jsonl"

    def refs_dir(self, task: str) -> Path:
        return self.task_dir(task) / "refs"

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "name": self.name or self.id,
                "repo": self.repo, "repos": list(self.repos), "roots": list(self.roots), "created": self.created,
                **({"max_running": self.max_running} if self.max_running is not None else {}),
                "env": dict(self.env), **({"efforts": self.efforts.copy()} if self.efforts else {}),
                **({"models": self.models.copy()} if self.models else {}), **({"lang": self.lang} if self.lang else {}),
                **({"fleet": self.fleet} if self.fleet else {}),
                **({"test_cmd": self.test_cmd} if self.test_cmd else {}),
                **({"sandbox": _copy_sandbox(self.sandbox)} if self.sandbox else {})}

    def ensure_files(self) -> None:
        self.tasks_dir.mkdir(parents=True, exist_ok=True)


SANDBOX_CLASS_RE = re.compile(r"[a-z][a-z0-9_-]*")
KUBE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]*(?:/[A-Za-z0-9._:@-]+)*")


def _copy_sandbox(sandbox: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if sandbox.get("reads"):
        out["reads"] = {c: list(paths) for c, paths in sandbox["reads"].items()}
    kube = sandbox.get("kube")
    if kube:
        out["kube"] = {**({"contexts": dict(kube["contexts"])} if kube.get("contexts") else {}),
                       **({"kubectl": kube["kubectl"]} if kube.get("kubectl") else {})}
    return out


def _read_sandbox(raw: Any) -> Dict[str, Any]:
    """The ``sandbox`` section of project.json; an unreadable shape is dropped here and refused at launch
    (a class with no usable value is missing on the project side)."""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    reads = raw.get("reads")
    if isinstance(reads, dict):
        paths_by_class = {str(c): [str(p) for p in paths if isinstance(p, str)]
                          for c, paths in reads.items() if isinstance(paths, list)}
        paths_by_class = {c: paths for c, paths in paths_by_class.items() if paths}
        if paths_by_class:
            out["reads"] = paths_by_class
    kube = raw.get("kube")
    if isinstance(kube, dict):
        contexts = kube.get("contexts")
        contexts = ({str(c): v for c, v in contexts.items() if isinstance(v, str)}
                    if isinstance(contexts, dict) else {})
        entry = {**({"contexts": contexts} if contexts else {}),
                 **({"kubectl": kube["kubectl"]} if isinstance(kube.get("kubectl"), str) and kube["kubectl"] else {})}
        if entry:
            out["kube"] = entry
    return out


def validate_id(pid: str) -> str:
    if not isinstance(pid, str) or not PROJECT_ID_RE.match(pid):
        raise ProjectError(
            f"invalid project id {pid!r}: use 1-64 chars of a-z 0-9 . _ - starting with a letter or digit")
    return pid


@contextmanager
def _registry_lock(home: Path) -> Iterator[None]:
    """Serialises registry changes (init, add-root, add-repo, migrate) across processes."""
    pdir = projects_dir(home)
    pdir.mkdir(parents=True, exist_ok=True)
    with open(pdir / ".lock", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _write_project(p: Project) -> None:
    tmp = p.dir / (PROJECT_FILE + ".tmp")
    tmp.write_text(json.dumps(p.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p.dir / PROJECT_FILE)


def _read_project(pdir: Path) -> Project:
    data = json.loads((pdir / PROJECT_FILE).read_text(encoding="utf-8"))
    return Project(
        id=pdir.name, dir=pdir, name=data.get("name") or pdir.name,
        repo=data.get("repo"), repos=data.get("repos") or [],
        roots=[str(r) for r in data.get("roots") or []], created=float(data.get("created") or 0),
        env={str(k): str(v) for k, v in (data.get("env") or {}).items()},
        models=dict(data.get("models") or {}),
        efforts=dict(data.get("efforts") or {}),
        max_running=check_max_running(data.get("max_running")),
        lang=data.get("lang") if isinstance(data.get("lang"), str) and data.get("lang").strip() else None,
        fleet=data.get("fleet") if isinstance(data.get("fleet"), str) and data.get("fleet").strip() else None,
        test_cmd=data.get("test_cmd") if isinstance(data.get("test_cmd"), str) and data.get("test_cmd").strip() else None,
        sandbox=_read_sandbox(data.get("sandbox")),
    )


def load_project(home: Path, pid: str) -> Project:
    validate_id(pid)
    pdir = projects_dir(home) / pid
    if not (pdir / PROJECT_FILE).is_file():
        known = ", ".join(p.id for p in list_projects(home)) or "none"
        raise UnknownProjectError(f"unknown project {pid!r} in {home} (known: {known}; blast project init {pid})")
    return _read_project(pdir)


def list_projects(home: Path) -> List[Project]:
    pdir = projects_dir(home)
    if not pdir.is_dir():
        return []
    out = []
    for d in sorted(pdir.iterdir()):
        if d.is_dir() and (d / PROJECT_FILE).is_file() and PROJECT_ID_RE.match(d.name):
            try:
                out.append(_read_project(d))
            except (OSError, ValueError):
                continue  # a half-written or hand-broken project.json must not hide the others
    return out


def _root_owner(projects: List[Project], root: str, exclude_id: Optional[str] = None) -> Optional[Project]:
    return next((p for p in projects if p.id != exclude_id and root in p.roots), None)


def _norm_roots(roots: Optional[List[str]]) -> List[str]:
    return list(dict.fromkeys(_norm(r) for r in (roots or [])))


def init_project(home: Path, pid: str, roots: Optional[List[str]] = None, name: Optional[str] = None,
                 repo: Optional[Any] = None, repos: Optional[List[str]] = None,
                 fleet: Optional[str] = None) -> Project:
    """Register a project. A root may belong to one project only; nested roots are fine
    (the deepest one wins when resolving)."""
    validate_id(pid)
    if fleet is not None:
        from .fleet import FleetError, load_fleet
        try:
            load_fleet(fleet, home)
        except FleetError as exc:
            raise ProjectError(str(exc)) from exc
    roots = _norm_roots(roots)
    norm_repos = _norm_repos(repos, repo)
    with _registry_lock(home):
        pdir = projects_dir(home) / pid
        if (pdir / PROJECT_FILE).exists():
            raise ProjectExistsError(f"project {pid!r} already exists")
        existing = list_projects(home)
        for r in roots:
            owner = _root_owner(existing, r, exclude_id=pid)
            if owner:
                raise ProjectExistsError(f"{r} already belongs to project {owner.id!r}")
        pdir.mkdir(exist_ok=True)
        p = Project(id=pid, dir=pdir, name=name or pid, repos=norm_repos,
                    roots=roots, created=time.time(), fleet=fleet)
        p.ensure_files()
        _write_project(p)
        return p


def add_root(home: Path, pid: str, root: str) -> Project:
    root = _norm(root)
    with _registry_lock(home):
        p = load_project(home, pid)
        owner = _root_owner(list_projects(home), root, exclude_id=pid)
        if owner:
            raise ProjectExistsError(f"{root} already belongs to project {owner.id!r}")
        if root not in p.roots:
            p.roots.append(root)
            _write_project(p)
        return p


def add_repo(home: Path, pid: str, repo: Any) -> Project:
    new_repos = _norm_repos(repo)
    if not new_repos:
        raise ProjectError("repo must not be empty")
    with _registry_lock(home):
        p = load_project(home, pid)
        changed = False
        for r in new_repos:
            if r not in p.repos:
                p.repos.append(r)
                changed = True
        p.repo = p.repos[0] if p.repos else None
        if changed:
            _write_project(p)
        return p


ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _check_env_name(name: str) -> str:
    if not isinstance(name, str) or not ENV_NAME_RE.match(name):
        raise ProjectError(f"invalid env name {name!r}: letters, digits and _, not starting with a digit")
    if name.startswith("BLAST_"):
        raise ProjectError(f"{name}: BLAST_* variables are set by the system and cannot be set in a project's env")
    return name


def set_env(home: Path, pid: str, name: str, value: str) -> Project:
    return update_project_settings(home, pid, env={name: value})


def unset_env(home: Path, pid: str, name: str) -> Project:
    return update_project_settings(home, pid, unset_env_names=(name,))


def project_env(home: Path, pid: str) -> Dict[str, str]:
    """The project's env, without any BLAST_* name; {} when the project is gone."""
    try:
        env = load_project(home, pid).env
    except (ProjectError, OSError, ValueError):
        return {}
    return {k: v for k, v in env.items() if not k.startswith("BLAST_")}


LANG_MAX_CHARS = 40


def check_lang(lang: Any) -> str:
    """A language name for agent output: free text (``zh``, ``German``, ``简体中文``), non-empty,
    one line, at most LANG_MAX_CHARS characters; returned stripped."""
    if not isinstance(lang, str) or not lang.strip():
        raise ProjectError("language must be a non-empty name, e.g. zh, en, German")
    s = lang.strip()
    if "\n" in s or "\r" in s:
        raise ProjectError("language must be one line")
    if len(s) > LANG_MAX_CHARS:
        raise ProjectError(f"language must be at most {LANG_MAX_CHARS} characters, got {len(s)}")
    return s


def set_lang(home: Path, pid: str, lang: Optional[str]) -> Project:
    """Set the project's default output language; None clears it."""
    return update_project_settings(home, pid, lang=lang, unset_lang=lang is None)


def check_max_running(value: Any) -> Optional[int]:
    if value is not None and (type(value) is not int or value < 1):
        raise ProjectError("max_running must be a positive integer")
    return value


def update_project_settings(
    home: Path, pid: str, *, lang: Optional[str] = None, unset_lang: bool = False,
    models: Optional[Mapping[str, Optional[str]]] = None,
    efforts: Optional[Mapping[str, Optional[str]]] = None,
    max_running: Optional[int] = None, unset_max_running: bool = False,
    fleet: Optional[str] = None, unset_fleet: bool = False,
    env: Optional[Mapping[str, str]] = None, unset_env_names: Tuple[str, ...] = (),
    test_cmd: Optional[str] = None, unset_test_cmd: bool = False,
    sandbox_reads: Optional[Mapping[str, Sequence[str]]] = None, unset_sandbox_reads: Tuple[str, ...] = (),
    sandbox_kube: Optional[Mapping[str, str]] = None, unset_sandbox_kube: Tuple[str, ...] = (),
    sandbox_kubectl: Optional[str] = None, unset_sandbox_kubectl: bool = False,
) -> Project:
    """Validate and persist project settings together under the registry lock."""
    if unset_lang and lang is not None:
        raise ProjectError("pass --lang or --unset-lang, not both")
    if unset_fleet and fleet is not None:
        raise ProjectError("pass --fleet or --unset-fleet, not both")
    if unset_test_cmd and test_cmd is not None:
        raise ProjectError("pass --test-cmd or --unset-test-cmd, not both")
    if test_cmd is not None and not test_cmd.strip():
        raise ProjectError("--test-cmd must not be empty (use --unset-test-cmd)")
    value = check_lang(lang) if lang is not None else None
    grants = {}
    for cls, paths in (sandbox_reads or {}).items():
        if not SANDBOX_CLASS_RE.fullmatch(cls):
            raise ProjectError(f"invalid sandbox read class {cls!r}: use lowercase letters, digits, - and _")
        for raw in paths:
            path = Path(raw).expanduser()
            if not path.is_absolute() or not path.exists():
                raise ProjectError(f"sandbox read path {raw!r} for {cls!r} must be an existing absolute path")
            grants.setdefault(cls, []).append(str(path.resolve()))
    if grants.keys() & set(unset_sandbox_reads):
        raise ProjectError("cannot set and unset the same sandbox read class")
    if unset_sandbox_kubectl and sandbox_kubectl is not None:
        raise ProjectError("pass --sandbox-kubectl or --unset-sandbox-kubectl, not both")
    kube_contexts = {}
    for ctx, target in (sandbox_kube or {}).items():
        if not KUBE_NAME_RE.fullmatch(ctx):
            raise ProjectError(f"invalid kube context {ctx!r}: use letters, digits, . _ - : @ and /")
        ns, sep, account = target.partition("/")
        if not sep or not KUBE_NAME_RE.fullmatch(ns) or not KUBE_NAME_RE.fullmatch(account) or "/" in account:
            raise ProjectError(f"--sandbox-kube takes CONTEXT=NAMESPACE/SERVICEACCOUNT, got {ctx}={target!r}")
        kube_contexts[ctx] = f"{ns}/{account}"
    if kube_contexts.keys() & set(unset_sandbox_kube):
        raise ProjectError("cannot set and unset the same kube context")
    kubectl_path = None
    if sandbox_kubectl is not None:
        kubectl = Path(sandbox_kubectl).expanduser()
        if not kubectl.is_absolute() or not kubectl.is_file():
            raise ProjectError(f"sandbox kubectl {sandbox_kubectl!r} must be an existing absolute file path")
        kubectl_path = str(kubectl.resolve())
    env_updates = {_check_env_name(name): str(val) for name, val in (env or {}).items()}
    if env_updates.keys() & set(unset_env_names):
        raise ProjectError("cannot set and unset the same environment variable")
    with _registry_lock(home):
        p = load_project(home, pid)
        if unset_fleet:
            p.fleet = None
        elif fleet is not None:
            from .fleet import FleetError, load_fleet
            try:
                load_fleet(fleet, home)
            except FleetError as exc:
                raise ProjectError(str(exc)) from exc
            p.fleet = fleet
        from .fleet import load_project_fleet
        active_fleet = load_project_fleet(home, project=p)
        for name in dict.fromkeys(unset_env_names):
            if name not in p.env:
                raise ProjectError(f"{name} is not set in project {pid!r}")
            del p.env[name]
        if max_running is not None or unset_max_running:
            p.max_running = check_max_running(max_running)
        effective_env = {**p.env, **env_updates}
        if models is not None:
            from .settings import check_role_models
            if not isinstance(models, dict):
                raise ProjectError("models must map roles to model names")
            combined = {**p.models, **models}
            p.models = check_role_models(combined, fleet=active_fleet, project_env=effective_env)
        if efforts is not None:
            from .config import EFFORTS
            if not isinstance(efforts, dict):
                raise ProjectError("efforts must map roles to effort levels")
            valid_roles = set(active_fleet.roles)
            for role, effort in efforts.items():
                if role not in valid_roles:
                    raise ProjectError(f"unknown role {role!r}")
                if effort is None:
                    p.efforts.pop(role, None)
                elif effort in EFFORTS:
                    p.efforts[role] = effort
                else:
                    raise ProjectError(f"{role} effort must be one of {', '.join(EFFORTS)}")
        p.env.update(env_updates)
        if grants or unset_sandbox_reads:
            reads = {c: list(v) for c, v in p.sandbox.get("reads", {}).items()}
            for cls in dict.fromkeys(unset_sandbox_reads):
                if cls not in reads:
                    raise ProjectError(f"sandbox read class {cls!r} is not set in project {pid!r}")
                del reads[cls]
            for cls, paths in grants.items():
                reads[cls] = list(dict.fromkeys([*reads.get(cls, []), *paths]))
            if reads:
                p.sandbox["reads"] = reads
            else:
                p.sandbox.pop("reads", None)
        if kube_contexts or unset_sandbox_kube or kubectl_path or unset_sandbox_kubectl:
            kube = {"contexts": dict(p.sandbox.get("kube", {}).get("contexts", {}))}
            current = p.sandbox.get("kube", {}).get("kubectl")
            for ctx in dict.fromkeys(unset_sandbox_kube):
                if ctx not in kube["contexts"]:
                    raise ProjectError(f"kube context {ctx!r} is not set in project {pid!r}")
                del kube["contexts"][ctx]
            kube["contexts"].update(kube_contexts)
            if kubectl_path:
                current = kubectl_path
            elif unset_sandbox_kubectl:
                current = None
            entry = {**({"contexts": kube["contexts"]} if kube["contexts"] else {}),
                     **({"kubectl": current} if current else {})}
            if entry:
                p.sandbox["kube"] = entry
            else:
                p.sandbox.pop("kube", None)
        if unset_lang or lang is not None:
            p.lang = value
        if unset_test_cmd:
            p.test_cmd = None
        elif test_cmd is not None:
            p.test_cmd = test_cmd.strip()
        _write_project(p)
        return p


def project_lang(home: Path, pid: str) -> Optional[str]:
    """The project's default output language; None when unset or the project is gone."""
    try:
        return load_project(home, pid).lang
    except (ProjectError, OSError, ValueError):
        return None


def project_form_defaults(home: Path, project: Optional[str]) -> Dict[str, Any]:
    """The configured values new forms start from: the one place settings become ``form_defaults``."""
    from .config import default_language
    return {"lang": (project_lang(home, project) if project else None) or default_language(home)}


def project_for_path(home: Path, path: Any) -> Optional[Project]:
    """The project whose deepest root contains path."""
    target = Path(_norm(path))
    best: Tuple[int, Optional[Project]] = (-1, None)
    for p in list_projects(home):
        for r in p.roots:
            rp = Path(r)
            if target == rp or rp in target.parents:
                depth = len(rp.parts)
                if depth > best[0]:
                    best = (depth, p)
    return best[1]


def resolve_project(home: Path, explicit: Optional[str] = None, cwd: Optional[Any] = None,
                    env: Optional[Mapping[str, str]] = None) -> Tuple[Project, str]:
    """(project, how it was found). Raises NoProjectError with a hint when nothing matches."""
    env = os.environ if env is None else env
    if explicit:
        return load_project(home, explicit), "--project"
    if env.get("BLAST_PROJECT"):
        return load_project(home, env["BLAST_PROJECT"]), "$BLAST_PROJECT"
    here = cwd if cwd is not None else os.getcwd()
    p = project_for_path(home, here)
    if p:
        return p, "cwd"
    raise NoProjectError(no_project_hint(home, here))


def no_project_hint(home: Path, cwd: Any) -> str:
    msg = f"no blast project for {_norm(cwd)}"
    known = [p.id for p in list_projects(home)]
    if known:
        msg += f" (known: {', '.join(known)})"
    return msg + ". Register this directory with `blast project init <id>`, or pass --project / set $BLAST_PROJECT"
