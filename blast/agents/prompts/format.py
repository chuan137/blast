"""Pure stateless formatters for blast prompts (no RunContext, no manifest_lines)."""
from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import yaml

from ...core.common import summary_points, summary_title, xml_section
from ...core.forms import ROLE, type_label
from ...core.items import Item, step_gits
from ...core.items.view import (
    _is_file, _plural, _yield_info, attached_files, diff_line, item_work, retry_note, summary_lines, task_total,
    tests_line, thaw,
)

PROMPTS = Path(str(files("blast_data"))) / "prompts"
ITEM_KIND = "item"  # ``work["kind"]`` of an item run (``harness.scheduler.item_work``)


def _money(value: Any) -> str:
    return f"${float(value):.2f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "-"


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line if line else line for line in str(text).splitlines())


def _untrusted(*pairs: Tuple[str, List[str]]) -> List[str]:
    """Untrusted XML blocks of the ``(tag, lines)`` pairs that have lines."""
    return [xml_section(tag, lines, untrusted=True) for tag, lines in pairs if lines]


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
        from ...setup.fleet import builtin_coding_fleet
        rdef = builtin_coding_fleet().roles.get(parts[0])
        if rdef is not None:
            return rdef.prompt.rstrip("\n")
    return p.read_text(encoding="utf-8").rstrip("\n")


@lru_cache(maxsize=None)
def _data(*parts: str) -> Dict[str, Any]:
    """A static-copy file of data/prompts (yaml), parsed once."""
    return yaml.safe_load(read_prompt(*parts))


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


def form_output_lines(form: Any, nxt: Any, descriptions: Optional[Mapping[str, str]] = None) -> List[str]:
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


def frozen_lines(before: Any) -> List[str]:
    """Files protected by an upstream step or before delegate."""
    out = ["Upstream tests are frozen. Do not change these files:"]
    for b in thaw(before) or []:
        files_list = b.get("files") or []
        out.append(f"- `{b.get('item')}` files: {', '.join(files_list) if files_list else '(none)'}")
    return out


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


def _guide_lines(why: Mapping[str, Any]) -> List[str]:
    guides = why.get("guides") or []
    if not guides:
        return []
    return ["Requests for guidance (answer with `blast bb report --answer KEY`):"] + [
        f"- `{g.get('key')}` from `{g.get('parent')}`: {g.get('title') or '(no title)'}" for g in guides
    ]


def _wake_lines(why: Mapping[str, Any], kind: str, data: Mapping[str, Any]) -> List[str]:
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
    return wake + _guide_lines(why)
