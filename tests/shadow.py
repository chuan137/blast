"""The patch check of docs/design/item-state.md: the ITEM_UPDATED patches a board holds against the
transition table.

``items.replay`` applies the transition table (``items.next_state``) to every record of a board, as
the write paths do when they append it. ``check_board`` does that for a board file: the patches the
file really holds must be the ones the table gives, no record that changes an item may lack its patch,
and the table's own guard must refuse no more than the write paths' guards do.

``conftest.py`` runs ``check_board`` on every board a test leaves under its ``tmp_path``."""
import json
from pathlib import Path
from typing import Any, Dict, List, Sequence

from blast.core.common import ITEM_UPDATED, iter_board_records
from blast.core.fleet import load_project_fleet
from blast.core.items import (
    DIRECTOR_ROLES, HUMAN_REPLY, ITEM, ItemRejected, Replay, is_comment_run, item_changes, replay, unpatched,  # noqa: F401
)
from blast.core.items import _fold_into
from blast.core.runs import pair_runs

Entries = Sequence[Dict[str, Any]]


def queued_outcome(entries: Entries, key: str) -> bool:
    """The one case the table's guard may refuse though the write paths accepted it (docs/design/item-state.md,
    Consistency): the item's last acting reply was written while a run of the item was open, and a REPORT
    or BLOCKED of the item came after it before the item's next run started."""
    reply = next((i for i in range(len(entries) - 1, -1, -1)
                  if entries[i].get("action") == HUMAN_REPLY and entries[i].get("item") == key
                  and not entries[i].get("reject") and not entries[i].get("open")), -1)
    runs = [r for r in pair_runs(entries, item=key) if not is_comment_run(r["started"])]
    if reply < 0 or not any(r["start_idx"] < reply and (r["finish_idx"] is None or r["finish_idx"] > reply) for r in runs):
        return False
    end = min((r["start_idx"] for r in runs if r["start_idx"] > reply), default=len(entries))
    return any(r.get("item") == key and r.get("action") in ("REPORT", "BLOCKED") for r in entries[reply:end])


def refused(records: Entries, *, director_roles: Sequence[str] = DIRECTOR_ROLES) -> List[str]:
    """The messages of a board the write paths wrote that the transition table's own guard would
    have refused: it must refuse no more than their guards do today (the known case aside)."""
    items: Dict[str, Dict[str, Any]] = {}
    causes: Dict[Any, Dict[str, Any]] = {}
    seen: List[Dict[str, Any]] = []
    out: List[str] = []
    for rec in records:
        if rec.get("kind") == "msg" and rec.get("action") != ITEM:
            try:
                item_changes(items, rec, director_roles=director_roles)
            except ItemRejected as e:
                if not any(queued_outcome(seen, k) for k in [rec.get("item")] + list(rec.get("keys") or ())):
                    out.append(f"{rec.get('action')} {rec.get('id')} is on the board, the table refuses it: {e}")
        _fold_into(items, rec, causes)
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


def legacy_yielding(want: List[Dict[str, Any]], got: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``want`` with ``yielding`` left out of each patch whose board patch has no such field: a patch
    written before ``yielding`` was stored. ``fold`` gives such a patch the value the table gives
    (``items._legacy_yielding``), so the folded item agrees with the table all the same."""
    by_cause = {(g["cause"], g["item"]): g["changes"] for g in got if isinstance(g.get("changes"), dict)}
    out = []
    for w in want:
        board = by_cause.get((w["cause"], w["item"]))
        if board is not None and "yielding" not in board and "yielding" in w["changes"]:
            w = {**w, "changes": {k: v for k, v in w["changes"].items() if k != "yielding"}}
        out.append(w)
    return out


def _board_director_roles(path: Path) -> Sequence[str]:
    try:
        pdir = path.parents[2]
        if (pdir / "project.json").is_file() and pdir.parent.name == "projects":
            return load_project_fleet(pdir.parent.parent, pdir.name).director_roles()
    except Exception:  # noqa: BLE001
        pass
    return DIRECTOR_ROLES


def check_board(path: Path) -> List[str]:
    """Every disagreement on a board file: per task, the patches the board holds against the ones the
    transition table gives, and the records whose patch is missing. A task where a record's patch is
    missing was written by hand in part (a test appending records): its stored state is not looked at."""
    d_roles = _board_director_roles(path)
    out: List[str] = []
    for tid, records in read_tasks(path).items():
        patches = [r for r in records if r.get("action") == ITEM_UPDATED and r.get("cause")]  # no cause: a person's ticks
        if not patches:
            continue
        out += [f"{tid}: {rec.get('action')} {rec.get('id')} changed item {key!r} and wrote no patch"
                for rec, key, _ in unpatched(records, director_roles=d_roles)]
        out += [f"{tid}: {line}" for line in refused(records, director_roles=d_roles)]
        live = {p["item"] for p in patches}
        rep = Replay(director_roles=d_roles).feed(records)
        got = [{"cause": p.get("cause"), "item": p.get("item"), "changes": p.get("changes")} for p in patches]
        want = legacy_yielding([p for p in rep.patches if p["item"] in live], got)
        if json.dumps(got, sort_keys=True) != json.dumps(want, sort_keys=True):
            out += [f"{tid}: patch {g} on the board, the table gives {w}" for g, w in zip(got, want) if g != w]
            out += [f"{tid}: {len(got)} patches on the board, the table gives {len(want)}"] * (len(got) != len(want))
    return out
