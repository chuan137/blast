"""What a run and its readers see of an item: ``item_work``, reply and yield expansion, summary lines.

Pure functions over task entries. It reads ``items``; ``items`` never imports it.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

from ..common import summary_points, summary_title, item_headline
from ..forms import ARTIFACT_REF_RE
from .model import BLOCKED, DELEGATE, DONE, DROP, ITEM, Item, REPORT, RETRY, YIELD
from .status import _Board
from .threads import _rfind, items_of, open_reply, observed_cursor, unobserved_guides
from .forms import _safe_schema, _spec, project_forms, step_gits
from .graph import diff_versions, flow_gates
from .state import folded
from .status import handoff_return, item_result, yield_return
from .predicates import directors_of, is_planned_item, run_cost

def thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    return [thaw(v) for v in value] if isinstance(value, (list, tuple)) else value

def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"

def _is_file(value: Any) -> bool:
    return isinstance(value, Mapping) and value.get("type") == "file" and isinstance(value.get("value"), str)

def _inline_text(value: Any) -> str:
    value = value.get("preview") if _is_file(value) else value
    return value if isinstance(value, str) else ""

def attached_files(entry: Mapping[str, Any]) -> List[str]:
    """The files a REPORT stored as field values or cited, in order."""
    values: List[Any] = []
    for value in (entry.get("form") or {}).values():
        values += value if isinstance(value, (list, tuple)) else [value]
    values += entry.get("refs") or []
    return list(dict.fromkeys(v["value"] for v in values
                              if isinstance(v, Mapping) and v.get("type") == "file" and isinstance(v.get("value"), str)))

def summary_lines(summary: Any) -> List[str]:
    title = summary_title(thaw(summary))
    return [title] + [f"- {p}" for p in summary_points(thaw(summary))] if title else []

def diff_line(git: Any) -> Optional[str]:
    git = thaw(git) or {}
    if not git.get("diff_ref") or not git.get("files"):
        return None
    return f"diff: {git['diff_ref']} ({_plural(len(git['files']), 'file')}, +{git.get('added') or 0}/-{git.get('deleted') or 0})"

def tests_line(form: Any) -> Optional[str]:
    form = thaw(form) or {}
    for name, value in form.items():
        m = ARTIFACT_REF_RE.search(_inline_text(value))
        if m:
            alone = [k for k in form if k.endswith("_stats")]
            stats = _inline_text(
                form.get(f"{name}_stats") if f"{name}_stats" in form else form[alone[0]] if len(alone) == 1 else None
            )
            return f"{m.group(1)}: {m.group(2)}" + (f" ({stats})" if stats.strip() else "")
    return None

def task_total(gits: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    done = [g for g in gits.values() if g.get("diff_ref") and g.get("files")]
    files = list(dict.fromkeys(f for g in done for f in g["files"]))
    return {
        "files": files, "added": sum(int(g.get("added") or 0) for g in done),
        "deleted": sum(int(g.get("deleted") or 0) for g in done), "steps": len(done),
    } if files else None

def _before_items(form_values: Mapping[str, Any]) -> List[str]:
    return [v["item"] for v in (form_values or {}).values()
            if isinstance(v, Mapping) and v.get("phase") == "before" and v.get("item")]

def _served_items(task: Mapping[str, Any], served: str, reports: Mapping[str, Any], *, individual: bool = False) -> List[str]:
    from ..delegation import container_of
    items = folded(task)
    scope = container_of(items, served)
    if scope and not individual:
        return [k for k, it in items.items() if it.get("parent") == scope and k in reports and is_planned_item(items, it)]
    seen: Dict[str, None] = {}

    def visit(key: str) -> None:
        if key not in seen and key in items:
            for a in items[key].get("after") or ():
                visit(a)
            seen[key] = None

    visit(served)
    return [k for k in seen if k in reports]

def _yield_info(task: Mapping[str, Any], key: str, yielded: Mapping[str, Any]) -> Dict[str, Any]:
    entries = task.get("entries") or ()
    rec_i = _rfind(entries, lambda r: r.get("action") == YIELD and r.get("item") == key)
    rec = entries[rec_i] if rec_i >= 0 else {}
    items = items_of(entries)
    delegates = {r.get("item") for r in entries if r.get("action") == DELEGATE and r.get("delegated_for")}
    children = {
        k: {"title": items[k].title, "input_prompt": items[k].input_prompt,
            "choices": {f.name: list(f.options) for f in _safe_schema(items[k]) if f.options}}
        for k in yielded if k in items
    }
    return {
        "id": rec.get("id"), "children": children,
        "omitted": any(it.parent == key and k not in yielded and k not in delegates for k, it in items.items()),
    }

def _reply(task: Mapping[str, Any], key: str, reports: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    from ..blackboard import _reply_refs
    got = open_reply(task, key)
    entries = task.get("entries") or ()
    if got is None:
        rec = next((r for r in entries if r.get("action") == ITEM and r.get("key") == key
                    and (r.get("why") or {}).get("kind") == "message"), None)
        if rec is None:
            return None
        got = {"reply": rec["id"], "text": rec["input_prompt"], "author": rec["author"],
               "pending": True, "ran": False, "refs": list(rec.get("refs") or ()), "earlier": [],
               "fresh": bool(rec["why"].get("fresh")), "side": rec["why"].get("side")}
    items, gits = items_of(entries), step_gits(entries)
    refs = list(dict.fromkeys(
        [r for e in got["earlier"] + [got] for r in _reply_refs(e.get("text") or "", items)]
        + [str(x.get("value")) for x in got["refs"] if isinstance(x, Mapping)]
    ))
    expanded: List[Dict[str, Any]] = []
    for r in refs:
        if r.startswith("@") and r[1:] in items:
            rep, git = reports.get(r[1:]) or {}, gits.get(r[1:])
            expanded.append({
                "ref": r, "item": r[1:], "report": rep.get("id"), "summary": rep.get("summary"),
                "refs": [x for x in rep.get("refs") or () if x.get("value") != rep.get("id")],
                **({"git": git} if git else {}),
            })
        else:
            expanded.append({"ref": r})
    return {**got, "expanded": expanded}

def retry_note(entries: Iterable[Mapping[str, Any]], key: str) -> Optional[Dict[str, Any]]:
    for rec in reversed(list(entries)):
        if (rec.get("action") == DROP and key in (rec.get("keys") or ())) or (
            rec.get("item") == key and rec.get("action") in (REPORT, YIELD, BLOCKED)
        ):
            return None
        if rec.get("item") == key and rec.get("action") == RETRY and not rec.get("comment"):
            text = rec.get("prompt")
            return {"retry": rec.get("id"), "author": rec.get("author"), "prompt": text} \
                if isinstance(text, str) and text.strip() else None
    return None

def _handoff_notes(task: Mapping[str, Any], item: Item, upstream: Iterable[str],
                   reports: Mapping[str, Mapping[str, Any]], *, rework: bool,
                   inlined: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The handoff notes a fresh run of ``item`` opens with: the latest REPORT of each item it waits for, its
    parent's YIELD that made it, and its own YIELD or, on rework, REPORT. ``inlined``: the items whose
    results the prompt already carries whole."""
    from ..handoff_note import render
    entries = task.get("entries") or ()
    records = [reports[k] for k in upstream if k in reports and k not in inlined and k != item.key]
    if item.parent:
        made = next((r for r in reversed(entries) if r.get("action") == YIELD and r.get("item") == item.parent
                     and item.key in (r.get("children") or ())), None)
        records += [made] if made else []
    own = next((r for r in reversed(entries)
                if r.get("item") == item.key and r.get("action") in (REPORT, YIELD, BLOCKED)), None)
    if own and (own.get("action") == YIELD or (rework and own.get("action") == REPORT)):
        records.append(own)
    return [{"id": r.get("id"), "item": r.get("item"), "action": r.get("action"),
             "title": summary_title(thaw(r.get("summary"))), "text": render(task, r)} for r in records]

