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
from ..core.blackboard import _reply_refs
from ..core.items import BLOCKED, REPORT, RETRY, Item, item_state, items_of, open_reply, run_cost
from .runner import RunContext

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
ITEM_KIND = "item"  # ``work["kind"]`` of an item run (``harness.scheduler.item_work``)
COMMENT_KIND = "comment"  # ``work["kind"]`` of a comment turn on a question (a ``human`` item)


def item_work(item: Item, task: Mapping[str, Any], running: Iterable[str] = ()) -> Dict[str, Any]:
    """What an item run is given for its first prompt: the item, the task it is on, the REPORTs
    (summary and refs) of the items it waits for, every item of the task with its state and a
    one-line result, the spend against the task budget, and ``reply``: the person's reply the run
    answers (``_reply``), or None. The task is read as it was when the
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
            "items": items, "retry_note": note, "reply": _reply(task, item.key, reports),
            "spend": {"cost_usd": round(run_cost(list(entries)), 4), "max_cost_usd": task.get("max_cost_usd")}}


def _reply(task: Mapping[str, Any], key: str,
           reports: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """``core.items.open_reply`` with its tokens resolved: ``expanded`` holds, for each ``@KEY``
    and ``[[REF]]`` of the reply and the earlier replies (the records' ``refs``, plus the text's
    tokens for records written without them), ``{"ref": "@KEY", "item", "report", "summary",
    "refs"}`` (the item's latest REPORT, its fields None when it has none) or ``{"ref": REF}``."""
    got = open_reply(task, key)
    if got is None:
        return None
    items = items_of(task.get("entries") or [])
    refs: List[str] = []
    for r in list(got["refs"]) + [x for e in got["earlier"] + [got] for x in _reply_refs(e.get("text") or "", items)]:
        if r not in refs:
            refs.append(r)
    expanded = []
    for r in refs:
        if r.startswith("@") and r[1:] in items:
            rep = reports.get(r[1:]) or {}
            expanded.append({"ref": r, "item": r[1:], "report": rep.get("id"), "summary": rep.get("summary"),
                             "refs": [x for x in rep.get("refs") or [] if x != rep.get("id")]})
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
    return (PROMPTS.joinpath(*parts)).read_text(encoding="utf-8").rstrip("\n")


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
    return (f"You are {ctx.author}, answering a person's comment in the thread of item {ctx.item} of blast "
            f"task {ctx.task}.\n\n{read_prompt('comment_turn.md')}")


_WAITS = {"asked": "it asked a person a question and waits for their answer",
          "approval": "it reported and waits for a person's approval"}


def comment_prompt(ctx: RunContext) -> str:
    """The first prompt of a comment turn: the new comment(s), oldest first. A resumed session
    already knows the item and its question; a fresh one (``not ctx.resume``) is told what the
    thread is about and how to read the rest from the board. ``work["root"]`` (``core.items.root_kind``)
    says how the item waits: ``asked``, ``approval``, or ``question`` (a legacy ``human`` item)."""
    work = thaw(ctx.work or {})
    reply = work.get("reply") or {}
    key, root = work.get("item"), work.get("root")
    out: List[str] = []
    if root in _WAITS:
        if ctx.resume:
            out += [f"A person commented on the thread of item `{key}` ({_WAITS[root]}). Answer the comment; "
                    f"do not redo the item's work.", ""]
        else:
            out.append(f"You are starting a new session. The thread is on item `{key}` "
                       f"({work.get('title') or key}) of the task: {_WAITS[root]}. Read what you need from the "
                       f"board before you answer (`blast bb show` shows the item).")
            if work.get("report"):
                files = "".join(f", then `blast bb ref {r}`" for r in work.get("report_refs") or [])
                out += ["", f"The item's result is board record `{work['report']}`: read it first with "
                            f"`blast bb ref {work['report']}`{files}."]
            if root == "asked" or reply.get("question"):
                out += ["", "The question:", _indent(work.get("question") or "(no text)")]
            out.append("")
    elif not ctx.resume:
        if work.get("by"):
            out.append(f"You are starting without the earlier conversation. The question thread is "
                       f"`{key}`, asked by item `{work['by']}`.")
        else:
            out.append(f"You are starting a new session. The question thread is `{key}`: a person "
                       f"wrote this question; no item of the task asked it, and you have not worked on this task "
                       f"in this session. Read what you need from the board before you answer.")
        out += ["", "The question:", _indent(work.get("question") or "(no text)"), ""]
    if not ctx.resume and work.get("under"):
        out += [f"The item hangs under board message `{work['under']}`: read it first with "
                f"`blast bb ref {work['under']}`."]
        out += [f"Attached to it: `{r}`, read it with `blast bb ref {r}`." for r in work.get("under_refs") or ()]
        out.append("")
    unanswered = list(reply.get("earlier") or []) + [reply]
    out.append("New comment:" if len(unanswered) == 1 else "New comments, oldest first:")
    for c in unanswered:
        out += ["", f"{c.get('author') or 'a person'} ({c.get('reply')}):", _indent(c.get("text") or "(empty)")]
    refs = expanded_lines(reply.get("expanded"))
    if refs:
        out += [""] + refs
    if not ctx.resume:
        out += ["", "Run `blast bb show` to read this item, and `blast bb ref <id>` for any board "
                    "record (an id such as `t12.3`) or attached file (`refs/...`), if you need more than this."]
    out += ["", "Reply once, then stop. Your final message is posted as your comment."]
    return "\n".join(out)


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


END_TURN = ("End this turn as before: `blast bb report` (a new REPORT supersedes your earlier one), "
            "or `blast bb report --ask` / `--blocked`.")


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
            hand = f"; handoff: {', '.join(e['refs'])}" if e.get("refs") else ""
            out.append(f"- `{ref}`: the latest REPORT of `{e['item']}` ({e['report']}{hand}):")
            out.append(_indent(e.get("summary") or "(no summary)", "    "))
        elif ref and not any(c.isspace() for c in ref):
            out.append(f"- `{ref}`: read it with `blast bb ref {ref}`.")
    return ["What the reply points at:"] + out if out else []


def reply_lines(reply: Any, resumed: bool) -> List[str]:
    """A person's reply on the item, for the run that answers it (``item_work``'s ``reply``):
    replies written before it since the item's last run, the reply, what its tokens point at.
    Resumed, the session knows the item and its question: only the reply and how to end the
    turn. Fresh, a section of the worker prompt, with the question the reply answers."""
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
    out += ["", str(reply["text"]), ""]
    points = expanded_lines(reply.get("expanded"))
    if points:
        out += points + [""]
    out.append(END_TURN if resumed else "Take this into account in the item's work.")
    return out


def worker_prompt(ctx: RunContext) -> str:
    """The first prompt of a worker item's run, whatever its role. A reply turn that resumes the
    item's session gets only the reply (``reply_lines``)."""
    work = ctx.work or {}
    reply = work.get("reply")
    if ctx.resume and reply and reply.get("pending") and reply.get("ran"):
        return "\n".join(reply_lines(reply, True))
    lines = task_lines(ctx.task, work.get("task") or {})
    lines += ["", "The item's payload:"] + payload_lines(work.get("payload"))
    lines += [""] + after_lines(work.get("after"))
    guidance = retry_lines(work.get("retry_note"))
    if guidance:
        lines += [""] + guidance
    given = reply_lines(reply, False)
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
           "expanded_lines", "payload_lines", "reply_lines", "read_prompt", "retry_lines", "retry_note", "task_lines", "thaw", "worker_prompt"]
