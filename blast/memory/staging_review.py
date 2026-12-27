"""A person's side of staging, for the dashboard: list and read candidates, promote or drop one.

A write takes the audit's own path (``audit.lock``, then the staging ``lock`` inside the store):
a ``planned`` line with trigger "human" in ``audit.jsonl``, the change, then ``applied``. A run that dies
in between is finished by the next audit, and no model decision for that candidate is written after it.
"""
from __future__ import annotations

import fcntl
import json
import logging
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from ..extract.textstream import _redact, env_secrets
from . import index
from .memory import CATEGORIES, MAX_SUMMARY_CHARS
from .staging import STATUSES, StagingStore
from .staging_audit import (HUMAN, ORIGIN, Busy, _append, _holds_secret, _project_lock, _write,
                            written_record)

log = logging.getLogger("blast.audit")

PROMOTABLE = ("pending", "held", "dropped")
DROPPABLE = ("pending", "held")


class Invalid(ValueError):
    """The request is not acceptable as it is."""


class Missing(LookupError):
    """This project has no such candidate."""


class Conflict(Exception):
    """The candidate is not in a state that allows this, or an audit is running."""


class Failed(RuntimeError):
    """The decision is logged but could not be written; a retry or the next audit finishes it."""


# -- reading ---------------------------------------------------------------------------------

def list_candidates(home: Path, project: str, status: str = "all", task: Optional[str] = None) -> Dict[str, Any]:
    """Newest first, without the excerpts. ``counts`` follow ``task`` and ignore ``status``."""
    if status != "all" and status not in STATUSES:
        raise Invalid(f"unknown status {status!r}: all, {', '.join(STATUSES)}")
    rows = StagingStore(home, project).records(task=task)
    shown = [{k: v for k, v in r.items() if k != "excerpt"} for r in rows if status in ("all", r["status"])]
    shown.sort(key=lambda r: r.get("created") or 0, reverse=True)
    return {"project": project, "counts": dict(Counter(r["status"] for r in rows)), "candidates": shown}


def _audits(path: Path, cid: str) -> List[Dict[str, Any]]:
    """The log lines of every run that names ``cid``, oldest first; unreadable lines are skipped."""
    lines: List[Dict[str, Any]] = []
    if path.exists():
        for raw in path.read_text(encoding="utf-8", errors="replace").split("\n"):
            try:
                rec = json.loads(raw)
                rec["run_id"], rec["state"]
            except (ValueError, KeyError, TypeError):
                continue
            lines.append(rec)
    runs = {r["run_id"]: r for r in lines if cid in (r.get("candidate_ids") or [])}

    def about(entries: Any) -> Optional[Mapping[str, Any]]:
        return next((d for d in entries or [] if cid in (d.get("ids") or [])), None)

    out = []
    for r in lines:
        run = runs.get(r["run_id"])
        if run is None:
            continue
        refused = about(r.get("rejected"))
        out.append({**{k: r.get(k, run.get(k)) for k in ("trigger", "model", "repo_commit")},
                    "run_id": r["run_id"], "ts": r.get("ts") or 0, "state": r["state"],
                    "decision": about(r.get("decisions")), "rejected": refused and refused.get("reason"),
                    "error": r.get("error")})
    return sorted(out, key=lambda a: a["ts"])


def candidate_detail(home: Path, project: str, cid: str) -> Dict[str, Any]:
    store = StagingStore(home, project)
    candidate = store.get(cid)
    if candidate is None:
        raise Missing(f"no candidate {cid!r} in project {project!r}")
    return {"candidate": candidate, "audits": _audits(store.dir / "audit.jsonl", cid)}


# -- writing ---------------------------------------------------------------------------------

