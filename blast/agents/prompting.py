"""First prompts of work-item runs, built from what the scheduler hands the run (``item_work``).

A worker is told its item, the task, and what the items it waits for left (``step_output_lines``); a
director why it was started, every item of the task, the spend and what its REPORT must contain.
``blast bb show`` renders the same view. Static copy: data/prompts (step_task.md, planner/plan_task.md,
planner/wake.yaml, yield_notes.yaml).
"""
from __future__ import annotations

import json
import logging
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import yaml

from ..core.common import summary_points, summary_title, xml_section
from ..core.forms import ROLE, type_label
from ..core.items import view as _item_view
from ..core.runs import COMMENT, turn_of
from ..memory import index as memory_index
from ..policy import profile_capabilities
from ..setup import config
from ..core.items import Item, step_gits
from ..core.items.view import (
    _inline_text, _is_file, _plural, _yield_info, attached_files, diff_line, retry_note, summary_lines, task_total,
    tests_line, thaw,
)
from .manifest import failed, manifest_lines
from .runner import RunContext

log = logging.getLogger(__name__)
PROMPTS = Path(str(files("blast_data"))) / "prompts"
ITEM_KIND = "item"  # ``work["kind"]`` of an item run (``harness.scheduler.item_work``)



def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = (),
              form_defaults: Optional[Mapping[str, Any]] = None,
              templates: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """``core.item_view.item_work``."""
    return _item_view.item_work(item, task, running, form_defaults, templates)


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
        from ..setup.fleet import builtin_coding_fleet
        rdef = builtin_coding_fleet().roles.get(parts[0])
        if rdef is not None:
            return rdef.prompt.rstrip("\n")
    return p.read_text(encoding="utf-8").rstrip("\n")


@lru_cache(maxsize=None)
def _data(*parts: str) -> Dict[str, Any]:
    """A static-copy file of data/prompts (yaml), parsed once."""
    return yaml.safe_load(read_prompt(*parts))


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
    return "\n\n".join([xml_section("identity", ident), xml_section("comment_protocol", read_prompt("comment_turn.md")),
                        *ltm_index_sections(ctx)])


def comment_prompt(ctx: RunContext) -> str:
    """The first prompt of a comment turn: the new comment(s), oldest first. A resumed session knows the
    item and its question; a fresh one (``not ctx.resume``) is told what the thread is about."""
    ctx.disclosed.clear()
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
    refs = expanded_lines(reply.get("expanded"), ctx)
    blocks += _context_blocks(ctx, work)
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


def doc_example(form: Any) -> List[str]:
    """The ``blast bb report --form -`` command for ``form``: a ``<summary>`` section, then one section per
    required field (a choice shows its options as ``a|b``, a boolean ``true|false``); delegated fields are the harness's."""
    out = ["blast bb report --form - <<'EOF'", "<summary>", "<TITLE>", "- <POINT>", "</summary>"]
    for f in thaw(form) or []:
        if f.get("required") and f.get("type") != ROLE:
            options = f.get("options") or (("true", "false") if f.get("type") == "boolean" else ())
            out += [f"<{f['name']}>", "|".join(options) if options else "...", f"</{f['name']}>"]
    return out + ["EOF"]


def _append_description(lines: List[str], field: Mapping[str, Any], descriptions: Optional[Mapping[str, str]]) -> None:
    if description := (descriptions or {}).get(field["name"]):
        lines.append(_indent(description, "    "))


def form_output_lines(form: Any, nxt: Any, document: bool = True,
                      descriptions: Optional[Mapping[str, str]] = None) -> List[str]:
    """The fields this run fills and how its ``next`` is set (docs/design/work-item-forms.md §3.1, §4)."""
    form, out = thaw(form) or [], []
    if form:
        delegated = [f for f in form if f.get("type") == ROLE]
        fields = [f for f in form if f.get("type") != ROLE]
        if fields or delegated:
            out.append("Form outputs:")
        for f in fields:
            bits = [type_label(f.get("type", "text")), "required" if f.get("required") else "optional"]
            if f.get("options"):
                bits.append("one of " + "/".join(f["options"]))
            if f.get("matches"):
                bits.append(f"matches `{f['matches']}`")
            if f.get("equals") is not None:
                bits.append(f"must be {f['equals'] if isinstance(f['equals'], str) else json.dumps(f['equals'])}")
            out.append(f"- `{f['name']}` ({', '.join(bits)}){': ' + f['label'] if f.get('label') else ''}")
            _append_description(out, f, descriptions)
        for f in delegated:
            value = f.get("value")
            role = value.get("role") if isinstance(value, Mapping) else value or f.get("role")
            if f.get("phase") == "before":
                out.append(f"The harness delegates `{f['name']}` to {role} before implementation.")
            else:
                out.append(f"The harness delegates `{f['name']}` to {role} after you report: never pass it.")
            _append_description(out, f, descriptions)
    if nxt not in (None, "", {}):
        out.append(f"prefilled next = {json.dumps(thaw(nxt), ensure_ascii=False)}")
    return out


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


