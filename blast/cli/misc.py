"""blast CLI: misc commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from ..core import run_context
from ..core.items import (
    items_of,
)
from ..core.projects import (
    default_home,
    load_project,
    project_for_path,
)


from .common import CliError, _author, _resolve_task, _text
from .views import _ltm_scope


def _preview(path: Path) -> str:
    """Bound the work per file even for large diffs and logs."""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            sample = stream.read(2048)
        text = " ".join(sample.split())
        if path.suffix == ".diff" and sample.startswith("diff --git "):
            text = sample.splitlines()[0]
    except OSError:
        return "(unreadable)"
    return (text[:119] + "…" if len(text) > 120 else text) or "(empty)"


_TEST_CMD_CHARS = 60
_TEST_JSON_LIMIT = 2 ** 20


def _test_result(path: Path) -> Optional[dict]:
    """A ``blast bb test run`` result file, None when it is not one."""
    try:
        if path.stat().st_size > _TEST_JSON_LIMIT:
            return None
        res = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ok = isinstance(res, dict) and all(isinstance(res.get(k), str) for k in ("cmd", "cwd", "tree"))
    return res if ok and "exit_code" in res else None


def _test_summary(res: dict) -> str:
    from ..agents import testrun
    cmd = " ".join(res["cmd"].split())
    if len(cmd) > _TEST_CMD_CHARS:
        cmd = cmd[:_TEST_CMD_CHARS - 1] + "…"
    try:
        counts = testrun.summary_line(res)
    except KeyError:
        counts = f"exit {res['exit_code']} (counts not parsed)"
    return f"{counts}, tree {res['tree'][:8]}, cmd: {cmd}"


def _ref_rows(tid, root: Path, files):
    """The directory listing. A test result is one summary line, and a ``<item>.tests.json`` copy is
    folded into the row of its cache entry ``tests/<cache_key>.json``."""
    from ..agents import testrun
    results = {}
    for f in files:
        if f.endswith(".tests.json") or re.fullmatch(r"tests/[0-9a-f]+\.json", f):
            res = _test_result(root / f)
            if res:
                results[f] = res
    copies: dict = {}
    for f, res in results.items():
        entry = f"tests/{testrun.cache_key(res['cwd'], res['tree'], res['cmd'])}.json"
        if f.endswith(".tests.json") and entry in results:
            copies.setdefault(entry, []).append(f)
    folded = {f for names in copies.values() for f in names}
    rows = []
    for f in files:
        if f in folded:
            continue
        summary = _test_summary(results[f]) if f in results else _preview(root / f)
        if f in copies:
            summary += f" (also {', '.join(copies[f])})"
        rows.append({"name": f, "path": f"refs/{tid}/{f}", "summary": summary})
    return rows


def cmd_refs(args, eng):
    target = args.target
    explicit = args.file is not None or re.fullmatch(r"#?\d+|t[1-9]\d*", target or "")
    tid = _resolve_task(eng, target if explicit else None)
    name = args.file if explicit else target
    result = task_refs(eng, tid, name)
    if isinstance(result, str):
        args.ref = result
        return cmd_ref(args, eng)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(format_refs(tid, result))
    run_context.record(eng)


def format_refs(tid, rows):
    return "\n".join(f"{row['name']}  {row['summary']}" for row in rows) or f"No ref files for {tid}."


def task_refs(eng, tid, name):
    """Return a task-scoped directory listing or the unique canonical ref path."""
    root = eng.refs_dir(tid)
    if root.is_symlink():
        raise CliError(f"refusing linked refs directory for {tid}")
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                   if not p.is_symlink() and p.is_file())
    if name is not None:
        name = name.removeprefix(f"refs/{tid}/")
        if "/" in name:
            relative = name.removeprefix("./")
            matches = [relative] if relative in files else []
        else:
            matches = [f for f in files if Path(f).name == name]
        if not matches:
            raise CliError(f"no file {name!r} in {tid}; list with blast bb refs {tid}")
        if len(matches) > 1:
            raise CliError(f"ambiguous file {name!r}; use a relative path: " + ", ".join(f"./{f}" for f in matches))
        return f"refs/{tid}/{matches[0]}"

    return _ref_rows(tid, root, files)


def cmd_ref(args, eng):
    if getattr(args, "reason", None) is not None:
        raise CliError("--reason requires a run gateway; no permission request was sent", code=3)
    if re.fullmatch(r"t[1-9][0-9]*/[^/]+", args.ref):
        raise CliError(f"ref does not take <task>/<item>: use blast bb show {args.ref}")
    try:
        res = eng.resolve_ref(args.ref)
    except ValueError as e:
        raise CliError(str(e))
    if res is None:
        raise CliError(f"ref {args.ref!r} not found")
    if res["type"] == "file" and not args.json:
        print(res["content"], end="" if res["content"].endswith("\n") else "\n")
    else:
        rec = dict(res.get("record") or res)
        rec.pop("embedding", None)
        print(json.dumps(rec, indent=2, default=str))
    if res["type"] == "file" and res["path"].startswith("refs/"):
        path = res["path"]
        if res.get("project") != eng.project_id:
            path = f"{res['project']}:{path}"
        run_context.record(eng, path, len(res["content"]))


def _check_may_run_tests(eng, tid: str, key: Optional[str]) -> None:
    """Only a run of a workspace-write item (or a person, no $BLAST_ITEM) may execute tests. The role
    comes from the item on the board, never from an environment variable an agent could change."""
    if not key:
        return
    t = eng.get_blackboard_state()["tasks"][tid]
    item = items_of(t["entries"]).get(key)
    role = item.role if item else None
    try:
        caps = eng.fleet().roles[role].capabilities if role else None
    except (KeyError, AttributeError):
        caps = None
    if caps != "workspace-write":
        raise CliError(f"blast bb test run is for roles that write the workspace (implementer, tester): item {key!r} (role {role or 'unknown'}) "
                       f"only reads the tests ref (blast bb ref refs/{tid}/<KEY>.tests.json)", code=3)


def cmd_test_run(args, eng):
    """blast bb test run: execute the test command once per (checkout, tree, command); reuse the result."""
    from ..agents import gitsnap, testrun
    from ..harness.worktree import task_cwd
    tid = _resolve_task(eng, None)
    key = os.environ.get("BLAST_ITEM") or None
    _check_may_run_tests(eng, tid, key)
    configured = load_project(eng.root, eng.project.id).test_cmd if eng.project else None
    cmd = (args.cmd or configured or "").strip()
    if not cmd:
        raise CliError("no test command: pass --cmd or set one (blast set --test-cmd CMD)")
    roots = list(eng.project.roots) if eng.project is not None else []
    if not roots:
        raise CliError("blast bb test run needs a project with a root directory")
    t = eng.get_blackboard_state()["tasks"][tid]
    try:
        cwd = task_cwd(roots[0], tid, t)
    except Exception as e:
        raise CliError(str(e))
    tree = gitsnap.tree(cwd)
    if not tree:
        raise CliError(f"{cwd} is not a git work tree: cannot key the result by content")
    ck = testrun.cache_key(cwd, tree, cmd)
    cache = eng.resolve_ref_path(f"refs/{tid}/tests/{ck}.json")
    cached = False
    res = None
    if cache.exists() and not args.force:
        try:
            res = json.loads(cache.read_text(encoding="utf-8"))
            cached = True
        except ValueError:
            res = None
    if res is None:
        res = {"cmd": cmd, "cwd": cwd, "tree": tree, **testrun.run_tests(cmd, cwd, timeout=args.timeout)}
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    name = (key or "manual").replace("/", "_")
    rel = f"refs/{tid}/{name}.tests.json"
    copy = eng.resolve_ref_path(rel)
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps({**res, "ref": rel, "cached": cached}, indent=2))
    else:
        print(f"tests: {rel} ({'cached' if cached else 'ran'}) {testrun.summary_line(res)}")
    if res.get("exit_code") != 0:
        raise CliError(f"tests failed: {testrun.summary_line(res)}", code=1)


def cmd_mem_query(args, eng):
    repo = _ltm_scope(eng, args.scope, args.repo)
    res = eng.query_memories(args.text, top_k=args.k,
                           filter_repo=repo, filter_category=args.category)
    if args.json:
        print(json.dumps([{k: v for k, v in r.items() if k != "embedding"} for r in res], indent=2, default=str))
        return
    if not res:
        print("no matching memories")
    for r in res:
        score = r.get("score")
        s = f"{score:.2f} " if isinstance(score, (int, float)) else ""
        repo = (r.get("metadata") or {}).get("repo") or r.get("repo") or "-"
        print(f"{s}{r.get('id')} [{r.get('category')}] {repo}: {r.get('summary')}")


def cmd_mem_stale(args, eng):
    from ..core.freshness import find_stale_memories, records_for_repo

    scope = _ltm_scope(eng, args.scope, args.repo)
    records = records_for_repo(eng.active_memory_records(), scope)
    stale = find_stale_memories(records, eng.project)
    now = time.time()
    for memory in stale:
        memory["age_days"] = max(0, int((now - float(memory["timestamp"])) / 86400)) \
            if memory.get("timestamp") else 0
    if args.json:
        print(json.dumps(stale, indent=2, default=str))
        return
    if not stale:
        print("no stale memories")
        return
    for memory in stale:
        task = f" task={memory['task']}" if memory.get("task") else ""
        print(f"{memory['id']} ({memory['age_days']}d){task} changed={','.join(memory['changed_paths'])}: "
              f"{memory['summary']}")


def cmd_mem_retire(args, eng):
    try:
        eid = eng.supersede_memory(args.id, reason=_text(args.reason) or "", author=_author(args, "human"))
    except ValueError as e:
        raise CliError(str(e))
    print(f"retired {args.id} ({eid})")


def cmd_mem_replace(args, eng):
    from ..core.freshness import memory_source

    summary = _text(args.summary) or ""
    if not summary.strip():
        raise CliError("blast mem replace needs non-empty replacement text")
    source = memory_source(os.getcwd(), task=os.environ.get("BLAST_TASK"),
                           item=os.environ.get("BLAST_ITEM"))
    try:
        eid = eng.replace_memory(args.id, summary, author=_author(args, "human"), source=source)
    except ValueError as e:
        raise CliError(str(e))
    print(f"replaced {args.id} with {eid}")


def cmd_setup_claude(args, eng=None) -> None:
    from .setup_claude import project_root, setup_claude, status_claude, uninstall_claude
    home = default_home(args.blast_home or args.home)
    pin = getattr(args, "pin_project", None)
    root = None if args.user else (Path(args.dir).expanduser().resolve() if args.dir else project_root())
    if pin:
        load_project(home, pin)  # refuse to pin a project that doesn't exist
    elif root is not None:
        matched = project_for_path(home, root)
        if matched is not None:
            pin = matched.id
    if getattr(args, "status", False):
        for line in status_claude(args.dir, user=args.user, blast_home=str(home), project=pin):
            print(line)
        return
    if getattr(args, "off", False):
        for line in uninstall_claude(args.dir, user=args.user):
            print(line)
        print("restart Claude Code to apply changes")
        return
    for line in setup_claude(args.dir, user=args.user, blast_home=str(home), project=pin, skill=args.skill):
        print(line)
    if not pin and root is not None:
        print(f"note: no blast project in {home} claims {root}; blast bb commands will refuse to run there "
              f"until you run `blast project init <id> --root {root}`" +
              (f" (or `blast --home {args.blast_home} project init ...`)" if args.blast_home else ""))
    print("restart Claude Code to load the configured BLAST environment")
