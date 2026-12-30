"""Thin declarative turn builders for blast worker, comment, and director prompts."""
from __future__ import annotations

from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

from ...core.common import xml_section
from ...core.runs import COMMENT, turn_of
from ...policy import profile_capabilities
from ..manifest import failed
from ..runner import RunContext
from .assemble import (
    _changed_items_lines, _context_blocks, _continuation_blocks, _form_blocks, _returned,
    assemble_turn, expanded_lines, ltm_index_sections, material_blocks, reply_lines, split_ruling,
)
from .format import (
    ITEM_KIND, _data, _guide_lines, _indent, _spend_line, _untrusted, form_input_lines, frozen_lines,
    handoff_lines, item_line, read_prompt, task_lines, thaw, total_line, yield_lines,
)


def is_item_run(ctx: RunContext) -> bool:
    """A run of a work item, as opposed to a turn of the turn loop on a task driven by hand."""
    return (ctx.work or {}).get("kind") == ITEM_KIND


def is_comment_turn(ctx: RunContext) -> bool:
    """A headless turn answering a person's comment in an item's thread (``core.items.comment_work``)."""
    return turn_of(ctx.work) == COMMENT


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
        xml_section("cli_guide", read_prompt("CLI-GUIDE.md")),
        *ltm_index_sections(ctx),
    ])


def comment_system(ctx: RunContext) -> str:
    """The system prompt of a comment turn, for any role. It never asks for a REPORT: the final message is the comment."""
    ident = (f"You are {ctx.author}, answering a person's comment in the thread of item {ctx.item} of blast "
             f"task {ctx.task}.")
    return "\n\n".join([xml_section("identity", ident), xml_section("comment_protocol", read_prompt("comment_turn.md")),
                        *ltm_index_sections(ctx)])


def comment_prompt(ctx: RunContext) -> str:
    """The first prompt of a comment turn: the new comment(s), oldest first. A resumed session knows the
    item and its question; a fresh one (``not ctx.resume``) is told what the thread is about."""
    ctx.disclosed.clear()
    work = thaw(ctx.work or {})
    reply, key = work.get("reply") or {}, work.get("item")
    header: List[str] = []
    tail: List[str] = []
    if not ctx.resume:
        if work.get("by"):
            lines = [f"You are starting without the earlier conversation. The question thread is "
                     f"`{key}`, asked by item `{work['by']}`."]
        else:
            lines = [f"You are starting a new session. The question thread is `{key}`: a person wrote this question; "
                     "no item of the task asked it, and you have not worked on this task in this session. "
                     "Read what you need from the board before you answer."]
        lines += ["", "The question:", _indent(work.get("question") or "(no text)")]
        if work.get("under"):
            lines += ["", f"The item hangs under board message `{work['under']}`: read it first with "
                      f"`blast bb ref {work['under']}`."]
            lines += [f"Attached to it: `{r['value']}`, read it with `blast bb ref {r['value']}`."
                      for r in work.get("under_refs") or () if isinstance(r, Mapping) and r.get("value")]
        header.append(xml_section("thread_context", lines, untrusted=True, item=key))
        header += _untrusted(("input_form", form_input_lines(work.get("form_inputs"))))
        tail.append(xml_section("read_hints",
                                "Run `blast bb show` to read this item, and `blast bb ref <RECORD_ID>` for any board "
                                "record (an id such as `t12.3`) or attached file (`refs/<TASK_ID>/...`), if you need more than this."))
    unanswered = list(reply.get("earlier") or []) + [reply]
    lines = ["New comment:" if len(unanswered) == 1 else "New comments, oldest first:"]
    for c in unanswered:
        lines += ["", f"{c.get('author') or 'a person'} ({c.get('reply')}):", _indent(c.get("text") or "(empty)")]
    refs = expanded_lines(reply.get("expanded"), ctx)
    focus = [xml_section("new_comments", lines + ([""] + refs if refs else []), untrusted=True)]
    tail.append(xml_section("turn_action", "Reply once, then stop. Your final message is posted as your comment."))
    return assemble_turn(header=header, listed=_context_blocks(ctx, work), focus=focus, tail=tail)


