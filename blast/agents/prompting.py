"""First prompts of work-item runs, built from what the scheduler hands the run (``item_work``).

A worker is told its item, the task, and what the items it waits for left (``step_output_lines``); a
director why it was started, every item of the task, the spend and what its REPORT must contain.
``blast bb show`` renders the same view. Static copy: blast/prompts (step_task.md, planner/plan_task.md,
planner/wake.yaml, yield_notes.yaml).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import yaml

from ..core.common import REPORT_SUMMARY_MAX_CHARS, summary_points, summary_title, xml_section
from ..core.forms import ROLE, type_label
from ..core import items as _items
from ..core.runs import COMMENT, turn_of
from ..core.items import (MATERIAL_FILE_CHARS, MATERIAL_ITEM_CHARS, MATERIAL_ITEMS, MATERIAL_TOTAL_CHARS,
                          _inline_text, _is_file, _plural, _yield_info, Item, diff_line, retry_note,
                          step_gits, summary_lines, task_total, tests_line, thaw)
from .runner import RunContext

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
ITEM_KIND = "item"  # ``work["kind"]`` of an item run (``harness.scheduler.item_work``)



def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = (),
              form_defaults: Optional[Mapping[str, Any]] = None, templates: Optional[Mapping[str, Any]] = None,
              read_ref: Optional[Callable[[str], str]] = None, task_id: Optional[str] = None) -> Dict[str, Any]:
    """``core.items.item_work`` cut to this module's ``MATERIAL_*`` budgets (read at call time)."""
    return _items.item_work(item, task, running, form_defaults, templates, read_ref, task_id,
                            (MATERIAL_ITEMS, MATERIAL_ITEM_CHARS, MATERIAL_TOTAL_CHARS, MATERIAL_FILE_CHARS))


def decision_materials(task: Mapping[str, Any], keys: Iterable[str], gits: Mapping[str, Mapping[str, Any]],
                       read_ref: Callable[[str], str], task_id: Optional[str]) -> List[Dict[str, Any]]:
    """``core.items.decision_materials`` cut to this module's ``MATERIAL_*`` budgets (read at call time)."""
    return _items.decision_materials(task, keys, gits, read_ref, task_id, (
        MATERIAL_ITEMS, MATERIAL_ITEM_CHARS, MATERIAL_TOTAL_CHARS, MATERIAL_FILE_CHARS))


def _money(value: Any) -> str:
    return f"${float(value):.2f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "-"


def value_text(value: Any) -> str:
    """A form value for a prompt: a stored file is its refs/ path (with size and preview), never its JSON."""
    if _is_file(value):
        if not value.get("preview"):
            return value["value"]
        return f"{value['value']} ({value.get('chars')} chars)\n{_indent(value['preview'], '  ')}"
    if isinstance(value, list) and any(_is_file(x) for x in value):
        return "\n".join(value_text(x) for x in value)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def step_output_lines(out: Any, indent: str = "    ") -> List[str]:
    """One step's output, the commit way (docs/design/step-outputs-and-diff.md): summary, ``diff:``, the
    form fields, then ``handoff:`` (attached files) and ``refs:`` (cited records) when the REPORT has them.
    ``out``: an ``item_work`` ``after`` entry or a reply expansion. Used by ``blast bb show`` too."""
    out = thaw(out) or {}
    lines = [_indent(l, indent) for l in summary_lines(out.get("summary"))] or [indent + "(no summary)"]
    lines += [indent + x for x in (diff_line(out.get("git")), tests_line(out.get("form"))) if x]
    lines += [_indent(f"{name}: {value_text(value)}", indent) for name, value in (out.get("form") or {}).items()]
    # The diff and stored form files already have their own lines above.
    shown = {v["value"] for v in (out.get("form") or {}).values() if _is_file(v)}
    git = out.get("git") or {}
    if diff_line(git):
        shown.add(git["diff_ref"])
    refs = [r for r in out.get("refs") or [] if isinstance(r, Mapping) and r.get("value") != out.get("report")
            and not (r.get("type") == "file" and r.get("value") in shown)]
    for label, group in (("handoff", [r for r in refs if r.get("type") == "file"]),
                         ("refs", [r for r in refs if r.get("type") != "file"])):
        if group:
            lines.append(f"{indent}{label}: {', '.join(ref_text(r) for r in group)}")
    return lines


