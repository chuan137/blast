"""blast CLI: ``blast mem staging``, the candidate memories waiting for the audit, and ``mem audit``."""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..extract.textstream import _redact, env_secrets, has_credential
from ..core.blackboard._text import normalize_tags
from ..memory import MAX_SUMMARY_CHARS, Memory
from ..memory.staging import STATUSES, StagingStore
from ..memory.staging_audit import Busy, Refused, _project_lock, run_audit, unwritten_ids, written_record
from ..pipeline.sinks import _holds_secret
from ..pipeline.stages import staging_candidate
from .common import CliError


def _stores(args, eng) -> List[StagingStore]:
    if getattr(args, "all", False):
        return StagingStore.all(eng.root)
    return [StagingStore(eng.root, eng.project_id)]


def _find(store: StagingStore, ids: List[str]) -> List[Dict[str, Any]]:
    out = []
    for i in ids:
        rec = store.get(i)
        if rec is None:
            raise CliError(f"no staged candidate {i} in {store.project or 'the unscoped store'} "
                           "(--project picks another)", 2)
        out.append(rec)
    return out


def cmd_mem_staging_list(args, eng) -> None:
    rows = []
    for store in _stores(args, eng):
        rows += store.records(status=args.status, task=args.task)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
        return
    for r in rows:
        source = r.get("source") or {}
        where = "/".join(x for x in (source.get("task"), source.get("item")) if x) or "-"
        why = f" ({r['reason']})" if r["status"] == "held" and r.get("reason") else ""
        print(f"{r['id']}  {r['status']:<8}  {r.get('project') or '-'}  {where}  [{r.get('category')}] "
              f"{r.get('summary')}{why}")
    if not rows:
        print("No staged candidates.")


def cmd_mem_staging_show(args, eng) -> None:
    [rec] = _find(StagingStore(eng.root, eng.project_id), [args.id])
    if args.json:
        print(json.dumps(rec, ensure_ascii=False))
        return
    print(f"{rec['id']}  {rec['status']}" + (f" ({rec['reason']})" if rec.get("reason") else ""))
    for key in ("project", "category", "tags", "summary", "proposed_supersedes", "gate_reason", "ended", "created"):
        print(f"{key}: {rec.get(key)}")
    for key, value in (rec.get("source") or {}).items():
        print(f"source.{key}: {value}")
    for key, value in (rec.get("excerpt") or {}).items():
        print(f"--- {key}\n{value}")


def cmd_mem_staging_drop(args, eng) -> None:
    if not args.reason.strip():
        raise CliError("--reason must say why", 2)
    store = StagingStore(eng.root, eng.project_id)
    records = _find(store, args.ids)  # all of them, before any is changed
    done = [r["id"] for r in records if r["status"] in ("promoted", "merged")]
    if done:
        raise CliError(f"already in long-term memory: {', '.join(done)} (use blast mem retire)", 2)
    with env_secrets(Path(eng.root)):
        reason = _redact(args.reason)
    for r in records:
        store.decide(r["id"], "dropped", reason=reason)
        print(f"dropped {r['id']}")


def _changes(args) -> Dict[str, Any]:
    """The fields ``edit`` was given, tidied as the writer's are; refused before anything is read."""
    changes: Dict[str, Any] = {}
    if args.summary is not None:
        summary = " ".join(line.strip() for line in args.summary.splitlines() if line.strip())
        if not summary or len(summary) > MAX_SUMMARY_CHARS:
            raise CliError(f"--summary must be 1-{MAX_SUMMARY_CHARS} characters", 2)
        changes["summary"] = summary
    if args.category is not None:
        changes["category"] = args.category
    if args.tags is not None:
        try:
            tags = normalize_tags(args.tags.split(",")) if args.tags else []
        except ValueError as e:
            raise CliError(f"--tags: {e}", 2) from None
        if len(tags) > 8:
            raise CliError("--tags takes at most 8 tags", 2)
        changes["tags"] = tags
    if not changes:
        raise CliError("nothing to edit: give --summary, --category or --tags", 2)
    return changes


def cmd_mem_staging_edit(args, eng) -> None:
    changes = _changes(args)
    with env_secrets(Path(eng.root)):
        # the summary as typed too: joining its lines must not hide a credential from the check
        if any(_holds_secret(s, changes.get("tags") or []) for s in (args.summary or "", changes.get("summary", ""))):
            raise CliError("the candidate would hold a credential", 2)
    store = StagingStore(eng.root, eng.project_id)
    _find(store, [args.id])  # before the lock, which would create the directory
    try:
        # the audit writes the text it showed the model: no edit while one runs
        with _project_lock(store):
            [rec] = _find(store, [args.id])
            if rec["status"] not in ("pending", "held"):
                raise CliError(f"cannot edit a {rec['status']} candidate: only pending or held", 2)
            if args.id in unwritten_ids(store) or written_record(eng, args.id) is not None:
                raise CliError(f"{args.id} is already decided: run `blast mem audit` to finish it", 2)
            store.edit(args.id, changes)
            rec = store.get(args.id)
    except Busy as e:
        raise CliError(str(e), 3) from e
    print(json.dumps(rec, ensure_ascii=False) if args.json else f"edited {args.id}")