def worker_prompt(ctx: RunContext) -> str:
    """The first prompt of a worker item's run, whatever its role. A continuation that resumes the item's
    session gets what is new, in causal order (handoff, yield return, person reply), then the materials."""
    ctx.disclosed.clear()
    # ``materials`` are a director's decision reports: a worker lists what it waits for.
    work = {**(ctx.work or {}), "materials": [], "worker_view": True}
    yielded = thaw(work.get("yielded"))
    handoff = (handoff_lines(work.get("handoff"), work.get("delegated"))
               if work.get("handoff") is not None else None)
    frozen = _untrusted(("frozen_files", frozen_lines(work["before"]) if work.get("before") else []))
    if ctx.resume and not ctx.compacted:  # a compacted session gets the whole item again, below
        cont = _continuation_blocks(ctx, work, handoff=handoff)
        if cont or work.get("ran_before"):
            found = any(failed(v) for v in (thaw(work.get("handoff")) or {}).values())
            listed = (material_blocks(ctx, work)
                      if work.get("after") or ctx.increment or found or work.get("transfer") or work.get("retry_note")
                      else _context_blocks(ctx, work))
            rendered = assemble_turn(listed=listed, focus=cont)
            return rendered if rendered else f"Continue item `{ctx.item or work.get('item')}`."
    inputs, outputs = _form_blocks(work, ctx=ctx)
    if not work.get("delegated"):
        _returned(ctx, work.get("handoff"))
    _returned(ctx, yielded)
    header = inputs + frozen
    if work.get("reviewed_briefs"):
        lines = ["Reviewed work:"]
        for brief in work["reviewed_briefs"]:
            lines.extend([f"{brief['key']} ({brief['role']})", brief["input_prompt"]])
        header.append(xml_section("reviewed_briefs", lines, untrusted=True))
    focus = _untrusted(
        # A delegate's fresh run reads what it judges in materials.
        ("handoff_return", handoff if handoff and not work.get("delegated") else []),
        ("person_reply", reply_lines(work.get("reply"), False, ctx)),
        # A compacted session is the one that yielded: it is not told it does not have it.
        ("yield_return", yield_lines(yielded, ctx.compacted, work.get("yield_info")) if yielded is not None else []))
    details = assemble_turn(header=header, listed=material_blocks(ctx, work), focus=focus, tail=outputs)
    return read_prompt("step_task.md").format(task=ctx.task, role=ctx.role, item=ctx.item or work.get("item"),
                                              details=details)


def _director_blocks(ctx: RunContext, work: Mapping[str, Any], *middle: Tuple[str, List[str]], reply: Any = None,
                     kind: Optional[str] = None) -> List[str]:
    """The blocks of a fresh director prompt: task context (with spend), the ``middle`` pairs, rulings,
    the person's reply / yield return, inputs, every other item of the task, the materials list, and the form."""
    spend = work.get("spend") or {}
    task_ctx = task_lines(ctx.task, work.get("task") or {}) + [_spend_line(spend)]
    me = ctx.item or work.get("item")
    items = [it for it in thaw(work.get("items") or []) if it.get("key") != me]
    item_lines = ["Items on the task:"] + ([item_line(it) for it in items] or ["(none yet)"]) + [total_line(work.get("total")) or ""]
    inputs, outputs = _form_blocks(work, document=False)
    task_and_middle = _untrusted(("task_context", task_ctx))
    for tag, lines in middle:
        task_and_middle += [xml_section(tag, lines, untrusted=True, **({"kind": kind} if tag == "wake_reason" else {}))]
    if (work.get("why") or {}).get("kind") == "message":
        # The instruction itself is already in input_prompt, including on a resumed session.
        who = (reply or {}).get("author") or "a person"
        person = [f"Message from {who} in input_prompt."] + expanded_lines((reply or {}).get("expanded"), ctx)
    else:
        person = reply_lines(reply, False, ctx) if reply else []
    person_and_yield = _untrusted(("person_reply", person))
    if work.get("yielded") is not None:
        _returned(ctx, work["yielded"])
        person_and_yield += _untrusted(("yield_return", yield_lines(work["yielded"], False, work.get("yield_info"))))
    task_items = _untrusted(("task_items", [l for l in item_lines if l]))
    rulings, materials = split_ruling(material_blocks(ctx, work))
    return [*task_and_middle, *rulings, *person_and_yield, *inputs, *task_items, *materials, *outputs]