def ref_text(ref: Any) -> str:
    """A typed ref for a prompt: its value, with its type unless a file, and its relation: ``t46 (task, follow-up)``."""
    ref = thaw(ref) or {}
    bits = [b for b in (None if ref.get("type") == "file" else ref.get("type"), ref.get("relation")) if b]
    return str(ref.get("value") or "") + (f" ({', '.join(bits)})" if bits else "")


def retry_lines(note: Any) -> List[str]:
    """The prompt section with the note a person left on the item's retry."""
    note = thaw(note)
    if not note or not note.get("prompt"):
        return []
    who = f" ({note['author']}, RETRY {note['retry']})" if note.get("author") and note.get("retry") else ""
    return [f"Guidance from a person on this retry{who}: the item was blocked before and retried by a person, "
            "who adds:", _indent(note["prompt"])]


def read_prompt(*parts: str) -> str:
    p = PROMPTS.joinpath(*parts)
    if not p.is_file() and len(parts) == 2 and parts[1] == "ROLE.md":
        from ..core.fleet import builtin_coding_fleet
        rdef = builtin_coding_fleet().roles.get(parts[0])
        if rdef is not None:
            return rdef.prompt.rstrip("\n")
    return p.read_text(encoding="utf-8").rstrip("\n")


@lru_cache(maxsize=None)
def _data(*parts: str) -> Dict[str, Any]:
    """A static-copy file of blast/prompts (yaml), parsed once."""
    return yaml.safe_load(read_prompt(*parts))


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
    """A headless turn answering a person's comment in an item's thread (``core.items.comment_work``)."""
    return turn_of(ctx.work) == COMMENT


def comment_system(ctx: RunContext) -> str:
    """The system prompt of a comment turn, for any role. It never asks for a REPORT: the final message is the comment."""
    ident = (f"You are {ctx.author}, answering a person's comment in the thread of item {ctx.item} of blast "
             f"task {ctx.task}.")
    return "\n\n".join([xml_section("identity", ident), xml_section("comment_protocol", read_prompt("comment_turn.md"))])


def comment_prompt(ctx: RunContext) -> str:
    """The first prompt of a comment turn: the new comment(s), oldest first. A resumed session knows the
    item and its question; a fresh one (``not ctx.resume``) is told what the thread is about."""
    work = thaw(ctx.work or {})
    reply, key = work.get("reply") or {}, work.get("item")
    blocks: List[str] = []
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
        blocks.append(xml_section("thread_context", lines, untrusted=True, item=key))
        blocks += _untrusted(("input_form", form_input_lines(work.get("form_inputs"))))
    unanswered = list(reply.get("earlier") or []) + [reply]
    lines = ["New comment:" if len(unanswered) == 1 else "New comments, oldest first:"]
    for c in unanswered:
        lines += ["", f"{c.get('author') or 'a person'} ({c.get('reply')}):", _indent(c.get("text") or "(empty)")]
    refs = expanded_lines(reply.get("expanded"))
    blocks.append(xml_section("new_comments", lines + ([""] + refs if refs else []), untrusted=True))
    if not ctx.resume:
        blocks.append(xml_section("read_hints",
                                  "Run `blast bb show` to read this item, and `blast bb ref <RECORD_ID>` for any board "
                                  "record (an id such as `t12.3`) or attached file (`refs/<TASK_ID>/...`), if you need more than this."))
    blocks.append(xml_section("turn_action", "Reply once, then stop. Your final message is posted as your comment."))
    return "\n\n".join(blocks)


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line if line else line for line in str(text).splitlines())


def _untrusted(*pairs: Tuple[str, List[str]]) -> List[str]:
    """Untrusted XML blocks of the ``(tag, lines)`` pairs that have lines."""
    return [xml_section(tag, lines, untrusted=True) for tag, lines in pairs if lines]


