"""blast CLI: comm commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from ..core import (
    BlastEngine,
    entry_text,
    headline,
    telemetry,
)
from . import style
from ..agents.prompting import (
    after_lines, item_line, item_work, ref_lines, ref_text, retry_lines,
    diff_line, step_gits, summary_lines, task_total, total_line, value_text,
)
from ..harness import gitstate
from ..agents import proxycost
from ..agents.runs import run_summary, running_keys
from ..core.common import (
    split_summary, summary_title,
)
from ..core.forms import type_label
from ..core.transfer import project as project_transfers
from ..core.runs import item_gits, pair_runs
from ..core.items import (
    review_cards,
    DEFAULT_HARNESS_AUTHOR,
    Item,
    board,
    directors_of,
    blocked_by_tasks,
    folded,
    held,
    idle,
    item_state,
    items_of,
    over_budget,
    project_output,
    run_cost,
    run_costs,
    why_idle,
)


from .common import CliError, _flag, _is_open, _label, _resolve_task, _tags
from . import views
from .views import STATE_ORDER, _checklist_lines, _directs, _drained_waiting, _entry_body, _entry_line, _env_item, _handler_acts, _handler_word, _item_states, _last_hold, _last_of, _ltm_scope, _next_label, _on_person, _result_line, _started, _state_counts, _task_tags, _waits_for, _warn_unserved, next_step


def cmd_ls(args, eng: BlastEngine) -> None:
    tasks = list(eng.get_blackboard_state()["tasks"].values())
    if not args.all:
        tasks = [t for t in tasks if _is_open(t)]
    want = _tags(getattr(args, "tag", None))
    if want:  # every given tag must be on the task
        tasks = [t for t in tasks if set(want) <= set(_task_tags(t))]
    if args.json:
        print(json.dumps([{k: t[k] for k in ("task", "number", "title", "run", "outcome", "tags")}
                          | {"label": _label(t), "flag": _flag(t)} | _ls_items_json(t) for t in tasks], indent=2))
        return
    if not tasks:
        what = "open tasks" if not args.all else "tasks"
        print(f"no {what} in project {eng.project_id}" + (f" tagged {', '.join(want)}" if want else "")
              + ("" if args.all else " (--all shows closed ones)"))
        return
    attention = _attention_lines([t for t in tasks if _is_open(t)])
    if attention:
        print("\n".join([style.paint("blocked or waiting on a person:", "yellow", "bold")] + attention + [""]))
    _warn_unserved(tasks)
    rows = [_ls_row(t) for t in tasks]
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    for (ident, flag, progress, cost, title, tags), t in zip(rows, tasks):
        over = _started(t) and over_budget(t)
        head = (f"{style.paint(f'{ident:<{widths[0]}}', 'bold')}  {style.status(flag, widths[1])}  "
                f"{progress:<{widths[2]}}  {style.paint(f'{cost:>{widths[3]}}', 'red' if over else 'dim')}  ")
        pad = " " * (sum(widths) + 8)
        text = title + (f"  {style.paint(tags.strip(), 'dim')}" if tags else "")
        print("\n".join(style.wrap(text, pad, head)))
        if getattr(args, "items", False):
            print("\n".join(_item_lines(t, Path(eng.root), eng.project_id)))


def _ls_row(t: Dict[str, Any]) -> tuple:
    """(ident, flag, progress, cost, title, tags) of one `blast bb ls` line."""
    shown = t["tags"]
    tags = f"  [{', '.join(shown)}]" if shown else ""
    if _started(t) or items_of(t["entries"]):
        cap = t.get("max_cost_usd")
        cost = f"${run_cost(t['entries']):.2f}" + (f"/${cap:.2f}" if cap is not None else "")
        counts = _state_counts(_item_states(t, workers=True)) or "no items"
        if _drained_waiting(t):
            counts += "  (waiting on you: blast bb msg)"
        return _label(t), _flag(t), counts, cost, t["title"], tags
    return (_label(t), _flag(t), "", "", t["title"], tags)


def _ls_items_json(t: Dict[str, Any]) -> Dict[str, Any]:
    if not _started(t) and not items_of(t["entries"]):
        return {}
    states = _item_states(t, workers=True)
    rows = _item_rows(t)
    return {"items": {st: sum(1 for s in states.values() if s == st) for st in STATE_ORDER if st in states.values()},
            "held": held(t), "drained_waiting": _drained_waiting(t),
            "waiting_on_person": [it.key for it in _on_person(t)],
            "blocked": [r["key"] for r in rows if r["state"] == "blocked"],
            "item_list": rows}


def _item_rows(t: Dict[str, Any], now: Optional[float] = None, home: Optional[Path] = None,
               project: Optional[str] = None) -> List[Dict[str, Any]]:
    """One dict per item of ``t`` that is not dropped, in board order: state, role, key, title,
    ``elapsed`` seconds since the active run started (running items, else None), ``cost_usd`` of the
    item's finished runs plus, given ``home``, what was recorded of its in-flight run's spend so far,
    and ``reason`` (blocked items, else None)."""
    now = time.time() if now is None else now
    entries = t["entries"]
    runs = pair_runs(entries)
    costs = run_costs(entries)
    view = board(t, running_keys(entries), director_roles=directors_of(t))
    rows = []
    for k, it in items_of(entries).items():
        st = view.state(k)
        if st == "dropped":
            continue
        mine = [r for r in runs if r["started"].get("item") == k]
        cost = sum(costs.get(r["finished"].get("id")) or 0.0 for r in mine if r["finished"])
        if home is not None and st == "running":
            for r in mine:
                if r["finished"] is None:
                    lv = proxycost.live(home, run_summary(r), now, project=project)
                    cost += float((lv or {}).get("cost_usd") or 0)
        elapsed = None
        if st == "running":
            stamps = [r["started"].get("timestamp") for r in mine if r["finished"] is None]
            stamps = [x for x in stamps if isinstance(x, (int, float))]
            elapsed = max(0.0, now - max(stamps)) if stamps else None
        reason = None
        if st == "blocked":
            rec = _last_of(t, "BLOCKED", k) or {}
            reason = headline(rec.get("summary") or "") or None
        rows.append({"key": k, "state": st, "role": it.role, "title": it.title,
                     "elapsed": elapsed, "cost_usd": round(cost, 4), "reason": reason})
    return rows


def _duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def _item_lines(t: Dict[str, Any], home: Optional[Path] = None, project: Optional[str] = None) -> List[str]:
    """`  running  implementer  parser  Fix it  3m05s  $0.42`: the lines `bb ls --items` prints under a task."""
    rows = _item_rows(t, home=home, project=project)
    if not rows:
        return []
    sw = max(len(r["state"]) for r in rows)
    rw = max(len(r["role"]) for r in rows)
    kw = max(len(r["key"]) for r in rows)
    out = []
    for r in rows:
        extra = [_duration(r["elapsed"])] if r["elapsed"] is not None else []
        extra.append(f"${r['cost_usd']:.2f}")
        if r["reason"]:
            extra.append(f"blocked: {r['reason'] if len(r['reason']) <= 60 else r['reason'][:57] + '...'}")
        out.append(f"    {style.state(r['state'], sw)}  {r['role']:<{rw}}  {style.paint(r['key'].ljust(kw), 'bold')}  "
                   f"{r['title']}  {style.paint('  '.join(extra), 'dim')}")
    return out


def _attention_lines(tasks: List[Dict[str, Any]]) -> List[str]:
    """`  t1/check  waits for an approval  Check LRU`: the items of ``tasks`` that wait on a person,
    then the blocked ones, each with what it waits for and its title."""
    rows: List[tuple] = []
    for t in tasks:
        for it in _on_person(t):
            rows.append((0, f"{_label(t)}/{it.key}", f"waits for {_waits_for(it, t)}", it.title))
    for t in tasks:
        items = items_of(t["entries"])
        for k, st in _item_states(t).items():
            if st == "blocked":
                rec = _last_of(t, "BLOCKED", k) or {}
                reason = headline(rec.get("summary") or "")
                reason = reason if len(reason) <= 60 else reason[:57] + "..."
                rows.append((1, f"{_label(t)}/{k}", f"blocked: {reason}", items[k].title))
    if not rows:
        return []
    kw = max(len(r[1]) for r in rows)
    ww = max(len(r[2]) for r in rows)
    return [f"  {style.paint(f'{r[1]:<{kw}}', 'bold')}  {style.paint(f'{r[2]:<{ww}}', 'yellow' if r[0] == 0 else 'red')}"
            f"  {r[3]}" for r in sorted(rows, key=lambda r: r[0])]


# -- bb watch -----------------------------------------------------------------------------------

def _watch_view(t: Dict[str, Any], home: Optional[Path] = None, project: Optional[str] = None) -> Dict[str, Any]:
    """What `bb watch` compares between two polls: the task's status and, per live item, its
    state, role, cost, what it waits on a person for, and its report headline or blocked reason."""
    rows = {r["key"]: r for r in _item_rows(t, home=home, project=project)}
    people = {it.key: it for it in _on_person(t)}
    items = {}
    for k, r in rows.items():
        line = _result_line(t, k, r["state"]) if r["state"] == "done" else None
        items[k] = {"state": r["state"], "role": r["role"], "title": r["title"], "cost": r["cost_usd"],
                    "reason": r["reason"], "result": line.split(": ", 1)[1] if line else None,
                    "result_id": line.split(" ")[1].rstrip(":") if line else None,
                    "waits": f"waits for {_waits_for(people[k], t)}" if k in people else None}
    return {"label": _label(t), "run": t["run"], "outcome": t["outcome"], "items": items}


def _watch_events(before: Optional[Dict[str, Any]], now: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The changes from view ``before`` (None: not seen yet) to ``now``, as event dicts, in order.
    On the first sight, items that are done are not announced."""
    out: List[Dict[str, Any]] = []
    task = now["label"]
    old_items = before["items"] if before else {}
    for k, it in now["items"].items():
        old = old_items.get(k)
        was = old["state"] if old else None
        if was != it["state"] and not (old is None and before is None and it["state"] == "done"):
            out.append({"event": "state", "task": task, "key": k, "role": it["role"], "from": was,
                        "to": it["state"], "cost_usd": it["cost"]})
            if it["state"] == "done" and it["result"]:
                out.append({"event": "report", "task": task, "key": k, "id": it["result_id"], "headline": it["result"]})
            if it["state"] == "blocked":
                out.append({"event": "blocked", "task": task, "key": k, "reason": it["reason"] or ""})
        if it["waits"] and not (old and old["waits"]):
            out.append({"event": "waiting", "task": task, "key": k, "for": it["waits"][len("waits for "):],
                        "title": it["title"]})
    for k, old in old_items.items():
        if k not in now["items"]:  # the view lists live items only: gone means dropped
            out.append({"event": "state", "task": task, "key": k, "role": old["role"], "from": old["state"],
                        "to": "dropped", "cost_usd": old["cost"]})
    if now["run"] == "closed" and (before is None or before["run"] != "closed"):
        out.append({"event": "resolved", "task": task, "outcome": now["outcome"]})
    return out