def _director_reply_prompt(ctx: RunContext, work: Mapping[str, Any], reply: Mapping[str, Any]) -> str:
    """A planner turn that answers a person's message (not an autonomous WAKE). Resumed, the session knows
    the task: the message and the items that reported since its last turn. Fresh: everything."""
    me = ctx.item or work.get("item")
    why = work.get("why") or {}
    guides = _untrusted(("guide_requests", _guide_lines(why)))
    if why.get("conversation_id") or why.get("anchor_item"):
        from ..buddy import topic_history
        from ...setup.projects import load_project
        history = topic_history(load_project(Path(ctx.home), ctx.project), ctx.task,
                                why.get("conversation_id"), why.get("anchor_item"),
                                records=(ctx.board_state or {}).get("entries", []), before=me)
        if history:
            guides += _untrusted(("topic_history", ["Discussion only. Follow the current message in input_prompt.", history]))
    close = " A person requested that you close this task." if why.get("side") == "close" else ""
    if ctx.resume and not ctx.compacted and (reply.get("ran") or why.get("kind") == "message"):
        header: List[str] = []
        focus = _continuation_blocks(ctx, work)
        if why.get("kind") == "message":
            # A shared session must still be told which item owns this turn.
            assignment = f"Answer this message as {ctx.role} on item `{me}`.{close}"
            header.append(xml_section("assignment", assignment, task=ctx.task, item=me, role=ctx.role, kind="message"))
            focus += _untrusted(("input_prompt", [work["input_prompt"]]),
                                ("references", expanded_lines(reply.get("expanded"), ctx)))
        elif not focus:
            focus = _untrusted(("person_reply", reply_lines(reply, True, ctx)))
        focus += guides
        yield_keys = list((thaw(work.get("yielded")) or {}).keys())
        return assemble_turn(
            header=header,
            listed=material_blocks(ctx, work),
            focus=focus,
            brief=_untrusted(("changed_items", _changed_items_lines(work, me, exclude=yield_keys))),
        )
    blocks = _director_blocks(ctx, work, reply=reply) + guides
    required = _data("planner", "wake.yaml")["answer"] + close
    return read_prompt("planner", "plan_task.md").format(task=ctx.task, item=me, role=ctx.role or me, kind="message",
                                                         details="\n\n".join(blocks), required=required)


