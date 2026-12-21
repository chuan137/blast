"""blast CLI: items_cmd commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

from ..core import (
    BlastEngine,
    TaskClosedError,
    TaskExistsError,
)
from ..agents.runs import running_keys
from ..core.common import (
    item_headline, legacy_item_prompt, validate_constraints, validate_goal, validate_input_prompt, validate_title,
)
from ..core.forms import FormSpec
from ..core.items import (
    in_comment_turn,
    ItemRejected,
    items_of,
)


from .common import CliError, _agent_run, _author, _derive_key, _json_arg, _label, _refs, _resolve_task, _split_ids, _summary, _text, _via
from .report import _add_next_arg, _check_available, _check_worktree_arg, _form_arg, _new_item_fields, _parse_booleans
from .views import _directs, _emit, _item_hint, _on_person, _roles, _task_hint, _waits_for, _wrote, _wrote_item


# -- a person steers an item task: add, reply, drop, retry, hold, release ----

ITEM_ARGS_RULE = (
    "TASK and KEY: TASK/KEY names both (t14/lru). Otherwise the first word is the TASK when it is "
    "written as one (t14, 14, #14 or a stored task id; not title words) and the words the command "
    "needs still follow it; every other word is a KEY. Without a TASK: $BLAST_TASK, else the only "
    "open task.")
_TASK_FORM = re.compile(r"#?\d+|t\d+")


def _looks_like_task(eng: BlastEngine, word: str) -> bool:
    return bool(_TASK_FORM.fullmatch(word)) or word in eng.get_blackboard_state()["tasks"]


def _item_target(args, eng: BlastEngine, words: Optional[List[str]], need: int, most: Optional[int] = None,
                 split: bool = True) -> tuple:
    """(task id, the other words) from an item command's positional words, by ITEM_ARGS_RULE.
    ``need``: how many words the command requires after the TASK; ``most``: how many it takes;
    ``split``: whether a word may be TASK/KEY (not for a title). Sets ``args.task`` to the task
    id, so a refusal's next: hint names the task."""
    words = list(words or [])
    task: Optional[str] = None
    if split:
        rest = []
        for w in words:
            if "/" in w:
                t_, _, k = w.partition("/")
                if not t_:
                    raise CliError(f"{w!r}: write TASK/KEY, e.g. t14/lru")
                if task is not None and _resolve_task(eng, t_) != _resolve_task(eng, task):
                    raise CliError(f"{w!r} names another task than {task!r}")
                task = t_
                w = k
                if not w:
                    continue
            rest.append(w)
        words = rest
    if task is None and len(words) > need and _looks_like_task(eng, words[0]):
        task = words.pop(0)
    if most is not None and len(words) > most:
        raise CliError(f"too many arguments: {' '.join(words)} ({ITEM_ARGS_RULE})")
    if len(words) < need:
        raise CliError(f"missing KEY ({ITEM_ARGS_RULE})")
    tid = _resolve_task(eng, task)
    args.task = tid
    return tid, words


def _person_key(eng: BlastEngine, tid: str, key: Optional[str], cmd: str) -> str:
    """KEY as given, else the task's only item waiting on a person; with none or several
    waiting, a CliError (several: each with its title and what it waits for)."""
    if key:
        return key
    t = eng.get_blackboard_state()["tasks"][tid]
    person = _on_person(t)
    if len(person) == 1:
        return person[0].key
    label = _label(t)
    if not person:
        raise CliError(f"nothing on {label} waits on a person; pass KEY (blast bb show {label} lists the items)")
    kw = max(len(it.key) for it in person) + len(label) + 1
    lines = [f"  {label + '/' + it.key:<{kw}}  waits for {_waits_for(it, t):<11}  {it.title}" for it in person]
    raise CliError(f"{len(person)} items of {label} wait on a person; pass one "
                   f"(blast bb {cmd} {label}/KEY):\n" + "\n".join(lines))


def _message_prompt(text: str, points: Optional[List[str]]) -> str:
    """Keep Markdown intact. Only explicit --point arguments become bullets."""
    if not text.strip():
        raise CliError("message is required")
    return validate_input_prompt(text + "".join(f"\n- {p.strip()}" for p in points or () if p.strip()))