def _watch_line(ev: Dict[str, Any]) -> str:
    e, who = ev["event"], f"{ev['task']}/{ev.get('key')}"
    if e == "state":
        return f"{who} {ev['role']} {ev['from'] or 'new'}->{ev['to']} ${ev['cost_usd']:.2f}"
    if e == "report":
        return f"{who} report {ev['id']}: {ev['headline']}"
    if e == "blocked":
        return f"{who} blocked: {ev['reason']}"
    if e == "waiting":
        return f"{who} waits for {ev['for']}: {ev['title']}"
    return f"{ev['task']} {ev['outcome']}"


def _watch_idle(views: Dict[str, Dict[str, Any]]) -> tuple:
    """(idle, blocked or waiting 'task/key' list): nothing of the open tasks runs or is ready
    (ready items count only on a running task, not a draft or paused one; items waiting on a
    person do not count). Closed tasks are skipped."""
    busy, attention = False, []
    for v in views.values():
        if v["run"] == "closed":
            continue
        for k, it in v["items"].items():
            if it["state"] == "blocked" or it["waits"]:
                attention.append(f"{v['label']}/{k}")
            elif it["state"] == "running" or (it["state"] == "ready" and v["run"] == "running"):
                busy = True
    return not busy, attention


def cmd_watch(args, eng: BlastEngine) -> None:
    """Poll the board and print one flushed line per change (see build_parser for the flags)."""
    state = eng.get_blackboard_state()["tasks"]
    if args.tasks:
        ids = [_resolve_task(eng, g) for g in args.tasks]
    else:
        ids = [k for k, t in state.items() if _is_open(t) and _started(t)]
        if not ids:
            raise CliError(f"no open started task in project {eng.project_id}; pass TASK (blast bb ls --all)")
    seen: Dict[str, Dict[str, Any]] = {}
    if not args.json:
        _warn_unserved([state[i] for i in ids if i in state])
    try:
        while True:
            tasks = eng.get_blackboard_state()["tasks"]
            views = {tid: _watch_view(tasks[tid], Path(eng.root), eng.project_id) for tid in ids if tid in tasks}
            for tid, v in views.items():
                for ev in _watch_events(seen.get(tid), v):
                    print(json.dumps(ev) if args.json else _watch_line(ev), flush=True)
            seen = views
            if args.until_idle:
                idle, attention = _watch_idle(views)
                if idle:
                    if attention:
                        raise CliError("blocked or waiting for a person: " + ", ".join(attention), code=4)
                    return
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return


