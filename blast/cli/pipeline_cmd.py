"""blast CLI: ``blast pipeline run | status | retry audit`` (docs/design/pipeline-skills.md section 6.3).

``audit`` here is the board audit (blast/pipeline/board_audit.py). ``blast mem audit`` reviews staged
memories and ``blast bb audit`` attributes a task's cost; neither is related.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any, Optional

from ..setup.projects import default_home
from .common import CliError


def _project(args) -> Optional[str]:
    return getattr(args, "project_sub", None) or args.project  # not $BLAST_PROJECT: the default is all


def _audit(args, **options: Any):
    from ..pipeline import BoardAudit, SkillError
    try:
        return BoardAudit(default_home(args.home), **options)
    except SkillError as e:
        raise CliError(str(e)) from e


def cmd_board_audit_run(args) -> None:
    from ..pipeline import SkillError
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    project, task = _project(args), args.task
    if task is not None and task.lstrip("t#").isdigit():
        task = "t" + task.lstrip("t#")
    audit = _audit(args, project=project, task=task, from_start=args.from_start, dry_run=args.dry_run)
    print(f"[blast] board audit -> {args.dry_run or 'pipelines-state/audit/results/'}", file=sys.stderr)
    fresh = audit.pipeline.ledger
    fresh.refresh()
    if fresh.started is None and not args.from_start:
        print("[blast] first run of this ledger: only records written from now on are read (--from-start "
              "reads the history)", file=sys.stderr)
    try:
        if args.once:
            done = audit.once()
            s = audit.pipeline.summary()
            print(f"[blast] {done} unit(s) attempted; {s['states']['waiting']} waiting to be retried, "
                  f"{s['states']['dead']} dead", file=sys.stderr)
        else:
            audit.follow()
    except KeyboardInterrupt:
        pass
    except SkillError as e:  # edited while running
        raise CliError(str(e)) from e
    finally:
        audit.stop()


def cmd_board_audit_status(args) -> None:
    """Read only: nothing is created or locked."""
    from ..pipeline.board_audit import fold_issues, read_results, results_dir
    audit = _audit(args)
    ledger = audit.pipeline.ledger
    summary = audit.pipeline.summary()
    root = results_dir(default_home(args.home))
    issues, decisions = [], 0
    for path in sorted(root.glob("*/*.jsonl")):
        results = read_results(path)
        decisions += sum(len(r.get("decisions") or []) for r in results)
        issues += [{"stream": f"{path.parent.name}/{path.stem}", **i}
                   for i in fold_issues(results).values() if i["status"] == "open"]
    out = {"pipeline": "audit", "ledger": ledger.path.exists(), "states": summary["states"],
           "skipped": summary["skipped"],
           "dead": [{"unit": i, "stream": ledger.units[i].stream, "error": ledger.units[i].error}
                    for i in summary["dead"]],
           "open_circuits": sorted({ledger.stage_engine[s] for s, is_open in summary["circuit"].items() if is_open}),
           "results": str(root), "decisions": decisions, "open_issues": issues}
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if not out["ledger"]:
        print("no ledger yet: `blast pipeline run audit` creates it")
        return
    print("units: " + (", ".join(f"{n} {state}" for state, n in out["states"].items() if n) or "none"))
    if out["skipped"]:
        print("skipped: " + ", ".join(f"{n} {reason}" for reason, n in out["skipped"].items()))
    for engine in out["open_circuits"]:
        print(f"circuit open: {engine}")
    for d in out["dead"]:
        print(f"dead: {d['unit']} {d['stream']}: {str(d['error'])[:200]}")
    if out["dead"]:
        print("  queue them again with `blast pipeline retry audit UNIT...` or `--all-dead`")
    print(f"results in {root}: {decisions} decision(s), {len(issues)} open issue(s)")
    for i in issues:
        print(f"  {i['stream']} [{i['severity']}] {i['issue_key']}: {' '.join(i['title'].split())}")


def cmd_board_audit_retry(args) -> None:
    if bool(args.units) == args.all_dead:
        raise CliError("name the units to retry, or pass --all-dead (not both)", 2)
    ledger = _audit(args).pipeline.ledger
    if not ledger.path.exists():  # taking the lock would create the state directory
        if args.all_dead:
            print("no ledger yet: no dead units")
            return
        raise CliError(f"no ledger yet: no unit {', '.join(args.units)}")
    with ledger.lock():
        ids = ledger.summary()["dead"] if args.all_dead else list(dict.fromkeys(args.units))
        problems = [f"no unit {i}" if i not in ledger.units else f"{i} is not dead"
                    for i in ids if i not in ledger.units or ledger.units[i].state != "dead"]
        if problems:
            raise CliError(f"{'; '.join(problems)}. Nothing was requeued")
        for i in ids:
            ledger.requeue(i)
    if not ids:
        print("no dead units")
        return
    print(f"queued again: {' '.join(ids)}. A running audit picks them up; else run "
          "`blast pipeline run audit --once`")


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    group = sub.add_parser(
        "pipeline", help="background pipelines: the board audit (not `blast mem audit`)").add_subparsers(
        dest="cmd", required=True)

    def add(name: str, fn: Any, help_: str) -> argparse.ArgumentParser:
        sp = group.add_parser(name, parents=[common], help=help_)
        sp.add_argument("name", choices=["audit"], help="audit: review task board records")
        sp.set_defaults(fn=fn, no_engine=True)
        return sp

    sp = add("run", cmd_board_audit_run, "follow the boards and review what is new (spends on models)")
    sp.add_argument("--once", action="store_true", help="review what is there now, then exit")
    sp.add_argument("--task", help="only this task (default: every task; --project narrows to a project)")
    sp.add_argument("--from-start", action="store_true", help="read boards not yet audited from their first record")
    sp.add_argument("--dry-run", metavar="FILE",
                    help="append results to FILE, with a ledger of its own (still spends on models)")
    sp.add_argument("-v", "--verbose", action="store_true")
    add("status", cmd_board_audit_status, "units, dead units, open issues")
    sp = add("retry", cmd_board_audit_retry, "queue dead units again")
    sp.add_argument("units", nargs="*", metavar="UNIT")
    sp.add_argument("--all-dead", action="store_true")
