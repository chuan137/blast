"""python -m blast.reviewer round|watch|hook-stop

    python -m blast.reviewer round t_3d98e3e4 --project blast   # one ready reviewer item, in the project's root
    python -m blast.reviewer watch                              # watch every project's auto tasks
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from ..harness.scheduler import Scheduler, SchedulerAlreadyRunning
from ..core import BlastEngine
from ..core.projects import resolve_project
from .hook import hook_stop
from .role import DEFAULT_TIMEOUT, reviewer_spec

log = logging.getLogger("blast.reviewer")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m blast.reviewer",
                                description="Claude Code reviewer rounds for the blast blackboard")
    p.add_argument("--home", help="blast home (default $BLAST_HOME, else ~/.blast)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def round_opts(sp):
        sp.add_argument("--model")
        sp.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    sp = sub.add_parser("round", help="run one ready reviewer item on an auto task (an ad hoc turn on a task driven by hand)")
    sp.add_argument("task")
    sp.add_argument("--project", help="project id (default $BLAST_PROJECT, else the project whose root holds cwd)")
    sp.add_argument("--cwd", help="code the reviewer may read (default: the project's first root)")
    round_opts(sp)
    sp = sub.add_parser("watch", help="watch auto tasks and run their reviewer items")
    round_opts(sp)
    sp.add_argument("--interval", type=float, default=1.0)
    sub.add_parser("hook-stop", help="Claude Code Stop hook (passed to reviewer runs)")
    a = p.parse_args(argv)

    if a.cmd == "hook-stop":
        out = hook_stop()
        if out:
            print(out)
        return 0

    home = Path(a.home or os.environ.get("BLAST_HOME") or Path.home() / ".blast")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.cmd == "round":
        proj, _ = resolve_project(home, a.project, cwd=Path.cwd())
        board = BlastEngine(str(home), project=proj.id)
        task = board.find_task(a.task)
        snapshot = board.task_fleet_snapshot(task)
        fleet = snapshot[0] if snapshot is not None else board.fleet()
        role = fleet.roles.get("reviewer")
        if role is None:
            p.error(f"fleet {fleet.name!r} has no reviewer role")
        spec = reviewer_spec(model=a.model, timeout=a.timeout, role_prompt=role.prompt, author=role.author)
        try:
            result = Scheduler(home).run_once(proj.id, task, spec, cwd=a.cwd)
        except SchedulerAlreadyRunning as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2))
        return 0

    def resolve_reviewer(project_id, fleet):
        role = fleet.roles.get("reviewer")
        if role is None:
            return {}
        return {"reviewer": reviewer_spec(model=a.model, timeout=a.timeout,
                                          role_prompt=role.prompt, author=role.author)}

    d = Scheduler(home, interval=a.interval, spec_resolver=resolve_reviewer)
    log.info("watching %s for reviews", home / "projects")
    try:
        d.run()
    except KeyboardInterrupt:
        pass
    finally:
        d.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
