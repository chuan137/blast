"""blast CLI: ``blast buddy status | scan | check | chat`` (docs/design/buddy-pipeline.md)."""
from __future__ import annotations

import json
from typing import List

from ..core import BlastEngine
from .common import CliError, _resolve_task, _text


def _tasks(args, eng: BlastEngine) -> List[str]:
    if args.task:
        return [_resolve_task(eng, args.task)]
    return sorted(eng.get_blackboard_state()["tasks"], key=lambda t: (len(t), t))


def cmd_buddy_status(args, eng: BlastEngine) -> None:
    from ..agents import buddy, buddy_pipeline  # here: every blast command (and hook) imports this module

    project = eng.project
    state = buddy_pipeline.PipelineState(project).read()
    rows = []
    for task in _tasks(args, eng):
        if not project.board_file(task).exists():
            continue
        rows.append({"task": task, "records": len(buddy._records(project, task)),
                     "gate_seq": state["gate_seq"].get(task), "board_seq": buddy.board_cursor(project, task),
                     "findings": buddy.open_findings(project, task),
                     "deferred": [{"lane": d["lane"], "signal_keys": [x["signal_key"] for x in d["signals"]],
                                   "attempts": d["attempts"], "next_try_at": d["next_try_at"]}
                                  for d in state["deferred"] if d["task"] == task]})
    if args.json:
        print(json.dumps({"project": project.id, "tasks": rows}, ensure_ascii=False))
        return
    if not rows:
        print("no tasks")
    for r in rows:
        seen = lambda n: "-" if n is None else n
        print(f"{r['task']}  records={r['records']}  gate_seq={seen(r['gate_seq'])}  "
              f"board_seq={seen(r['board_seq'])}  findings={len(r['findings'])}  deferred={len(r['deferred'])}")
        for f in r["findings"]:
            print(f"  [{f['severity']}] {f['turn_id']} {f['title']}")
        for d in r["deferred"]:
            print(f"  deferred {d['lane']}: {', '.join(d['signal_keys'])}")


def cmd_buddy_scan(args, eng: BlastEngine) -> None:
    from ..agents import buddy, buddy_pipeline

    pipeline = buddy_pipeline.BuddyPipeline(buddy.BuddyRunner(eng.root), buddy_pipeline.RulesBuddyGate())
    signals = pipeline.scan(eng.project, _tasks(args, eng) if args.task else None)
    if args.json:
        print(json.dumps({"signals": signals}, ensure_ascii=False))
        return
    if not signals:
        print("no new signals")
    for s in signals:
        print(f"{s['task']}  {s['kind']}  {s['signal_key']}")


def cmd_buddy_check(args, eng: BlastEngine) -> None:
    from ..agents import buddy, buddy_pipeline

    runner = buddy.BuddyRunner(eng.root)
    pipeline = buddy_pipeline.BuddyPipeline(runner, buddy_pipeline.RulesBuddyGate())
    project, task = eng.project, _resolve_task(eng, args.task)
    try:
        outcome = pipeline.check(project, task, args.mode, args.focus)
    finally:
        runner.shutdown()
    turn = buddy.buddy_turns(project, task)[-1] if outcome == "done" else None
    if args.json:
        print(json.dumps({"task": task, "outcome": outcome, "turn": turn}, ensure_ascii=False))
    elif turn:
        print(f"{task}  {turn['id']} {turn['kind']}\n{turn['answer']}")
        if turn.get("finding"):
            print(f"[{turn['finding']['severity']}] {turn['finding']['title']}")
    if outcome == "busy":
        raise CliError(f"{task}: another Buddy turn or an agent run holds it; try again later", code=3)
    if outcome == "failed":
        raise CliError(f"{task}: the Buddy turn failed; nothing was written", code=1)
    if outcome == "none" and not args.json:
        print(f"{task}: nothing new to sum up")


def cmd_buddy_chat(args, eng: BlastEngine) -> None:
    from ..agents import buddy

    if len(args.words) > 2:
        raise CliError('usage: blast buddy chat [task] "question" (quote the question)', code=2)
    given, question = args.words if len(args.words) == 2 else (None, args.words[0])
    task = _resolve_task(eng, given)
    runner = buddy.BuddyRunner(eng.root)
    try:
        turn = runner.chat(eng.project, task, _text(question))
    except ValueError as e:  # also an @file or stdin that is not UTF-8
        raise CliError(str(e), code=2)
    except buddy.BuddyError as e:
        raise CliError(f"{task}: the Buddy turn failed; nothing was written: {e}", code=1)
    finally:
        runner.shutdown()
    if args.json:
        print(json.dumps(turn, ensure_ascii=False))
        return
    print(f"{task}  {turn['id']} {turn['kind']}\n{turn['answer']}")
    if turn.get("finding"):
        print(f"[{turn['finding']['severity']}] {turn['finding']['title']}")
    if turn.get("proposals"):
        print("proposals (not run):")
        for p in turn["proposals"]:
            if p["type"] == "dispatch":
                print(f"  dispatch  {p['label']}: {p['message']}")
            elif p["type"] == "task":
                print(f"  task  {p['title']}: {p['goal']}")
            else:
                print(f"  todos  {p['title']}")
                for i in p["items"]:
                    print(f"    - {i['text']}")
    for d in turn.get("doc_edits") or []:
        print(f"edited {d['path']}  +{d['added']}/-{d['deleted']}")