def cmd_show(args, eng: BlastEngine) -> None:
    given, key = args.task, getattr(args, "item", None)
    if given and "/" in given:  # <task>/<item>: split on the first "/" (item keys such as planner@t1.7 have none)
        given, short = given.split("/", 1)
        if not given or not short:
            raise CliError(f"bad item reference {args.task!r}: use <task>/<item>")
        if key and key != short:
            raise CliError(f"{args.task!r} and --item {key!r} name different items")
        key = short
    tid = _resolve_task(eng, given)
    key = key or _env_item(eng, tid, given)
    if args.cwd is not None and not args.preview:
        raise CliError("--cwd requires --preview")
    if args.preview and not key:
        raise CliError("--preview needs a work item, e.g. blast bb show t1/build --preview")
    if key:
        extra = [f for f, on in (("--full", args.full), ("--all", args.all), ("--ltm", args.ltm)) if on]
        if extra:
            raise CliError(f"{', '.join(extra)}: only for the task view, not for item {key!r}")
        _show_item(args, eng, tid, key)
        return
    repo = _ltm_scope(eng, "project", None)
    ctx = eng.get_task_turn_context(tid, repo=repo, include_ltm=args.ltm)
    board = eng.get_blackboard_state()["tasks"]
    t = board[tid]
    with_items = _started(t) or bool(items_of(t["entries"]))
    if getattr(args, "all", False):  # interleave events with the messages since the checkpoint
        records = t["entries"]
        cp_id = (ctx["checkpoint"] or {}).get("id")
        if cp_id:
            records = records[next(i for i, r in enumerate(records) if r.get("id") == cp_id) + 1:]
        ctx["subsequent_entries"] = records
    total = task_total(step_gits(t["entries"]))
    if args.json:
        extra = {"items": _items_json(t)} if with_items else {}
        print(json.dumps(ctx | {"next": next_step(t, board), "total": total} | extra, indent=2, default=str))
        return
    _warn_unserved([t])
    status = f"status {style.status(_flag(t))}"
    tags = _task_tags(t)
    if tags:
        status += style.paint(f"  [{', '.join(tags)}]", "dim")
    out = [
        style.paint(f"# {_label(t)}: {ctx['title']}" + (f" ({tid})" if _label(t) != tid else ""), "bold"),
        status,
        *style.wrap(ctx['goal'] or '-', "      ", "goal: "),
    ]
    blockers = blocked_by_tasks(tid, board) if _is_open(t) else []
    if blockers:
        out.insert(2, "waits for: " + ", ".join(f"{b} (blocks)" for b in blockers))
    if t.get("flow"):
        out.append(f"flow: {t['flow']}")
    if ctx["constraints"]:
        out.append("constraints:")
        out += [line for c in ctx["constraints"] for line in style.wrap(c, "    ", "  - ")]
    if ctx.get("refs"):
        out.append("refs: " + ", ".join(ref_text(r) for r in ctx["refs"]))
    said = summary_lines(t.get("summary"))
    if said:
        out += [line for x in said for line in style.wrap(x, "    ", "  " if x.startswith("- ") else "said: ")]
    stream = with_items and not args.full and not getattr(args, "all", False)
    if with_items:
        # by default one stream in time order: each item with its own records, and the task's
        # records between them; --full lists the items, then every record
        out += [""] + _items_block(t, ctx["subsequent_entries"] if stream else None)
    cp = ctx["checkpoint"] or {}
    if cp.get("action") == "CHECKPOINT":
        out.append(f"checkpoint {cp.get('id')}: {summary_title(cp.get('summary'))}")
    entries = [] if stream else ctx["subsequent_entries"]
    if not stream:
        out.append("")
    if not entries and not stream:
        out.append("(no entries since the checkpoint)")
    for e in entries:
        out.append(_entry_line(e))
        if args.full:
            out += _entry_body(e)
    if ctx.get("ltm_memories"):
        out.append("")
        out.append(f"long-term memory ({ctx.get('ltm_source')}):")
        for m in ctx["ltm_memories"]:
            out.append(f"  {m.get('id')} [{m.get('category')}] {m.get('summary')}")
    out += [""] + style.wrap(next_step(t, board), "      ", f"{_next_label()} ")
    wt = _worktree_line(eng, t)
    tl = _real_total_line(eng, t) or total_line(total)
    if wt or tl:
        out.append("")
        out += [x for x in (wt, tl) if x]
    print("\n".join(style.fit(out)))