def _discussion(items: Iterable[Mapping[str, Any]], default: str) -> List[str]:
    out = []
    for c in items:
        out += [f"- {c.get('author') or default}:" if default else f"- {c.get('reply')}{' (' + c['author'] + ')' if c.get('author') else ''}:",
                _indent(c.get("text") or "", "    ")]
    return out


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


def _return_entry_lines(key: str, result: Mapping[str, Any], *, child: Optional[Mapping[str, Any]] = None,
                        resumed: bool = True) -> List[str]:
    """Compact bullet for one yield/handoff return entry (no raw JSON, skips empty values and lang metadata)."""
    child = child or {}
    head = child.get("title") if resumed else child.get("input_prompt")
    summary = thaw(result.get("summary"))
    title, points = summary_title(summary), summary_points(summary)
    status = ([f"blocked: {result.get('reason') or 'no reason given'}"] if result.get("blocked") else []) + (
        ["declined"] if result.get("declined") else [])
    body = f"{title} ({'; '.join(status)})" if title and status else (title or "; ".join(status))
    meta = f" ({head})" if head else ""
    lines = [f"- `{key}`{meta}: {body}" if body else f"- `{key}`{meta}"]
    if not resumed and child.get("choices"):
        lines.append("  choices: " + ", ".join(f"{k}=[{'/'.join(v)}]" for k, v in child["choices"].items()))
    lines += [f"  - {p}" for p in points]

    def _fmt_file(name: str, val: Mapping[str, Any]) -> str:
        c = val.get("chars")
        sz = f" ({int(c)} B)" if isinstance(c, (int, float)) and not isinstance(c, bool) and c < 1000 else (
            f" ({c / 1000:.1f} kB)" if isinstance(c, (int, float)) and not isinstance(c, bool) else "")
        prev = str(val.get("preview") or "").strip()
        return f"  {name}{sz}: `{val['value']}`" + (f" — {prev}" if prev else "")

    for name, value in (thaw(result.get("form")) or {}).items():
        if name in ("lang", "output_lang") or value in (None, "", [], {}):
            continue
        if _is_file(value):
            lines.append(_fmt_file(name, value))
        elif isinstance(value, list) and any(_is_file(x) for x in value):
            lines += [_fmt_file(name, x) if _is_file(x) else f"  {name}: {x}" for x in value if x not in (None, "", [], {})]
        elif isinstance(value, list):
            lines.append(f"  {name}: {', '.join(str(x) for x in value)}")
        else:
            lines.append(f"  {name}: {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}")
    refs = [ref_text(r) for r in (thaw(result.get("refs")) or ())
            if isinstance(r, Mapping) and r.get("type") != "file" and r.get("value")]
    if refs:
        lines.append(f"  refs: {', '.join(refs)}")
    return lines


def yield_lines(yielded: Mapping[str, Any], resumed: bool, info: Optional[Mapping[str, Any]] = None) -> List[str]:
    """The return of a ``yield`` (``core.items.yield_return``), compactly by child key (no raw JSON)."""
    yielded, info = thaw(yielded) or {}, thaw(info) or {}
    children = info.get("children") or {}
    yid = f" ({info['id']})" if info.get("id") else ""
    header = (f"Yield{yid} done:" if resumed else
              f"Earlier in this item (new session), yielded sub-items{yid} finished:")
    out = [header]
    if not yielded:
        out.append("(none: no sub-item returned a result)")
    else:
        for key, result in yielded.items():
            if isinstance(result, Mapping):
                out.extend(_return_entry_lines(key, result, child=children.get(key), resumed=resumed))
            else:
                out.append(f"- `{key}`: {result}")
    if info.get("omitted"):
        out += ["", "Not listed: intermediate steps of a sub-item's chain, and sub-items dropped other than by a person."]
    for flag, note in _data("yield_notes.yaml").items():
        if any(isinstance(v, Mapping) and v.get(flag) for v in yielded.values()):
            out += ["", note]
    return out + ([] if resumed else ["", "Take this into account in the item's work."])


