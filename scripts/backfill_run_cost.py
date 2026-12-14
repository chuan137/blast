#!/usr/bin/env python3
"""Fill in the cost of abandoned runs that were recorded with none, from the capture proxy.

Usage: python scripts/backfill_run_cost.py [--home ~/.blast] [--project blast] [--since 2026-11-16] [--apply]

Without --apply it only prints what it would change. With --apply it rewrites the matching
AGENT_FINISHED lines of each task board of the project (tasks/t<n>/board.jsonl) in place (under the board's lock)
after saving a copy next to it as board.jsonl.bak-costfix-<time>. Each fixed record gets ``cost_usd`` plus
``data.usage``, ``data.models``, ``data.cost_estimated`` and ``data.recovered_from`` = "proxy".
Run it while no blast server is writing to that board.
"""
import argparse
import fcntl
import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from blast.agents.proxycost import recover, recovered_fields  # noqa: E402


def fix_board(home: Path, board: Path, since: float, apply: bool) -> None:

    with open(board, "r+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        lines = f.read().splitlines()
        recs = []
        for ln in lines:
            try:
                recs.append(json.loads(ln))
            except ValueError:
                recs.append(None)
        started = {r["id"]: r for r in recs if r and r.get("action") == "AGENT_STARTED" and "id" in r}
        total, changed = 0.0, 0
        for i, r in enumerate(recs):
            if not (r and r.get("action") == "AGENT_FINISHED" and r.get("started") in started):
                continue
            if r.get("outcome") != "abandoned" or r.get("cost_usd") is not None or (r.get("data") or {}).get("recovered_from"):
                continue
            if (r.get("timestamp") or 0) < since:
                continue
            s = started[r["started"]]
            sid, t0 = s.get("session_id"), s.get("timestamp")
            if not sid or not isinstance(t0, (int, float)):
                continue
            later = [x["timestamp"] for x in started.values()
                     if x is not s and x.get("session_id") == sid
                     and isinstance(x.get("timestamp"), (int, float)) and x["timestamp"] > t0]
            end = r.get("timestamp")
            rec = recover(home, sid, t0, min(([end] if isinstance(end, (int, float)) else []) + later, default=None),
                          model=s.get("model"), project=board.parent.parent.parent.name, run_id=s["id"])
            if not rec:
                continue
            when = (datetime.fromtimestamp(r["timestamp"]).strftime("%m-%d %H:%M")
                    if isinstance(r.get("timestamp"), (int, float)) else "??-?? ??:??")
            print(f"{when} {r.get('task')} {r['id']} session {sid[:8]}: {rec['calls']} calls, "
                  f"out {rec['usage']['out']}, cost {rec['cost_usd']}")
            if rec["cost_usd"] is None:
                print("   no price for its model - skipped")
                continue
            total += rec["cost_usd"]
            changed += 1
            r["cost_usd"] = rec["cost_usd"]
            r["data"] = {**(r.get("data") or {}), **recovered_fields(rec)}
            lines[i] = json.dumps(r, ensure_ascii=False)
        print(f"{changed} record(s), about ${total:.2f} recovered" + ("" if apply else " (dry run; pass --apply)"))
        if apply and changed:
            shutil.copy2(board, f"{board}.bak-costfix-{int(time.time())}")
            f.seek(0)
            f.write("\n".join(lines) + "\n")
            f.truncate()



def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", default=os.environ.get("BLAST_HOME") or "~/.blast")
    ap.add_argument("--project", default="blast")
    ap.add_argument("--since", help="only runs finished on/after this date (YYYY-MM-DD, local time)")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    home = Path(a.home).expanduser()
    since = datetime.fromisoformat(a.since).timestamp() if a.since else 0.0
    boards = sorted((home / "projects" / a.project / "tasks").glob("t*/board.jsonl"))
    for board in boards:
        fix_board(home, board, since, a.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