def task_lines(task_id: str, task: Mapping[str, Any]) -> List[str]:
    out = [f"Task {task_id}: {task.get('title') or task_id}"]
    out += declaration_lines(task.get("goal"), task.get("constraints"), task.get("refs"))
    said = summary_lines(task.get("summary"))
    return out + (["", "What the task's declaration says so far:"] + [_indent(l) for l in said] if said else [])


def declaration_lines(goal: Any, constraints: Any, refs: Any) -> List[str]:
    """The task declaration (docs/design/work-item-forms.md §4): ``Goal:``,
    ``Constraints:`` and ``Refs:``, each only when set."""
    out: List[str] = []
    if str(goal or "").strip():
        out += ["Goal:", _indent(str(goal).strip())]
    cons = [c for c in thaw(constraints) or [] if str(c).strip()]
    if cons:
        out += ["Constraints:"] + [f"- {c}" for c in cons]
    return out + ref_lines(refs)


def ref_lines(refs: Any) -> List[str]:
    refs = [r for r in thaw(refs) or [] if isinstance(r, Mapping)]
    if not refs:
        return []
    return ["Refs (`blast bb ref <value>` reads a record, task or file):"] + [f"- {ref_text(r)}" for r in refs]


def _report_head(a: Mapping[str, Any]) -> str:
    return f"- `{a.get('item')}` ({'REPORT ' + a['report'] if a.get('report') else 'no REPORT'}):"


def after_lines(after: Any) -> List[str]:
    after = thaw(after) or []
    if not after:
        return ["It waits for no other item."]
    out = ["What the items it waits for reported: the summary, the diff it made (`blast bb ref <diff>` to read it), "
           "its form, and any handoff (`blast bb ref <id>` for the record):"]
    for a in after:
        out += [_report_head(a)] + step_output_lines(a)
    return out


def previous_lines(previous: Any) -> List[str]:
    previous = thaw(previous)
    return ["What this item reported before this run (read a `diff:` with `blast bb ref <diff>`):",
            _report_head(previous)] + step_output_lines(previous)


# The summary of an agent's REPORT, shown first among the fields of its form.
SUMMARY_LINE = (f"- `summary` (text, required, at most {REPORT_SUMMARY_MAX_CHARS} chars): line 1 the title, "
                "each further line one point.")


def doc_example(form: Any) -> List[str]:
    """The ``blast bb report --form -`` command for ``form``: a ``<summary>`` section, then one section per
    required field (a choice shows its options as ``a|b``, a boolean ``true|false``); delegated fields are the harness's."""
    out = ["blast bb report --form - <<'EOF'", "<summary>", "<TITLE>", "- <POINT>", "</summary>"]
    for f in thaw(form) or []:
        if f.get("required") and f.get("type") != ROLE:
            options = f.get("options") or (("true", "false") if f.get("type") == "boolean" else ())
            out += [f"<{f['name']}>", "|".join(options) if options else "...", f"</{f['name']}>"]
    return out + ["EOF"]


def form_output_lines(form: Any, nxt: Any, document: bool = True) -> List[str]:
    """The fields this run fills and how its ``next`` is set (docs/design/work-item-forms.md §3.1, §4).
    ``document``: the run reports with ``--form -``; a director (False) passes its fields as arguments."""
    form, out = thaw(form) or [], []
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
            if f.get("equals") is not None:
                bits.append(f"must be {f['equals'] if isinstance(f['equals'], str) else json.dumps(f['equals'])}")
            out.append(f"- `{f['name']}` ({', '.join(bits)}){': ' + f['label'] if f.get('label') else ''}")
        for f in delegated:
            value = f.get("value")
            role = value.get("role") if isinstance(value, Mapping) else value or f.get("role")
            if f.get("phase") == "before":
                out.append(f"The harness delegates `{f['name']}` to {role} before implementation.")
                continue
            out.append(f"The harness delegates `{f['name']}` to {role} after you report: never pass it.")
        if document:
            out += ["Write one `<NAME>` ... `</NAME>` section per field, each tag alone on its line; the text between "
                    "is taken as it is, and an optional field may be left out:", "```bash", *doc_example(fields), "```"]
    if nxt not in (None, "", {}):
        out.append(f"The creator prefilled next = {json.dumps(thaw(nxt), ensure_ascii=False)}: it applies when "
                   f"you report; you do not choose it.")
    return out