def cmd_mem_staging_prune(args, eng) -> None:
    m = re.fullmatch(r"(\d+)d?", args.older_than)
    if not m:
        raise CliError(f"--older-than takes days, such as 30d, not {args.older_than!r}", 2)
    store = StagingStore(eng.root, eng.project_id)
    removed = store.prune(apply=args.apply, older_than_days=int(m.group(1)))["expired"]
    expired = store.expire_pending(apply=args.apply)
    if args.json:
        print(json.dumps({"applied": args.apply, "removed": removed, "expired": expired}))
        return
    for i in removed:
        print(f"{'removed' if args.apply else 'would remove'} {i} (decided)")
    for i in expired:
        print(f"{'expired' if args.apply else 'would expire'} {i} (pending over 90 days)")
    print(f"{len(removed)} to remove, {len(expired)} to expire"
          + ("" if args.apply else "; preview only, --apply does it"))


def _rows(path: str) -> List[Tuple[int, Dict[str, Any]]]:
    """(line number, row) of a JSONL file."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise CliError(f"cannot read {path}: {e}", 2) from e
    out = []
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            raise CliError(f"{path}:{n}: not a JSON object", 2)
        out.append((n, row))
    return out


def _shown(value: Any) -> str:
    """``value`` for a message, unless it holds a credential. The caller holds ``env_secrets``."""
    text = str(value)
    return "(hidden: a credential)" if has_credential(text) else text


def cmd_mem_staging_import(args, eng) -> None:
    """All or nothing: every row is checked before the first is written."""
    turns = {t.get("turn_id"): t for _, t in _rows(args.turns)}
    batches: Dict[str, Tuple[StagingStore, List[Dict[str, Any]]]] = {}
    refused = []
    with env_secrets(Path(eng.root)):
        for n, row in _rows(args.file):
            missing = [k for k in ("id", "turn_id", "summary") if not isinstance(row.get(k), str) or not row[k]]
            if missing:
                raise CliError(f"{args.file}:{n}: a row has no {', '.join(missing)}; nothing imported", 2)
            turn = turns.get(row["turn_id"])
            if turn is None:
                raise CliError(f"{args.file}:{n}: turn {_shown(row['turn_id'])} is not in {args.turns}; nothing imported", 2)
            turn = {**turn, "ended": row.get("ended", turn.get("ended"))}
            project = row.get("project") or None
            try:
                store = batches[project or ""][0] if (project or "") in batches else StagingStore(eng.root, project)
            except ValueError as e:
                raise CliError(f"{args.file}:{n}: {_shown(e)}; nothing imported", 2) from None
            memory = Memory(row["summary"], row.get("category") or "observation", list(row.get("tags") or []),
                            list(row.get("supersedes") or []))
            source = {k: turn.get(k) for k in ("turn_id", "session_id", "agent", "role", "task", "item")}
            candidate = staging_candidate(row["id"], turn, memory, project=store.project, source=source,
                                          gate_reason=turn.get("gate_reason"))
            if candidate is None:
                refused.append(n)
                continue
            batches.setdefault(project or "", (store, []))[1].append(candidate)
    total = sum(len(c) for _, c in batches.values())
    added = sum(len(store.add_many(candidates)) for store, candidates in batches.values())
    for n in refused:
        print(f"refused {args.file}:{n}: the row holds a credential", file=sys.stderr)
    print(f"imported {added}, already staged {total - added}, refused {len(refused)}")


def cmd_mem_audit(args, eng) -> None:
    try:
        res = run_audit(eng, task=args.task, lead=args.lead, dry_run=args.dry_run, retry_held=args.retry_held,
                        limit=args.limit, model=args.model)
    except Refused as e:
        raise CliError(str(e), 2) from e
    except Busy as e:
        raise CliError(str(e), 3) from e
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        for r in res["results"]:
            print(f"{r['id']}  {r['action']:<9}  {r['reason_code'] or '-'}")
        for line in res["skipped"]:
            print(f"skipped: {line}")
        count = Counter(r["action"] for r in res["results"])
        print(f"promoted {count['promote'] + count['supersede']}, merged {count['merge']}, dropped {count['drop']}, "
              f"pending {count['pending']}, held {count['held'] + count['hold']}; cost ${res['cost_usd']:.4f}"
              + (f"; dry run, nothing changed, log: {res['log']}" if args.dry_run and res["log"] else ""))
    if res["errors"]:
        raise CliError("audit failed: " + "; ".join(res["errors"]), 1)