def cmd_reply(args, eng):
    """Reply to an item, or submit another instruction to a top-level director."""
    tid, words = _item_target(args, eng, args.words, need=0, most=1)
    key = _person_key(eng, tid, words[0] if words else None, "reply")
    author = _author(args, "human")
    mode = getattr(args, "mode", None)
    text = _text(args.summary)
    fleet = eng.fleet()
    director = not mode and (key in fleet.director_roles() or _directs(eng.get_blackboard_state(tid), key, eng))
    summary = _message_prompt(text, args.point) if director else _summary(text, args.point)
    eid = eng.reply_task(tid, summary, author=author, refs=_refs(eng, args.ref), item=key,
                         fresh=args.fresh, roles=fleet.role_traits(), via=_via(args, author),
                         mode=mode, may_start=not os.environ.get("BLAST_ITEM"))
    if director:
        _wrote(args, eng, tid, eid)
    else:
        _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key))


def cmd_msg(args, eng):
    """Submit one instruction as an independent director turn."""
    tid = _resolve_task(eng, args.task)
    author = _author(args, "human")
    prompt = _message_prompt(_text(args.text), args.point)
    try:
        eid = eng.message_planner(tid, prompt, author=author, fresh=args.fresh, refs=_refs(eng, args.ref),
                                  decision=args.decision, via=_via(args, author), may_start=not os.environ.get("BLAST_ITEM"))
    except (ItemRejected, TaskClosedError, ValueError) as e:
        raise CliError(str(e))
    _wrote(args, eng, tid, eid)


def _entry_id(tid: str, ref: Optional[str]) -> Optional[str]:
    """``--under``: a message id as written (t14.6) or without the task (6)."""
    if not ref:
        return None
    ref = ref.strip()
    return ref if "." in ref else f"{tid}.{ref}"


def _add_prompt(args, words: List[str]) -> tuple[str, str]:
    """Normalize once, before allocating a task or item key. Keep the legacy flag bounds."""
    title = " ".join(words).strip()
    if args.input_prompt is not None:
        if title or args.goal is not None or args.constraint:
            raise CliError("--input-prompt replaces TITLE, --goal and --constraint")
        prompt = validate_input_prompt(_text(args.input_prompt))
        return item_headline(prompt, args.key or "item"), prompt
    if not title:
        raise CliError("blast bb add needs a TITLE or --input-prompt")
    try:
        title = validate_title(title, "the item title")
        goal = validate_goal(_text(args.goal))
        constraints = validate_constraints(args.constraint)
    except ValueError as e:
        if args.new:
            raise CliError(str(e))
        raise ItemRejected(str(e))
    return title, legacy_item_prompt(title, goal, constraints)


def _add_item_dict(args, eng: BlastEngine, key: str, prompt: str, *, after: List[str],
                   under: Optional[str], tid: Optional[str] = None) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "key": key, "input_prompt": prompt, "refs": _refs(eng, args.ref),
        "role": args.role, "after": after, "under": under,
    }
    for name in ("input_form", "output_form"):
        raw = getattr(args, name)
        if raw is not None:
            flag = "--" + name.replace("_", "-")
            data = _json_arg(raw, flag)
            if not isinstance(data, dict):
                raise CliError(f"{flag} must be a JSON object")
            item[name] = data
    form = _form_arg(args, command=None)
    if form:
        fields = _new_item_fields(eng, item, form, tid)
        _parse_booleans(args, form, fields)
        if "fields" in form and args.field:
            # --field overrides belong to the custom schema's prefills, not beside the schema.
            names = {pair.partition("=")[0].strip() for pair in args.field}
            unknown = names - fields.keys()
            if unknown:
                raise CliError(f"--field: unknown custom field(s) {', '.join(sorted(unknown))}")
            overrides = {name: form.pop(name) for name in names}
            form = FormSpec.parse(None, None, form).with_values(overrides)
        item["form"] = form
    nxt = _add_next_arg(getattr(args, "next", None))
    if nxt is not None:
        item["next"] = nxt
    if getattr(args, "staged", False):
        item["staged"] = True
    return item


def cmd_add(args, eng):
    """A person adds an item; it runs through the gates like any other. Not gated by approve.
    With ``--new`` the words are the title of a new task that holds just this item;
    ``--running`` starts the new task with the item already on it."""
    if args.new:
        return _add_new(args, eng)
    for flag, given in (("--running", args.running), ("--no-worktree", args.worktree is False)):
        if given:
            raise CliError(f"{flag} goes with --new: it creates a new task for this item")
    tid, words = _item_target(args, eng, args.words, need=0 if args.input_prompt is not None else 1, split=False)
    title, prompt = _add_prompt(args, words)
    t = eng.get_blackboard_state()["tasks"][tid]
    key = args.key or _derive_key(title, items_of(t["entries"]))
    item = _add_item_dict(args, eng, key, prompt, after=_split_ids(args.after), under=_entry_id(tid, args.under), tid=tid)
    roles = _roles(eng, tid)
    _check_available([item], roles, eng, tid)
    added = eng.add_items(tid, [item], roles=roles, author=_author(args, "human"))
    if not added:
        _emit(args, {"id": None, "task": tid, "added": []},
              [f"no change: item {key} is already on {_label(t)}", f"next: {_item_hint(t, key)}"])
        return
    rec = next(e for e in reversed(eng.get_blackboard_state()["tasks"][tid]["entries"]) if e.get("key") == key)
    _wrote_item(args, eng, tid, rec["id"], lambda t: _item_hint(t, key), [f"added item {key}"])


