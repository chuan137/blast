"""First prompts of work-item runs, built from what the scheduler hands the run (``item_work``).

An item run starts knowing what to do, without a "read it with ``blast bb show``" turn:

    worker    the item's title, goal, constraints and refs, the task's goal and constraints, and what
              the items it waits for left: summary, diff ref and stats, form fields, handoff
              (``step_output_lines``)
    director  why it was started (the item's ``why``: the kind and the blocked items with
              their reasons), every item of the task with its state and one-line result, the
              spend against the budget, and what its REPORT must contain for this kind

``item_work`` builds what the scheduler hands an item run; ``blast bb show`` renders the same
view. Templates: blast/prompts/step_task.md (workers) and blast/prompts/planner/plan_task.md.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from ..core import headline
from ..core.blackboard import _reply_refs
from ..core.common import REPORT_SUMMARY_MAX_CHARS, summary_points, summary_title, xml_section
from ..core.forms import ARTIFACT_REF_RE, ROLE, apply_form_defaults, locked_inputs, type_label
from ..core.items import (BLOCKED, DELEGATE, REPORT, observed_cursor, RETRY, YIELD, Item, folded, item_result, item_schema, item_state, items_of, open_reply,
                          run_cost, yield_return, handoff_return, is_planned_item)
from ..core.delegation import container_of
from ..core.runs import item_gits
from .runner import RunContext

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
ITEM_KIND = "item"  # ``work["kind"]`` of an item run (``harness.scheduler.item_work``)
COMMENT_KIND = "comment"  # ``work["kind"]`` of a comment turn on a question (a ``human`` item)


def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = (),
              form_defaults: Optional[Mapping[str, Any]] = None,
              templates: Optional[Mapping[str, Any]] = None,
              read_ref: Optional[Callable[[str], str]] = None, task_id: Optional[str] = None) -> Dict[str, Any]:
    """What an item run is given for its first prompt: the item, the task it is on, the REPORTs
    (summary and refs) of the items it waits for, every item of the task with its state and a
    one-line result, the spend against the task budget, and ``reply``: the person's reply the run
    answers (``_reply``), or None. The task is read as it was when the
    item was started; a director starts only when nothing else runs, so its states are current.
    ``running``: the running item keys, for the states (``blast bb show`` passes them).
    ``form_defaults`` fill the creator fields an item added before they were stored lacks.
    ``form_inputs`` / ``form_outputs``: the item's form in two halves, what is already set and locked and
    what the run fills, each a list of ``Field.to_dict()``.
    ``read_ref``: reads ``refs/<task>/<file>`` text (raises when it cannot); given, a woken director also
    gets ``materials`` (``decision_materials``): the decision's REPORTs in full, never a read outside ``task_id``."""
    entries = task.get("entries") or []
    reports = {r.get("item"): r for r in entries if r.get("action") == REPORT}
    blocks = {r.get("item"): r for r in entries if r.get("action") == BLOCKED}
    gits = step_gits(entries)

    def report(key: str) -> Dict[str, Any]:
        rep = reports.get(key) or {}
        res = item_result(task, key)
        git = gits.get(key)
        form = res["form"] or dict(rep.get("form") or {})  # not done yet (a delegate reads it): the report's own
        return {"item": key, "report": rep.get("id"), "summary": res["summary"] or rep.get("summary"),
                "refs": res["refs"] or list(rep.get("refs") or []), **({"git": git} if git else {}),
                **({"form": form} if form else {})}

    def line(key: str, state: str) -> Optional[str]:
        rec = reports.get(key) if state == "done" else blocks.get(key) if state == "blocked" else None
        return headline(rec.get("summary")) if rec else None

    running = set(running)
    woken = folded(task).get(item.key) or {}  # a director the harness woke: why (WAKE), over the ITEM's own
    wake = woken.get("wake") or item.why
    yielded = yield_return(task, item.key)  # {child: form} when the item resumes after a yield, else None
    last_start = observed_cursor(entries, item.key)  # t94 cursor: the last ok non-comment run, not any start
    changed = [r.get("item") for r in entries[last_start + 1:]
               if r.get("action") in (REPORT, BLOCKED) and r.get("item") and r.get("item") != item.key]
    note = retry_note(entries, item.key)
    handoff = handoff_return(task, item.key)
    served = (woken.get("delegated_for") or {}).get("item")
    upstream = _served_items(task, served, reports) if served else list(item.after)
    if served:  # t112: the reviewer sees the tests too: the tester's diff is not in the implementer's own
        upstream = list(dict.fromkeys(_before_delegates(task, upstream or [served]) + upstream))
    before = [{**report(v["item"]), "files": list((gits.get(v["item"]) or {}).get("files") or [])}
              for v in (woken.get("form_values") or {}).values()
              if isinstance(v, Mapping) and v.get("phase") == "before" and v.get("item")]  # t112: tester's report
    items = []
    for key, it in items_of(entries).items():
        state = item_state(task, key, running)
        git = gits.get(key) if state == "done" else None
        items.append({"key": key, "title": it.title, "role": it.role, "after": list(it.after),
                      "state": state, "result": line(key, state), **({"git": git} if git else {})})
    reply = _reply(task, item.key, reports)
    materials: List[Dict[str, Any]] = []
    if read_ref is not None and (wake or item.why or (reply or {}).get("pending")):
        wk = thaw(wake) or {}
        keys = [s_.get("key") for s_ in wk.get("stops") or []] + [b.get("key") for b in wk.get("blocked") or []] \
            + list(wk.get("dead_ends") or []) + [c.get("item") for c in wk.get("challenged") or []] \
            + [k for k in changed if k not in (wk.get("dead_ends") or [])]
        keys = [k for k in dict.fromkeys(keys) if isinstance(k, str) and k != item.key]
        materials = decision_materials(task, keys[-MATERIAL_ITEMS:], gits, read_ref, task_id or task.get("id"))
    return {"kind": "item", "entry": None, "item": item.key, "title": item.title, "goal": item.goal,
            "constraints": list(item.constraints), "refs": [dict(r) for r in item.refs],
            "role": item.role, "template": item.template, "final": bool(woken.get("final")) or item.final,
            **({"why": dict(wake)} if wake else {}),
            "after": [report(k) for k in upstream],
            "before": before,
            "handoff": handoff, "delegated": served,
            "task": {"title": task.get("title"), "goal": task.get("goal"),
                     "constraints": list(task.get("constraints") or []),
                     "refs": list(task.get("refs") or []), "summary": task.get("summary")},
            "items": items, "materials": materials, "changed": list(dict.fromkeys(changed)), "retry_note": note, "reply": reply,
            "spend": {"cost_usd": round(run_cost(list(entries)), 4), "max_cost_usd": task.get("max_cost_usd")},
            "total": task_total(gits),
            "yielded": yielded, **({"yield_info": _yield_info(task, item.key, yielded)} if yielded is not None else {}),
            "reported": item.key in reports, "form_inputs": _form_inputs(item, templates, form_defaults),
            "form_outputs": _form_outputs(item, templates), "next": item.next}


