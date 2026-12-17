"""blast CLI: views commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from ..core import (
    BlastEngine,
    entry_text,
    headline,
)
from . import style
from ..agents.prompting import (
    ref_text, summary_lines, value_text,
)
from ..agents.runs import running_keys
from ..agents.traits import AVAILABLE_ROLES_ENV, default_role_traits
from ..core import liveness
from ..core.items import (
    directors_of,
    is_directed_task,
    HUMAN_ROLE,
    Item,
    RoleTraits,
    drained_waiting,
    is_director_item,
    ItemRejected,
    folded,
    held,
    idle,
    item_schema,
    item_state,
    items_of,
    over_budget,
    board,
    why_idle,
)


from .common import _closed_label, _is_open, _label, _split_ids


def _roles(eng: Optional[BlastEngine] = None, tid: Optional[str] = None) -> Dict[str, RoleTraits]:
    """The role -> traits mapping the engine validates items against: the task's fleet roles
    (shared with the scheduler), limited to $BLAST_PLAN_ROLES in a director run."""
    raw = os.environ.get(AVAILABLE_ROLES_ENV)
    avail = None if raw is None else [r.strip() for r in raw.split(",") if r.strip()]
    if eng is not None:
        return eng.task_fleet(tid).role_traits(avail)
    return default_role_traits(avail)


def _directs(t: Dict[str, Any], key: str, eng: Optional[BlastEngine] = None) -> bool:
    item = items_of(t["entries"]).get(key)
    traits = eng.fleet().role_traits() if eng is not None else default_role_traits()
    return item is not None and is_director_item(item, [role for role, trait in traits.items() if trait.directs])


def _item_next(t: Dict[str, Any], key: Optional[str]) -> str:
    """next step on an open auto task: what the run of item ``key`` still owes, or (no item)
    where the task's items stand."""
    tid = _label(t)
    items = items_of(t["entries"])
    if key and key in items:
        st = item_state(t, key, running_keys(t["entries"]))
        if st == "blocked" and folded(t)[key].get("review_state") == "human":
            return _item_hint(t, key)
        if st in ("done", "blocked", "dropped"):
            return f"item {key} is {st}: its run is over. Reply with one line and stop."
        if _directs(t, key):
            return (f"end item {key} with one REPORT: blast bb report --summary \"...\" and --items '[...]', "
                    f"--retry KEY or --close STATUS")
        return (f"end item {key}: blast bb report --summary \"...\" when its success "
                f"criterion is met, blast bb ask \"...\" when only a person's answer unblocks it, or "
                f"blast bb report --blocked \"...\" when it cannot be met")
    return _task_hint(t, hints=True)


# -- items, for people ------------------------------------------------------------------------

STATE_ORDER = ("running", "ready", "waiting", "blocked", "done", "dropped")


def _item_states(t: Dict[str, Any], workers: bool = False) -> Dict[str, str]:
    """Fold once for all rows, excluding top-level director turns from worker progress."""
    roles = directors_of(t)
    view = board(t, running_keys(t["entries"]), director_roles=roles)
    return {k: view.state(k) for k, it in view.items.items() if not (workers and is_director_item(it, roles))}


def _state_counts(states: Dict[str, str]) -> str:
    """`running 1/3, done 2/3`: counts by state, in STATE_ORDER."""
    n = len(states)
    return ", ".join(f"{st} {c}/{n}" for st in STATE_ORDER
                     for c in [sum(1 for s in states.values() if s == st)] if c)


def _drained_waiting(t: Dict[str, Any]) -> bool:
    """A person-directed task whose worker items are all finished: it waits on a person."""
    return _is_open(t) and drained_waiting(t, running_keys(t["entries"]), director_roles=directors_of(t))


def _waits_for(it: Item, t: Dict[str, Any]) -> str:
    """What an item waiting on a person waits for."""
    return "an answer"


