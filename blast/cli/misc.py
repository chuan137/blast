"""blast CLI: misc commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

from ..core import attachments
from ..core import run_context
from ..memory.memory import readable_query
from ..policy import profile_capabilities
from ..core.items import (
    items_of,
)
from ..setup.projects import (
    default_home,
    load_project,
    project_for_path,
)


from .common import CliError, _author, _resolve_task, _text
from .views import _ltm_scope


def cmd_guide(args, eng=None) -> None:
    """Print the Blast CLI guide (the single source read by agents and the lead skill)."""
    from ..agents.prompting import read_prompt
    print(read_prompt("CLI-GUIDE.md"))


def cmd_context(args, eng):
    from ..agents.context import format_context, task_context

    tid = _resolve_task(eng, args.task)
    try:
        data = task_context(eng, tid, cards_only=args.cards)
    except ValueError as exc:
        raise CliError(str(exc)) from exc
    print(json.dumps(data, ensure_ascii=False) if args.json else format_context(data))
    if not args.cards:
        run_context.record(eng)


def cmd_diff(args, eng):
    from ..core.board_diff import message_diff, range_task
    from ..agents.ref_index import format_diff, summarize_diff

    try:
        tid = _resolve_task(eng, range_task(args.range))
        data = message_diff(eng.get_blackboard_state(tid), args.range, args.scope)
        result = summarize_diff(eng.refs_dir(tid), data)
    except ValueError as exc:
        raise CliError(str(exc)) from exc
    print(json.dumps(result, ensure_ascii=False) if args.json else format_diff(result))
    run_context.record(eng)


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


def task_refs(eng, tid, name, *, entries=None):
    """Return a task-scoped directory listing or the unique canonical ref path."""
    from ..agents.ref_index import published_files, ref_rows, task_files

    root = eng.refs_dir(tid)
    try:
        if name is None and entries is None:
            entries = eng.get_blackboard_state(tid)["entries"]
        files = published_files(root, tid, entries) if name is None else task_files(root)
    except ValueError as exc:
        raise CliError(str(exc)) from exc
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

    return ref_rows(tid, root, files)


def cmd_ref(args, eng):
    if getattr(args, "reason", None) is not None:
        raise CliError("--reason requires a run gateway; no permission request was sent", code=3)
    attach = getattr(args, "attach", None)
    if attach is not None:
        return _attach_ref(args, eng)
    if getattr(args, "description", None) is not None or getattr(args, "task", None) is not None:
        raise CliError("--description and --task go with --attach")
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
        run_context.record(eng, path, res["content"])


def _attach_ref(args, eng):
    """blast bb ref --attach: copy a local file into a task's refs/, no server needed."""
    if eng.project is None:
        raise CliError("--attach needs a project: pass --project")
    tid = _resolve_task(eng, args.task)
    source = Path(args.attach).expanduser()
    try:
        with source.open("rb") as stream:
            data = stream.read(attachments.MAX_FILE_BYTES + 1)
        saved = attachments.save(eng.refs_dir(tid), source.name, data, args.description or "")
    except (OSError, ValueError) as exc:
        raise CliError(f"cannot attach {args.attach}: {exc}") from exc
    res = {"path": f"refs/{tid}/{saved['filename']}", **saved}
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"attached {res['path']} ({res['mime_type']}, {res['size']} bytes)")


def _check_may_run_tests(eng, tid: str, key: Optional[str]) -> None:
    """Only a run of a workspace-write item (or a person, no $BLAST_ITEM) may execute tests. The role
    comes from the item on the board, never from an environment variable an agent could change."""
    if not key:
        return
    t = eng.get_blackboard_state()["tasks"][tid]
    item = items_of(t["entries"]).get(key)
    role = item.role if item else None
    try:
        caps = profile_capabilities(eng.fleet().roles[role].profile_spec) if role else None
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
    if args.text and not readable_query(args.text, eng.embedder.model_id):
        print("mem query: 记忆是英文的，查询里没有英文词；请改用英文或英文关键词 "
              "(memories are in English: query in English)", file=sys.stderr)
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
    from ..memory.freshness import find_stale_memories, records_for_repo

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


def _typed_by(author: str) -> Optional[str]:
    """Who typed a ``mem replace`` when it cannot be taken as a person's own, else None. A person's: no sign
    of an agent, and typed at a terminal (an agent this does not know of has no terminal either)."""
    env = os.environ
    if env.get("BLAST_AUTHOR") or env.get("BLAST_TASK"):
        return env.get("BLAST_AUTHOR") or "agent"
    if env.get("CLAUDECODE"):
        return "claude"
    if env.get("CODEX_THREAD_ID"):
        return "codex"
    return None if author == "human" and sys.stdin.isatty() else "unknown"


def cmd_mem_replace(args, eng):
    from ..memory.freshness import memory_source

    summary = _text(args.summary) or ""
    if not summary.strip():
        raise CliError("blast mem replace needs non-empty replacement text")
    source = memory_source(os.getcwd(), task=os.environ.get("BLAST_TASK"),
                           item=os.environ.get("BLAST_ITEM"))
    author = _author(args, "human")
    try:
        eid = eng.replace_memory(args.id, summary, author=author, source=source, typed_by=_typed_by(author))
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
