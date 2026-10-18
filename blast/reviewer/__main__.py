"""python -m blast.reviewer round|watch|hook-stop

    python -m blast.reviewer round t_3d98e3e4 --project blast   # one round now, in the project's root
    python -m blast.reviewer watch                              # watch every project's board
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from ..agents.dispatch import Dispatcher
from ..agents.runner import run_round
from ..projects import resolve_project
from .hook import hook_stop
from .role import DEFAULT_TIMEOUT, reviewer_spec

PLUGIN_HELP = "plugin dir or .zip (default: $BLAST_REVIEWER_PLUGIN, else the one in blast/reviewer/plugin)"
log = logging.getLogger("blast.reviewer")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m blast.reviewer",
                                description="Claude Code reviewer rounds for the blast blackboard")
    p.add_argument("--home", help="blast home (default $BLAST_HOME, else ~/.blast)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def round_opts(sp):
        sp.add_argument("--plugin", type=Path, help=PLUGIN_HELP)
        sp.add_argument("--model")
        sp.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    sp = sub.add_parser("round", help="run one reviewer round on a topic, if it is open for the reviewer")
    sp.add_argument("topic")
    sp.add_argument("--project", help="project id (default $BLAST_PROJECT, else the project whose root holds cwd)")
    sp.add_argument("--cwd", help="code the reviewer may read (default: the project's first root)")
    round_opts(sp)
    sp = sub.add_parser("watch", help="watch every project's board and run rounds as reviews come due")
    round_opts(sp)
    sp.add_argument("--interval", type=float, default=1.0)
    sub.add_parser("hook-stop", help="Claude Code Stop hook (used by the plugin)")
    a = p.parse_args(argv)

    if a.cmd == "hook-stop":
        out = hook_stop()
        if out:
            print(out)
        return 0

    home = Path(a.home or os.environ.get("BLAST_HOME") or Path.home() / ".blast")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    spec = reviewer_spec(plugin=a.plugin, model=a.model, timeout=a.timeout)
    if a.cmd == "round":
        proj, _ = resolve_project(home, a.project, cwd=Path.cwd())
        print(json.dumps(run_round(home, proj.id, a.topic, spec, cwd=a.cwd), indent=2))
        return 0
    d = Dispatcher(home, interval=a.interval).subscribe(spec)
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