def _on_person(t: Dict[str, Any]) -> List[Item]:
    """The items of ``t`` waiting on a person, in board order."""
    b = board(t)
    return [it for k, it in items_of(t["entries"]).items() if b.on_person(k)]


def _last_hold(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The record that paused the task: the TASK_UPDATED that set ``run`` to paused."""
    for e in reversed(t["entries"]):
        if e.get("action") == "TASK_UPDATED" and (e.get("changes") or {}).get("run") == "paused":
            return e
    return None


def _started(t: Dict[str, Any]) -> bool:
    """The task was started once: its ``run`` is running, paused or closed (not a draft)."""
    return t.get("run") in ("running", "paused", "closed")


def _task_tags(t: Dict[str, Any]) -> List[str]:
    """The task's tags (running a task is the ``run`` setting, not a tag)."""
    return list(t.get("tags") or [])


def _last_of(t: Dict[str, Any], action: str, key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for e in reversed(t["entries"]):
        if e.get("action") == action and (key is None or e.get("item") == key):
            return e
    return None


def _result_line(t: Dict[str, Any], key: str, state: str) -> Optional[str]:
    """`report t1.5: <headline>` for a done item, `blocked t1.9: <reason>` for a blocked one."""
    if state == "done":
        rec = _last_of(t, "REPORT", key) or _last_of(t, "HUMAN_REPLY", key)
        word = "report" if rec is not None and rec.get("action") == "REPORT" else "answer"
    elif state == "blocked":
        rec, word = _last_of(t, "BLOCKED", key), "blocked"
    else:
        return None
    if rec is None:
        return None
    return f"{word} {rec.get('id')}: {headline(rec.get('summary') or entry_text(rec))}"


def _handler_acts(t: Dict[str, Any]) -> bool:
    """Whether the scheduler's idle step does something on this started task: a flow's handler runs, or
    the planner is on duty (``is_directed_task``); a person-directed task just waits."""
    return _started(t) and (bool(t.get("flow")) or is_directed_task(t))


def _handler_word(t: Dict[str, Any]) -> str:
    return "calls the task handler" if t.get("flow") else "wakes the planner"


_HOME: Optional[Path] = None  # the blast home of this command, set by main(); None skips the server check


def _server_problem() -> Optional[str]:
    """One line saying no live, current blast-server will run auto tasks (and the fix), else None."""
    return liveness.problem(_HOME) if _HOME is not None else None


def _warn_unserved(tasks) -> None:
    """Print the server warning once when one of ``tasks`` is an open, unheld auto task."""
    if any(_is_open(t) and _started(t) and not held(t) for t in tasks):
        why = _server_problem()
        if why:
            print(f"warning: {why}", flush=True)


def _task_hint(t: Dict[str, Any], hints: bool = False) -> str:
    """What happens next on an open item task, or what a person can do."""
    tid = _label(t)
    items = items_of(t["entries"])
    started = _started(t)
    if held(t):
        return (f"{tid} is held: nothing new starts and no planner is added; running items finish. "
                f"blast set {tid} --run running resumes it.")
    if not items:
        if _handler_acts(t):
            return (f"running task with no items yet: "
                    + (_server_problem() or f"the scheduler {_handler_word(t)} on its next scan."))
        return f"{tid} has no items."
    states = _item_states(t, workers=True)
    where = ", ".join(f"{sum(1 for s in states.values() if s == st)} {st}" for st in STATE_ORDER
                      if st in states.values())
    where = where or "no worker items"
    out = f"running task, items: {where}." if started else f"items: {where}."
    human_reviews = [k for k, it in folded(t).items()
                     if it.get("review_state") == "human" and states.get(k) == "blocked"]
    for key in human_reviews:
        out += " " + _item_hint(t, key)
    person = _on_person(t)
    if person:
        out += " Waiting for you: " + "; ".join(f"{tid}/{it.key} ({_waits_for(it, t)})" for it in person) + \
               " (blast bb reply to discuss, blast bb report --item KEY --summary to answer, or blast bb reply --mode reject)."
    if not started:
        return out + f" {tid} is a draft: the scheduler does not run it (blast set {tid} --run running starts it)."
    if hints and t.get("run") == "running":
        out += _interactive_hints(t)
    ready_ = [k for k, s in states.items() if s == "ready"
              and (items[k].role != HUMAN_ROLE) and (items[k].final or not over_budget(t))]
    if ready_:
        out += " " + (_server_problem() or f"The scheduler starts {', '.join(ready_)} on its next scan.")
    elif not human_reviews and idle(t, running_keys(t["entries"])):
        out += f" The task is idle ({why_idle(t).kind}): " + (
            _server_problem() or f"the scheduler {_handler_word(t)} on its next scan.")
    return out


def _interactive_hints(t: Dict[str, Any]) -> str:
    """What a person can do on a running task: message its planner, take over or hand back the direction, close it."""
    tid = _label(t)
    lead = f" Waiting on you: all items are finished;" if _drained_waiting(t) else ""
    drive = (f"blast set {tid} --director none stops the planner waking on its own" if is_directed_task(t)
             else f"blast set {tid} --director planner puts the planner on duty")
    return (f"{lead} blast bb msg {tid} \"...\" talks to the planner; {drive}; "
            f"blast bb resolve {tid} closes it.")


def review_label(review: Mapping[str, Any]) -> str:
    rounds = review["rounds"]
    return f"{review['scope']} review {review['stage']}, {rounds} round{'s' if rounds != 1 else ''}"


def _item_hint(t: Dict[str, Any], key: str) -> str:
    """What happens next to item ``key``, or what a person can do with it."""
    tid = _label(t)
    if not _is_open(t):
        return f"task is {_closed_label(t['outcome'])}; nothing more runs."
    items = items_of(t["entries"])
    it = items[key]
    st = item_state(t, key, running_keys(t["entries"]))
    if st == "done":
        return f"{key} is done. " + _task_hint(t)
    if st == "dropped":
        return f"{key} is dropped. " + _task_hint(t)
    if st == "blocked":
        if folded(t)[key].get("review_state") == "human":
            return (f"{key} needs a person after its final review. To reset attempts and restart the review cycle, "
                    f'run blast bb retry {tid}/{key} --note "what to change".')
        return (f"{key} is blocked: blast bb retry {tid}/{key} runs it again; otherwise the planner gets it "
                f"(why: stuck) when nothing else on {tid} runs.")
    if st == "running":
        return f"{key} is running."
    view = board(t, running_keys(t["entries"]), director_roles=directors_of(t))
    if st == "waiting" and key in view.director_queue:
        return f"{key} is queued for the next available director run."
    if view.on_person(key):
        discuss = f"blast bb reply {tid}/{key} --summary \"...\" discusses it (the agent answers with a comment)"
        return (f"{key} waits for an answer: {discuss}; blast bb report {tid} --item {key} --summary \"...\" [--field "
                f"NAME=VALUE] closes it (or blast bb reply {tid}/{key} --mode reject --summary \"...\").")
    if held(t):
        return f"{tid} is held: {key} can start after blast set {tid} --run running."
    if not _started(t):
        return f"{tid} is not started: the scheduler does not start {key} (blast set {tid} --run running)."
    pending = [a for a in it.after if item_state(t, a) != "done"]
    if st == "waiting" and pending:
        return f"{key} starts when {', '.join(pending)} {'is' if len(pending) == 1 else 'are'} done."
    if st == "ready" and over_budget(t) and not it.final:
        return f"{tid} is over budget: {key} does not start."
    return _server_problem() or f"the scheduler starts {key} on its next scan."


def next_step(t: Dict[str, Any], tasks: Optional[Dict[str, Dict[str, Any]]] = None,
              item: Optional[str] = None) -> str:
    """One line telling the agent what the protocol expects next. On an auto task, ``item`` is
    the work item the caller runs ($BLAST_ITEM)."""
    tid = _label(t)
    if _started(t) and _is_open(t):
        return _item_next(t, item)
    if not _is_open(t):
        mg = t.get("merge")
        if mg and mg.get("commit"):
            msg = f"task is {_closed_label(t['outcome'])}, merged as {str(mg['commit'])[:10]}"
            if t.get("worktree"):
                from ..harness.worktree import WORKTREES_DIR
                path = f"{WORKTREES_DIR}/{t['task']}"
                return f"{msg}; remove the worktree if it still exists: git worktree remove {path}."
            return f"{msg}; nothing to do."
        if t.get("worktree"):
            from ..harness.worktree import WORKTREES_DIR, branch_name
            path, branch = f"{WORKTREES_DIR}/{t['task']}", branch_name(t["task"])
            return (f"task is {_closed_label(t['outcome'])}. Review {branch} with git log HEAD..{branch} "
                    f"and check git -C {path} status for remaining edits. Merge with blast bb merge {t['task']}.")
        return f"task is {_closed_label(t['outcome'])}; nothing to do (a person can reopen it with blast set --run running)."
    n = len(items_of(t["entries"]))
    if n:
        return f"{n} item(s) on {tid}; blast set {tid} --run running runs them"
    return f"no items on {tid}: read it with blast bb show {tid}; close it: blast bb resolve {tid} --outcome RESOLVED|BUDGET_LIMITED|ABANDONED --summary \"...\""


def _entry_line(e: Dict[str, Any]) -> str:
    act = e.get("action", "?")
    turn = f"T{e['turn']}" if isinstance(e.get("turn"), int) else "--"
    tag = ""
    if act == "RESOLVE_TASK":
        tag = f"[{e.get('outcome')}] "
    elif act == "ITEM" and (e.get("why") or {}).get("kind") == "message":
        tag = f"[{e['key']}] "
    links = e.get("links") or []
    if links:
        link_text = ", ".join(f"{link['relation']} {link['id']}" for link in links)
        targets = {link["id"] for link in links}
    else:
        target = e.get("idea_id") or e.get("parent_id")
        link_text = target or ""
        targets = {target} if target else set()
    on = f" -> {link_text}" if link_text else ""
    turn_col = f" {turn:>3}" if turn != "--" else ""   # item tasks have no turns
    line = (f"{e.get('id', '?'):<6}{turn_col} {style.action(act, 13)} {style.paint(e.get('author') or '-', 'dim')}"
            f"{on}: {tag}{headline(e.get('summary') or entry_text(e))}")
    refs = [ref_text(r) for r in (e.get("refs") or []) if isinstance(r, dict) and r.get("value") not in targets]
    if refs:
        line += style.paint(f"  (refs: {', '.join(refs)})", "dim")
    return line


def _entry_body(e: Dict[str, Any]) -> List[str]:
    out = []
    points = summary_lines(e.get("summary"))[1:]  # the entry line already shows the title
    out += [f"    {p}" for p in points]
    if e.get("action") == "ITEM":
        prompt_lines = Item.from_record(e).input_prompt.strip().splitlines()
        out += ["    " + line for line in prompt_lines[1:]]
    if e.get("goal") and e.get("action") == "TASK_CREATED":
        out.append("    goal: " + str(e["goal"]).replace("\n", "\n    "))
    if e.get("data"):
        out.append(f"    data: {json.dumps(e['data'], sort_keys=True)}")
    if e.get("constraints") and e.get("action") == "TASK_CREATED":
        out.append(f"    constraints: {'; '.join(e['constraints'])}")
    if e.get("action") == "TASK_CREATED" and e.get("tags"):
        out.append(f"    tags: {', '.join(e['tags'])}")
    return out


def _ltm_scope(eng: BlastEngine, scope: Optional[str], repo: Optional[str]) -> Any:
    """LTM repo filter: explicit --repo wins, else the project's repos (or None for --scope all)."""
    explicit_repos = _split_ids([repo]) if repo is not None else []
    explicit_repo: Any = (explicit_repos[0] if len(explicit_repos) == 1 else explicit_repos) if explicit_repos else repo
    p = eng.project
    if p is None or (scope or "project") == "all":
        return explicit_repo
    proj_repo: Any = p.repos if len(p.repos) > 1 else p.repo
    return explicit_repo if repo is not None else proj_repo


def _checklist_lines(t: Dict[str, Any], item: Item, templates: Optional[Mapping[str, Any]] = None) -> List[str]:
    """A ``human`` item's checklist as ``[x]`` / ``[ ]`` lines with each to-do's notes and command, then
    the values it asks for and how to tick; [] for an item without a boolean field."""
    if item.role != HUMAN_ROLE:
        return []
    try:
        schema = [f for f in item_schema(item, templates) or () if f.fill == "output" and f.type != "role"]
    except ItemRejected:
        return []
    if not any(f.type == "boolean" for f in schema):
        return []
    state = folded(t).get(item.key) or {}
    values = state.get("form_values") or {}
    out = []
    for f in schema:
        v = values.get(f.name, f.value)
        extra = "" if f.required else ", optional"
        if f.type == "boolean":
            out.append(f"  {'[x]' if v is True else '[ ]'} {f.label or f.name}  ({f.name}{extra})")
            out += [f"      {line}" for line in f.background.split("\n") if line and not line.startswith("```")]
        else:
            shown = "(unset)" if v in (None, "", []) else value_text(v)
            out.append(f"  {f.name}{extra}: {shown}")
    if state.get("state") == "open":
        out.append(f"  tick: blast bb check {t['task']}/{item.key} FIELD  (a value: FIELD=VALUE)")
    return out


def _emit(args: argparse.Namespace, payload: Dict[str, Any], lines: List[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print("\n".join(lines))


def _wrote(args, eng: BlastEngine, tid: str, eid: str, extra: Optional[List[str]] = None,
           payload: Optional[Dict[str, Any]] = None, item: Optional[str] = None, *,
           show_next: bool = True) -> None:
    tasks = eng.get_blackboard_state()["tasks"]
    t = tasks[tid]
    rec = next((e for e in reversed(t["entries"]) if e.get("id") == eid), {})
    nxt = next_step(t, tasks, item)
    lines = [f"recorded {_entry_line(rec)}"] + (extra or [])
    if show_next:
        lines.append(f"{_next_label()} {nxt}")
    _emit(args, {"id": eid, "task": tid, "record": rec, "next": nxt, **(payload or {})}, lines)


def _next_label() -> str:
    return style.paint("next:", "bold")


def _env_item(eng: BlastEngine, tid: str, given_task: Optional[str]) -> Optional[str]:
    """$BLAST_ITEM, when it belongs to task ``tid``: no TASK was typed, or it is $BLAST_TASK."""
    key = os.environ.get("BLAST_ITEM")
    if not key or not given_task:
        return key or None
    env_task = os.environ.get("BLAST_TASK")
    try:
        return key if env_task and eng.find_task(env_task) == tid else None
    except LookupError:
        return None


def _wrote_item(args, eng: BlastEngine, tid: str, eid: Optional[str], hint, extra: Optional[List[str]] = None) -> None:
    """Print what a person's command wrote and the next: hint ``hint(task)``."""
    tasks = eng.get_blackboard_state()["tasks"]
    t = tasks[tid]
    rec = next((e for e in reversed(t["entries"]) if e.get("id") == eid), {}) if eid else {}
    nxt = hint(t)
    lines = ([f"recorded {_entry_line(rec)}"] if rec else []) + (extra or []) + [f"next: {nxt}"]
    _emit(args, {"id": eid, "task": tid, "record": rec, "next": nxt}, lines)