def form_input_lines(inputs: Any, descriptions: Optional[Mapping[str, str]] = None) -> List[str]:
    """Render locked inputs with their values and instructions."""
    inputs = thaw(inputs) or []
    out = ["Form inputs (locked):"] if inputs else []
    for f in inputs:
        v = f.get("value")
        if v in (None, "", []):
            text = "(disabled)" if f.get("type") == ROLE else "(unset)"
        elif isinstance(v, list) and not any(_is_file(x) for x in v):
            text = ", ".join(str(x) for x in v)
        else:
            text = value_text(v)
        label = f" — {f['label']}" if f.get("label") else ""
        out.append(f"- {f['name']}:{label}\n{_indent(text, '    ')}" if "\n" in text else f"- {f['name']}: {text}{label}")
        _append_description(out, f, descriptions)
    return out


def _input_ref_label(ref: Mapping[str, Any], ctx: Optional[RunContext]) -> str:
    label = ref_text(ref)
    value = str(ref.get("value") or "")
    if ctx is not None and value.startswith(f"refs/{ctx.task}/") and ".." not in value.split("/"):
        try:
            from ..setup.projects import load_project, resolve_task_ref
            from . import ref_index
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


def frozen_lines(before: Any) -> List[str]:
    """Files protected by an upstream step or before delegate."""
    out = ["Upstream tests are frozen. Do not change these files:"]
    for b in thaw(before) or []:
        files = b.get("files") or []
        out.append(f"- `{b.get('item')}` files: {', '.join(files) if files else '(none)'}")
    return out


def handoff_lines(handoff: Any, delegated: Any) -> List[str]:
    """What a delegation hands the run (``core.items.handoff_return``), compactly without raw JSON."""
    handoff = thaw(handoff)
    if delegated:
        return [f"`{delegated}` reported again. Judge the work as it is now: see `<materials>`."]
    any_blocked = any(isinstance(v, Mapping) and v.get("blocked") for v in (handoff or {}).values())
    header = ("Your report was not accepted yet. Items marked blocked could not be completed — report again to "
              "have them run once more, or report `--blocked`:" if any_blocked else
              "Your report was not accepted yet. Fix what it found within your item, verify again, then report:")
    out = [header]
    for key, result in (handoff or {}).items():
        if isinstance(result, Mapping):
            out.extend(_return_entry_lines(key, result, resumed=True))
        else:
            out.append(f"- `{key}`: {result}")
    return out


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


def _changes_lines(ctx, work, transfer):
    """The catch-up rows (lines, ids shown): newest complete entries first within a size bound."""
    from ..setup.projects import load_project
    from .ref_index import format_diff, summarize_diff

    delta = transfer.get("changes")
    if not delta:
        return [], []
    from .context import covered_ids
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
    from .context import context_lines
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
        if cont:  # what it waits for stays listed, with or without an increment: the full diffs are the fallback
            found = any(failed(v) for v in (thaw(work.get("handoff")) or {}).values())
            listed = (material_blocks(ctx, work) if work.get("after") or ctx.increment or found or work.get("transfer")
                      else _context_blocks(ctx, work))
            rulings = [b for b in listed if b.startswith("<ruling")]
            materials = [b for b in listed if not b.startswith("<ruling")]
            if work.get("transfer") and (handoff or yielded is not None):
                assignment = xml_section("assignment", f"Continue item `{ctx.item}`.", task=ctx.task,
                                         item=ctx.item, role=ctx.role)
                return "\n\n".join([assignment] + rulings + cont + frozen + materials)
            return "\n\n".join(rulings + cont + frozen + materials)
    inputs, outputs = _form_blocks(work, ctx=ctx)
    if not work.get("delegated"):
        _returned(ctx, work.get("handoff"))
    _returned(ctx, yielded)
    blocks = inputs + frozen
    if work.get("reviewed_briefs"):
        lines = ["Reviewed work:"]
        for brief in work["reviewed_briefs"]:
            lines.extend([f"{brief['key']} ({brief['role']})", brief["input_prompt"]])
        blocks.append(xml_section("reviewed_briefs", lines, untrusted=True))
    focus = _untrusted(
        # A delegate's fresh run reads what it judges in materials.
        ("handoff_return", handoff if handoff and not work.get("delegated") else []),
        ("person_reply", reply_lines(work.get("reply"), False, ctx)),
        # A compacted session is the one that yielded: it is not told it does not have it.
        ("yield_return", yield_lines(yielded, ctx.compacted, work.get("yield_info")) if yielded is not None else []))
    listed = material_blocks(ctx, work)
    rulings = [b for b in listed if b.startswith("<ruling")]
    materials = [b for b in listed if not b.startswith("<ruling")]
    blocks = blocks + rulings + focus + materials + outputs
    return read_prompt("step_task.md").format(task=ctx.task, role=ctx.role, item=ctx.item or work.get("item"),
                                              details="\n\n".join(blocks))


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