def _yield_info(task: Mapping[str, Any], key: str, yielded: Mapping[str, Any]) -> Dict[str, Any]:
    """What a yield's return says about itself (``yield_lines``): the YIELD's ``id``; ``children``,
    ``{child_key: {title, goal, choices}}`` of the returned children (``choices``: ``{field: options}``
    of its choice fields); ``omitted``, whether some item under ``key`` has no result in the return
    (a delegate of ``key`` is no sub-item it asked for; its ``delegated_for`` field is cleared once it
    settles, so it is told by its DELEGATE record)."""
    rec = next((r for r in reversed(list(task.get("entries") or []))
                if r.get("action") == YIELD and r.get("item") == key), None) or {}
    items = items_of(task.get("entries") or [])
    delegates = {r.get("item") for r in task.get("entries") or []
                 if r.get("action") == DELEGATE and r.get("delegated_for")}
    children: Dict[str, Any] = {}
    for k in yielded:
        it = items.get(k)
        if it is None:
            continue
        try:
            schema = item_schema(it) or ()
        except ValueError:
            schema = ()
        children[k] = {"title": it.title, "goal": it.goal,
                       "choices": {f.name: list(f.options) for f in schema if f.options}}
    omitted = any(it.parent == key and k not in yielded and k not in delegates for k, it in items.items())
    return {"id": rec.get("id"), "children": children, "omitted": omitted}


def _before_delegates(task: Mapping[str, Any], keys: Iterable[str]) -> List[str]:
    """The delegates (``phase: before``, the tester) that settled for the items ``keys``, which have reported."""
    items, reported = folded(task), {r.get("item") for r in task.get("entries") or [] if r.get("action") == REPORT}
    out: List[str] = []
    for k in keys:
        for v in ((items.get(k) or {}).get("form_values") or {}).values():
            if (isinstance(v, Mapping) and v.get("phase") == "before" and v.get("item") in reported
                    and v["item"] not in out):
                out.append(v["item"])
    return out


def _served_items(task: Mapping[str, Any], served: str, reports: Mapping[str, Any]) -> List[str]:
    """What a delegate of item ``served`` reads, in order: every reported planned step of its
    container, else ``served`` and everything it waits for through ``after``."""
    items = folded(task)
    scope = container_of(items, served)
    if scope:
        return [k for k, it in items.items()
                if it.get("parent") == scope and k in reports and is_planned_item(items, it)]
    seen: Dict[str, None] = {}

    def visit(key: str) -> None:
        if key not in seen and key in items:
            for a in items[key].get("after") or ():
                visit(a)
            seen[key] = None

    visit(served)
    return [k for k in seen if k in reports]