def director_prompt(ctx: RunContext) -> str:
    """The first prompt of a director item's run (the planner): the item's ``why``, the task's items and
    spend, and what its REPORT must contain."""
    ctx.disclosed.clear()
    work = ctx.work or {}
    reply = thaw(work.get("reply"))
    why = thaw(work.get("why")) or {}
    if why.get("kind") == "message" or (reply and reply.get("text") and reply.get("pending")):
        return _director_reply_prompt(ctx, work, reply or {})
    kind: str = why.get("kind") or ("yield_return" if work.get("yielded") is not None else "start")
    final = bool(work.get("final")) or kind == "over_budget"
    data = _data("planner", "wake.yaml")
    guides = why.get("guides") or []
    wake: List[str] = []
    if kind != "yield_return":
        wake.append(f"Why you were started ({kind}): {data['why'].get(kind, '')}".rstrip())
    if why.get("scope") and kind == "thread_reply":
        wake.append(f"Thread: `{why['scope']}` (add its steps with parent `{why['scope']}`)")
    elif why.get("scope") or why.get("scopes"):
        scopes = why.get("scopes") or [why["scope"]]
        wake.append("Affected branches: " + ", ".join(f"`{key}`" for key in scopes))
    if why.get("reply"):
        wake.append(f"{why.get('by') or 'A person'} wrote: {why['reply']}")
    for head, rows, fmt in (
            ("Stopped steps: ", why.get("stops"), lambda s: f"`{s.get('key')}` ({s.get('kind')})"),
            ("Stopped routes (no next step): ", why.get("dead_ends"), lambda k: f"`{k}`")):
        if rows:
            wake.append(head + ", ".join(fmt(r) for r in rows))
    for head, rows, fmt in (
            ("Blocked items:", why.get("blocked"), lambda b: f"- `{b.get('key')}` ({b.get('role')}): {b.get('reason') or 'no reason given'}"),
            ("Failed reviews:", why.get("challenged"), lambda c: f"- `{c.get('item')}`: {c.get('summary') or '(no summary)'}")):
        if rows:
            wake += [head] + [fmt(r) for r in rows]
    wake += _guide_lines(why)
    if ctx.resume and not ctx.compacted:
        me = ctx.item or work.get("item")
        role = ctx.role or me
        spend = work.get("spend") or {}
        if final or kind == "over_budget" or spend.get("max_cost_usd") is not None:
            wake.append(_spend_line(spend))
        yield_block: List[str] = []
        yield_keys: List[str] = []
        if work.get("yielded") is not None:
            yield_keys = list((thaw(work["yielded"]) or {}).keys())
            _returned(ctx, work["yielded"])
            yield_block = _untrusted(("yield_return", yield_lines(work["yielded"], True, work.get("yield_info"))))
        tail: List[str] = []
        if final:
            tail.append(xml_section("turn_requirement", data["final"]))
        elif guides:
            tail.append(xml_section("turn_requirement",
                                    data["report"]["guidance"] if kind == "guidance" else data["guides"]))
        return assemble_turn(
            header=[
                xml_section("assignment", f"Direct blast task {ctx.task}: you run its {role} item `{me}` ({kind}).",
                            task=ctx.task, item=me, role=role, kind=kind),
                *_untrusted(("wake_reason", wake)),
            ],
            listed=material_blocks(ctx, work),
            focus=yield_block,
            brief=_untrusted(("changed_items", _changed_items_lines(work, me, exclude=yield_keys))),
            tail=tail,
        )
    required = data["final"] if final else data["report"].get(kind, data["report"]["drained"])
    if guides and not final and kind != "guidance":
        required += " " + data["guides"]
    return read_prompt("planner", "plan_task.md").format(
        task=ctx.task, item=ctx.item or work.get("item"), role=ctx.role or ctx.item or work.get("item"), kind=kind,
        details="\n\n".join(_director_blocks(ctx, work, ("wake_reason", wake), kind=kind)), required=required)


def preview_context(home: Path, project: str, task: str, work: Mapping[str, Any], *,
                    role_def: Any = None, state: Optional[Mapping[str, Any]] = None,
                    cwd: Optional[str] = None) -> str:
    """Render a fresh launch with the same prompt builder, without publishing refs or consuming pins."""
    from ...core import gittree
    from ...setup.projects import load_project
    from .. import review, runs

    item, role = work["item"], work.get("role") or ""
    ctx = RunContext(home=Path(home), project=project, task=task, role=role, author="", cwd="",
                     work=work, session_id="", resume=False, item=item, preview=True, board_state=state)
    if state:
        ctx.rebuild = runs.lost_session(state.get("entries") or (), role, item)
    if role_def is not None and profile_capabilities(role_def.profile_spec) == "reviewer" and state:
        entries = state.get("entries") or ()
        if review.last_reviewed_tree(entries, item):
            cwd = gittree.run_directory(load_project(ctx.home, project).roots, task, bool(state.get("worktree")), cwd)
            if cwd:
                tree = gittree.tree(cwd)
                if tree:
                    ctx.increment = review.compute_increment(state, cwd, task, item, tree,
                                                             [a.get("item") for a in work.get("after") or ()])
    director = role_def.kind == "director" if role_def else bool(work.get("why"))
    return director_prompt(ctx) if director else worker_prompt(ctx)