def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = (),
              form_defaults: Optional[Mapping[str, Any]] = None,
              templates: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Build the full context dict handed to an item's first prompt."""
    from ..blackboard import headline
    entries = task.get("entries") or ()
    b = _Board(task, running)
    reports = {r.get("item"): r for r in entries if r.get("action") == REPORT}
    blocks = {r.get("item"): r for r in entries if r.get("action") == BLOCKED}
    gits = step_gits(entries)
    replaced: Dict[str, Optional[str]] = {}

    def report(key: str) -> Dict[str, Any]:
        rep, res, git = reports.get(key) or {}, item_result(task, key), gits.get(key)
        form = res["form"] or dict(rep.get("form") or {})
        return {
            "item": key, "report": rep.get("id"), "summary": res["summary"] or rep.get("summary"),
            "refs": res["refs"] or list(rep.get("refs") or ()),
            **({"git": git} if git else {}), **({"form": form} if form else {}),
        }

    woken = b.items.get(item.key) or {}
    wake = woken.get("wake") or item.why
    yielded = yield_return(task, item.key)
    # A queued message may be the first run to observe a worker's guide request.
    # Include it even when the wake was proposed before the guide arrived.
    if wake and not item.parent and item.role and not item.final:
        guides = unobserved_guides(task, item.role, director_roles=directors_of(task, item.role))
        if guides:
            wake = {**wake, "guides": guides}
    last_start = observed_cursor(entries, item.role if wake and not item.parent else item.key)
    changed = list(dict.fromkeys(
        r["item"] for r in entries[last_start + 1:]
        if r.get("action") in (REPORT, BLOCKED) and r.get("item") and r["item"] != item.key
    ))
    served = (woken.get("delegated_for") or {}).get("item")
    upstream = _served_items(task, served, reports, individual=item.parent == served) if served else list(item.after)
    gate = next((g for g in flow_gates(entries) if g["reviewer"] == item.key), None)
    reviewed = [k for k in gate["targets"] if b.state(k) == DONE] if gate else []
    briefs = []
    if gate or item.role == "reviewer":
        targets = reviewed if gate else upstream
        briefs = [{"key": k, "role": b.items[k].get("role"), "input_prompt": b.items[k]["input_prompt"]}
                  for k in targets if k in b.items and b.state(k) == DONE]
    upstream += [k for k in reviewed if k in reports and k not in upstream]
    if gate and gate["baseline"]:  # a re-review: a target unchanged since the last verdict shows no diff again
        versions = diff_versions(entries)
        since = {k: None if versions.get(k) == v["run"] else gate["increment"].get(k, gits.get(k))
                 for k, v in gate["baseline"].items()}
        # recorded diff file -> the one that replaces it in the "changes since your last run" (None: left out)
        replaced = {gits[k]["diff_ref"]: (g or {}).get("diff_ref")
                    for k, g in since.items() if (gits.get(k) or {}).get("diff_ref")}
        gits = {k: v for k, v in {**gits, **since}.items() if v}
    if served:
        before_dels = list(dict.fromkeys(
            k for key in (upstream or [served])
            for k in _before_items((b.items.get(key) or {}).get("form_values") or {}) if k in reports
        ))
        upstream = list(dict.fromkeys(before_dels + upstream))
    frozen = [k for k in b.bindings.get(item.key, {}).get("frozen_by", ()) if k in b.done]
    before = [{**report(k), "files": list((gits.get(k) or {}).get("files") or ())}
              for k in frozen + _before_items(woken.get("form_values") or {})]
    items_summary = []
    for key, it in b.items.items():
        state = b.state(key)
        rec = reports.get(key) if state == "done" else blocks.get(key) if state == "blocked" else None
        git = gits.get(key) if state == "done" else None
        items_summary.append({
            "key": key, "title": item_headline(it["input_prompt"], key), "role": it.get("role"), "after": list(it.get("after") or ()),
            "state": state, "result": headline(rec.get("summary")) if rec else None, **({"git": git} if git else {}),
        })
    reply = _reply(task, item.key, reports)
    if yielded is not None and reply and (item.why or {}).get("kind") == "message":
        reply.update(pending=False, ran=True)
    # The reports a director's decision rests on, listed in its prompt.
    materials: List[Dict[str, Any]] = []
    if wake or item.why or (reply or {}).get("pending"):
        wk = thaw(wake) or {}
        keys = (
            [s_.get("key") for s_ in wk.get("stops") or ()] + [bl.get("key") for bl in wk.get("blocked") or ()]
            + list(wk.get("dead_ends") or ()) + [c.get("item") for c in wk.get("challenged") or ()] + changed
        )
        materials = [report(k) for k in dict.fromkeys(keys)
                     if isinstance(k, str) and k != item.key and (k in reports or k in blocks)]
    from ..transfer import for_work
    schema = _safe_schema(item, templates, form_defaults)
    prefilled = _spec(item).prefilled() if schema else {}
    transfer = for_work(task, item.key, b.items, gits, last_start)
    for row in (transfer.get("changes") or {}).get("messages", ()) if replaced else ():
        row["refs"] = [{**r, "path": replaced.get(r["path"], r["path"])}
                       for r in row["refs"] if replaced.get(r["path"], r["path"])]
    handoff = handoff_return(task, item.key)
    return {
        "transfer": transfer,
        **({"reviewed_briefs": briefs} if briefs else {}),
        "kind": "item", "entry": None, "item": item.key, "title": item.title, "input_prompt": item.input_prompt,
        **project_forms(schema, woken.get("form_values")), "refs": [dict(r) for r in item.refs],
        "role": item.role, "template": item.template, "final": bool(woken.get("final")) or item.final,
        **({"why": dict(wake)} if wake else {}),
        "after": [report(k) for k in upstream], "before": before,
        **({"previous": report(item.key)} if item.key in reports else {}),
        "handoff": handoff, "delegated": served,
        "handoff_note": _handoff_notes(task, item, upstream, reports, rework=handoff is not None and not served,
                                       inlined={**(yielded or {}), **(handoff or {})}),
        "task": {
            "title": task.get("title"), "goal": task.get("goal"),
            "constraints": list(task.get("constraints") or ()),
            "refs": list(task.get("refs") or ()), "summary": task.get("summary"),
        },
        "items": items_summary, "materials": materials, "changed": changed,
        "ran_before": last_start >= 0, **({"own_git": gits[item.key]} if item.key in gits else {}),
        "retry_note": retry_note(entries, item.key), "reply": reply,
        "spend": {"cost_usd": round(run_cost(list(entries)), 4), "max_cost_usd": task.get("max_cost_usd")},
        "total": task_total(step_gits(entries)), "yielded": yielded,
        **({"yield_info": _yield_info(task, item.key, yielded)} if yielded is not None else {}),
        "reported": item.key in reports, "next": item.next,
        "field_descriptions": {f.name: f.instructions(prefilled, form_defaults) for f in schema},
    }