def step_gits(entries: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Each item's cumulative git summary (``core.runs.item_gits``), cut to what a prompt shows:
    ``files`` (paths), ``added``, ``deleted`` and ``diff_ref`` (absent when the item changed nothing)."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, g in item_gits(list(entries)).items():
        files = [f.get("path") if isinstance(f, dict) else f for f in g.get("files") or []]
        out[key] = {"files": [f for f in files if isinstance(f, str)], "added": int(g.get("added") or 0),
                    "deleted": int(g.get("deleted") or 0), **({"diff_ref": g["diff_ref"]} if g.get("diff_ref") else {})}
    return out


def task_total(gits: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the task's steps changed, from their recorded summaries (no git): ``files`` (distinct
    paths, in step order), ``added`` and ``deleted`` (summed over the steps), ``steps`` (how many
    recorded a diff); None when no step changed a file."""
    files: List[str] = []
    added = deleted = steps = 0
    for g in gits.values():
        if not g.get("diff_ref") or not g.get("files"):
            continue
        steps += 1
        added, deleted = added + int(g.get("added") or 0), deleted + int(g.get("deleted") or 0)
        files += [f for f in g["files"] if f not in files]
    return {"files": files, "added": added, "deleted": deleted, "steps": steps} if files else None


def diff_line(git: Any) -> Optional[str]:
    """``diff: refs/<task>/<key>.diff (N files, +a/-b)``, or None when the step changed no file."""
    git = thaw(git) or {}
    n = len(git.get("files") or [])
    if not git.get("diff_ref") or not n:
        return None
    return f"diff: {git['diff_ref']} ({n} file{'' if n == 1 else 's'}, +{git.get('added') or 0}/-{git.get('deleted') or 0})"


def tests_line(form: Any) -> Optional[str]:
    """``<field>: refs/<task>/<key>.<artifact>.json (N passed, ...)`` when a text field of the step cites
    an artifact ref (``blast bb test run``), with the counts of its ``<field>_stats`` field when it has
    one; None otherwise. A legacy record cites ``tests: ...`` with ``test_stats``: same line as before."""
    form = thaw(form) or {}
    for name, value in form.items():
        m = ARTIFACT_REF_RE.search(_inline_text(value))
        if m:
            # the form has no schema here: ``<field>_stats``, else (legacy ``test_stats``) the one ``*_stats`` field
            alone = [k for k in form if k.endswith("_stats")]
            stats = _inline_text(form.get(f"{name}_stats") if f"{name}_stats" in form
                                 else form[alone[0]] if len(alone) == 1 else None)
            return f"{m.group(1)}: {m.group(2)}" + (f" ({stats})" if stats.strip() else "")
    return None


def _is_file(value: Any) -> bool:
    return isinstance(value, Mapping) and value.get("type") == "file" and isinstance(value.get("value"), str)


def _inline_text(value: Any) -> str:
    """A text field's value as the record holds it: the string, or a stored file's preview."""
    if _is_file(value):
        value = value.get("preview")
    return value if isinstance(value, str) else ""


def value_text(value: Any) -> str:
    """A form value for a prompt: a stored file is its refs/ path (with its size and preview when it
    has them), never its JSON."""
    if _is_file(value):
        if not value.get("preview"):
            return value["value"]
        return f"{value['value']} ({value.get('chars')} chars)\n{_indent(value['preview'], '  ')}"
    if isinstance(value, list) and any(_is_file(x) for x in value):
        return "\n".join(value_text(x) for x in value)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def step_output_lines(out: Any, indent: str = "    ") -> List[str]:
    """One step's output, the commit way (docs/design/step-outputs-and-diff.md, Agent context): the
    summary (the why), ``diff:`` (the change, recorded by the harness; omitted when it changed
    nothing), the form fields, then ``handoff:`` (attached files) and ``refs:`` (cited records) only
    when the REPORT has them. ``out``: an
    ``item_work`` ``after`` entry or a reply expansion (``summary``, ``git``, ``form``, ``refs``,
    ``report``). Used by ``after_lines``, ``expanded_lines`` and so ``blast bb show``."""
    out = thaw(out) or {}
    lines = [_indent(l, indent) for l in summary_lines(out.get("summary"))] or [indent + "(no summary)"]
    d = diff_line(out.get("git"))
    if d:
        lines.append(indent + d)
    t = tests_line(out.get("form"))
    if t:
        lines.append(indent + t)
    for name, value in (out.get("form") or {}).items():  # the latest snapshot of its form
        lines.append(_indent(f"{name}: {value_text(value)}", indent))
    refs = [r for r in out.get("refs") or [] if isinstance(r, Mapping) and r.get("value") != out.get("report")]
    files = [r for r in refs if r.get("type") == "file"]   # attached docs (refs/<task>/<file>)
    if files:
        lines.append(f"{indent}handoff: {', '.join(ref_text(r) for r in files)}")
    others = [r for r in refs if r.get("type") != "file"]  # board records, tasks, memories, PRs, ...
    if others:
        lines.append(f"{indent}refs: {', '.join(ref_text(r) for r in others)}")
    return lines


def summary_lines(summary: Any) -> List[str]:
    """A ``{"title", "points"}`` summary as lines: the title, then one ``- point`` per point ([] for none)."""
    summary = thaw(summary)
    title = summary_title(summary)
    return [title] + [f"- {p}" for p in summary_points(summary)] if title else []


def ref_text(ref: Any) -> str:
    """A typed ref for a prompt: its value, with its type unless it is a file, and its relation:
    ``refs/t1/t1.3-handoff.md``, ``t46 (task, follow-up)``."""
    ref = thaw(ref) or {}
    bits = [b for b in (None if ref.get("type") == "file" else ref.get("type"), ref.get("relation")) if b]
    return str(ref.get("value") or "") + (f" ({', '.join(bits)})" if bits else "")


def _form_inputs(item: Item, templates: Optional[Mapping[str, Any]] = None,
                 form_defaults: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The set, locked half of the item's form (``core.forms.locked_inputs``)."""
    try:
        schema = apply_form_defaults(item_schema(item, templates) or (), form_defaults)
    except ValueError:
        return []
    return locked_inputs(schema)


def _form_outputs(item: Item, templates: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """The fields this item's run fills; a locked one that already has a value is an input only."""
    try:
        schema = item_schema(item, templates) or ()
    except ValueError:
        return []
    given = {f["name"] for f in locked_inputs(schema)}
    return [f.to_dict() for f in schema if f.fill == "agent" and not (f.is_locked and f.name in given)
            and not (f.type == ROLE and isinstance(f.value, Mapping) and not f.value.get("role"))]


def _reply(task: Mapping[str, Any], key: str,
           reports: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """``core.items.open_reply`` with its tokens resolved: ``expanded`` holds, for each ``@KEY``
    and ``[[REF]]`` of the reply and the earlier replies (the text's tokens in order, then the records'
    other ``refs``), ``{"ref": "@KEY", "item", "report", "summary", "refs"}`` (the item's latest REPORT, its
    fields None when it has none) or ``{"ref": VALUE}`` for a typed ref of the record or a ``[[REF]]``."""
    got = open_reply(task, key)
    if got is None:
        return None
    items = items_of(task.get("entries") or [])
    refs: List[str] = []
    for r in ([x for e in got["earlier"] + [got] for x in _reply_refs(e.get("text") or "", items)]
              + [str(x.get("value")) for x in got["refs"] if isinstance(x, Mapping)]):
        if r not in refs:
            refs.append(r)
    expanded = []
    gits = step_gits(task.get("entries") or [])
    for r in refs:
        if r.startswith("@") and r[1:] in items:
            rep = reports.get(r[1:]) or {}
            git = gits.get(r[1:])
            expanded.append({"ref": r, "item": r[1:], "report": rep.get("id"), "summary": rep.get("summary"),
                             "refs": [x for x in rep.get("refs") or [] if x.get("value") != rep.get("id")],
                             **({"git": git} if git else {})})
        else:
            expanded.append({"ref": r})
    return {**got, "expanded": expanded}


def retry_note(entries: Iterable[Mapping[str, Any]], key: str) -> Optional[Dict[str, Any]]:
    """The note a person left on the latest RETRY of item ``key`` (``prompt``, with the RETRY's id
    and author), when no BLOCKED of the item came after it; None otherwise."""
    for rec in reversed(list(entries)):
        if rec.get("item") != key:
            continue
        if rec.get("action") == BLOCKED:
            return None
        if rec.get("action") == RETRY and not rec.get("comment"):  # a comment turn's RETRY is no note
            text = rec.get("prompt")
            if not isinstance(text, str) or not text.strip():
                return None
            return {"retry": rec.get("id"), "author": rec.get("author"), "prompt": text}
    return None


def retry_lines(note: Any) -> List[str]:
    """The section of a worker prompt with the note a person left on the item's retry."""
    note = thaw(note)
    if not note or not note.get("prompt"):
        return []
    who = f" ({note['author']}, RETRY {note['retry']})" if note.get("author") and note.get("retry") else ""
    return [f"Guidance from a person on this retry{who}: the item was blocked before and retried "
            "by a person, who adds:", _indent(note["prompt"])]


def read_prompt(*parts: str) -> str:
    p = PROMPTS.joinpath(*parts)
    if p.is_file():
        return p.read_text(encoding="utf-8").rstrip("\n")
    if len(parts) == 2 and parts[1] == "ROLE.md":
        from ..core.fleet import builtin_coding_fleet
        rdef = builtin_coding_fleet().roles.get(parts[0])
        if rdef is not None:
            return rdef.prompt.rstrip("\n")
    return p.read_text(encoding="utf-8").rstrip("\n")


def worker_system(ctx: RunContext, role: str, role_instructions: Optional[str] = None) -> str:
    """The system prompt of any worker role: identity, role instructions, worker protocol, board protocol."""
    ident = (f"You are {ctx.author}, the {role} for blast task {ctx.task}. You run headless: nobody answers "
             f"in this session, so a question goes to a person with `blast bb ask`.")
    spec = role_instructions if role_instructions is not None else read_prompt(role, "ROLE.md")
    return "\n\n".join([
        xml_section("identity", ident),
        xml_section("role_instructions", spec, role=role),
        xml_section("worker_protocol", read_prompt("WORKER.md")),
        xml_section("board_protocol", read_prompt("PROTOCOL.md")),
    ])


def is_item_run(ctx: RunContext) -> bool:
    """A run of a work item, as opposed to a turn of the turn loop on a task driven by hand."""
    return (ctx.work or {}).get("kind") == ITEM_KIND


def is_comment_turn(ctx: RunContext) -> bool:
    """A headless turn that answers a person's comment in an item's thread: ``ctx.item`` is the
    item that waits for a person, ``ctx.work`` is ``core.items.comment_work``: ``{"kind": "comment",
    "item", "root", "title", "question", "by", "under", "under_refs", "reply"}``."""
    return (ctx.work or {}).get("kind") == COMMENT_KIND


def comment_system(ctx: RunContext) -> str:
    """The system prompt of a comment turn, for any role. It never asks for a REPORT: the turn's
    final message is the comment and the board is not changed."""
    ident = (f"You are {ctx.author}, answering a person's comment in the thread of item {ctx.item} of blast "
             f"task {ctx.task}.")
    return "\n\n".join([
        xml_section("identity", ident),
        xml_section("comment_protocol", read_prompt("comment_turn.md")),
    ])


def comment_prompt(ctx: RunContext) -> str:
    """The first prompt of a comment turn: the new comment(s), oldest first. A resumed session
    already knows the item and its question; a fresh one (``not ctx.resume``) is told what the
    thread is about and how to read the rest from the board. ``work["root"]`` (``core.items.root_kind``)
    is ``question``: every item with a comment thread is a ``human`` item."""
    work = thaw(ctx.work or {})
    reply = work.get("reply") or {}
    key = work.get("item")
    blocks: List[str] = []
    if not ctx.resume:
        ctx_lines: List[str] = []
        if work.get("by"):
            ctx_lines.append(f"You are starting without the earlier conversation. The question thread is "
                             f"`{key}`, asked by item `{work['by']}`.")
        else:
            ctx_lines.append(f"You are starting a new session. The question thread is `{key}`: a person "
                             f"wrote this question; no item of the task asked it, and you have not worked on this task "
                             f"in this session. Read what you need from the board before you answer.")
        ctx_lines += ["", "The question:", _indent(work.get("question") or "(no text)")]
        if work.get("under"):
            ctx_lines += ["", f"The item hangs under board message `{work['under']}`: read it first with "
                          f"`blast bb ref {work['under']}`."]
            ctx_lines += [f"Attached to it: `{r['value']}`, read it with `blast bb ref {r['value']}`."
                          for r in work.get("under_refs") or () if isinstance(r, Mapping) and r.get("value")]
        blocks.append(xml_section("thread_context", ctx_lines, untrusted=True, item=key))
    inputs = [] if ctx.resume else form_input_lines(work.get("form_inputs"))
    if inputs:
        blocks.append(xml_section("form_inputs", inputs, untrusted=True))
    unanswered = list(reply.get("earlier") or []) + [reply]
    comment_lines: List[str] = ["New comment:" if len(unanswered) == 1 else "New comments, oldest first:"]
    for c in unanswered:
        comment_lines += ["", f"{c.get('author') or 'a person'} ({c.get('reply')}):", _indent(c.get("text") or "(empty)")]
    refs = expanded_lines(reply.get("expanded"))
    if refs:
        comment_lines += [""] + refs
    blocks.append(xml_section("new_comments", comment_lines, untrusted=True))
    if not ctx.resume:
        blocks.append(xml_section("read_hints",
                                  "Run `blast bb show` to read this item, and `blast bb ref <RECORD_ID>` for any board "
                                  "record (an id such as `t12.3`) or attached file (`refs/<TASK_ID>/...`), if you need more than this."))
    blocks.append(xml_section("turn_action", "Reply once, then stop. Your final message is posted as your comment."))
    return "\n\n".join(blocks)


def thaw(value: Any) -> Any:
    """``RunAssignment`` freezes ``work`` (mapping proxies, tuples); plain dicts and lists back."""
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    return value


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line if line else line for line in str(text).splitlines())


def task_lines(task_id: str, task: Mapping[str, Any]) -> List[str]:
    out = [f"Task {task_id}: {task.get('title') or task_id}"]
    out += declaration_lines(task.get("goal"), task.get("constraints"), task.get("refs"))
    said = summary_lines(task.get("summary"))
    if said:
        out += ["", "What the task's declaration says so far:"] + [_indent(l) for l in said]
    return out


def declaration_lines(goal: Any, constraints: Any, refs: Any) -> List[str]:
    """The declaration a task and an item share (docs/design/work-item-forms.md §4), after the title:
    ``Goal:``, ``Constraints:`` and ``Refs:``, each only when set."""
    out: List[str] = []
    if str(goal or "").strip():
        out += ["Goal:", _indent(str(goal).strip())]
    cons = [c for c in thaw(constraints) or [] if str(c).strip()]
    if cons:
        out.append("Constraints:")
        out += [f"- {c}" for c in cons]
    refs = [r for r in thaw(refs) or [] if isinstance(r, Mapping)]
    if refs:
        out.append("Refs (`blast bb ref <value>` reads a record, task or file):")
        out += [f"- {ref_text(r)}" for r in refs]
    return out


def after_lines(after: Any) -> List[str]:
    after = thaw(after) or []
    if not after:
        return ["It waits for no other item."]
    out = ["What the items it waits for reported: the summary, the diff it made (`blast bb ref <diff>` to read it), "
           "its form, and any handoff (`blast bb ref <id>` for the record):"]
    for a in after:
        out.append(f"- `{a.get('item')}` ({'REPORT ' + a['report'] if a.get('report') else 'no REPORT'}):")
        out += step_output_lines(a)
    return out


# The summary of an agent's REPORT, shown first among the fields of its form.
SUMMARY_LINE = (f"- `summary` (text, required, at most {REPORT_SUMMARY_MAX_CHARS} chars): line 1 the title, "
                "each further line one point.")


def doc_example(form: Any) -> List[str]:
    """The ``blast bb report --form -`` command for ``form``: a ``<summary>`` section, then one section per
    required field (a choice shows its options as ``a|b``, a boolean ``true|false``). Delegated (role)
    fields are the harness's."""
    out = ["blast bb report --form - <<'EOF'", "<summary>", "<TITLE>", "- <POINT>", "</summary>"]
    for f in thaw(form) or []:
        if not f.get("required") or f.get("type") == ROLE:
            continue
        options = f.get("options") or (("true", "false") if f.get("type") == "boolean" else ())
        out += [f"<{f['name']}>", "|".join(options) if options else "...", f"</{f['name']}>"]
    return out + ["EOF"]


def form_output_lines(form: Any, nxt: Any, document: bool = True) -> List[str]:
    """The fields this run fills and how its ``next`` is set (docs/design/work-item-forms.md §3.1, §4).
    ``document``: the run reports with ``--form -``; a director (False) passes its fields as arguments."""
    form, out = thaw(form) or [], []
    delegated: List[Any] = []
    fields: List[Any] = []
    if form:
        delegated = [f for f in form if f.get("type") == ROLE]
        fields = [f for f in form if f.get("type") != ROLE]
        if document:
            out += ["Form outputs (one document on stdin of `blast bb report --form -`):", SUMMARY_LINE]
        elif fields:
            out.append("Form outputs (`--field NAME=VALUE` on `blast bb report`):")
        for f in fields:
            bits = [type_label(f.get("type", "text")), "required" if f.get("required") else "optional"]
            if f.get("options"):
                bits.append("one of " + "/".join(f["options"]))
            if f.get("matches"):
                bits.append(f"matches `{f['matches']}`")
            want = f.get("equals")
            if want is not None:
                bits.append(f"must be {want if isinstance(want, str) else json.dumps(want)}")
            out.append(f"- `{f['name']}` ({', '.join(bits)}){': ' + f['label'] if f.get('label') else ''}")
        for f in delegated:
            role = (f.get("value") or {}).get("role") or f.get("role")
            out.append(f"The harness delegates `{f['name']}` to {role} after you report: never pass it.")
        if document:
            out += ["Write one `<NAME>` ... `</NAME>` section per field, each tag alone on its line; the text between "
                    "is taken as it is, and an optional field may be left out:", "```bash", *doc_example(fields), "```"]
    if nxt not in (None, "", {}):
        out.append(f"The creator prefilled next = {json.dumps(thaw(nxt), ensure_ascii=False)}: it applies when "
                   f"you report; you do not choose it.")
    return out


def end_turn(reported: Any) -> str:
    """The one sentence that closes a resumed worker's continuation turn; a superseding REPORT is
    mentioned only when the item already filed one."""
    return ("Finish with `blast bb report`" + (" (a new REPORT supersedes your earlier one)" if reported else "")
            + ", `blast bb yield` for more sub-items, `blast bb ask` for a person, or `blast bb report --blocked`.")


def expanded_lines(expanded: Any) -> List[str]:
    """What the reply's tokens point at: an item's latest REPORT and handoff, a ref to read. A
    ``[[ref]]`` that is not a ref (it has spaces) stays plain text in the reply: no line."""
    out = []
    for e in thaw(expanded) or []:
        ref = str(e.get("ref") or "")
        if e.get("item"):
            if not e.get("report"):
                out.append(f"- `{ref}`: item `{e['item']}` has no REPORT yet.")
                continue
            out.append(f"- `{ref}`: the latest REPORT of `{e['item']}` ({e['report']}):")
            out += step_output_lines(e)
        elif ref and not any(c.isspace() for c in ref):
            out.append(f"- `{ref}`: read it with `blast bb ref {ref}`.")
    return ["What the reply points at:"] + out if out else []


def reply_lines(reply: Any, resumed: bool) -> List[str]:
    """A person's reply on the item, for the run that answers it (``item_work``'s ``reply``):
    replies written before it since the item's last run, the reply, what its tokens point at.
    Resumed, the session knows the item and its question: only the reply. Fresh, a section of the worker prompt, with the question the reply answers."""
    reply = thaw(reply)
    if not reply or not reply.get("text"):
        return []
    who = f" ({reply['author']})" if reply.get("author") else ""
    out: List[str] = []
    earlier = reply.get("earlier") or []
    if earlier:
        out.append("Earlier replies on this item" + (" since its last run:" if reply.get("ran") else ":"))
        for e in earlier:
            by = f" ({e['author']})" if e.get("author") else ""
            out.append(f"- {e.get('reply')}{by}:")
            out.append(_indent(e.get("text") or "", "    "))
        out.append("")
    comments = [] if resumed else reply.get("comments") or []  # a resumed session took part in them
    if resumed:
        out.append(f"A person resolved your question{who}; the resolution is the answer:" if reply.get("resolve")
                   else f"A person answered your question{who}:" if reply.get("ask")
                   else f"A person replied on this item{who}:")
    elif reply.get("ask"):
        out.append(f"You asked a person: {reply.get('question') or '(question not recorded)'}")
        if comments:
            out += ["", "The discussion that followed, oldest first:"]
            for c in comments:
                out.append(f"- {c.get('author') or ('the agent' if c.get('agent') else 'a person')}:")
                out.append(_indent(c.get("text") or "", "    "))
            out.append("")
        out.append(f"The resolution{who}:" if reply.get("resolve") else f"The answer{who}:")
    elif reply.get("ran"):
        out.append(f"A person replied on this item after its earlier runs{who} (this is a new session):")
    else:
        out.append(f"A person added to the item's brief{who}:")
    out += ["", str(reply["text"])]
    points = expanded_lines(reply.get("expanded"))
    if points:
        out += [""] + points
    if not resumed:
        out += ["", "Take this into account in the item's work."]
    return out


def yield_lines(yielded: Mapping[str, Any], resumed: bool,
                info: Optional[Mapping[str, Any]] = None) -> List[str]:
    """The return of a ``yield`` (``core.items.yield_return``), for the item that yielded: by child key,
    each result ``{summary, refs, form}`` under the child's title (``info``: ``_yield_info``). Resumed,
    the session knows what it asked for; fresh, it is told it yielded earlier and each child also
    carries its goal and its choice fields' options."""
    yielded, info = thaw(yielded) or {}, thaw(info) or {}
    children = info.get("children") or {}
    shown: Dict[str, Any] = {}
    for key, result in yielded.items():
        child = children.get(key) or {}
        head = {"title": child["title"]} if child.get("title") else {}
        if not resumed:
            head.update({k: child[k] for k in ("goal", "choices") if child.get(k)})
        shown[key] = {**head, **result}
    yid = f" ({info['id']})" if info.get("id") else ""
    out = [f"Your yield{yid} is done. Results by child key:" if resumed else
           f"Earlier in this item, in a session you do not have, you yielded sub-items{yid}. They are done. "
           "Results by child key:", "",
           json.dumps(shown, indent=2, ensure_ascii=False) if shown else "(none: no sub-item returned a result)"]
    if info.get("omitted"):
        out += ["", "Not listed: intermediate steps of a sub-item's chain, and sub-items dropped other than by a person."]
    if any(isinstance(v, Mapping) and v.get("declined") for v in yielded.values()):
        out += ["", "Items marked \"declined\": true were explicitly declined by the person — do NOT re-ask those questions. "
                "Proceed using your best judgment and recommended defaults (honoring any note in summary), or report/park clearly if you cannot continue."]
    if any(isinstance(v, Mapping) and v.get("blocked") for v in yielded.values()):
        out += ["", "Items marked \"blocked\": true could not be completed (reason = why): do that work yourself within "
                "your role, or report `--blocked`."]
    if any(isinstance(v, Mapping) and v.get("dropped") for v in yielded.values()):
        out += ["", "Items marked \"dropped\": true were dropped by the person (summary = their reason): they do not want that "
                "decision made or that work done now. Do NOT proceed with it, re-ask it or use the recommended default: "
                "report that you stopped, and wait for the person's next message."]
    if not resumed:
        out += ["", "Take this into account in the item's work."]
    return out


def form_input_lines(inputs: Any) -> List[str]:
    """The set, locked form fields: ``- name: value — label``; [] when there is none."""
    inputs = thaw(inputs) or []
    if not inputs:
        return []
    out = ["Form inputs (locked):"]
    for f in inputs:
        v = f.get("value")
        if isinstance(v, list) and not any(_is_file(x) for x in v):
            text = ", ".join(str(x) for x in v)
        else:
            text = value_text(v)  # a stored file: its path, size and preview
        first, sep, rest = text.partition("\n")
        label = f" — {f['label']}" if f.get("label") else ""
        if sep:  # a multi-line value goes under its name and label, indented
            out.append(f"- {f['name']}:{label}\n{_indent(text, '    ')}")
        else:
            out.append(f"- {f['name']}: {first}{label}")
    return out


def _form_blocks(work: Mapping[str, Any], document: bool = True) -> Tuple[List[str], List[str]]:
    """``<form_inputs>`` and ``<form_outputs>`` of a run's first prompt, each [] when empty."""
    inputs = form_input_lines(work.get("form_inputs"))
    outputs = form_output_lines(work.get("form_outputs"), work.get("next"), document)
    return ([xml_section("form_inputs", inputs, untrusted=True)] if inputs else [],
            [xml_section("form_outputs", outputs)] if outputs else [])


def before_lines(before: Any) -> List[str]:
    """What the delegates a ``phase: before`` role field settled reported (the tester): their report as
    ``after_lines`` shows one, then the files they changed, which the item must not change."""
    before = thaw(before) or []
    out = ["Delegates that ran before your first turn (their files are frozen: you may not change them):"]
    for b in before:
        out.append(f"- `{b.get('item')}` ({'REPORT ' + b['report'] if b.get('report') else 'no REPORT'}):")
        out += step_output_lines(b)
        files = b.get("files") or []
        out.append(f"    files: {', '.join(files) if files else '(none)'}")
    return out


def handoff_lines(handoff: Any, after: Any, delegated: Any) -> List[str]:
    """What a delegation hands the run (``core.items.handoff_return``): for the item served, its
    delegate's halting verdict (or that the delegate blocked); for a delegate, the new report and
    what its upstream reports now say."""
    handoff = thaw(handoff)
    if delegated:
        return [f"`{delegated}` reported again. Judge the work as it is now:", "", *after_lines(after)]
    out = ["Your report was not accepted yet. What came back, as {item: {summary, refs, form}}:", "",
           json.dumps(handoff, indent=2, ensure_ascii=False), ""]
    if any(isinstance(v, Mapping) and v.get("blocked") for v in (handoff or {}).values()):
        out.append("Items marked \"blocked\": true could not be completed (reason = why): report again to have it "
                   "run once more, or report `--blocked`.")
    else:
        out.append("Fix what it found within your item, verify again, then report.")
    return out


def _continuation_blocks(work: Mapping[str, Any], *, handoff: Optional[List[str]] = None,
                         closing: Optional[str] = None) -> List[str]:
    """XML-wrapped blocks for a resumed continuation turn: ``<handoff_return>``, ``<yield_return>`` and
    ``<person_reply>``, each when present; ``closing`` is the last line of the last block."""
    yielded = thaw(work.get("yielded"))
    reply = thaw(work.get("reply"))
    parts: List[Tuple[str, List[str]]] = []
    if handoff:
        parts.append(("handoff_return", list(handoff)))
    if yielded is not None:
        parts.append(("yield_return", yield_lines(yielded, True, work.get("yield_info"))))
    if reply and reply.get("pending") and reply.get("ran"):
        given = reply_lines(reply, True)
        if given:
            parts.append(("person_reply", given))
    if parts and closing:
        parts[-1][1].extend(["", closing])
    return [xml_section(tag, lines, untrusted=True) for tag, lines in parts]


def worker_prompt(ctx: RunContext) -> str:
    """The first prompt of a worker item's run, whatever its role. A continuation that resumes the
    item's session gets only what is new, in causal order: the yield's return (``<yield_return>``), then
    the person's reply (``<person_reply>``), each when present."""
    work = ctx.work or {}
    reply = work.get("reply")
    yielded = thaw(work.get("yielded"))
    handoff = (handoff_lines(work.get("handoff"), work.get("after"), work.get("delegated"))
               if work.get("handoff") is not None else None)
    if ctx.resume:
        cont = _continuation_blocks(work, handoff=handoff, closing=end_turn(work.get("reported")))
        if cont:
            return "\n\n".join(cont)
    blocks = [xml_section("task_context", task_lines(ctx.task, work.get("task") or {}), untrusted=True)]
    decl = declaration_lines(work.get("goal"), work.get("constraints"), work.get("refs"))
    if decl:
        blocks.append(xml_section("item_declaration", ["This item:"] + decl, untrusted=True))
    inputs, outputs = _form_blocks(work)
    blocks += inputs
    blocks.append(xml_section("upstream_reports", after_lines(work.get("after")), untrusted=True))
    if work.get("before"):
        blocks.append(xml_section("before_reports", before_lines(work.get("before")), untrusted=True))
    blocks += outputs
    guidance = retry_lines(work.get("retry_note"))
    if guidance:
        blocks.append(xml_section("retry_guidance", guidance, untrusted=True))
    if handoff and not work.get("delegated"):  # a delegate's fresh run has it all in upstream_reports
        blocks.append(xml_section("handoff_return", handoff, untrusted=True))
    given = reply_lines(reply, False)
    if given:
        blocks.append(xml_section("person_reply", given, untrusted=True))
    if yielded is not None:
        blocks.append(xml_section("yield_return", yield_lines(yielded, False, work.get("yield_info")), untrusted=True))
    return read_prompt("step_task.md").format(task=ctx.task, role=ctx.role, item=ctx.item or work.get("item"),
                                              title=work.get("title") or "", details="\n\n".join(blocks))


# -- directors -------------------------------------------------------------------------------

_WHY = {
    "start": "The task has no items yet.",
    "drained": "Every item of the task is done or dropped.",
    "stuck": "The route stopped (blocked items or an empty next, below) and needs your decision.",
    "over_budget": "The task has spent its budget.",
    "route_stop": "A step stopped (blocked, a failed review or an empty next, below) while other items still run.",
    "thread_reply": "A person replied inside a thread (below); answer them there.",
    "guidance": "A worker yielded to you for design guidance (below) and waits, keeping its session.",
}

_REPORT = {
    "start": ("Plan the work as form items (`title`, `goal`, `constraints`, `role`, `next`, `staged` where needed). End with one "
              "REPORT: `blast bb report --summary \"...\" --items '[...]'`, or `--close RESOLVED|ABANDONED` "
              "if there is nothing to do."),
    "drained": ("Judge the reports against the task's goal. End with one REPORT: `--close RESOLVED` when the "
                "goal is met, `--items` for the work still needed, or `--close ABANDONED` when it cannot "
                "be met." + " If nothing new is needed, post a summary-only REPORT that says what the task waits for (nothing is blocked here, so nothing is dropped)."),
    "stuck": ("End with one REPORT that settles the stopped route: `--retry KEY[,KEY]` runs a blocked item "
              "again as it is (it keeps its key and its dependants). Every blocked item you do not retry is "
              "dropped, with its dependants, when the REPORT is written: add replacement or fix items with "
              "`--items`. Or `--close` the task. A summary-only REPORT also ends your turn and still drops every blocked item you do not retry, with its dependants; it does not keep blocked work for a person."),
    "route_stop": ("Route only the stopped thread: add its next steps with `--items` under the same `parent`, "
                   "`--retry KEY` a blocked item, or post a summary-only REPORT that ends your turn while the other "
                   "items run. That REPORT does not hold a blocked item: every one you do not retry is dropped with its dependants."),
    "guidance": ("Answer with one REPORT: `blast bb report --summary \"...\" --answer <REQUEST_KEY>` (repeat `--answer` for "
                 "several requests; long text in `notes`). The summary says clearly either **continue** (and the direction: "
                 "a direction or a plan, never the patch itself) or **stop and report** (the worker then reports `--blocked` "
                 "with how far it got, and you are woken to re-plan). Do not drop a worker that waits for an answer. "
                 "Your REPORT ends the turn."),
    "thread_reply": ("Answer the person in the thread: a summary-only REPORT is valid. Steps you add for it take "
                     "`parent` = the thread's key, so they stay in that thread. Do not `--close` unless asked."),
}

_FINAL = ("This item is final: your REPORT must close the task, `--close BUDGET_LIMITED`, or `--close RESOLVED` "
          "if the goal is already met. `--items` and `--retry` are refused.")


def _money(value: Any) -> str:
    return f"${float(value):.2f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "-"


# -- decision materials (the planner's wake, preloaded) ----------------------------------------
# Budgets are characters of prompt text. Measured/target figures: docs/design/interactive-planner.md.
MATERIAL_ITEMS = 6        # most recent related items shown in full
MATERIAL_ITEM_CHARS = 3000   # one item's REPORT text + form + attached files
MATERIAL_TOTAL_CHARS = 12000  # all materials of one prompt
MATERIAL_FILE_CHARS = 1500   # one attached file


def _cut(text: str, limit: int, ref: str) -> str:
    """``text`` cut to ``limit`` chars; a cut says the original length and the ``blast bb ref`` that reads it all."""
    if len(text) <= limit:
        return text
    return f"{text[:max(limit, 0)].rstrip()}\n[truncated: {limit} of {len(text)} chars; full text: `blast bb ref {ref}`]"


def _read_file(ref: str, task_id: Optional[str], read_ref: Callable[[str], str]) -> Dict[str, Any]:
    """One attached ``refs/<task>/<file>`` read for a prompt: ``{"ref", "text"}`` or ``{"ref", "note"}``.
    Never raises; a ref of another task, a malformed one or an unreadable one is named, not read."""
    parts = ref.split("/") if isinstance(ref, str) else []
    if not (len(parts) >= 3 and parts[0] == "refs" and task_id and parts[1] == task_id and ".." not in parts
            and all(parts[2:])):
        return {"ref": str(ref), "note": f"not read: outside this task's refs (`refs/{task_id}/<file>`) or malformed"}
    if ref.endswith(".diff"):
        return {"ref": ref, "note": "diff body not inlined; read with `blast bb ref`"}
    try:
        return {"ref": ref, "text": read_ref(ref)}
    except Exception as exc:  # missing, binary, unreadable: say so
        return {"ref": ref, "note": f"not read: {type(exc).__name__}: file missing or unreadable"}


def decision_materials(task: Mapping[str, Any], keys: Iterable[str], gits: Mapping[str, Mapping[str, Any]],
                       read_ref: Callable[[str], str], task_id: Optional[str]) -> List[Dict[str, Any]]:
    """The latest REPORT of each of ``keys`` for a planner's wake: summary, form fields, attached files
    (file text read through ``read_ref``, this task only), the diff index (ref and stats). Each item is
    cut to ``MATERIAL_ITEM_CHARS`` and the whole to ``MATERIAL_TOTAL_CHARS``; items past the total are
    listed with their ``blast bb ref`` only. Order: ``keys`` order. Plain data (``material_lines`` renders)."""
    out: List[Dict[str, Any]] = []
    used = 0
    for key in keys:
        res = item_result(task, key)
        report_id = next((r.get("id") for r in reversed(list(task.get("entries") or []))
                          if r.get("action") in (REPORT, BLOCKED) and r.get("item") == key), None)
        if res["summary"] is None and report_id is None:
            continue
        mat: Dict[str, Any] = {"item": key, "report": report_id}
        left = MATERIAL_TOTAL_CHARS - used
        if left <= 0:
            mat["omitted"] = f"total budget {MATERIAL_TOTAL_CHARS} chars spent; read with `blast bb ref {report_id}`"
            out.append(mat)
            continue
        budget = min(MATERIAL_ITEM_CHARS, left)
        fb = f"{report_id}" if report_id else key
        body = "\n".join(summary_lines(res["summary"]))
        mat["summary"] = _cut(body, budget, fb)
        used_here = len(mat["summary"])
        form: Dict[str, str] = {}
        files: List[Dict[str, Any]] = []
        seen = set()
        for name, value in (res["form"] or {}).items():
            if isinstance(value, Mapping) and value.get("type") == "file" and isinstance(value.get("value"), str):
                value = value["value"]
            text = value if isinstance(value, str) else json.dumps(thaw(value), ensure_ascii=False)
            if re.fullmatch(r"refs/\S+", text.strip()) and "\n" not in text:   # a file-typed field: its text
                f = _read_file(text.strip(), task_id, read_ref)
                f["field"] = name
                files.append(f)
                seen.add(f["ref"])
            else:
                form[name] = text
        for r in res["refs"]:
            if isinstance(r, Mapping) and r.get("type") == "file" and r.get("value") not in seen:
                files.append(_read_file(str(r.get("value")), task_id, read_ref))
                seen.add(r.get("value"))
        for k, v in list(form.items()):
            room = max(budget - used_here, 0)
            form[k] = _cut(v, min(room, MATERIAL_FILE_CHARS) if room else 0, f"{fb}") if room else \
                f"[omitted: item budget spent; `blast bb ref {fb}`]"
            used_here += len(form[k])
        for f in files:
            if "text" in f:
                room = max(min(budget - used_here, MATERIAL_FILE_CHARS), 0)
                full = f["text"]
                f["text"] = _cut(full, room, f["ref"]) if room else f"[omitted: item budget spent; `blast bb ref {f['ref']}`]"
                used_here += len(f["text"])
        mat["form"], mat["files"] = form, files
        git = gits.get(key) or {}
        d = diff_line(git)
        if d:
            mat["diff"] = d
        t = tests_line(res["form"])
        if t:
            mat["cited"] = t
        used += used_here
        out.append(mat)
    return out


def material_lines(materials: Any) -> List[str]:
    """``decision_materials`` as prompt lines ([] for none)."""
    mats = thaw(materials) or []
    if not mats:
        return []
    out = ["The latest REPORT of each item this decision rests on, in full (cut where marked; `blast bb ref` reads the rest):"]
    for m in mats:
        out.append(f"- `{m['item']}` (REPORT {m.get('report')}):")
        if m.get("omitted"):
            out.append(f"    omitted: {m['omitted']}")
            continue
        out += [_indent(l, "    ") for l in (m.get("summary") or "(no summary)").splitlines()]
        for name, text in (m.get("form") or {}).items():
            out += [f"    {name}: {text}".split("\n")[0]] + [_indent(l, "      ") for l in text.split("\n")[1:]]
        for f in m.get("files") or []:
            head = f"    file {f['ref']}" + (f" (field {f['field']})" if f.get("field") else "")
            if "text" in f:
                out.append(head + ":")
                out += [_indent(l, "      ") for l in f["text"].splitlines()] or ["      (empty)"]
            else:
                out.append(f"{head}: {f['note']}")
        for k in ("diff", "cited"):
            if m.get(k):
                out.append(f"    {m[k]}")
    return out


def item_line(it: Mapping[str, Any]) -> str:
    after = f", after {', '.join(it['after'])}" if it.get("after") else ""
    line = f"- `{it.get('key')}` {it.get('role')}, {it.get('state')}{after}: {it.get('title')}"
    if it.get("result"):
        line += f"\n    {'blocked' if it.get('state') == 'blocked' else 'report'}: {it['result']}"
    d = diff_line(it.get("git"))
    if d:
        line += f"\n    {d}"
    return line


def total_line(total: Any) -> Optional[str]:
    """``task changes: N files, +a/-b across K steps`` (``task_total``), or None when nothing changed."""
    total = thaw(total) or {}
    n = len(total.get("files") or [])
    if not n:
        return None
    k = int(total.get("steps") or 0)
    return (f"task changes: {n} file{'' if n == 1 else 's'}, +{total.get('added') or 0}/-{total.get('deleted') or 0}"
            f" across {k} step{'' if k == 1 else 's'} (each step's `diff:` ref has its part)")


_ANSWER = ("A person is messaging you; this turn answers them. A discussion-only REPORT is valid: "
           "`blast bb report --summary \"...\" --point \"...\"` with no `--items`, `--retry` or `--close` when "
           "the answer is all they need. Otherwise plan the next step as the person asks. Do not `--close` "
           "unless they asked you to (or this item is final).")


def _director_reply_prompt(ctx: RunContext, work: Mapping[str, Any], reply: Mapping[str, Any]) -> str:
    """A planner turn that answers a person's message (not an autonomous WAKE). Resumed, the session
    knows the task: the message and the items that reported since its last turn. Fresh: the task, every
    item and the message."""
    me = ctx.item or work.get("item")
    items = [it for it in thaw(work.get("items") or []) if it.get("key") != me]
    resumed = bool(ctx.resume and reply.get("ran"))
    yielded = thaw(work.get("yielded"))
    if resumed:
        blocks = _continuation_blocks(work)
        if not blocks:
            blocks = [xml_section("person_reply", reply_lines(reply, True), untrusted=True)]
        changed = [k for k in thaw(work.get("changed") or [])]
        by_key = {it.get("key"): it for it in items}
        delta = [by_key[k] for k in changed if k in by_key]
        if delta:
            delta_lines = ["Items that changed since your last turn:"] + [item_line(it) for it in delta]
            tl = total_line(work.get("total"))
            if tl:
                delta_lines.append(tl)
            blocks.append(xml_section("changed_items", delta_lines, untrusted=True))
        ml = material_lines(work.get("materials"))
        if ml:
            blocks.append(xml_section("decision_materials", ml, untrusted=True))
        blocks.append(xml_section("turn_requirement", _ANSWER))
        return "\n\n".join(blocks)
    spend = work.get("spend") or {}
    task_ctx = task_lines(ctx.task, work.get("task") or {})
    cap = spend.get("max_cost_usd")
    task_ctx.append(f"Spend: {_money(spend.get('cost_usd') or 0.0)}"
                    + (f" of {_money(cap)}" if cap is not None else " (no budget set)"))
    item_lines = ["Items on the task:"] + ([item_line(it) for it in items] or ["(none yet)"])
    tl = total_line(work.get("total"))
    if tl:
        item_lines.append(tl)
    blocks = [
        xml_section("task_context", task_ctx, untrusted=True),
        xml_section("task_items", item_lines, untrusted=True),
        xml_section("person_reply", reply_lines(reply, False), untrusted=True),
    ]
    ml = material_lines(work.get("materials"))
    if ml:
        blocks.append(xml_section("decision_materials", ml, untrusted=True))
    inputs, outputs = _form_blocks(work, document=False)
    blocks += inputs + outputs
    if yielded is not None:
        blocks.append(xml_section("yield_return", yield_lines(yielded, False, work.get("yield_info")), untrusted=True))
    return read_prompt("planner", "plan_task.md").format(task=ctx.task, item=me, role=ctx.role or me, kind="message",
                                                         details="\n\n".join(blocks), required=_ANSWER)


def director_prompt(ctx: RunContext) -> str:
    """The first prompt of a director item's run (the planner): the item's ``why``, the
    task's items and spend, and what its REPORT must contain."""
    work = ctx.work or {}
    reply = thaw(work.get("reply"))
    if reply and reply.get("text") and reply.get("pending"):
        return _director_reply_prompt(ctx, work, reply)
    why = thaw(work.get("why")) or {}
    kind: str = why.get("kind") or "start"
    final = bool(work.get("final")) or kind == "over_budget"
    spend = work.get("spend") or {}
    task_ctx = task_lines(ctx.task, work.get("task") or {})
    cap = spend.get("max_cost_usd")
    task_ctx.append(f"Spend: {_money(spend.get('cost_usd') or 0.0)}"
                    + (f" of {_money(cap)}" if cap is not None else " (no budget set)"))
    wake_lines = [f"Why you were started ({kind}): {_WHY.get(kind, '')}".rstrip()]
    if why.get("scope"):
        wake_lines.append(f"Thread: `{why['scope']}` (add its steps with parent `{why['scope']}`)")
    if why.get("reply"):
        wake_lines.append(f"{why.get('by') or 'A person'} wrote: {why['reply']}")
    stops = why.get("stops") or []
    if stops:
        wake_lines.append("Stopped steps: " + ", ".join(f"`{s.get('key')}` ({s.get('kind')})" for s in stops))
    blocked = why.get("blocked") or []
    if blocked:
        wake_lines.append("Blocked items:")
        wake_lines += [f"- `{b.get('key')}` ({b.get('role')}): {b.get('reason') or 'no reason given'}" for b in blocked]
    guides = why.get("guides") or []
    if guides:
        wake_lines.append("Requests for guidance (answer with `blast bb report --answer KEY`):")
        wake_lines += [f"- `{g.get('key')}` from `{g.get('parent')}`: {g.get('title') or '(no title)'}" for g in guides]
    dead = why.get("dead_ends") or []
    if dead:
        wake_lines.append("Stopped routes (no next step): " + ", ".join(f"`{k}`" for k in dead))
    challenged = why.get("challenged") or []
    if challenged:
        wake_lines.append("Failed reviews:")
        wake_lines += [f"- `{c.get('item')}`: {c.get('summary') or '(no summary)'}" for c in challenged]
    items = [it for it in thaw(work.get("items") or []) if it.get("key") != (ctx.item or work.get("item"))]
    item_lines = ["Items on the task:"] + ([item_line(it) for it in items] or ["(none yet)"])
    tl = total_line(work.get("total"))
    if tl:
        item_lines.append(tl)
    blocks = [
        xml_section("task_context", task_ctx, untrusted=True),
        xml_section("wake_reason", wake_lines, untrusted=True, kind=kind),
        xml_section("task_items", item_lines, untrusted=True),
    ]
    ml = material_lines(work.get("materials"))
    if ml:
        blocks.append(xml_section("decision_materials", ml, untrusted=True))
    inputs, outputs = _form_blocks(work, document=False)
    blocks += inputs + outputs
    required = _FINAL if final else _REPORT.get(kind, _REPORT["drained"])
    if guides and not final and kind != "guidance":
        required += (" This wake also carries requests for guidance: answer them in your REPORT with `--answer <REQUEST_KEY>` "
                     "(the summary says continue + direction, or stop and report); do not drop a worker that waits for an answer.")
    return read_prompt("planner", "plan_task.md").format(
        task=ctx.task, item=ctx.item or work.get("item"), role=ctx.role or ctx.item or work.get("item"), kind=kind, details="\n\n".join(blocks), required=required)


__all__ = ["ITEM_KIND", "PROMPTS", "after_lines", "diff_line", "director_prompt", "form_input_lines", "form_output_lines",
           "declaration_lines", "decision_materials", "material_lines", "is_item_run", "item_line", "item_work", "expanded_lines", "ref_text",
           "summary_lines", "doc_example", "value_text",
           "reply_lines", "read_prompt", "retry_lines", "retry_note", "step_gits", "step_output_lines",
           "task_lines", "task_total", "thaw", "total_line", "worker_prompt", "worker_system", "xml_section"]