def expanded_lines(expanded: Any) -> List[str]:
    """What the reply's tokens point at: an item's latest REPORT and handoff, or a ref to read. A
    ``[[ref]]`` that is not a ref (it has spaces) stays plain text: no line."""
    out = []
    for e in thaw(expanded) or []:
        ref = str(e.get("ref") or "")
        if e.get("item") and not e.get("report"):
            out.append(f"- `{ref}`: item `{e['item']}` has no REPORT yet.")
        elif e.get("item"):
            out += [f"- `{ref}`: the latest REPORT of `{e['item']}` ({e['report']}):"] + step_output_lines(e)
        elif ref and not any(c.isspace() for c in ref):
            out.append(f"- `{ref}`: read it with `blast bb ref {ref}`.")
    return ["What the reply points at:"] + out if out else []


def _discussion(items: Iterable[Mapping[str, Any]], default: str) -> List[str]:
    out = []
    for c in items:
        out += [f"- {c.get('author') or default}:" if default else f"- {c.get('reply')}{' (' + c['author'] + ')' if c.get('author') else ''}:",
                _indent(c.get("text") or "", "    ")]
    return out


def reply_lines(reply: Any, resumed: bool) -> List[str]:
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
    points = expanded_lines(reply.get("expanded"))
    return out + ["", str(reply["text"])] + ([""] + points if points else []) + ([] if resumed else ["", "Take this into account in the item's work."])


def yield_lines(yielded: Mapping[str, Any], resumed: bool, info: Optional[Mapping[str, Any]] = None) -> List[str]:
    """The return of a ``yield`` (``core.items.yield_return``), by child key, each ``{summary, refs, form}``
    under the child headline. Fresh runs get full prompts and choices."""
    yielded, info = thaw(yielded) or {}, thaw(info) or {}
    children, shown = info.get("children") or {}, {}
    for key, result in yielded.items():
        child = children.get(key) or {}
        fields = ("title",) if resumed else ("input_prompt", "choices")
        head = {k: child[k] for k in fields if child.get(k)}
        shown[key] = {**head, **result}
    yid = f" ({info['id']})" if info.get("id") else ""
    out = [f"Your yield{yid} is done. Results by child key:" if resumed else
           f"Earlier in this item, in a session you do not have, you yielded sub-items{yid}. They are done. "
           "Results by child key:", "",
           json.dumps(shown, indent=2, ensure_ascii=False) if shown else "(none: no sub-item returned a result)"]
    if info.get("omitted"):
        out += ["", "Not listed: intermediate steps of a sub-item's chain, and sub-items dropped other than by a person."]
    for flag, note in _data("yield_notes.yaml").items():
        if any(isinstance(v, Mapping) and v.get(flag) for v in yielded.values()):
            out += ["", note]
    return out + ([] if resumed else ["", "Take this into account in the item's work."])


def form_input_lines(inputs: Any) -> List[str]:
    """The set, locked form fields: ``- name: value — label``; [] when there is none."""
    inputs = thaw(inputs) or []
    out = ["Form inputs (locked):"] if inputs else []
    for f in inputs:
        v = f.get("value")
        text = ", ".join(str(x) for x in v) if isinstance(v, list) and not any(_is_file(x) for x in v) else value_text(v)
        label = f" — {f['label']}" if f.get("label") else ""
        out.append(f"- {f['name']}:{label}\n{_indent(text, '    ')}" if "\n" in text else f"- {f['name']}: {text}{label}")
    return out


