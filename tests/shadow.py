"""The shadow check of docs/design/item-state.md (phases 1 to 2): the stored item state against
today's derivation.

``items.replay`` applies the transition table (``items.next_state``) to every record of a board, as
the write paths do when they append and as ``migrate-items`` does for an item without patches;
``disagreements`` compares what that adds up to with what ``core.items`` and ``harness.runs`` work
out from the record order, after every record of the board. ``check_board`` does it for a board file, and for the patches the file really holds: they
must be the ones the table gives.

``conftest.py`` runs ``check_board`` on every board a test leaves under its ``tmp_path``, and
``disagreements`` on the boards ``test_items.py`` builds in memory."""
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from blast.core.common import AGENT_FINISHED, AGENT_STARTED, ITEM_UPDATED, iter_board_records
from blast.core.items import (
    HUMAN_REPLY, HUMAN_ROLE, ITEM, ItemRejected, Replay, fold, is_comment_run,
    item_changes, replay, stored_state, unpatched, waits_how, whole_state,
)
from blast.core.items import (
    _derived_board as board,
    _derived_comment_due as comment_due, _derived_open_reply as open_reply,
    _derived_root_kind as root_kind, _derived_state as item_state, is_asked,
)
from blast.core.items import _fold_into
from blast.core.runs import pair_runs
from blast.harness.runs import attempts_for_item

Entries = Sequence[Dict[str, Any]]


def _derived_session(entries: Entries, key: str) -> Any:
    """The session a reply turn resumes (``agents.runs.last_session`` with ``failed``): that of the
    item's last run that is no comment turn. ``...`` when a ``fresh`` reply came after that run
    started: the runner then starts a new session whatever the runs say."""
    runs = [r for r in pair_runs(entries, item=key) if not is_comment_run(r["started"])]
    if not runs:
        return None
    if any(r.get("action") == HUMAN_REPLY and r.get("item") == key and r.get("fresh") and not r.get("reject")
           and not r.get("open") for r in entries[runs[-1]["start_idx"]:]):
        return ...
    return (runs[-1]["finished"] or {}).get("session_id") or runs[-1]["started"].get("session_id")


def queued_outcome(entries: Entries, key: str) -> bool:
    """The one case where the two are known to differ (docs/design/item-state.md, Consistency): the
    item's last acting reply was written while a run of the item was open, and a REPORT or BLOCKED
    of the item came after it before the item's next run started. Today's derivation ignores that
    record until the next run starts and counts it from then on; the stored state ignores the run's
    own for good and counts one written after the run ended at once."""
    reply = next((i for i in range(len(entries) - 1, -1, -1)
                  if entries[i].get("action") == HUMAN_REPLY and entries[i].get("item") == key
                  and not entries[i].get("reject") and not entries[i].get("open")), -1)
    runs = [r for r in pair_runs(entries, item=key) if not is_comment_run(r["started"])]
    if reply < 0 or not any(r["start_idx"] < reply and (r["finish_idx"] is None or r["finish_idx"] > reply) for r in runs):
        return False
    end = min((r["start_idx"] for r in runs if r["start_idx"] > reply), default=len(entries))
    return any(r.get("item") == key and r.get("action") in ("REPORT", "BLOCKED") for r in entries[reply:end])


def disagreements(entries: Entries, items: Optional[Dict[str, Dict[str, Any]]] = None, *,
                  max_cost_usd: Optional[float] = None, run: Optional[str] = None) -> List[str]:
    """Where the stored state ``items`` (default: ``replay(entries)``) and today's derivation of
    ``entries`` differ, one line per item and fact; empty when they agree."""
    entries = [r for r in entries if r.get("action") != ITEM_UPDATED]
    items = replay(entries) if items is None else items
    task = {"task": "t", "entries": entries, "max_cost_usd": max_cost_usd, "run": run}
    running = {k for k, it in items.items() if it.get("run")}
    with_runs, plain = board(task, running), board(task, ())
    out: List[str] = []

    known = {k for k in items if queued_outcome(entries, k)}

    for key, it in items.items():
        if not it.get("state"):
            continue  # no patch was ever written for it

        def differ(what: str, stored: Any, derived: Any) -> None:
            if stored != derived:
                out.append(f"{key}: {what}: stored {stored!r}, derived {derived!r}")

        human = it.get("role") == HUMAN_ROLE
        differ("asked", bool(it.get("ask")), is_asked(entries, key))
        differ("reply", it.get("reply"), (open_reply(entries, key) or {}).get("reply"))
        # a comment turn is no attempt: today's count leaves it out by its ``work.reply``, which a board
        # written by hand may lack
        differ("attempts", it.get("attempts"), attempts_for_item(
            [r for r in entries if not (r.get("action") == AGENT_STARTED and is_comment_run(r))], key))
        runs = pair_runs(entries, item=key)
        differ("turns", it.get("turns"), len(runs))
        cost = sum(float(c) for c in ((r["finished"] or {}).get("cost_usd") for r in runs)
                   if isinstance(c, (int, float)) and not isinstance(c, bool))
        differ("cost_usd", round(it.get("cost_usd") or 0.0, 6), round(cost, 6))
        session = _derived_session(entries, key)
        differ("session", it.get("session"), it.get("session") if session is ... else session)
        if key in known or known & set(it.get("after") or ()):
            continue  # its state, or that of an item it waits for, is the known case
        state = it["state"]
        deps = all((items.get(a) or {}).get("state") == "done" for a in it.get("after") or ())
        if state in ("open", "asked", "approval"):  # ready / waiting stay derived
            ready = state == "open" and deps and not human and not with_runs.held
            state = "ready" if ready else "waiting"
        differ("state", state, with_runs.state(key))
        waits = stored_state(it, running=False)
        differ("waits on a person", (waits in ("asked", "approval") or (waits == "open" and human)) and deps,
               plain.on_person(key))
        differ("root", waits_how(it), root_kind(task, key))
        differ("comment turn due", bool(waits_how(it) and it.get("comment")
                                        and it.get("comment") != it.get("comment_seen")),
               comment_due(task, key, default_role="*"))
    return out