def _add_new(args, eng: BlastEngine) -> None:
    """``blast bb add --new TITLE --role R [--running]``: a new task with one item."""
    title, prompt = _add_prompt(args, args.words or [])
    if args.after or args.under:
        raise CliError("--after and --under name things of the same task; a new task has none yet")
    author = _author(args, "human")
    roles = _roles(eng)
    key = args.key or _derive_key(title, {})
    item = _add_item_dict(args, eng, key, prompt, after=[], under=None)
    _check_available([item], roles, eng)
    _check_worktree_arg(args, eng)
    try:
        eid = eng.declare_task(None, title=title, author=author, run="running" if args.running else None,
                               worktree=args.worktree, via=_via(args, author), items=[item], roles=roles)
    except ItemRejected:
        raise
    except (TaskExistsError, ValueError) as e:
        raise CliError(str(e))
    tid = re.split(r"[.#]", eid, maxsplit=1)[0]
    args.task = tid
    extra = [f"task {tid}: {title}", f"added item {key}"]
    if args.running:
        extra.append("started: the scheduler runs it")
    rec = next(e for e in reversed(eng.get_blackboard_state()["tasks"][tid]["entries"]) if e.get("key") == key)
    _wrote_item(args, eng, tid, rec["id"], lambda t: _item_hint(t, key), extra)


def cmd_drop(args, eng):
    tid, keys = _item_target(args, eng, args.words, need=1)
    summary = _text(args.summary) or ""
    if not summary.strip():
        raise CliError("blast bb drop needs --summary: why the items go")
    before = eng.get_blackboard_state()["tasks"][tid]
    running = running_keys(before["entries"])
    eid = eng.drop_items(tid, keys, _summary(summary, args.point), author=_author(args, "human"))
    if eid is None:
        _emit(args, {"id": None, "task": tid}, [f"no change: {', '.join(keys)} already dropped",
                                                f"next: {_task_hint(before)}"])
        return
    rec = next(e for e in eng.get_blackboard_state()["tasks"][tid]["entries"] if e.get("id") == eid)
    stopped = [k for k in rec.get("keys") or [] if k in running]
    extra = [f"dropped: {', '.join(rec.get('keys') or [])}"]
    if stopped:
        extra.append(f"the scheduler stops the run of {', '.join(stopped)} on its next scan")
    _wrote_item(args, eng, tid, eid, _task_hint, extra)


def cmd_retry(args, eng):
    tid, words = _item_target(args, eng, args.words, need=1, most=1)
    key = words[0]
    note = _text(args.note) if args.note is not None else None
    if args.note is not None and not (note or "").strip():
        raise CliError("--note is empty: give the note for the next attempt, or leave --note out")
    human = _agent_run() is None and not os.getenv("BLAST_AUTHOR") and not os.getenv("BLAST_TURN")
    eid = eng.retry_item(tid, key, author=_author(args, "human"), prompt=note, pins=args.pin or [], human=human)
    extra = [f"{key}: block cleared, attempt count restarts"]
    if note:
        extra.append("the note is appended to the first prompt of its next attempt")
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key), extra)


def cmd_checkpoint(args, eng):
    tid = _resolve_task(eng, args.task)
    eid = eng.checkpoint_task(tid, summary=_summary(_text(args.summary), args.point),
                               author=_author(args), refs=_refs(eng, args.ref))
    _wrote(args, eng, tid, eid)


def _links(args) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """(add, remove) link specs from --blocks/--relates and --unlink TYPE=TASK."""
    add = [{"type": t, "task": v} for t, vals in (("blocks", args.blocks), ("relates", args.relates)) for v in vals or []]
    remove = []
    for spec in args.unlink or []:
        typ, eq, other = spec.partition("=")
        if not eq or not other:
            raise CliError(f"--unlink takes TYPE=TASK (e.g. blocks=t5), got {spec!r}")
        remove.append({"type": typ.strip(), "task": other.strip()})
    return add, remove