def _recorded_prompt(eng: BlastEngine, entries: List[Dict[str, Any]], key: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """The latest recorded verbatim prompt for item ``key``: ``(run_id, prompt_ref, text)``,
    or ``(None, None, None)`` if no run recorded one (or the file is missing)."""
    for e in reversed(entries):
        if e.get("action") == "AGENT_STARTED" and e.get("item") == key and e.get("prompt_ref"):
            rel = str(e["prompt_ref"])
            try:
                path = eng.resolve_ref_path(rel)
                if path.is_file():
                    return str(e.get("id") or ""), rel, path.read_text(encoding="utf-8").rstrip("\n")
            except OSError:
                continue
    return None, None, None


def item_preview(eng: BlastEngine, tid: str, key: str, *, cwd: Optional[str] = None,
                 registered_only: bool = False) -> Dict[str, Any]:
    """CLI and dashboard use the scheduler's task fleet and fresh-session context."""
    from ..agents.prompting import preview_context
    from ..core.gittree import run_directory

    task = eng.get_blackboard_state(tid)
    key = project_transfers(task).get(key, {}).get("recipient") or key
    item = items_of(task["entries"]).get(key)
    if not item or not item.role or item.role == "human":
        raise ValueError(f"{tid}/{key} must name an agent item")
    fleet = eng.task_fleet(tid)
    work = item_work(item, task, form_defaults=eng.form_defaults(), templates=fleet.templates())
    roots = eng.project.roots if eng.project else []
    default = run_directory(roots, tid, bool(task.get("worktree")))
    options = list(dict.fromkeys([default, *roots])) if default else []
    if cwd is not None:
        if registered_only and cwd not in options:
            raise ValueError("Choose a registered project directory or the task worktree")
        if not cwd or (cwd != default and not Path(cwd).expanduser().is_dir()):
            raise ValueError(f"Unknown preview directory: {cwd}")
    directory = run_directory(roots, tid, bool(task.get("worktree")), cwd)
    preview = preview_context(Path(eng.root), eng.project_id, tid, work, role_def=fleet.roles.get(item.role),
                              state=task, cwd=directory)
    return {"task": tid, "item": key, "preview": preview, "cwd": directory, "directories": options}


def _show_item(args, eng: BlastEngine, tid: str, key: str) -> None:
    """One work item: its declaration and upstream context, its form key-values, its own records
    (reports, blocks, replies, diff), and the verbatim recorded prompt if it ran. A director item
    also shows ``why``, every item of the task with its state and result, and the spend."""
    if args.preview:
        try:
            data = item_preview(eng, tid, key, cwd=args.cwd)
        except ValueError as exc:
            raise CliError(str(exc)) from exc
        print(json.dumps(data, ensure_ascii=False) if args.json else data["preview"])
        return
    t = eng.get_blackboard_state()["tasks"][tid]
    item = items_of(t["entries"]).get(key)
    if item is None:
        raise CliError(f"task {tid} has no item {key!r} (blast bb show {tid} lists the task)")
    templates = eng.task_templates(tid)
    work = item_work(item, t, running_keys(t["entries"]), form_defaults=eng.form_defaults(),
                     templates=templates)
    state = next(it["state"] for it in work["items"] if it["key"] == key)
    directs = _directs(t, key, eng)
    nxt = next_step(t, None, key)
    fields = _item_fields(work)
    records = [e for e in t["entries"]
               if e.get("action") in _ITEM_RECORDS | {"YIELD", "DELEGATE"} and key in _record_keys(e)]
    transfers = project_transfers(t)
    routing = [k for k, transfer in transfers.items() if key in transfer.get("scopes", ())]
    prompt_run, prompt_ref, prompt = _recorded_prompt(eng, t["entries"], key)
    if args.json:
        action = {"done": "REPORT", "blocked": "BLOCKED"}.get(state)
        report = (_last_of(t, action, key) if action else None) or {}
        output = project_output(report, item_gits(t["entries"]).get(key), bool(folded(t)[key].get("declined")))
        print(json.dumps({"task": tid, "item": key, "state": state, "directs": directs, "work": work,
                          "headline": item.title, "input_prompt": item.input_prompt,
                          "input_form": work["input_form"], "output_form": work["output_form"], "output": output,
                          "refs": [dict(r) for r in item.refs], "fields": fields, "records": records,
                          "routing": routing, "prompt_ref": prompt_ref, "prompt": prompt, "next": nxt},
                         indent=2, default=str))
        return
    out = [style.paint(f"# {_label(t)} item {key}: {item.title}", "bold")]
    wt = _worktree_line(eng, t)
    if wt:
        out.append(wt + "  (work there: cd into it before editing)")
    tl = total_line(work.get("total"))
    if tl:
        out.append(tl)
    facts = [f"role {style.paint(item.role or 'container', 'magenta')}", f"state {style.state(state)}"]
    if item.template:
        facts.append(f"template {item.template}")
    if item.after:
        facts.append(f"after {', '.join(item.after)}")
    if item.next not in (None, "", {}):
        facts.append(f"next {json.dumps(item.next, ensure_ascii=False)}")
    facts.append(f"max_attempts {item.max_attempts}")
    if item.final:
        facts.append("final")
    out.append(", ".join(facts))
    transfer = transfers.get(key, {})
    if transfer.get("owner"):
        out.append(f"owner: {transfer['owner']}")
    ruling = transfer.get("ruling")
    if ruling:
        out.append(f"ruling {ruling['id']}:")
        lines = ruling["prompt"].splitlines() if ruling.get("prompt") else summary_lines(ruling.get("summary"))
        out.extend("  " + line for line in lines)
    if transfer.get("pins"):
        out.append("pinned: " + ", ".join(transfer["pins"]))
    for rid, status in transfer.get("dispositions", {}).items():
        if status != "still_open":
            out.append(f"{status} {rid}")
    for issue in transfer.get("open", ()):
        out.append(f"open {issue['id']}: {summary_title(issue.get('summary'))}")
    if routing:
        out.append("routing: " + ", ".join(routing))
    if directs:
        why = item.why or {}
        out += ["", f"why: {why.get('kind') or '-'}" + (f" (basis {why['basis_id']})" if why.get("basis_id") else "")]
        out += [f"  blocked {b.get('key')} ({b.get('role')}): {b.get('reason') or 'no reason given'}"
                for b in why.get("blocked") or []]
        if why.get("dead_ends"):
            out.append("  stopped routes: " + ", ".join(why["dead_ends"]))
        out += [f"  failed review {c.get('item')}: {c.get('summary') or '(no summary)'}"
                for c in why.get("challenged") or []]
        cap = t.get("max_cost_usd")
        out.append(f"spend: ${run_cost(t['entries']):.2f}" + (f" of ${cap:.2f}" if cap is not None else " (no budget)")
                   + _warnings_note({"warnings": telemetry.warning_counts(t["entries"])}))
        others = [it for it in work["items"] if it["key"] != key]
        out += ["", "items:" if others else "items: none yet"] + [item_line(it) for it in others]
    out += ["", "Input Prompt:", *style.wrap(item.input_prompt)]
    inputs = [f for f in fields if f["kind"] == "input"]
    values = work["input_form"]["values"]
    roles = [f"  {f['name']} (delegation): {values[f['name']] or 'disabled'}"
             for f in fields if f["kind"] == "output" and f["type"] == "role" and f["name"] in values]
    refs = ref_lines(work.get("refs"))
    if inputs or roles or refs or work["after"]:
        out += ["", "Input Form:", *_field_lines(inputs), *roles, *refs]
    if not directs:
        out += [""] + after_lines(work["after"])
        guidance = retry_lines(work.get("retry_note"))
        if guidance:
            out += [""] + guidance
    if state == "blocked":
        out += [""] + _blocked_lines(t, key)
    outputs = [f for f in fields if f["kind"] == "output"]
    checklist = _checklist_lines(t, item, templates)
    if outputs or checklist:
        out += ["", "Output Form:"] + (["checklist:", *checklist] if checklist else _field_lines(outputs))
    dl = diff_line(step_gits(t["entries"]).get(key))
    if records or dl:
        out += ["", "activity:"]
        for e in records:
            out.append("  " + _entry_line(e))
            out += ["  " + line for line in _entry_body(e)]
        if dl:
            out.append("  " + style.paint(dl, "dim"))
    if prompt is not None:
        meta = ", ".join(x for x in (prompt_run, prompt_ref) if x)
        out += ["", f"prompt ({meta}):" if meta else "prompt:"] + prompt.splitlines()
    out += [""] + style.wrap(nxt, "      ", f"{_next_label()} ")
    print("\n".join(style.fit(out)))


def _blocked_lines(t: Dict[str, Any], key: str) -> List[str]:
    """`blocked (t5.2, by blast): <title>` and one `  - <point>` line per point: the BLOCKED record
    that blocks item ``key`` (`bb show <task>/<item>` of a blocked item)."""
    rec = _last_of(t, "BLOCKED", key)
    if rec is None:
        return [style.paint("blocked:", "red", "bold") + " (no BLOCKED record)"]
    summary = rec.get("summary") if isinstance(rec.get("summary"), dict) else split_summary(entry_text(rec))
    who = ", ".join(x for x in (rec.get("id"), f"by {rec['author']}" if rec.get("author") else "") if x)
    out = style.wrap(str(summary.get("title") or "(no title)"), "  ",
                     style.paint("blocked", "red", "bold") + (f" ({who})" if who else "") + ": ")
    for p in summary.get("points") or []:
        out += style.wrap(str(p), "    ", "  - ")
    return out


def _item_fields(work: Dict[str, Any]) -> List[Dict[str, Any]]:
    """CLI field rows in template order, with the same values as the run's I/O projection."""
    fields = {}
    for kind in ("input", "output"):
        form = work[kind + "_form"]
        for f in form["fields"]:
            name = f["name"]
            value = form["values"].get(name)
            fields[name] = {"name": name, "kind": kind, "type": f["type"],
                            "required": bool(f.get("required")), "value": None if value in ("", [], {}) else value,
                            **({"label": f["label"]} if f.get("label") else {})}
    return [fields[name] for name in work["field_descriptions"]]


def _field_lines(fields: List[Dict[str, Any]]) -> List[str]:
    out = []
    for f in fields:
        v = f["value"]
        text = "(unset)" if v is None else value_text(v)  # a stored file: its path, size and preview
        head = f"  {f['name']} ({f['kind']}, {'required' if f['required'] else 'optional'}, {type_label(f['type'])}): "
        first, *rest = text.split("\n")
        out += style.wrap(first, "      ", head)
        for line in rest:
            out += style.wrap(line.strip(), "      ", "      ")
    return out


def _items_json(t: Dict[str, Any]) -> Dict[str, Any]:
    """The items of ``t`` for `show --json`: each with its state and result, plus held, spend
    and why the task is idle."""
    view = board(t, running_keys(t["entries"]), director_roles=directors_of(t))
    states = {k: view.state(k) for k in view.items}
    queued = set(view.director_queue)
    person = {it.key: _waits_for(it, t) for it in _on_person(t)}
    hold = _last_hold(t) if held(t) else None
    running = running_keys(t["entries"])
    is_idle = _is_open(t) and idle(t, running)
    transfers = project_transfers(t)
    reviews = review_cards(t["entries"])
    return {"flow": t.get("flow"), "approve": t.get("approve"), "held": hold.get("reason") if hold else None,
            "cost_usd": round(run_cost(t["entries"]), 4), "max_cost_usd": t.get("max_cost_usd"),
            "idle": why_idle(t).kind if is_idle else None,
            "warnings": telemetry.warning_counts(t["entries"]),
            "items": [_declared(it) | {**({"review": reviews[k]} if k in reviews else {}),
                                       "state": states[k], "waits_for": person.get(k), "transfer": transfers.get(k),
                                       **({"queued": True} if states[k] == "waiting" and k in queued else {}),
                                       "result": _result_line(t, k, states[k])}
                      for k, it in items_of(t["entries"]).items()]}


def _declared(it: Item) -> Dict[str, Any]:
    """The canonical declaration, including a compact display headline."""
    return {"headline": it.title, "refs": [], **it.to_fields()}


def _warnings_note(data: Mapping[str, Any]) -> str:
    """The task's run warnings, after its spend: ``; warnings: ref_storm x2``; '' when there is none."""
    counts = data.get("warnings")
    return "; " + style.paint(f"warnings: {telemetry.warnings_text(counts)}", "yellow") if counts else ""


def _items_block(t: Dict[str, Any], stream: Optional[List[Dict[str, Any]]] = None) -> List[str]:
    """The task's items as `blast bb show` prints them: spend, held, why it is idle, then each
    item with its state, role, key, title and notes. With ``stream`` (the task's records), each
    item is followed by its own records (report, approval, block, ...) and the other records of
    ``stream`` sit between the items, all in board order; without it each item shows its result."""
    data = _items_json(t)
    gits = step_gits(t["entries"])
    cap = data["max_cost_usd"]
    spend = f"spent ${data['cost_usd']:.2f}" + (f" of ${cap:.2f}" if cap is not None else " (no budget)")
    if over_budget(t):
        spend = style.paint(spend + ", over budget", "red")
    out = [f"{style.paint('items', 'bold')} (approve {data['approve']}): {spend}{_warnings_note(data)}"]
    if data["held"] is not None:
        out.append(f"held: {data['held']} (blast set {_label(t)} --run running)")
    if data["idle"]:
        blocked = [b.key for b in why_idle(t).blocked]
        human = any(it["state"] == "blocked" and (it.get("transfer") or {}).get("owner") == "human"
                    and it["role"] != "human" for it in data["items"])
        out.append(f"idle: {data['idle']}" + (f", blocked {', '.join(blocked)}" if blocked else "")
                   + ("; waiting for a review decision" if human else
                      "; " + (views._server_problem() or f"the scheduler {_handler_word(t)} on its next scan")
                      if _handler_acts(t) else ""))
    items = data["items"]
    if not items:
        return out + ["  (no items yet)"]
    keys = {it["key"] for it in items}
    own: Dict[str, List[Dict[str, Any]]] = {k: [] for k in keys}   # item key -> its records
    added: Dict[str, int] = {}                                       # item key -> index of its ITEM
    for i, e in enumerate(t["entries"]):
        act = e.get("action")
        if act == "ITEM" and e.get("key") in keys:
            added.setdefault(e["key"], i)
        elif stream is not None and act in _ITEM_RECORDS:
            for k in _record_keys(e):
                if k in own:
                    own[k].append(e)
    others = [] if stream is None else [
        e for e in stream if e.get("action") not in ("FLOW", "FLOW_LOOP")
        and (e.get("action") not in _ITEM_RECORDS | {"ITEM"} or not set(_record_keys(e)) & keys)]
    pos = {e.get("id"): i for i, e in enumerate(t["entries"])}
    # one line per item: `role  state  [key] title`; under it its records: `who  label  [id] text`
    rows = {k: [_event_row(e) for e in own[k]] for k in keys}
    if stream is None:
        rows = {it["key"]: [_result_row(it["result"])] if it["result"] else [] for it in items}
    by_id = {e.get("id"): e for e in t["entries"]}
    task_rows = [(pos.get(e.get("id"), len(t["entries"])), _event_row(e, by_id)) for e in others]
    every = [r for rs in rows.values() for r in rs] + [r for _, r in task_rows]
    rw = max([len(it["role"] or "-") for it in items] + [len(r[0]) for r in every])
    sw = max([len(it["state"]) for it in items] + [len(r[1]) for r in every] + [len("report")])
    indent = " " * (2 + rw + 2 + sw + 2)

    def emit(row) -> None:
        who, label, rid, text, styles = row
        first = (f"  {style.paint(f'{who:<{rw}}', 'magenta')}  {style.paint(f'{label:<{sw}}', *styles)}  "
                 f"{style.paint(f'[{rid}]', 'dim')}" + (" " if text else ""))
        out.extend(style.wrap(text, indent + " " * (len(rid) + 3), first,
                              *(("cyan",) if label in ("", "report") else ())))

    order = sorted(items, key=lambda it: added.get(it["key"], len(t["entries"])))
    kids: Dict[str, List[Dict[str, Any]]] = {}
    for it in order:
        if it.get("parent") in keys and it["parent"] != it["key"]:
            kids.setdefault(it["parent"], []).append(it)
    depth: Dict[str, int] = {}
    topo: List[Dict[str, Any]] = []

    def walk(it, d) -> None:
        if it["key"] in depth:
            return
        depth[it["key"]] = d
        topo.append(it)
        for c in kids.get(it["key"], []):
            walk(c, d + 1)

    for it in order:
        if not (it.get("parent") in keys and it["parent"] != it["key"]):
            walk(it, 0)
    for it in order:   # a parent cycle: still show every item
        walk(it, 0)
    for it in topo:
        at = added.get(it["key"], len(t["entries"]))
        while task_rows and task_rows[0][0] < at:
            emit(task_rows.pop(0)[1])
        notes = []
        transfer = it.get("transfer") or {}
        if transfer.get("scopes"):
            notes.append(f"routes {', '.join(transfer['scopes'])}")
        if transfer.get("ruling_id"):
            notes.append(f"ruling {transfer['ruling_id']}")
        if transfer.get("owner") and transfer["owner"] != it["role"]:
            notes.append(f"owner {transfer['owner']}")
        if it["after"]:
            notes.append(f"after {', '.join(it['after'])}")
        if it.get("review"):
            notes.append(views.review_label(it["review"]))
        if it["waits_for"]:
            notes.append(f"waits for {it['waits_for']}")
        if it.get("queued"):
            notes.append("queued")
        if it["group"]:
            notes.append(f"group {it['group']}")
        role = f"{it['role'] or '-':<{rw}}"
        first = f"  {style.paint(role, 'magenta')}  {style.state(it['state'], sw)}  {style.paint('[' + it['key'] + ']', 'dim')} "
        arrow = "  " * (depth[it["key"]] - 1) + "↳ " if depth[it["key"]] else ""
        mark = "[决策] " if (it.get("why") or {}).get("decision") else ""
        lines = style.wrap(arrow + mark + it["headline"], indent + " " * (len(it["key"]) + 3), first)
        if notes:
            lines[-1] += style.paint(f"  ({'; '.join(notes)})", "yellow")
        out.extend(lines)
        out += [" " * (rw + 2 + sw + 2) + line
                for line in _checklist_lines(t, items_of(t["entries"])[it["key"]])]
        dl = diff_line(gits.get(it["key"]))
        after_own = True   # the last line printed is the item's or its own run's
        for row, e in zip(rows[it["key"]], own[it["key"]] if stream is not None else [None] * len(rows[it["key"]])):
            if not row[0] and not after_own and e is not None:
                # the item's own record after someone else's (e.g. a report after an approval): name it
                row = (_who(e) or it["role"] or "-", row[1] or "report") + row[2:]
            after_own = not row[0] or (e is not None and e.get("action") in ("REPORT", "BLOCKED"))
            emit(row)
        if dl:
            out.append(" " * (rw + 4 + sw) + style.paint(dl, "dim"))
    for _, row in task_rows:
        emit(row)
    return out


# records about one item, shown under it in `blast bb show`
_ITEM_RECORDS = {"REPORT", "STALE_REPORT", "BLOCKED", "RETRY", "DROP", "HUMAN_REPLY", "REJECT", "PROGRESS"}
# the label a record gets in the role column; a REPORT has none (its text is cyan)
_EVENT_LABEL = {"REPORT": "", "STALE_REPORT": "stale", "BLOCKED": "blocked", "RETRY": "retry",
                "DROP": "dropped", "PROGRESS": "progress", "HUMAN_REPLY": "answer", "REJECT": "rejected", "RESOLVE_TASK": "closed"}


def _record_keys(e: Dict[str, Any]) -> List[str]:
    """The item keys a record is about: its ``item`` (``key`` on an ITEM), else its ``keys`` (DROP)."""
    if e.get("item") or e.get("key"):
        return [e.get("item") or e["key"]]
    return [k for k in e.get("keys") or [] if isinstance(k, str)]


def _who(e: Dict[str, Any]) -> str:
    """The author of a record as a short name: `claude-planner` -> `planner`; the engine -> ''."""
    author = str(e.get("author") or "")
    return "" if author in ("blast", DEFAULT_HARNESS_AUTHOR) else author.removeprefix("claude-")


def _event_row(e: Dict[str, Any], by_id: Optional[Dict[str, Dict[str, Any]]] = None) -> tuple:
    """(who, label, id, text, styles) of a record shown in the items stream. A record by the
    item's own run (its REPORT or BLOCKED) has no `who`: it sits under the item it belongs to."""
    act = e.get("action", "?")
    label = _EVENT_LABEL.get(act, act.lower())
    text = summary_title(e.get("summary")) if e.get("summary") else headline(entry_text(e))
    who = "" if act in ("REPORT", "BLOCKED") else _who(e)
    styles = {"blocked": ("red",), "rejected": ("red",)}.get(label, ("yellow",))
    if act == "RESOLVE_TASK":
        label = str(e.get("outcome") or "closed").lower()
        styles = style.STATUS_STYLE.get(str(e.get("outcome")), ("bold",))
        # a close made by a REPORT carries that report's summary, shown just above: don't repeat it
        reports = [by_id[r["value"]] for r in e.get("refs") or [] if by_id and r.get("type") == "record"
                   and r.get("value") in by_id and by_id[r["value"]].get("action") == "REPORT"]
        if any(summary_title(r.get("summary")) == text for r in reports):
            text = ""
    elif act == "RETRY" and isinstance(e.get("prompt"), str) and e["prompt"].strip():
        text = f"note: {headline(e['prompt'])}"
    elif act == "DROP":
        text = text.removeprefix("dropped ")
    return who, label, str(e.get("id", "?")), text, styles


def _result_row(result: str) -> tuple:
    label, text = _result_parts(result)
    word, _, rid = label.rpartition(" ")
    return "", word, rid, text, (("red",) if word == "blocked" else ())


def _result_parts(result: str) -> tuple:
    """(`t1.5`, text) of a report line, (`blocked t1.9`, reason) or (`answer t1.4`, text) otherwise."""
    word, _, text = result.partition(": ")
    return (word[len("report "):] if word.startswith("report ") else word), text


def _real_total_line(eng: BlastEngine, t: Dict[str, Any]) -> Optional[str]:
    """``task changes:`` from git (the merge commit or the live worktree), or None to fall back."""
    roots = list(eng.project.roots) if eng.project is not None else []
    if not roots or not (t.get("worktree") or t.get("merge")):
        return None
    try:
        res = gitstate.task_total(roots, t["task"], t.get("merge"))
    except Exception:
        return None
    n = len(res.get("files") or [])
    if res.get("source") == "none" or not n:
        return None
    where = {"commit": f"merged {str(res.get('commit') or '')[:7]}", "worktree": "live worktree",
             "branch": "unmerged branch"}.get(res["source"], res["source"])
    return f"task changes: {n} file{'' if n == 1 else 's'}, +{res['added']}/-{res['deleted']} ({where})"


def _worktree_line(eng: BlastEngine, t: Dict[str, Any]) -> Optional[str]:
    if not t.get("worktree"):
        return None
    from ..harness.worktree import branch_name, worktree_path
    roots = list(eng.project.roots) if eng.project is not None else []
    if not roots:
        return f"worktree: (no project root) branch {branch_name(t['task'])}"
    path = worktree_path(roots[0], t["task"])
    shown = path.relative_to(Path(roots[0]).expanduser().resolve()) if path.is_relative_to(
        Path(roots[0]).expanduser().resolve()) else path
    made = "" if path.exists() else ", made on its first run"
    return f"worktree: {shown} (branch {branch_name(t['task'])}{made})"


def cmd_audit(args, eng: BlastEngine) -> None:
    """Where a task's money, cache and context went, from its board alone."""
    tid = _resolve_task(eng, args.task)
    t = eng.get_blackboard_state()["tasks"][tid]
    data = {"task": tid, **telemetry.audit(t["entries"])}
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print("\n".join(_audit_lines(_label(t), data)))


def _table(rows: List[List[str]]) -> List[str]:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  " + "  ".join(f"{cell:<{w}}" for cell, w in zip(r, widths)).rstrip() for r in rows]


_HOTSPOTS = 15


def _cell(value: Any, fmt: str = "{}") -> str:
    """``-`` for a measurement the run does not have."""
    return "-" if value is None else fmt.format(value)


def _audit_lines(label: str, data: Mapping[str, Any]) -> List[str]:
    total = data["cost_usd"]
    head = f"# {label}: ${total:.2f} over {data['finished_runs']} finished runs"
    if data["running_runs"]:
        head += f", {data['running_runs']} still running (not counted)"
    if data["unpriced_runs"]:
        head += f", {data['unpriced_runs']} with no cost recorded"
    out = [head, "", "cost by kind of run"]
    out += _table([["kind", "runs", "cost", "share"]] + [
        [kind, str(b["runs"]), f"${b['cost_usd']:.2f}", f"{b['cost_usd'] / total:.0%}" if total else "-"]
        for kind, b in data["attribution"].items()])
    if data["warnings"]:
        out += ["", "warnings: " + telemetry.warnings_text(data["warnings"])]
    if not data["runs"]:
        return out
    out += ["", "cache health by run (tokens; - = not recorded)"]
    out += _table([["run", "item", "kind", "resumed", "gap_s", "first_in", "first_cr", "hit", "last_ctx", "cost",
                    "warnings"]] + [
        [str(r["run"]), r["item"] or r["role"] or "-", r["category"], "yes" if r["resumed"] else "no",
         _cell(r.get("gap_s"), "{:.0f}"), _cell(r.get("first_call_in")), _cell(r.get("first_call_cr")),
         _cell(r.get("cache_hit"), "{:.0%}"), _cell(r.get("last_ctx_tokens")), _cell(r["cost_usd"], "${:.2f}"),
         ",".join(r["warnings"])] for r in data["runs"]])
    if data["hotspots"]:
        out += ["", "context hotspots (`blast bb ref` reads by file; total_chars = reads x size)"]
        out += _table([["file", "reads", "runs", "chars", "total_chars"]] + [
            [h["path"], str(h["reads"]), str(h["runs"]), str(h["chars"]), str(h["total_chars"])]
            for h in data["hotspots"][:_HOTSPOTS]])
        if len(data["hotspots"]) > _HOTSPOTS:
            out.append(f"  {len(data['hotspots']) - _HOTSPOTS} more files: --json lists them all.")
    gaps = {k: n for k, n in data["missing"].items() if n}
    if gaps:
        out += ["", "not recorded: " + ", ".join(f"{k} in {n} of {data['finished_runs']} runs" for k, n in gaps.items())]
        if "first_call_in" in gaps:
            out.append("cold_reload cannot be judged for a run without first_call_in; it counts as first or rework.")
    return out
