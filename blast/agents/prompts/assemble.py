"""Context/materials assembly and Focus-First turn layout for blast prompts."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ...core.common import xml_section
from ...memory import index as memory_index
from ...setup import config
from ..manifest import manifest_lines
from ..runner import RunContext
from .format import (
    _discussion, _indent, _untrusted, attached_files, form_input_lines, form_output_lines, item_line, ref_lines,
    ref_text, retry_lines, step_output_lines, thaw, total_line, yield_lines,
)

log = logging.getLogger(__name__)


def split_ruling(blocks: Iterable[str]) -> Tuple[List[str], List[str]]:
    """Split ``material_blocks`` output into ``(rulings, materials)``."""
    rulings: List[str] = []
    materials: List[str] = []
    for block in blocks:
        if block.startswith("<ruling"):
            rulings.append(block)
        else:
            materials.append(block)
    return rulings, materials


def assemble_turn(header: Iterable[str] = (), *, listed: Iterable[str] = (), focus: Iterable[str] = (),
                  brief: Iterable[str] = (), tail: Iterable[str] = ()) -> str:
    """Join prompt sections in Focus-First order: header, ruling, focus, brief, materials, tail."""
    rulings, materials = split_ruling(listed)
    return "\n\n".join(b for b in (*header, *rulings, *focus, *brief, *materials, *tail) if b)


def ltm_index_sections(ctx: RunContext) -> List[str]:
    """The project memory index as system prompt sections: none unless ``ltm.index_inject`` is on and it
    holds a line. An isolated run is not asked to fetch bodies, which it cannot read."""
    try:
        if not ctx.project or not config.values(config.read_config(Path(ctx.home)))["ltm.index_inject"]:
            return []
        text = memory_index.block(Path(ctx.home), ctx.project, write=not ctx.preview,
                                  bodies=ctx.policy is None or ctx.policy.isolation != "srt")
    except Exception:  # the index never stops a role from starting
        log.warning("memory index left out of the prompt", exc_info=True)
        return []
    return [text] if text else []


def expanded_lines(expanded: Any, ctx: Optional[RunContext] = None) -> List[str]:
    """What the reply's tokens point at: an item's latest REPORT and handoff, or a ref to read. A
    ``[[ref]]`` that is not a ref (it has spaces) stays plain text: no line. With ``ctx``, what is inlined
    is recorded."""
    out = []
    for e in thaw(expanded) or []:
        ref = str(e.get("ref") or "")
        if e.get("item") and not e.get("report"):
            out.append(f"- `{ref}`: item `{e['item']}` has no REPORT yet.")
        elif e.get("item"):
            out += [f"- `{ref}`: the latest REPORT of `{e['item']}` ({e['report']}):"] + step_output_lines(e)
            if ctx is not None:
                ctx.disclosed.append({"item": e["item"], "report": e["report"], "level": "summary"})
        elif ref and not any(c.isspace() for c in ref):
            out.append(f"- `{ref}`: read it with `blast bb ref {ref}`.")
    return ["What the reply points at:"] + out if out else []


def reply_lines(reply: Any, resumed: bool, ctx: Optional[RunContext] = None) -> List[str]:
    """A person's reply on the item, for the run that answers it: earlier replies since the item's last
    run, the reply, what its tokens point at. Resumed, only the reply; fresh, with the question it answers."""
    reply = thaw(reply)
    if not reply or not reply.get("text"):
        return []
    who = f" ({reply['author']})" if reply.get("author") else ""
    out: List[str] = []
    if reply.get("side") == "close":
        out.append("A person requested that you close this task.")
    if reply.get("earlier"):
        out.append("Earlier replies on this item" + (" since its last run:" if reply.get("ran") else ":"))
        out += _discussion(reply["earlier"], "") + [""]
    comments = [] if resumed else reply.get("comments") or []  # a resumed session took part in them
    if resumed:
        out.append(f"A person resolved your question{who}; the resolution is the answer:" if reply.get("resolve")
                   else f"A person answered your question{who}:" if reply.get("ask")
                   else f"A person replied on this item{who}:")
    elif reply.get("ask"):
        out.append(f"You asked a person: {reply.get('question') or '(question not recorded)'}")
        if comments:
            out += ["", "The discussion that followed, oldest first:"]
            out += [x for c in comments for x in (f"- {c.get('author') or ('the agent' if c.get('agent') else 'a person')}:",
                                                   _indent(c.get("text") or "", "    "))] + [""]
        out.append(f"The resolution{who}:" if reply.get("resolve") else f"The answer{who}:")
    elif reply.get("ran"):
        out.append(f"A person replied on this item after its earlier runs{who} (this is a new session):")
    else:
        out.append(f"A person added to the item's brief{who}:")
    points = expanded_lines(reply.get("expanded"), ctx)
    return out + ["", str(reply["text"])] + ([""] + points if points else []) + ([] if resumed else ["", "Take this into account in the item's work."])


def _input_ref_label(ref: Mapping[str, Any], ctx: Optional[RunContext]) -> str:
    label = ref_text(ref)
    value = str(ref.get("value") or "")
    if ctx is not None and value.startswith(f"refs/{ctx.task}/") and ".." not in value.split("/"):
        try:
            from ...setup.projects import load_project, resolve_task_ref
            from .. import ref_index
            project = load_project(Path(ctx.home), ctx.project)
            path = resolve_task_ref(project, value)
            if path and path.is_file():
                summary = ref_index.preview(path)
                if summary and summary not in ("(unreadable)", "(empty)"):
                    return f"{label} — {summary}"
        except Exception:
            pass
    return label


def _form_blocks(work: Mapping[str, Any], document: bool = True,
                 ctx: Optional[RunContext] = None) -> Tuple[List[str], List[str]]:
    """Keep instructions, supplied values and the executable report contract distinct."""
    prompt = work.get("input_prompt") or work.get("title")
    inputs = thaw(work.get("input_form")) or {}
    values = inputs.get("values", {})
    descriptions = work.get("field_descriptions")
    if work.get("worker_view"):
        # Simple scalar fields already show their type, requiredness and locked value.
        descriptions = dict(descriptions or {})
        for field in [*inputs.get("fields", ()), *(work.get("output_form") or {}).get("fields", ())]:
            if (field.get("type") in ("text", "number", "boolean") and field.get("description")
                    and not field.get("multi") and not field.get("options") and (field.get("locked") or field.get("default") is None)):
                descriptions[field["name"]] = f"含义：{field['description']}"
    locked = form_input_lines([{**f, "value": values.get(f["name"])} for f in inputs.get("fields", ())], descriptions)
    refs = work.get("refs") or ()
    if not work.get("worker_view"):
        locked += ref_lines(refs)
    # The run-specific output selection excludes disabled delegates.
    fields = [f for f in (work.get("output_form") or {}).get("fields", ())
              if f.get("type") != "role" or values.get(f["name"])]
    outputs = form_output_lines(fields, work.get("next"), document, descriptions)
    assignment = _untrusted(("input_prompt", [prompt] if prompt else []), ("input_form", locked))
    if work.get("worker_view"):
        labels = dict.fromkeys(_input_ref_label(r, ctx) for r in refs if r.get("value"))
        assignment += _untrusted(("input_refs", [f"- {label}" for label in labels]))
    return assignment, _untrusted(("output_form", outputs))


def _returned(ctx: RunContext, returns: Any) -> None:
    """Record the reports and attached files a handoff or yield return inlines."""
    latest: Dict[str, str] = {}
    for entry in (ctx.board_state or {}).get("entries") or ():
        if entry.get("action") == "REPORT" and entry.get("item") and entry.get("id"):
            latest[str(entry["item"])] = str(entry["id"])
    for key, value in (thaw(returns) or {}).items():
        if not isinstance(value, Mapping):
            continue
        rid = value.get("report") or latest.get(str(key))
        if value.get("summary") or rid:
            row: Dict[str, Any] = {"item": key, "level": "summary"}
            if rid:
                row["report"] = rid
            ctx.disclosed.append(row)
        for ref in attached_files(value):
            ctx.disclosed.append({"ref": ref, "level": "line", "item": key})


def _continuation_blocks(ctx: RunContext, work: Mapping[str, Any], *, handoff: Optional[List[str]] = None) -> List[str]:
    """Untrusted blocks of a resumed turn: ``<handoff_return>``, ``<yield_return>``, ``<person_reply>``, each when present."""
    yielded, reply = thaw(work.get("yielded")), thaw(work.get("reply"))
    if handoff and not work.get("delegated"):
        _returned(ctx, work.get("handoff"))
    _returned(ctx, yielded)
    return _untrusted(("handoff_return", handoff or []),
                      ("yield_return", yield_lines(yielded, True, work.get("yield_info")) if yielded is not None else []),
                      ("person_reply", reply_lines(reply, True, ctx) if reply and reply.get("pending") and reply.get("ran") else []))


def _changes_lines(ctx: RunContext, work: Mapping[str, Any], transfer: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """The catch-up rows (lines, ids shown): newest complete entries first within a size bound."""
    from ...setup.projects import load_project
    from ..ref_index import format_diff, summarize_diff

    delta = transfer.get("changes")
    if not delta:
        return [], []
    from ..context import covered_ids
    covered = covered_ids(ctx, work)
    messages = [m for m in delta["messages"] if m["id"] not in covered]
    if ctx.resume and not ctx.compacted:
        messages = [m for m in messages
                    if not (m.get("item") == ctx.item and m.get("action") in ("REPORT", "YIELD"))
                    and not (m.get("action") == "ITEM" and not m.get("refs"))]
    if not messages:
        return [], []
    try:
        root = load_project(Path(ctx.home), ctx.project).refs_dir(ctx.task)
    except (OSError, ValueError):
        root = None
    # Fit newest complete entries first, then display them in board order.
    remaining, blocks, omitted, indexed = 3000, [], False, []
    for message in reversed(messages[-12:]):
        row = {**message, "refs": message["refs"][:8]}
        line = format_diff(summarize_diff(root, {"to": delta["to"], "messages": [row]}))
        if len(line) > remaining:
            if not blocks:
                blocks.append(line[:remaining])
            omitted = True
            break
        omitted |= len(message["refs"]) > 8
        blocks.append(line)
        indexed.append(message["id"])
        remaining -= len(line) + 1
    text = "\n".join(reversed(blocks))
    if omitted or len(messages) > 12:
        text += f"\n… Full task index: `blast bb diff {delta['from']}..{delta['to']}`"
    return [f"Changes since you last looked (board {delta['from']}..{delta['to']}):", *text.splitlines()], indexed


def _context_blocks(ctx: RunContext, work: Mapping[str, Any]) -> List[str]:
    """A turn with no materials block: the context lines alone, in a block of their own."""
    lines = _context_lines(ctx, work)
    return _untrusted(("materials", lines)) if lines else []


def _context_lines(ctx: RunContext, work: Mapping[str, Any], indexed: Iterable[str] = ()) -> List[str]:
    """Workers receive decisions only. Other readers receive the task index."""
    if ctx.board_state is None or (work.get("why") or {}).get("kind") == "over_budget":
        return []
    from ..context import context_lines
    lines = context_lines(ctx, work, indexed)
    if not lines:
        return []
    return ["Decisions and human input:" if work.get("worker_view") else "Task index:", *lines]


def material_blocks(ctx: RunContext, work: Mapping[str, Any], note: Iterable[str] = ()) -> List[str]:
    """The ``<materials>`` block of ``work``: ``note``, decisions or task index, catch-up changes and the
    list of what there is to read, under one row budget. Woken over budget, a director only closes the
    task: titles and the list, no bodies."""
    over = (thaw(work.get("why")) or {}).get("kind") == "over_budget"
    transfer = thaw(work.get("transfer")) or {}
    focus = []
    if transfer and not over:
        goal = (work.get("task") or {}).get("goal")
        if goal and not work.get("worker_view") and not (ctx.board_state or {}).get("goal"):
            focus.append(f"Goal: {goal}")
        if transfer.get("owner") and (not work.get("worker_view") or transfer["owner"] != ctx.role):
            focus.append(f"Current owner: {transfer['owner']}")
        if work.get("delegated"):
            focus.append(f"Delegated by {work['delegated']}.")
        elif transfer.get("open") and not work.get("why"):
            focus.append("Address the remaining findings under the current decision.")
        if transfer.get("dispositions"):
            focus.append("Prior findings: " + ", ".join(
                f"{rid} {state}" for rid, state in transfer["dispositions"].items()))
    changes, indexed = ([], []) if over else _changes_lines(ctx, work, transfer)
    ruling = transfer.get("ruling") or {}
    guidance = retry_lines(work.get("retry_note"))
    # The context rows share the budget: count them before the list (they only shrink once it is known).
    full = {**work, "transfer": transfer}
    reserved = sum(l.startswith(("- ", "### ")) for l in [*changes, *_context_lines(ctx, full, indexed)])
    listed = manifest_lines(ctx.home, ctx.project, ctx.task, full,
                            lambda entry: step_output_lines(entry, ""),
                            own=not ctx.resume or ctx.compacted, increment=ctx.increment,
                            seen=ctx.seen if ctx.resume and not ctx.compacted else None,
                            disclosed=ctx.disclosed, budget=not ctx.rebuild, inline=0 if over else None,
                            preview=ctx.preview, ruling_lines=guidance, reserved=reserved)
    blocks = []
    if guidance and not over:
        source = ruling or work.get("retry_note") or {}
        blocks.append(xml_section("ruling", guidance, untrusted=True, source=source.get("id") or source.get("retry"),
                                  author=source.get("author") or source.get("item")))
    lines = [*focus, *note, *_context_lines(ctx, full, indexed), *changes, *listed]
    if lines:
        blocks.append(xml_section("materials", lines, untrusted=True, scope=transfer.get("scope")))
    return blocks


def _changed_items_lines(work: Mapping[str, Any], me: Optional[str], exclude: Iterable[str] = ()) -> List[str]:
    skipped = set(exclude)
    by_key = {it.get("key"): it for it in thaw(work.get("items") or []) if it.get("key") != me and it.get("key") not in skipped}
    delta = [by_key[k] for k in thaw(work.get("changed") or []) if k in by_key]
    if not delta:
        return []
    # a REPORT's text is a row of ``<materials>``: list it once
    lines = ["Items that changed since your last turn:"] + [
        item_line(it if it.get("state") == "blocked" else {**it, "result": None}) for it in delta]
    tot = total_line(work.get("total"))
    return lines + ([tot] if tot else [])