def cmd_link(args, eng):
    """blast bb link: typed links from a task to others (TASK_UPDATED links). Only blocks holds a task back."""
    tid = _resolve_task(eng, args.task)
    author = _author(args, "human")
    add, remove = _links(args)
    if os.environ.get("BLAST_ITEM") and any(ln["type"] == "blocks" for ln in add + remove):
        raise CliError(f"blocks links are for people: an item run ($BLAST_ITEM={os.environ['BLAST_ITEM']}) "
                       f"cannot hold a task back or release it (--relates is allowed)", code=3)
    if args.reason is not None and not (add or remove):
        raise CliError("--reason goes with a link to add or remove (--blocks, --relates, --unlink)")
    tasks = eng.get_blackboard_state()["tasks"]
    try:
        for ln in add + remove:
            ln["task"] = eng.find_task(ln["task"])
    except LookupError as e:
        raise CliError(str(e))
    if not (add or remove):
        mine = tasks[tid].get("links") or []
        back = [{"type": x["type"], "task": k} for k, t in tasks.items() for x in t.get("links") or []
                if x["task"] == tid]
        lines = [f"{tid} {x['type']} {x['task']}" for x in mine] + [f"{x['task']} {x['type']} {tid}" for x in back]
        _emit(args, {"task": tid, "links": mine, "linked_from": back}, lines or [f"{tid}: no links"])
        return
    try:
        eid = eng.link_task(tid, add=add, remove=remove, summary=_text(args.reason) or "", author=author)
    except ValueError as e:
        raise CliError(str(e))
    if eid is None:
        why = "no such link" if remove and not add else f"{tid} already has these links"
        _emit(args, {"id": None, "task": tid}, [f"no change: {why}"])
        return
    _wrote(args, eng, tid, eid)


def cmd_merged(args, eng):
    """Record where the task's branch was merged, so its diff stays reviewable after the worktree is gone."""
    from ..harness.gitstate import merge_record
    tid = _resolve_task(eng, args.task)
    roots = list(eng.project.roots) if eng.project is not None else []
    try:
        rec = merge_record(roots, tid, args.commit)
    except ValueError as e:
        raise CliError(str(e))
    eid = eng.record_merge(tid, rec["commit"], base=rec["base"] or "", branch=rec["branch"] or "",
                           from_sha=rec["from"] or "", author=args.author or "human")
    if eid is None:
        raise CliError(f"task {tid} already has a merge recorded")
    _wrote(args, eng, tid, eid, [f"merge {rec['commit'][:10]} (from {(rec['from'] or '-')[:10]}) "
                                 f"of {rec['branch']} into {rec['base']}"], payload={"merge": rec})


def cmd_commit(args, eng):
    """Commit uncommitted changes in a task's checkout (its worktree if --worktree, else project root)."""
    from ..harness.gitstate import commit_task
    if in_comment_turn():
        raise CliError("blast bb commit is not allowed in a comment turn", code=3)
    tid = _resolve_task(eng, args.task)
    t = eng.get_blackboard_state()["tasks"][tid]
    roots = list(eng.project.roots) if eng.project is not None else []
    msg = (_text(args.message) or "").strip() or f"{tid}: {t.get('title') or 'changes'}"
    try:
        rec = commit_task(roots, tid, bool(t.get("worktree")), msg, home=eng.root)
    except ValueError as e:
        raise CliError(str(e), code=3)
    if args.json:
        _print_json({"task": tid, **rec})
    else:
        print(f"committed {rec['commit'][:10]} on {rec['branch']}: {rec['message']}")


def cmd_merge(args, eng):
    """Commit (if dirty) and merge a worktree task's branch into the main checkout, recording the merge."""
    from ..harness.gitstate import merge_task
    if in_comment_turn():
        raise CliError("blast bb merge is not allowed in a comment turn", code=3)
    tid = _resolve_task(eng, args.task)
    t = eng.get_blackboard_state()["tasks"][tid]
    roots = list(eng.project.roots) if eng.project is not None else []
    msg = (_text(args.message) or "").strip() or f"{tid}: {t.get('title') or 'changes'}"
    try:
        rec = merge_task(roots, tid, bool(t.get("worktree")),
                         commit_message=msg, remove_worktree=not args.keep_worktree, home=eng.root)
    except ValueError as e:
        raise CliError(str(e), code=3)
    eid = eng.record_merge(tid, rec["commit"], base=rec["base"] or "", branch=rec["branch"] or "",
                           from_sha=rec["from"] or "", author=args.author or _author(args, "human"))
    lines = [f"merged {rec['branch']} into {rec['base']} ({rec['commit'][:10]})"]
    if rec.get("worktree_removed"):
        lines.append("removed worktree")
    if args.json:
        _print_json({"task": tid, "id": eid, **rec})
    else:
        for line in lines:
            print(line)
