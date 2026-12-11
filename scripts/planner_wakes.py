"""Planner wake statistics per task and per period, read from the board files.

    python scripts/planner_wakes.py [--home ~/.blast] [--project blast]

Periods are split at the merges of the fixes that changed when the planner wakes
(docs/design/planner-wake-metrics.md). Read-only: it never writes the board.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import json
import os
import re

FIXES = [  # (label, merge time): a task belongs to the period it was created in
    ("t85", "2026-11-30T22:19:23+01:00"),   # dead_end no longer re-wakes as stuck
    ("t94", "2026-12-01T21:14:05+01:00"),   # wake only on unobserved board input
    ("t101", "2026-12-03T21:33:20+01:00"),  # review via role field; branch fails stay in the branch
]
DIRECTORS = ("planner", "chair")


def period(ts: float) -> str:
    label = "before t85"
    for name, when in FIXES:
        if ts >= dt.datetime.fromisoformat(when).timestamp():
            label = f"after {name}"
    return label


def task_stats(path: str) -> dict | None:
    recs = [json.loads(line) for line in open(path, encoding="utf-8")]
    if not recs:
        return None
    created = next((r["timestamp"] for r in recs if r.get("action") == "TASK_CREATED"), recs[0].get("timestamp"))
    runs = [r for r in recs if r.get("action") == "AGENT_STARTED" and (r.get("work") or {}).get("kind") != "comment"]
    if not runs:
        return None
    children = {r.get("key") for r in recs if r.get("action") == "ITEM" and r.get("parent")}
    director_runs = {r["id"] for r in runs if r.get("role") in DIRECTORS and r.get("item") not in children}
    cost = collections.Counter()
    for r in recs:
        if r.get("action") == "AGENT_FINISHED":
            cost["planner" if r.get("started") in director_runs else "worker"] += r.get("cost_usd") or 0
    items = {r.get("key") or r.get("item") for r in recs
             if r.get("action") == "ITEM" and r.get("role") not in (None, "human")
             and (r.get("role") not in DIRECTORS or r.get("parent"))}
    wakes = collections.Counter()
    for r in recs:
        kind = (r.get("why") or {}).get("kind")
        if r.get("action") == "WAKE" or (r.get("action") == "ITEM" and r.get("role") in DIRECTORS
                                        and not r.get("parent") and not r.get("revises") and kind and kind != "message"):
            wakes[kind or "?"] += 1
    return {
        "period": period(created), "items": len(items),
        "planner_runs": len(director_runs),
        "worker_runs": len(runs) - len(director_runs),
        "planner_cost": cost["planner"], "worker_cost": cost["worker"], "wakes": wakes,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--home", default=os.environ.get("BLAST_HOME", "~/.blast"))
    ap.add_argument("--project", default="blast")
    args = ap.parse_args()
    root = os.path.join(os.path.expanduser(args.home), "projects", args.project, "tasks")
    rows = []
    for d in sorted(glob.glob(os.path.join(root, "t*")), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
        board = os.path.join(d, "board.jsonl")
        s = task_stats(board) if os.path.exists(board) else None
        if s:
            rows.append((os.path.basename(d), s))
    for t, s in rows:
        print(f"{t:5} {s['period']:11} items={s['items']:2} planner_runs={s['planner_runs']:2} "
              f"planner_cost=${s['planner_cost']:.2f} worker_cost=${s['worker_cost']:.2f} wakes={dict(s['wakes'])}")
    print()
    print("| period | tasks | planner runs / item | planner runs / task | stuck / drained wakes | planner cost share |")
    print("|---|---|---|---|---|---|")
    order = ["before t85"] + [f"after {n}" for n, _ in FIXES]
    for p in order:
        group = [s for _, s in rows if s["period"] == p]
        if not group:
            continue
        items = sum(s["items"] for s in group)
        pruns = sum(s["planner_runs"] for s in group)
        pc, wc = sum(s["planner_cost"] for s in group), sum(s["worker_cost"] for s in group)
        stuck = sum(s["wakes"]["stuck"] for s in group)
        drained = sum(s["wakes"]["drained"] for s in group)
        print(f"| {p} | {len(group)} | {pruns / max(items, 1):.2f} | {pruns / len(group):.1f} | {stuck} / {drained} "
              f"| {pc / max(pc + wc, 1e-9):.0%} |")


if __name__ == "__main__":
    main()