def _form_blocks(work: Mapping[str, Any], document: bool = True) -> Tuple[List[str], List[str]]:
    """Keep instructions, supplied values and the executable report contract distinct."""
    prompt = work.get("input_prompt") or work.get("title")
    inputs = thaw(work.get("input_form")) or {}
    values = inputs.get("values", {})
    locked = form_input_lines([{**field, "value": values[field["name"]]} for field in inputs.get("fields", ())
                               if values.get(field["name"]) not in (None, "", [])])
    refs = ref_lines(work.get("refs"))
    # The run-specific output selection excludes disabled delegates.
    fields = [f for f in (work.get("output_form") or {}).get("fields", ())
              if f.get("type") != "role" or values.get(f["name"])]
    outputs = form_output_lines(fields, work.get("next"), document)
    descriptions = [f"- {name}: {text}" for name, text in (work.get("field_descriptions") or {}).items()]
    return (_untrusted(("input_prompt", [prompt] if prompt else []), ("field_descriptions", descriptions),
                       ("input_form", locked + refs)),
            [xml_section("output_form", outputs, untrusted=True)] if outputs else [])


def before_lines(before: Any) -> List[str]:
    """What the ``phase: before`` delegates (the tester) reported, then the files they changed, which the item must not change."""
    out = ["Delegates that ran before your first turn (their files are frozen: you may not change them):"]
    for b in thaw(before) or []:
        files = b.get("files") or []
        out += [_report_head(b)] + step_output_lines(b) + [f"    files: {', '.join(files) if files else '(none)'}"]
    return out


def handoff_lines(handoff: Any, after: Any, delegated: Any) -> List[str]:
    """What a delegation hands the run (``core.items.handoff_return``): for the item served, its delegate's
    halting verdict (or that the delegate blocked); for a delegate, the new report and its upstream."""
    handoff = thaw(handoff)
    if delegated:
        return [f"`{delegated}` reported again. Judge the work as it is now:", "", *after_lines(after)]
    out = ["Your report was not accepted yet. What came back, as {item: {summary, refs, form}}:", "",
           json.dumps(handoff, indent=2, ensure_ascii=False), ""]
    if any(isinstance(v, Mapping) and v.get("blocked") for v in (handoff or {}).values()):
        return out + ["Items marked \"blocked\": true could not be completed (reason = why): report again to have it "
                      "run once more, or report `--blocked`."]
    return out + ["Fix what it found within your item, verify again, then report."]


def _continuation_blocks(work: Mapping[str, Any], *, handoff: Optional[List[str]] = None) -> List[str]:
    """Untrusted blocks of a resumed turn: ``<handoff_return>``, ``<yield_return>``, ``<person_reply>``, each when present."""
    yielded, reply = thaw(work.get("yielded")), thaw(work.get("reply"))
    return _untrusted(("handoff_return", handoff or []),
                      ("yield_return", yield_lines(yielded, True, work.get("yield_info")) if yielded is not None else []),
                      ("person_reply", reply_lines(reply, True) if reply and reply.get("pending") and reply.get("ran") else []))


def worker_prompt(ctx: RunContext) -> str:
    """The first prompt of a worker item's run, whatever its role. A continuation that resumes the item's
    session gets only what is new, in causal order: handoff, yield return, person reply."""
    work = ctx.work or {}
    yielded = thaw(work.get("yielded"))
    handoff = (handoff_lines(work.get("handoff"), work.get("after"), work.get("delegated"))
               if work.get("handoff") is not None else None)
    if ctx.resume:
        cont = _continuation_blocks(work, handoff=handoff)
        if cont:
            return "\n\n".join(cont)
    inputs, outputs = _form_blocks(work)
    blocks = _untrusted(("task_context", task_lines(ctx.task, work.get("task") or {})))
    blocks += inputs + _untrusted(("upstream_reports", after_lines(work.get("after"))),
                                  ("before_reports", before_lines(work.get("before")) if work.get("before") else []))
    # A fresh session has not seen what this item itself reported before.
    previous = work.get("previous") if not ctx.resume else None
    blocks += outputs + _untrusted(("previous_report", previous_lines(previous) if previous else []),
                                   ("retry_guidance", retry_lines(work.get("retry_note"))),
                                   # a delegate's fresh run has the handoff in upstream_reports
                                   ("handoff_return", handoff if handoff and not work.get("delegated") else []),
                                   ("person_reply", reply_lines(work.get("reply"), False)),
                                   ("yield_return", yield_lines(yielded, False, work.get("yield_info")) if yielded is not None else []))
    return read_prompt("step_task.md").format(task=ctx.task, role=ctx.role, item=ctx.item or work.get("item"),
                                              details="\n\n".join(blocks))


