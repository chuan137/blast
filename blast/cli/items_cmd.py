"""blast CLI: items_cmd commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ..core import (
    BlastEngine,
    TaskClosedError,
    TaskExistsError,
)
from ..agents.runs import running_keys
from ..core.common import (
    validate_constraints, validate_goal, validate_title,
)
from ..core.items import (
    in_comment_turn,
    HUMAN_ROLE,
    ItemRejected,
    approval_values,
    items_of,
)


from .common import CliError, _author, _derive_key, _label, _refs, _resolve_task, _split_ids, _summary, _tags, _text, _via
from .report import _add_next_arg, _check_available, _check_worktree_arg, _form_arg, _new_item_fields, _parse_booleans
from .views import _emit, _item_hint, _on_person, _roles, _task_hint, _waits_for, _wrote, _wrote_item


# -- a person steers an item task: add, approve, reject, reply, drop, retry, hold, release ----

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


def cmd_reply(args, eng):
    """Reply to an item (HUMAN_REPLY). On an item that waits for a person (a
    ``human`` item) it discusses (``open``: the agent answers with a comment, nothing changes);
    otherwise it clears a block, follows up or adds to the brief. ``--answer`` writes a plain
    reply (not ``open``) that closes a ``human`` item."""
    tid, words = _item_target(args, eng, args.words, need=0, most=1)
    summary = _summary(_text(args.summary), args.point)
    key = _person_key(eng, tid, words[0] if words else None, "reply")
    author = _author(args, "human")
    eid = eng.reply_task(tid, summary, author=author, refs=_refs(eng, args.ref), item=key,
                         fresh=args.fresh, roles=eng.fleet().role_traits(), via=_via(args, author),
                         open=False if getattr(args, "answer", False) else None,
                         mode=getattr(args, "mode", None))
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key))


def cmd_msg(args, eng):
    """``blast bb msg TASK TEXT``: a person's message to the task's planner (HUMAN_REPLY on the
    planner item, made on the first message); it wakes the planner whatever the task's ``auto``."""
    tid = _resolve_task(eng, args.task)
    author = _author(args, "human")
    text = _text(args.text)
    summary = _summary(text, args.point, what="message")
    try:
        eid = eng.message_planner(tid, summary, author=author, fresh=args.fresh, refs=_refs(eng, args.ref),
                                  via=_via(args, author))
    except (ItemRejected, TaskClosedError, ValueError) as e:
        raise CliError(str(e))
    _wrote(args, eng, tid, eid, [])


def _person_report(args, eng, form: Optional[Dict[str, Any]], note: Optional[str], cmd: str,
                   *, declined: bool = False) -> None:
    """A person closes a ``human`` item: a REPORT of it (docs/design/work-item-forms.md §3.4), with
    ``form`` filled in (or ``declined=True`` to decline all questions). There are no APPROVE / RESOLVE records."""
    tid, words = _item_target(args, eng, args.words, need=0, most=1)
    key = _person_key(eng, tid, words[0] if words else None, cmd)
    it = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    if it is None or it.role != HUMAN_ROLE:
        raise CliError(f"item {key!r} is no question for a person: only a {HUMAN_ROLE!r} item is closed this way")
    if form is not None and not declined:  # approve: the item's yes/no choice field
        form = approval_values(it, eng.fleet().templates())
    author = _author(args, "human")
    default_summary = "Declined" if declined else ("approved" if cmd == "approve" else "resolved")
    eid = eng.report_item(tid, key, _summary(note or default_summary, what="--note"),
                          roles=_roles(eng), author=author, form=None if declined else form, declined=declined)
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key))


def cmd_approve(args, eng):
    """Sugar: a person answers ``yes`` on an approval card (a REPORT of the human item)."""
    _person_report(args, eng, {}, None, "approve")


def cmd_settle(args, eng):
    """Sugar: a person closes a ``human`` item with a note or --decline (a REPORT of it)."""
    _person_report(args, eng, None, _text(args.note) if getattr(args, "note", None) else None, "settle",
                   declined=bool(getattr(args, "decline", False)))


def cmd_reject(args, eng):
    tid, words = _item_target(args, eng, args.words, need=0, most=1)
    reason = _text(args.reason) or ""
    if not reason.strip():
        raise CliError("blast bb reject needs --reason: why the item is refused")
    key = _person_key(eng, tid, words[0] if words else None, "reject")
    author = _author(args, "human")
    eid = eng.reply_task(tid, _summary(reason, what="--reason"), author=author, refs=_refs(eng, args.ref),
                         item=key, reject=True,
                         via=_via(args, author))
    _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key))


def _entry_id(tid: str, ref: Optional[str]) -> Optional[str]:
    """``--under``: a message id as written (t14.6) or without the task (6)."""
    if not ref:
        return None
    ref = ref.strip()
    return ref if "." in ref else f"{tid}.{ref}"