def shadow(entries: Entries, **task: Any) -> List[str]:
    """``disagreements`` after every record of the board: ``"<n records>: <line>"``."""
    entries = [r for r in entries if r.get("action") != ITEM_UPDATED]
    rep, out = Replay(), []
    for n, rec in enumerate(entries, 1):
        rep.add(rec)
        if rec.get("action") in (ITEM, AGENT_STARTED, AGENT_FINISHED) or rec.get("item") or rec.get("keys"):
            out += [f"{n} records ({rec.get('action')} {rec.get('id')}): {line}"
                    for line in disagreements(entries[:n], rep.items, **task)]
    return out


def refused(records: Entries) -> List[str]:
    """The messages of a board the write paths wrote that the transition table's own guard would
    have refused: it must refuse no more than their guards do today (the known case aside)."""
    items: Dict[str, Dict[str, Any]] = {}
    seen: List[Dict[str, Any]] = []
    out: List[str] = []
    for rec in records:
        if rec.get("kind") == "msg" and rec.get("action") != ITEM:
            try:
                item_changes(items, rec)
            except ItemRejected as e:
                if not any(queued_outcome(seen, k) for k in [rec.get("item")] + list(rec.get("keys") or ())):
                    out.append(f"{rec.get('action')} {rec.get('id')} is on the board, the table refuses it: {e}")
        _fold_into(items, rec)
        if rec.get("action") != ITEM_UPDATED:
            seen.append(rec)
    return out


def read_tasks(path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """{task: its records in board order} of a board file, from each task's TASK_CREATED on."""
    tasks: Dict[str, List[Dict[str, Any]]] = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for rec in iter_board_records(f, path):
            if not isinstance(rec, dict) or not rec.get("task") or rec.get("kind") not in ("msg", "event"):
                continue
            if rec.get("action") == "TASK_CREATED":
                tasks.setdefault(rec["task"], [])
            if rec["task"] in tasks:
                tasks[rec["task"]].append(rec)
    return tasks


def check_board(path: Path) -> List[str]:
    """Every disagreement on a board file: per task, ``shadow`` of its records, and its patches
    against the ones the transition table gives. A task where a record's patch is missing was
    written by hand in part (a test appending records): its stored state is not looked at."""
    out: List[str] = []
    for tid, records in read_tasks(path).items():
        if any(r.get("action") in ("ITEM", "YIELD") and (r.get("staged") or r.get("parent") or r.get("action") == "YIELD")
               for r in records):
            continue  # a board with the form envelope (staged items, parents, yields): today's derivation does not know it
        out += [f"{tid}: {line}" for line in shadow(records)]
        patches = [r for r in records if r.get("action") == ITEM_UPDATED]
        if not patches:
            continue
        out += [f"{tid}: {rec.get('action')} {rec.get('id')} changed item {key!r} and wrote no patch"
                for rec, key, _ in unpatched(records)]
        out += [f"{tid}: {line}" for line in refused(records)]
        # an item written before patches has them from its migration patch on (no ``cause``: its whole state)
        live = {p["item"] for p in patches} - {p["item"] for p in patches if not p.get("cause")}
        rep, want = Replay(), []
        for rec in records:
            if rec.get("action") == ITEM_UPDATED and not rec.get("cause"):
                live.add(rec.get("item"))
                want.append({"cause": None, "item": rec.get("item"),
                             "changes": whole_state(rep.items.get(rec.get("item")) or {})})
            n = len(rep.patches)
            rep.add(rec)
            want += [p for p in rep.patches[n:] if p["item"] in live]
        got = [{"cause": p.get("cause"), "item": p.get("item"), "changes": p.get("changes")} for p in patches]
        if json.dumps(got, sort_keys=True) != json.dumps(want, sort_keys=True):
            out += [f"{tid}: patch {g} on the board, the table gives {w}" for g, w in zip(got, want) if g != w]
            out += [f"{tid}: {len(got)} patches on the board, the table gives {len(want)}"] * (len(got) != len(want))
        out += [f"{tid}: fold: {line}" for line in disagreements(records, fold(records))]
    return out