def material_lines(materials: Any) -> List[str]:
    """``decision_materials`` as prompt lines ([] for none)."""
    mats = thaw(materials) or []
    out = ["The latest REPORT of each item this decision rests on, in full (cut where marked; `blast bb ref` reads the rest):"] if mats else []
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
                out += [head + ":"] + ([_indent(l, "      ") for l in f["text"].splitlines()] or ["      (empty)"])
            else:
                out.append(f"{head}: {f['note']}")
        out += [f"    {m[k]}" for k in ("diff", "cited") if m.get(k)]
    return out


def item_line(it: Mapping[str, Any]) -> str:
    after = f", after {', '.join(it['after'])}" if it.get("after") else ""
    line = f"- `{it.get('key')}` {it.get('role')}, {it.get('state')}{after}: {it.get('title')}"
    if it.get("result"):
        line += f"\n    {'blocked' if it.get('state') == 'blocked' else 'report'}: {it['result']}"
    d = diff_line(it.get("git"))
    return line + (f"\n    {d}" if d else "")


def total_line(total: Any) -> Optional[str]:
    """``task changes: N files, +a/-b across K steps`` (``task_total``), or None when nothing changed."""
    total = thaw(total) or {}
    if not total.get("files"):
        return None
    return (f"task changes: {_plural(len(total['files']), 'file')}, +{total.get('added') or 0}/-{total.get('deleted') or 0}"
            f" across {_plural(int(total.get('steps') or 0), 'step')} (each step's `diff:` ref has its part)")


def _director_blocks(ctx: RunContext, work: Mapping[str, Any], *middle: Tuple[str, List[str]], reply: Any = None,
                     kind: Optional[str] = None) -> List[str]:
    """The blocks of a fresh director prompt: task context (with spend), the ``middle`` pairs, every other
    item of the task, the person's reply, the decision materials, the form."""
    spend = work.get("spend") or {}
    cap = spend.get("max_cost_usd")
    task_ctx = task_lines(ctx.task, work.get("task") or {}) + [
        f"Spend: {_money(spend.get('cost_usd') or 0.0)}" + (f" of {_money(cap)}" if cap is not None else " (no budget set)")]
    me = ctx.item or work.get("item")
    items = [it for it in thaw(work.get("items") or []) if it.get("key") != me]
    item_lines = ["Items on the task:"] + ([item_line(it) for it in items] or ["(none yet)"]) + [total_line(work.get("total")) or ""]
    inputs, outputs = _form_blocks(work, document=False)
    blocks = _untrusted(("task_context", task_ctx))
    for tag, lines in middle:
        blocks += [xml_section(tag, lines, untrusted=True, **({"kind": kind} if tag == "wake_reason" else {}))]
    if (work.get("why") or {}).get("kind") == "message":
        # The instruction itself is already in input_prompt, including on a resumed session.
        who = (reply or {}).get("author") or "a person"
        person = [f"Message from {who} in input_prompt."] + expanded_lines((reply or {}).get("expanded"))
    else:
        person = reply_lines(reply, False) if reply else []
    blocks += _untrusted(("task_items", [l for l in item_lines if l]),
                         ("retry_guidance", retry_lines(work.get("retry_note"))),
                         ("person_reply", person),
                         ("decision_materials", material_lines(work.get("materials"))))
    if work.get("yielded") is not None:
        blocks += _untrusted(("yield_return", yield_lines(work["yielded"], False, work.get("yield_info"))))
    return blocks + inputs + outputs


def _guide_lines(why: Mapping[str, Any]) -> List[str]:
    guides = why.get("guides") or []
    if not guides:
        return []
    return ["Requests for guidance (answer with `blast bb report --answer KEY`):"] + [
        f"- `{g.get('key')}` from `{g.get('parent')}`: {g.get('title') or '(no title)'}" for g in guides
    ]