def _spend_line(spend: Mapping[str, Any]) -> str:
    cap = spend.get("max_cost_usd")
    return f"Spend: {_money(spend.get('cost_usd') or 0.0)}" + (f" of {_money(cap)}" if cap is not None else " (no budget set)")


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


def _director_blocks(ctx: RunContext, work: Mapping[str, Any], *middle: Tuple[str, List[str]], reply: Any = None,
                     kind: Optional[str] = None) -> List[str]:
    """The blocks of a fresh director prompt: task context (with spend), the ``middle`` pairs, every other
    item of the task, the person's reply, the materials list, the form."""
    spend = work.get("spend") or {}
    task_ctx = task_lines(ctx.task, work.get("task") or {}) + [_spend_line(spend)]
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
        person = [f"Message from {who} in input_prompt."] + expanded_lines((reply or {}).get("expanded"), ctx)
    else:
        person = reply_lines(reply, False, ctx) if reply else []
    blocks += _untrusted(("task_items", [l for l in item_lines if l]),
                         ("person_reply", person))
    if work.get("yielded") is not None:
        _returned(ctx, work["yielded"])
        blocks += _untrusted(("yield_return", yield_lines(work["yielded"], False, work.get("yield_info"))))
    blocks += material_blocks(ctx, work)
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
    if why.get("conversation_id") or why.get("anchor_item"):
        from .buddy import topic_history
        from ..setup.projects import load_project
        history = topic_history(load_project(Path(ctx.home), ctx.project), ctx.task,
                                why.get("conversation_id"), why.get("anchor_item"),
                                records=(ctx.board_state or {}).get("entries", []), before=me)
        if history:
            guides += _untrusted(("topic_history", ["Discussion only. Follow the current message in input_prompt.", history]))
    close = " A person requested that you close this task." if why.get("side") == "close" else ""
    if ctx.resume and not ctx.compacted and (reply.get("ran") or why.get("kind") == "message"):
        blocks = _continuation_blocks(ctx, work)
        if why.get("kind") == "message":
            # A shared session must still be told which item owns this turn.
            assignment = f"Answer this message as {ctx.role} on item `{me}`.{close}"
            blocks.insert(0, xml_section("assignment", assignment, task=ctx.task, item=me, role=ctx.role, kind="message"))
            blocks += _untrusted(("input_prompt", [work["input_prompt"]]),
                                 ("references", expanded_lines(reply.get("expanded"), ctx)))
        elif not blocks:
            blocks = _untrusted(("person_reply", reply_lines(reply, True, ctx)))
        return "\n\n".join(blocks + guides + _untrusted(
            ("changed_items", _changed_items_lines(work, me)))
            + material_blocks(ctx, work))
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
        blocks = [
            xml_section("assignment", f"Direct blast task {ctx.task}: you run its {role} item `{me}` ({kind}).",
                        task=ctx.task, item=me, role=role, kind=kind),
            *_untrusted(("wake_reason", wake)),
            *yield_block,
            *_untrusted(("changed_items", _changed_items_lines(work, me, exclude=yield_keys))),
            *material_blocks(ctx, work),
        ]
        if final:
            blocks.append(xml_section("turn_requirement", data["final"]))
        elif guides:
            blocks.append(xml_section("turn_requirement",
                                      data["report"]["guidance"] if kind == "guidance" else data["guides"]))
        return "\n\n".join(blocks)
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
    from ..core import gittree
    from ..setup.projects import load_project
    from . import review, runs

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


__all__ = ["ITEM_KIND", "PROMPTS", "preview_context", "after_lines", "diff_line", "director_prompt", "form_input_lines", "form_output_lines",
           "declaration_lines", "material_blocks", "is_item_run", "item_line", "item_work", "expanded_lines", "ref_lines", "ref_text",
           "summary_lines", "doc_example", "value_text",
           "reply_lines", "read_prompt", "retry_lines", "retry_note", "step_gits", "step_output_lines",
           "task_lines", "task_total", "thaw", "total_line", "worker_prompt", "worker_system", "xml_section"]
