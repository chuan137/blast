"""python -m blast.agents round ROLE TASK | hook-stop ROLE

    python -m blast.agents round planner t5 --project blast    # one planner run now, if t5 needs one
    python -m blast.agents round explorer t6                   # one planned step, if t6 needs it
    python -m blast.agents hook-stop planner                   # Claude Code Stop hook (passed to runs)

The server runs these roles continuously on auto plan tasks (blast-server); ``round``
runs one scheduler-validated assignment on an auto plan task. Non-auto tasks stay on the
interactive turn path. A request is rejected while another scheduler owns BLAST_HOME.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from ..core import BlastEngine
from .scheduler import Scheduler, SchedulerAlreadyRunning
from ..core.projects import resolve_project
from .hooks import hook_stop
from .roles import SPECS


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m blast.agents", description="planner and explorer runs")
    p.add_argument("--home", help="blast home (default $BLAST_HOME, else ~/.blast)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("round", help="run one planned assignment on an auto task")
    sp.add_argument("role", choices=sorted(SPECS))
    sp.add_argument("task")
    sp.add_argument("--project", help="project id (default $BLAST_PROJECT, else the project whose root holds cwd)")
    sp.add_argument("--cwd", help="working directory for the run (default: the project's first root)")
    sp.add_argument("--model")
    sp.add_argument("--timeout", type=float)
    sp = sub.add_parser("hook-stop", help="Claude Code Stop hook for ROLE's runs")
    sp.add_argument("role", choices=sorted(SPECS))
    a = p.parse_args(argv)

    if a.cmd == "hook-stop":
        out = hook_stop(a.role)
        if out:
            print(out)
        return 0

    home = Path(a.home or os.environ.get("BLAST_HOME") or Path.home() / ".blast")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    kw = {k: v for k, v in (("model", a.model), ("timeout", a.timeout)) if v is not None}
    spec = SPECS[a.role](**kw)
    proj, _ = resolve_project(home, a.project, cwd=Path.cwd())
    task = BlastEngine(str(home), project=proj.id).find_task(a.task)  # t12, 12, #12 or title words
    try:
        result = Scheduler(home).run_once(proj.id, task, spec, cwd=a.cwd)
    except SchedulerAlreadyRunning as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