def _director_reply_prompt(ctx: RunContext, work: Mapping[str, Any], reply: Mapping[str, Any]) -> str:
    """A planner turn that answers a person's message (not an autonomous WAKE). Resumed, the session knows
    the task: the message and the items that reported since its last turn. Fresh: everything."""
    me = ctx.item or work.get("item")
    why = work.get("why") or {}
    guides = _untrusted(("guide_requests", _guide_lines(why)))
    close = " A person requested that you close this task." if why.get("side") == "close" else ""
    if ctx.resume and (reply.get("ran") or why.get("kind") == "message"):
        blocks = _continuation_blocks(work)
        if why.get("kind") == "message":
            # A shared session must still be told which item owns this turn.
            assignment = f"Answer this message as {ctx.role} on item `{me}`.{close}"
            blocks.insert(0, xml_section("assignment", assignment, task=ctx.task, item=me, role=ctx.role, kind="message"))
            blocks += _untrusted(("input_prompt", [work["input_prompt"]]),
                                 ("references", expanded_lines(reply.get("expanded"))))
        elif not blocks:
            blocks = _untrusted(("person_reply", reply_lines(reply, True)))
        by_key = {it.get("key"): it for it in thaw(work.get("items") or []) if it.get("key") != me}
        delta = [by_key[k] for k in thaw(work.get("changed") or []) if k in by_key]
        return "\n\n".join(blocks + guides + _untrusted(
            ("retry_guidance", retry_lines(work.get("retry_note"))),
            ("changed_items", ["Items that changed since your last turn:"] + [item_line(it) for it in delta]
             + [total_line(work.get("total")) or ""] if delta else []),
            ("decision_materials", material_lines(work.get("materials")))))
    blocks = _director_blocks(ctx, work, reply=reply) + guides
    required = _data("planner", "wake.yaml")["answer"] + close
    return read_prompt("planner", "plan_task.md").format(task=ctx.task, item=me, role=ctx.role or me, kind="message",
                                                         details="\n\n".join(blocks), required=required)


def director_prompt(ctx: RunContext) -> str:
    """The first prompt of a director item's run (the planner): the item's ``why``, the task's items and
    spend, and what its REPORT must contain."""
    work = ctx.work or {}
    reply = thaw(work.get("reply"))
    why = thaw(work.get("why")) or {}
    if why.get("kind") == "message" or (reply and reply.get("text") and reply.get("pending")):
        return _director_reply_prompt(ctx, work, reply or {})
    kind: str = why.get("kind") or "start"
    final = bool(work.get("final")) or kind == "over_budget"
    data = _data("planner", "wake.yaml")
    guides = why.get("guides") or []
    wake = [f"Why you were started ({kind}): {data['why'].get(kind, '')}".rstrip()]
    if why.get("scope"):
        wake.append(f"Thread: `{why['scope']}` (add its steps with parent `{why['scope']}`)")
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
    required = data["final"] if final else data["report"].get(kind, data["report"]["drained"])
    if guides and not final and kind != "guidance":
        required += " " + data["guides"]
    return read_prompt("planner", "plan_task.md").format(
        task=ctx.task, item=ctx.item or work.get("item"), role=ctx.role or ctx.item or work.get("item"), kind=kind,
        details="\n\n".join(_director_blocks(ctx, work, ("wake_reason", wake), kind=kind)), required=required)


__all__ = ["ITEM_KIND", "PROMPTS", "after_lines", "diff_line", "director_prompt", "form_input_lines", "form_output_lines",
           "declaration_lines", "decision_materials", "material_lines", "is_item_run", "item_line", "item_work", "expanded_lines", "ref_lines", "ref_text",
           "summary_lines", "doc_example", "value_text",
           "reply_lines", "read_prompt", "retry_lines", "retry_note", "step_gits", "step_output_lines",
           "task_lines", "task_total", "thaw", "total_line", "worker_prompt", "worker_system", "xml_section"]
