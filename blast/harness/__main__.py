"""python -m blast.harness round ROLE TASK | hook-stop ROLE

    python -m blast.harness round planner t5 --project blast    # t5's ready planner item, if it has one
    python -m blast.harness round explorer t6                   # t6's first ready explorer item
    python -m blast.harness hook-stop planner                   # Claude Code Stop hook (passed to runs)

The server runs these roles continuously on the work items of auto tasks (blast-server);
``round`` runs one ready item of the role on an auto task, through the scheduler's gates.
A task driven by hand has nothing to run. A request is rejected while
another scheduler owns BLAST_HOME.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from ..agents.roles import spec_from_role
from ..core import BlastEngine
from ..setup.fleet import builtin_coding_fleet, load_project_fleet
from ..setup.projects import resolve_project
from .hooks import hook_stop
from .scheduler import Scheduler, SchedulerAlreadyRunning


def main(argv=None, *, prog: str = "python -m blast.harness") -> int:
    p = argparse.ArgumentParser(prog=prog, description="agent role runs")
    p.add_argument("--home", help="blast home (default $BLAST_HOME, else ~/.blast)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("round", help="run one ready item of ROLE on an auto task")
    sp.add_argument("role")
    sp.add_argument("task")
    sp.add_argument("--project", help="project id (default $BLAST_PROJECT, else the project whose root holds cwd)")
    sp.add_argument("--cwd", help="working directory for the run (default: the project's first root)")
    sp.add_argument("--model")
    sp.add_argument("--timeout", type=float)
    sp = sub.add_parser("hook-stop", help="Claude Code Stop hook for ROLE's runs")
    sp.add_argument("role")
    a = p.parse_args(argv)

    if a.cmd == "hook-stop":
        out = hook_stop(a.role)
        if out:
            print(out)
        return 0

    home = Path(a.home or os.environ.get("BLAST_HOME") or Path.home() / ".blast")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    kw = {k: v for k, v in (("model", a.model), ("timeout", a.timeout)) if v is not None}
    proj, _ = resolve_project(home, a.project, cwd=Path.cwd())
    eng = BlastEngine(str(home), project=proj.id)
    task = eng.find_task(a.task)  # t12, 12, #12 or title words
    snapshot = eng.task_fleet_snapshot(task)
    fleet = snapshot[0] if snapshot is not None else load_project_fleet(home, project=proj.id)
    if a.role in fleet.roles:
        spec = spec_from_role(fleet.roles[a.role], fleet=fleet, **kw)
    else:
        builtin = builtin_coding_fleet()
        if a.role in builtin.roles:
            spec = spec_from_role(builtin.roles[a.role], fleet=builtin, **kw)
        else:
            p.error(f"unknown role {a.role!r} for fleet {fleet.name!r} (roles: {', '.join(sorted(fleet.roles))})")
    try:
        result = Scheduler(home).run_once(proj.id, task, spec, cwd=a.cwd)
    except SchedulerAlreadyRunning as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