def _add_item_dict(args, eng: BlastEngine, key: str, title: str, *, after: List[str],
                   under: Optional[str]) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "key": key, "title": title, "goal": _text(getattr(args, "goal", None)) or "",
        "constraints": list(getattr(args, "constraint", None) or []), "refs": _refs(eng, getattr(args, "ref", None)),
        "role": args.role, "after": after, "group": args.group, "under": under,
    }
    if getattr(args, "parent", None):
        item["parent"] = args.parent
    if getattr(args, "template", None):
        item["template"] = args.template
    form = _form_arg(args, command=None)
    if form:
        _parse_booleans(args, form, _new_item_fields(eng, item, form))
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
    ``--running`` (alias ``--auto``) starts the new task with the item already on it."""
    if args.new:
        return _add_new(args, eng)
    for flag, value in (("--auto", args.auto), ("--running", args.running), ("--task-goal", args.task_goal), ("--max-cost", args.max_cost),
                        ("--worktree", args.worktree is True)):
        if value:
            raise CliError(f"{flag} goes with --new: it creates a new task for this item")
    tid, words = _item_target(args, eng, args.words, need=1, split=False)
    title = " ".join(words).strip()
    if not title:
        raise CliError("blast bb add needs a TITLE: one line for people (the rest goes in --goal and --constraint)")
    t = eng.get_blackboard_state()["tasks"][tid]
    key = args.key or _derive_key(title, items_of(t["entries"]))
    item = _add_item_dict(args, eng, key, title, after=_split_ids(args.after), under=_entry_id(tid, args.under))
    roles = _roles(eng)
    _check_available([item], roles, eng)
    added = eng.add_items(tid, [item], roles=roles, author=_author(args, "human"))
    if not added:
        _emit(args, {"id": None, "task": tid, "added": []},
              [f"no change: item {key} is already on {_label(t)}", f"next: {_item_hint(t, key)}"])
        return
    rec = next(e for e in reversed(eng.get_blackboard_state()["tasks"][tid]["entries"]) if e.get("key") == key)
    _wrote_item(args, eng, tid, rec["id"], lambda t: _item_hint(t, key), [f"added item {key}"])


def _add_new(args, eng: BlastEngine) -> None:
    """``blast bb add --new TITLE --role R [--running]``: a new task with one item."""
    title = " ".join(args.words or []).strip()
    if not title:
        raise CliError("blast bb add --new needs a TITLE: one line for people")
    if args.after or args.under:
        raise CliError("--after and --under name things of the same task; a new task has none yet")
    author = _author(args, "human")
    roles = _roles(eng)
    key = args.key or _derive_key(title, {})
    item = _add_item_dict(args, eng, key, title, after=[], under=None)
    _check_available([item], roles, eng)
    _check_worktree_arg(args, eng)
    try:
        validate_title(item["title"], "the item title")
        validate_goal(item.get("goal", ""))
        validate_constraints(item.get("constraints"))
        eid = eng.declare_task(None, title=title, goal=_text(args.task_goal) or "", author=author,
                               tags=_tags(args.tag), run="running" if (args.auto or args.running) else None,
                               max_cost_usd=args.max_cost, approve=args.approve, worktree=args.worktree,
                               via=_via(args, author), tier=args.tier)
    except (TaskExistsError, ValueError) as e:
        raise CliError(str(e))
    tid = re.split(r"[.#]", eid, maxsplit=1)[0]
    args.task = tid
    eng.add_items(tid, [item], roles=roles, author=author)
    extra = [f"task {tid}: {title}", f"added item {key}"]
    if args.auto or args.running:
        extra.append("started: the scheduler runs it")
    rec = next(e for e in reversed(eng.get_blackboard_state()["tasks"][tid]["entries"]) if e.get("key") == key)
    _wrote_item(args, eng, tid, rec["id"], lambda t: _item_hint(t, key), extra)


def cmd_drop(args, eng):
    tid, keys = _item_target(args, eng, args.words, need=1)
    reason = _text(args.reason) or ""
    if not reason.strip():
        raise CliError("blast bb drop needs --summary: why the items go")
    before = eng.get_blackboard_state()["tasks"][tid]
    running = running_keys(before["entries"])
    eid = eng.drop_items(tid, keys, _summary(reason, args.point, what="--reason"), author=_author(args, "human"))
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
    note = _text(args.prompt) if args.prompt is not None else None
    if args.prompt is not None and not (note or "").strip():
        raise CliError("--prompt is empty: give the note for the next attempt, or leave --prompt out")
    eid = eng.retry_item(tid, key, author=_author(args, "human"), prompt=note)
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
    """(add, remove) link specs from --blocks/--part-of/--relates and --unlink TYPE=TASK."""
    add = [{"type": t, "task": v} for t, vals in (("blocks", args.blocks), ("part-of", args.part_of),
                                                  ("relates", args.relates)) for v in vals or []]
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
        _emit(args, {"id": None, "task": tid}, [f"no change: {tid} already has these links"])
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
        rec = commit_task(roots, tid, bool(t.get("worktree")), msg)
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
                         commit_message=msg, remove_worktree=not args.keep_worktree)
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
