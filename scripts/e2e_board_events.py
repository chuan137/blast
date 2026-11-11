"""Read-only views for the board-events e2e test (setup steps: docs/e2e-board-events.md).

    uv run python scripts/e2e_board_events.py status    # tasks: who is due, active run, recent runs
    uv run python scripts/e2e_board_events.py runs      # every AGENT_STARTED/AGENT_FINISHED, paired

Reads $BLAST_HOME (default: .e2e/home) and $BLAST_PROJECT (default: e2e).
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from blast import BlastEngine
from blast.agents.runs import active_runs, run_summary
from blast.core.runs import pair_runs
from blast.harness.decision import decide

HOME = Path(os.environ.get("BLAST_HOME", ".e2e/home")).resolve()
PROJECT = os.environ.get("BLAST_PROJECT", "e2e")


def eng() -> BlastEngine:
    return BlastEngine(str(HOME), project=PROJECT)


def _ago(ts) -> str:
    return f"{time.time() - ts:.0f}s ago" if ts else "-"


def status(_a) -> None:
    state = eng().get_blackboard_state()
    for tid, t in state["tasks"].items():
        due = sorted({intent.role for intent in decide(t).runs
                      if not active_runs(t["entries"],
                                         step_id=intent.step.step_id if intent.step else None,
                                         plan=intent.step.plan if intent.step else None)})
        runs = [run_summary(r) for r in pair_runs(t["entries"])]
        active = next((r for r in runs if r["active"]), None)
        print(f"{tid}  {t['status']}  turns {t['turns_used']}/{t['budget_max_turns']}"
              f"  awaiting_decider={t['awaiting_decider']}  halted={t['halted_by_decider']}")
        print(f"    open for: {', '.join(due) or '-'}")
        if active:
            print(f"    ACTIVE: {active['role']} pid {active['pid']} started {_ago(active['started_at'])}")
        for r in runs[-3:]:
            print(f"    run {r['started_id']} {r['role']:<8} {r['outcome'] or 'running':<9} "
                  f"session {(r['session_id'] or '')[:8]} {'resumed' if r['resumed'] else 'new':<7} "
                  f"${r['cost_usd'] or 0:.4f}")
        last = [e for e in t["entries"] if e["action"] not in ("AGENT_STARTED", "AGENT_FINISHED")][-1]
        print(f"    last entry: {last['action']} {last['entry_id']} by {last.get('author')}")


def runs(_a) -> None:
    for tid, t in eng().get_blackboard_state()["tasks"].items():
        for r in pair_runs(t["entries"]):
            s, f = r["started"], r["finished"] or {}
            print(f"{tid} {s['entry_id']} {s.get('role')} pid={s.get('pid')} work={s.get('work')} "
                  f"-> {f.get('outcome', 'UNFINISHED')} {f.get('data', '')}")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("status", "runs"):
        sub.add_parser(name)
    a = p.parse_args()
    globals()[a.cmd](a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
