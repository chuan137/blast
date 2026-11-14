"""First prompts of work-item runs, built from what the scheduler hands the run (``item_work``).

An item run starts knowing what to do, without a "read it with ``blast bb show``" turn:

    worker    the item's title and payload, the task's target and constraints, and the REPORT
              summaries (with refs) of the items it waits for
    director  why it was started (``why`` in its payload: the kind and the blocked items with
              their reasons), every item of the task with its state and one-line result, the
              spend against the budget, and what its REPORT must contain for this kind

``item_work`` builds what the scheduler hands an item run; ``blast bb show`` renders the same
view. Templates: blast/prompts/step_task.md (workers) and blast/prompts/planner/plan_task.md.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from ..core import headline
from ..core.items import BLOCKED, REPORT, RETRY, Item, item_state, items_of, pending_answer, run_cost
from .runner import RunContext

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
ITEM_KIND = "item"  # ``work["kind"]`` of an item run (``harness.scheduler.item_work``)


def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = ()) -> Dict[str, Any]:
    """What an item run is given for its first prompt: the item, the task it is on, the REPORTs
    (summary and refs) of the items it waits for, every item of the task with its state and a
    one-line result, and the spend against the task budget. The task is read as it was when the
    item was started; a director starts only when nothing else runs, so its states are current.
    ``running``: the running item keys, for the states (``blast bb show`` passes them)."""
    entries = task.get("entries") or []
    reports = {r.get("item"): r for r in entries if r.get("action") == REPORT}
    blocks = {r.get("item"): r for r in entries if r.get("action") == BLOCKED}

    def report(key: str) -> Dict[str, Any]:
        rep = reports.get(key) or {}
        return {"item": key, "report": rep.get("id"), "summary": rep.get("summary"),
                "refs": list(rep.get("refs") or [])}

    def line(key: str, state: str) -> Optional[str]:
        rec = reports.get(key) if state == "done" else blocks.get(key) if state == "blocked" else None
        return headline(rec.get("reason") or rec.get("summary") or "") if rec else None

    running = set(running)
    note = retry_note(entries, item.key)
    items = []
    for key, it in items_of(entries).items():
        state = item_state(task, key, running)
        items.append({"key": key, "title": it.title, "role": it.role, "after": list(it.after),
                      "state": state, "result": line(key, state)})
    return {"kind": "item", "entry": None, "item": item.key, "title": item.title, "role": item.role,
            "final": item.final, "payload": item.payload, "after": [report(k) for k in item.after],
            "task": {"title": task.get("title"), "target": task.get("target"),
                     "description": task.get("description"),
                     "constraints": list(task.get("constraints") or [])},
            "items": items, "retry_note": note, "answer": pending_answer(entries, item.key),
            "spend": {"cost_usd": round(run_cost(list(entries)), 4), "max_cost_usd": task.get("max_cost_usd")}}


def retry_note(entries: Iterable[Mapping[str, Any]], key: str) -> Optional[Dict[str, Any]]:
    """The note a person left on the latest RETRY of item ``key`` (``prompt``, with the RETRY's id
    and author), when no BLOCKED of the item came after it; None otherwise."""
    for rec in reversed(list(entries)):
        if rec.get("item") != key:
            continue
        if rec.get("action") == BLOCKED:
            return None
        if rec.get("action") == RETRY:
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
    return (PROMPTS.joinpath(*parts)).read_text(encoding="utf-8").rstrip("\n")


def is_item_run(ctx: RunContext) -> bool:
    """A run of a work item, as opposed to a turn of the turn loop on a task driven by hand."""
    return (ctx.work or {}).get("kind") == ITEM_KIND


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
    if task.get("target"):
        out.append(f"Target: {task['target']}")
    if task.get("constraints"):
        out.append("Constraints:")
        out += [f"- {c}" for c in task["constraints"]]
    if task.get("description"):
        out += ["", str(task["description"])]
    return out


def payload_lines(payload: Any) -> List[str]:
    payload = thaw(payload)
    if payload in (None, "", {}, []):
        return ["(empty)"]
    if isinstance(payload, str):
        return [payload]
    if isinstance(payload, dict) and all(isinstance(v, (str, int, float)) for v in payload.values()):
        out = []
        for k, v in payload.items():
            text = str(v)
            out.append(f"- {k}: {text}" if "\n" not in text else f"- {k}:\n{_indent(text, '    ')}")
        return out
    return [json.dumps(payload, indent=2, ensure_ascii=False)]


def after_lines(after: Any) -> List[str]:
    after = thaw(after) or []
    if not after:
        return ["It waits for no other item."]
    out = ["What the items it waits for reported (`blast bb ref <id>` for the record, "
           "`blast bb ref refs/<file>` for a handoff):"]
    for a in after:
        refs = [r for r in a.get("refs") or [] if r != a.get("report")]
        where = f"REPORT {a['report']}" if a.get("report") else "no REPORT"
        if refs:
            where += f"; refs: {', '.join(refs)}"
        out.append(f"- `{a.get('item')}` ({where}):")
        out.append(_indent(a.get("summary") or "(no summary)", "    "))
    return out


def answer_lines(answer: Any, resumed: bool) -> List[str]:
    """The person's answer to the item's question. A resumed session already knows the question."""
    if not answer or not answer.get("text"):
        return []
    who = f" ({answer['author']})" if answer.get("author") else ""
    if resumed:
        return [f"A person answered your question{who}:", "", str(answer["text"]), "",
                "Continue the item with this answer and end it as before (REPORT, or --ask / --blocked again)."]
    return [f"You asked a person: {answer.get('question') or '(question not recorded)'}",
            f"The answer{who}: {answer['text']}",
            "Continue the item with this answer (the earlier session could not be resumed)."]


def worker_prompt(ctx: RunContext) -> str:
    """The first prompt of a worker item's run, whatever its role. A run that resumes the session
    of an answered ASK gets only the answer."""
    work = ctx.work or {}
    if ctx.resume and work.get("answer"):
        return "\n".join(answer_lines(work["answer"], True))
    lines = task_lines(ctx.task, work.get("task") or {})
    lines += ["", "The item's payload:"] + payload_lines(work.get("payload"))
    lines += [""] + after_lines(work.get("after"))
    guidance = retry_lines(work.get("retry_note"))
    if guidance:
        lines += [""] + guidance
    given = answer_lines(work.get("answer"), False)
    if given:
        lines += [""] + given
    return read_prompt("step_task.md").format(task=ctx.task, role=ctx.role, item=ctx.item or work.get("item"),
                                              title=work.get("title") or "", details="\n".join(lines))


# -- directors -------------------------------------------------------------------------------

_WHY = {
    "start": "The task has no items yet.",
    "drained": "Every item of the task is done or dropped.",
    "stuck": "Some items are blocked (below), so the work that waits on them cannot start.",
    "over_budget": "The task has spent its budget.",
}

_REPORT = {
    "start": ("Plan the work. End with one REPORT: `blast bb report --summary \"...\" --items '[...]'` with "
              "the items to run, or `--close RESOLVED|ABANDONED` if there is nothing to do."),
    "drained": ("Judge the reports against the task's target. End with one REPORT: `--close RESOLVED` when the "
                "target is met, `--items` for the work still needed, or `--close ABANDONED` when it cannot "
                "be met."),
    "stuck": ("End with one REPORT that settles every blocked item: `--retry KEY[,KEY]` runs a blocked item "
              "again as it is (it keeps its key and its dependants). Every blocked item you do not retry is "
              "dropped, with its dependants, when the REPORT is written: add what should replace it under a "
              "new key with `--items`. Or `--close` the task."),
}

_FINAL = ("This item is final: your REPORT must close the task, `--close BUDGET_LIMITED`, or `--close RESOLVED` "
          "if the target is already met. `--items` and `--retry` are refused.")


def _money(value: Any) -> str:
    return f"${float(value):.2f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "-"


def item_line(it: Mapping[str, Any]) -> str:
    after = f", after {', '.join(it['after'])}" if it.get("after") else ""
    line = f"- `{it.get('key')}` {it.get('role')}, {it.get('state')}{after}: {it.get('title')}"
    if it.get("result"):
        line += f"\n    {'blocked' if it.get('state') == 'blocked' else 'report'}: {it['result']}"
    return line


def director_prompt(ctx: RunContext) -> str:
    """The first prompt of a director item's run (the planner): ``why`` from its payload, the
    task's items and spend, and what its REPORT must contain."""
    work = ctx.work or {}
    payload = thaw(work.get("payload")) or {}
    why = (payload.get("why") if isinstance(payload, dict) else None) or {}
    kind: str = why.get("kind") or "start"
    final = bool(work.get("final")) or kind == "over_budget"
    spend = work.get("spend") or {}
    lines = task_lines(ctx.task, work.get("task") or {})
    cap = spend.get("max_cost_usd")
    lines.append(f"Spend: {_money(spend.get('cost_usd') or 0.0)}"
                 + (f" of {_money(cap)}" if cap is not None else " (no budget set)"))
    lines += ["", f"Why you were started ({kind}): {_WHY.get(kind, '')}".rstrip()]
    blocked = why.get("blocked") or []
    if blocked:
        lines.append("Blocked items:")
        lines += [f"- `{b.get('key')}` ({b.get('role')}): {b.get('reason') or 'no reason given'}" for b in blocked]
    items = [it for it in thaw(work.get("items") or []) if it.get("key") != (ctx.item or work.get("item"))]
    lines += ["", "Items on the task:"] + ([item_line(it) for it in items] or ["(none yet)"])
    required = _FINAL if final else _REPORT.get(kind, _REPORT["drained"])
    return read_prompt("planner", "plan_task.md").format(
        task=ctx.task, item=ctx.item or work.get("item"), kind=kind, details="\n".join(lines), required=required)


__all__ = ["ITEM_KIND", "PROMPTS", "after_lines", "director_prompt", "is_item_run", "item_line", "item_work",
           "answer_lines", "payload_lines", "read_prompt", "retry_lines", "retry_note", "task_lines", "thaw", "worker_prompt"]