def _decide(eng: Any, cid: str, expected: str, allowed: tuple, decision: Dict[str, Any]) -> str:
    """Log and carry out a person's decision on a candidate that still has the status they saw."""
    store = StagingStore(eng.root, eng.project_id)
    if store.get(cid) is None:  # before the lock, which would create the directory
        raise Missing(f"no candidate {cid!r} in project {eng.project_id!r}")
    action = decision["action"]
    try:
        with _project_lock(store):
            row = store.get(cid)
            if row is None:
                raise Missing(f"no candidate {cid!r} in project {eng.project_id!r}")
            if row["status"] != expected:
                raise Conflict(f"{cid} is {row['status']} now, not {expected}: reload it")
            if expected not in allowed:
                raise Conflict(f"cannot {action} a {expected} candidate")
            _check_unwritten(eng, cid, decision)
            if action == "promote" and _holds_secret(decision, [row]):
                raise Invalid("the memory would hold a credential")
            logfile = store.dir / "audit.jsonl"
            record = {
                "run_id": "h_" + uuid.uuid4().hex[:12], "ts": time.time(), "trigger": HUMAN,
                "project": eng.project_id, "task": (row.get("source") or {}).get("task"),
                "candidate_ids": [cid], "decisions": [decision], "rejected": [], "error": None,
                "seen_decided": row["decided"],  # a replay reopens a dropped candidate only if nothing followed
                "candidates": [{k: row.get(k) for k in ("id", "category", "summary", "tags", "source", "excerpt")}],
            }
            _append(logfile, {**record, "state": "planned"})
            out: Dict[str, Any] = {"errors": []}
            if _write(eng, store, logfile, record, 0, out) is None:
                raise Failed("; ".join(out["errors"]))
            try:
                index.rebuild(Path(eng.root), eng.project_id)
            except Exception:  # the next reader builds it
                log.warning("review: %s: memory index not rebuilt", eng.project_id, exc_info=True)
            return store.get(cid)["status"]
    except Busy as e:
        raise Conflict(str(e)) from None


def _check_unwritten(eng: Any, cid: str, decision: Mapping[str, Any]) -> None:
    """A write that died half way may have left the memory already. The same promote may finish it;
    anything else would be silently lost or would contradict it."""
    record = written_record(eng, cid)
    if record is None:
        return
    payload = record.get("payload") or {}
    if decision["action"] == "drop":
        if payload.get("audit_run"):
            raise Conflict(f"{cid} is already a memory: an unfinished decision wrote it")
        return
    same = (payload.get("origin") == ORIGIN and record.get("summary") == decision["summary"]
            and record.get("category") == decision["category"]
            and payload.get("index_line") == decision["index_line"])
    if not same:
        raise Conflict(f"{cid} is already a memory with other text: run `blast mem audit` to finish it")


class _Embedded:
    """The embedder of one write: the text computed beforehand, and nothing else."""

    def __init__(self, model_id: str, text: str, vector: Any):
        self.model_id, self._vectors = model_id, {text: vector}

    def encode(self, texts: List[str]) -> List[Any]:
        return [self._vectors[t] for t in texts]


def promote(eng: Any, cid: str, *, status: str, summary: str, category: str, index_line: str) -> Dict[str, Any]:
    """Write the candidate to long-term memory, under its id, in the person's words. The candidate's
    ``proposed_supersedes`` are not carried out."""
    summary = summary.strip()
    if not summary or len(summary) > MAX_SUMMARY_CHARS:
        raise Invalid(f"summary must be 1-{MAX_SUMMARY_CHARS} characters")
    if category not in CATEGORIES:
        raise Invalid("unknown category")
    why = index.check_line(index_line, summary, [], cid)
    if why:
        raise Invalid(why)
    decision = {"ids": [cid], "action": "promote", "summary": summary, "category": category,
                "index_line": index_line.strip(), "supersedes": []}
    with env_secrets(Path(eng.root)):
        if _holds_secret(decision, []):
            raise Invalid("the memory would hold a credential")
        # before anything is logged: a planned line that cannot be written now would be written later.
        # The write reuses this vector, so it does not ask the embedder a second time.
        eng._embedder = _Embedded(eng.embedder.model_id, summary, eng.embedder.encode([summary])[0])
        return {"id": cid, "status": _decide(eng, cid, status, PROMOTABLE, decision)}


def drop(eng: Any, cid: str, *, status: str, reason: str) -> Dict[str, Any]:
    if not reason.strip():
        raise Invalid("a reason is needed")
    with env_secrets(Path(eng.root)):
        decision = {"ids": [cid], "action": "drop", "reason": _redact(reason.strip())}
        return {"id": cid, "status": _decide(eng, cid, status, DROPPABLE, decision)}
