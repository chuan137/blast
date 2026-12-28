"""The audit: check the model's decisions, log them, then apply them to long-term memory.

    $BLAST_HOME/projects/<id>/staging/
        audit.lock     flock held for a whole run: one audit per project
        audit.jsonl    append-only, redacted: per batch a "planned" line (the decisions and what they
                       were made on), then "applied"; or one "error" line

``planned`` is written before anything changes, so a run that dies in between is finished from the
log by the next one, without asking the model again.

A person's promote or drop (staging_review) is logged the same way with trigger "human"; it wins over
a model decision on the same candidate that is not written yet.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..core.errors import SupersedeError
from ..extract.textstream import _redact, env_secrets, has_credential
from ..harness import gitstate
from ..pipeline.engines import parse_json
from ..pipeline.stages import _visible
from .audit_engine import AuditEngine, AuditError, build_prompt, export, resolve_commit
from . import index
from .memory import CATEGORIES, MAX_SUMMARY_CHARS
from .staging import FINAL, MAX_ATTEMPTS, PENDING, StagingStore

log = logging.getLogger("blast.audit")

ACTIONS = ("promote", "merge", "supersede", "drop", "hold")
LOCAL = "local_environment"  # why a candidate is held for a person: only this machine can settle it
REASON_CODES = {"documented": ("code", "doc"), "task_constraint": ("turn",), "snapshot": ("turn",),
                "stale": ("code", "doc"), "duplicate": ("memory",), "lost_condition": ("turn",),
                "not_reusable": ("turn",)}
UNFINISHED = ("ABANDONED", "BUDGET_LIMITED")
LEAD = "LEAD"  # the outcome of a batch that belongs to no task
MIN_QUOTE_CHARS = 4
CHANGES_CHARS = 300
NEARBY = 5
HUMAN = "human"  # the trigger of a person's decision, and the author of the memory it writes
ORIGIN = "dashboard"  # payload.origin of that memory


class Refused(Exception):
    """The run may not start."""


class Busy(Exception):
    """Another audit of this project is running."""


# -- checking the answer ---------------------------------------------------------------------

def _flat(text: Any) -> str:
    return " ".join(str(text or "").split())


def _quoted(quote: str, text: Any) -> bool:
    return len(_flat(quote)) >= MIN_QUOTE_CHARS and _flat(quote) in _flat(text)


def _check_evidence(e: Any, mine: Sequence[Mapping[str, Any]], known: set, root: Path) -> Optional[str]:
    """Why this piece of evidence does not hold, or None. ``mine`` are the decision's candidates."""
    if not isinstance(e, dict) or not isinstance(e.get("ref"), str) or not e["ref"].strip():
        return "evidence without a ref"
    kind, ref, quote = e.get("kind"), e["ref"].strip(), str(e.get("quote") or "")
    if kind == "search":
        return None
    if kind == "memory":
        return None if ref in known else f"unknown memory {ref}"
    if kind == "turn":  # the words are what is checked; the ref only helps a reader find them
        for c in mine:
            if any(_quoted(quote, part) for part in (c.get("excerpt") or {}).values()):
                return None
        return f"quote is not in the excerpt ({ref})"
    if kind in ("code", "doc"):
        name, sep, line = ref.rpartition(":")
        path = Path(name if sep and line.replace("-", "").isdigit() else ref)
        try:
            base = Path(root).resolve()
            target = (base / path).resolve()
            if path.is_absolute() or not target.is_relative_to(base):
                return f"{ref} is outside the repository copy"
            text = target.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return f"cannot read {ref}"
        return None if _quoted(quote, text) else f"quote is not in {ref}"
    return f"unknown evidence kind {kind!r}"


def _check(d: Mapping[str, Any], by_id: Mapping[str, Any], offered: Mapping[str, Any], root: Path,
           outcome: str) -> Optional[str]:
    """Why one decision is refused, or None. Its ids are already known to be this batch's, once each."""
    ids, action = d["ids"], d.get("action")
    mine = [by_id[i] for i in ids]
    try:  # an escape such as \ud800 parses, but can be neither logged nor stored
        json.dumps(d, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return "text that is not valid unicode"
    if action not in ACTIONS:
        return "unknown action"
    evidence, old = d.get("evidence"), d.get("supersedes") or []
    if not isinstance(evidence, list) or not evidence:
        return "no evidence"
    known = set(offered) | (set(by_id) - set(ids))
    for e in evidence:
        why = _check_evidence(e, mine, known, root)
        if why:
            return why
    kinds = {e["kind"] for e in evidence}

    if action == "drop":
        code = d.get("reason_code")
        need = REASON_CODES.get(code) if isinstance(code, str) else None
        if need is None:
            return "unknown reason_code"
        return None if kinds & set(need) else f"{d['reason_code']} needs a {' or '.join(need)} citation"

    if action == "hold":
        if len(ids) != 1:
            return "hold takes one candidate"
        if d.get("reason_code") != LOCAL:
            return f"hold needs reason_code {LOCAL}"
        return None if "turn" in kinds else "hold needs a turn quote"

    changes = d.get("changes")
    if not isinstance(changes, str) or not changes.strip() or len(changes) > CHANGES_CHARS:
        return f"changes must be 1-{CHANGES_CHARS} characters"
    summary, line = d.get("summary"), d.get("index_line")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > MAX_SUMMARY_CHARS:
        return f"summary must be 1-{MAX_SUMMARY_CHARS} characters"
    why = index.check_line(line, summary, d.get("scope"), ids[0])  # ids[0] becomes the memory's id
    if why:
        return why
    if d.get("category") not in CATEGORIES:
        return "unknown category"
    if outcome in UNFINISHED and "decision" in {d["category"], *(c.get("category") for c in mine)}:
        return f"no decision is promoted from a task that ended {outcome}"
    if not isinstance(old, list) or not all(isinstance(o, str) for o in old) or len(set(old)) != len(old):
        return "supersedes must be a list of distinct memory ids"
    ended = [c.get("ended") for c in mine]
    for o in old:
        if o not in offered:
            return f"{o} was not shown to this batch"
        at = offered[o].get("ended")
        if at is None or None in ended or not at < min(ended):
            return f"{o} is not older than the candidate"

    if action == "promote":
        if len(ids) != 1:
            return "promote takes one candidate"
        return None if {"turn", "search"} <= kinds else "promote needs a turn quote and a search"
    if action == "merge":
        if len(ids) + len(old) < 2:
            return "merge needs two sources"
        for c in mine:  # each needs a quote from its own excerpt
            if not any(e["kind"] == "turn" and not _check_evidence(e, [c], known, root) for e in evidence):
                return f"no turn quote for {c['id']}"
        return None
    if len(ids) != 1 or not old:
        return "supersede takes one candidate and the memories it replaces"
    return None if kinds & {"code", "turn"} else "supersede needs a code or turn quote"


def _cycled(decisions: Sequence[Mapping[str, Any]], by_id: Mapping[str, Any]) -> set:
    """The candidates that are dropped as duplicates of each other, directly or round a ring: dropping
    them all would lose what they say."""
    edges: Dict[str, set] = {}
    for d in decisions:
        if d.get("action") == "drop" and d.get("reason_code") == "duplicate":
            refs = {e["ref"].strip() for e in d["evidence"] if e.get("kind") == "memory"}
            for i in d["ids"]:
                edges.setdefault(i, set()).update(r for r in refs if r in by_id)

    def reaches_itself(start: str) -> bool:
        todo, seen = list(edges.get(start, ())), set()
        while todo:
            node = todo.pop()
            if node == start:
                return True
            if node not in seen:
                seen.add(node)
                todo += edges.get(node, ())
        return False

    return {i for i in edges if reaches_itself(i)}


def check_batch(raw: str, candidates: Sequence[Mapping[str, Any]], offered: Mapping[str, Mapping[str, Any]],
                code_root: Path, outcome: str = "RESOLVED") -> Dict[str, Any]:
    """The decisions that hold. Nothing is decided by default: an id without an accepted decision
    stays pending, and an answer that is not JSON leaves the whole batch pending."""
    by_id = {c["id"]: c for c in candidates}
    out: Dict[str, Any] = {"accepted": [], "rejected": [], "pending": list(by_id), "error": None}
    try:
        answer = parse_json(raw)
    except ValueError:  # its message quotes the answer, cut: a cut secret would match no redaction rule
        out["error"] = f"the answer is not JSON ({len(raw or '')} characters)"
        return out
    decisions = answer.get("decisions") if isinstance(answer, dict) else None
    if not isinstance(decisions, list):
        out["error"] = "the answer has no list of decisions"
        return out

    def ids_of(d: Any) -> List[str]:
        ids = d.get("ids") if isinstance(d, dict) else None
        return [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []

    seen = Counter(i for d in decisions for i in ids_of(d))
    for d in decisions:
        ids = ids_of(d)
        if not ids or len(ids) != len(d["ids"]):
            why = "a decision without candidate ids"
        elif any(i not in by_id for i in ids):
            why = "not a candidate of this batch"
        elif any(seen[i] > 1 for i in ids):
            why = "a candidate appears more than once"
        else:
            why = _check(d, by_id, offered, code_root, outcome)
        if why:
            out["rejected"].append({"ids": ids, "reason": why})
        else:
            out["accepted"].append(d)
    ring = _cycled(out["accepted"], by_id)
    for d in [d for d in out["accepted"] if ring.intersection(d["ids"])]:
        out["accepted"].remove(d)
        out["rejected"].append({"ids": d["ids"], "reason": "candidates dropped as duplicates of each other"})
    done = {i for d in out["accepted"] for i in d["ids"]}
    out["pending"] = [i for i in by_id if i not in done]
    return out


# -- the log ---------------------------------------------------------------------------------

def _clean(value: Any) -> Any:
    """Every string redacted, at any depth."""
    if isinstance(value, str):  # a lone surrogate would fail the write
        return _redact(value).encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _append(path: Path, record: Mapping[str, Any]) -> None:
    data = (json.dumps(_clean(dict(record)), ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":  # after a torn line
            data = b"\n" + data
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
    finally:
        os.close(fd)


def _unapplied(path: Path) -> List[Dict[str, Any]]:
    """The planned batches the log does not show as applied; ``failures`` counts the tries to write one."""
    planned: Dict[str, Dict[str, Any]] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8", errors="replace").split("\n"):
            try:
                rec = json.loads(raw)
                if rec["state"] == "planned":
                    planned[rec["run_id"]] = {**rec, "failures": 0}
                elif rec["state"] == "error" and rec.get("stage") == "apply":
                    planned[rec["run_id"]]["failures"] += 1
                elif rec["state"] == "applied":
                    planned.pop(rec["run_id"], None)
            except (ValueError, KeyError, TypeError):
                continue
    return list(planned.values())


def _human_runs(path: Path) -> Dict[str, str]:
    """{candidate id: the run of the latest decision a person made on it}."""
    out: Dict[str, str] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8", errors="replace").split("\n"):
            try:
                rec = json.loads(raw)
                if rec["state"] == "planned" and rec["trigger"] == HUMAN:
                    out.update((i, rec["run_id"]) for i in rec["candidate_ids"])
            except (ValueError, KeyError, TypeError):
                continue
    return out


def written_record(eng: Any, memory_id: str) -> Optional[Dict[str, Any]]:
    """The official memory under this id, in any status; needs no embedder."""
    if not eng.events_file.exists():
        return None
    with open(eng.events_file, "r", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        return eng._load_memories(f).get(memory_id)


def unwritten_ids(store: StagingStore) -> set:
    """The candidates whose decision is logged but not written yet: they are written from the log, not
    reviewed again."""
    return {i for r in _unapplied(store.dir / "audit.jsonl") for d in r.get("decisions") or []
            for i in d.get("ids") or []}


@contextlib.contextmanager
def _project_lock(store: StagingStore) -> Iterator[None]:
    store.dir.mkdir(parents=True, exist_ok=True)
    os.chmod(store.dir, 0o700)
    fd = os.open(store.dir / "audit.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(f"another audit of {store.project} is running") from None
        yield
    finally:
        os.close(fd)


# -- applying --------------------------------------------------------------------------------

def _holds_secret(d: Mapping[str, Any], mine: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the memory this decision would write holds a credential."""
    texts = [d.get("summary"), d.get("index_line")]
    for c in mine:
        texts += [*(c.get("tags") or []), json.dumps(c.get("source") or {}, ensure_ascii=False)]
    return any(has_credential(str(t)) for t in texts if t)


def _apply(eng: Any, store: StagingStore, record: Mapping[str, Any]) -> List[str]:
    """Carry out a planned batch; safe to repeat. Returns the candidate ids it applied to."""
    applied: List[str] = []
    human = record.get("trigger") == HUMAN
    decided = _human_runs(store.dir / "audit.jsonl")
    for d in record.get("decisions") or []:
        rows = [store.get(i) for i in d["ids"]]
        if any(r is None for r in rows):
            continue
        # a person decided these in another run: that one stands
        newer = {i for i in d["ids"] if decided.get(i, record["run_id"]) != record["run_id"]}
        # a person may also promote what was dropped, unless it was decided again since (the CLI logs nothing)
        reopens = human and d["action"] == "promote"
        open_ids = [r["id"] for r in rows if r["id"] not in newer and (
            r["status"] not in FINAL
            or (reopens and r["status"] == "dropped" and r["decided"] == record.get("seen_decided")))]
        if d["action"] == "drop":
            for i in open_ids:
                store.decide(i, "dropped", reason=d.get("reason" if human else "reason_code"))
            applied += open_ids
            continue
        if d["action"] == "hold":
            for i in open_ids:
                store.decide(i, "held", reason=LOCAL)
            applied += open_ids
            continue
        first, mid = rows[0], d["ids"][0]
        written = mid in eng._get_fold_cache()["memories"]
        if mid in newer or (not written and len(open_ids) != len(rows)):
            continue  # someone decided a source by hand since the plan was made
        source = first.get("source") or {}
        ended = [r["ended"] for r in rows if r.get("ended") is not None]
        old = list(d.get("supersedes") or [])
        repo = Path(source["repo"]).name if source.get("repo") else (eng.project.repo if eng.project else None)
        eng.push_memory(
            d["summary"], category=d["category"], author=HUMAN if human else "curator", repo=repo,
            project_id=eng.project_id,
            session_id=source.get("session_id"), task_id=source.get("task"), memory_id=mid, exist_ok=True,
            tags=list(dict.fromkeys(t for r in rows for t in r.get("tags") or [])),
            supersedes=old or None, on_supersede_conflict="ignore",
            payload={**({"origin": ORIGIN} if human else {"origin": "curator", "via": "audit"}),
                     "audit_run": record["run_id"],
                     "index_line": d["index_line"], "turn_id": source.get("turn_id"), "source": source,
                     "candidates": list(d["ids"]), **({"ended": max(ended)} if ended else {})})
        records = eng._get_fold_cache()["memories"]
        for o in old:  # a crash between the memory and its SUPERSEDE records leaves the old ones active
            if records.get(o, {}).get("status") == "ACTIVE" and records.get(mid, {}).get("status") == "ACTIVE":
                try:
                    eng.supersede_memory(o, new_id=mid, reason=f"Superseded by {mid}", author="curator")
                except SupersedeError as e:
                    log.warning("audit: %s: cannot supersede %s (%s)", mid, o, e)
        status = "merged" if d["action"] == "merge" else "promoted"
        for i in open_ids:
            store.decide(i, status, reason=record["run_id"])
        applied += open_ids
    return applied


def _write(eng: Any, store: StagingStore, logfile: Path, record: Mapping[str, Any], failures: int,
           out: Dict[str, Any], **extra: Any) -> Optional[List[str]]:
    """Apply a planned batch and log it; the ids applied to. None if the write failed: that is logged,
    the rest of the run goes on, and the third failure holds the batch's candidates."""
    run_id, task = record["run_id"], record.get("task")
    line = {"run_id": run_id, "task": task, "repo_commit": record.get("repo_commit"), **extra}
    try:
        applied = _apply(eng, store, record)
    except Exception as e:  # whatever it is, it must not stop the other batches
        why = _redact(f"{type(e).__name__}: {e}")[:300]  # redacted before the cut
        log.warning("audit: %s: cannot write %s (%s)", eng.project_id, run_id, why)
        _append(logfile, {**line, "state": "error", "stage": "apply", "ts": time.time(), "error": why})
        out["errors"].append(f"{task or 'lead'}: cannot write {run_id}: {why}")
        if failures + 1 >= MAX_ATTEMPTS:
            for d in record.get("decisions") or []:
                for i in d["ids"]:
                    row = store.get(i)
                    if row is not None and row["status"] == PENDING:
                        store.decide(i, "held", reason="write failed")
        return None
    _append(logfile, {**line, "state": "applied", "ts": time.time(), "applied_ids": applied})
    return applied


# -- a run -----------------------------------------------------------------------------------

def _task_state(eng: Any, task: str) -> Optional[Dict[str, Any]]:
    try:
        return eng.get_blackboard_state(task)
    except (KeyError, ValueError):
        return None


def _final_diff(eng: Any, task: str, state: Mapping[str, Any]) -> Optional[str]:
    """The task total diff: the recorded merge, else the worktree or its branch."""
    roots = list(eng.project.roots)
    if not roots:
        return None
    try:
        return gitstate.task_total(roots, task, state.get("merge"))["diff"] or None
    except (OSError, ValueError, KeyError) as e:
        log.warning("audit: no diff for %s: %s", task, e)
        return None


def _repo_of(eng: Any, candidate: Mapping[str, Any]) -> Optional[str]:
    """The main checkout the candidate came from, else the project's first one."""
    for path in ((candidate.get("source") or {}).get("repo"), *eng.project.roots):
        if path and (Path(path).expanduser() / ".git").exists():
            return str(Path(path).expanduser())
    return None


def _nearby(eng: Any, candidates: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not eng.events_file.exists():
        return out
    visible = _visible(eng)
    records = eng._get_fold_cache()["memories"]
    for c in candidates:
        found = [m["id"] for m in eng.query_memories(c.get("summary") or "", top_k=NEARBY, where=visible)]
        found += [i for i in c.get("proposed_supersedes") or []
                  if i in records and records[i]["status"] == "ACTIVE" and visible(records[i])]
        for i in found:
            record = records[i]
            out[i] = {"ended": (record.get("payload") or {}).get("ended") or record.get("timestamp"),
                      "summary": record.get("summary"), "category": record.get("category")}
    return out


def _failed(store: StagingStore, ids: Sequence[str], dry_run: bool) -> None:
    """A review that decided nothing about these: three of them hold a candidate."""
    if not dry_run:
        for i in ids:
            store.record_attempt(i)


def run_audit(eng: Any, *, task: Optional[str] = None, lead: bool = False, dry_run: bool = False,
              retry_held: bool = False, limit: Optional[int] = None, model: str = "sonnet",
              engine: Optional[AuditEngine] = None, trigger: str = "manual") -> Dict[str, Any]:
    """Audit this project's candidates: of one task, of no task (``lead``), or all of them.

    A dry run still asks the model (and costs money), changes nothing, and logs to a temporary file.
    Returns {"results": [{id, action, reason_code, status}], "errors", "skipped", "cost_usd", "log"}."""
    store = StagingStore(eng.root, eng.project_id)
    out: Dict[str, Any] = {"results": [], "errors": [], "skipped": [], "cost_usd": 0.0, "log": None}
    if task is not None and not dry_run:
        state = _task_state(eng, task)
        if state is None or state.get("run") != "closed":
            raise Refused(f"{task} is not a closed task here; only --dry-run may audit it")
    formal = store.dir / "audit.jsonl"
    if not store.path.exists() and not formal.exists():
        return out
    engine = engine or AuditEngine(model=model, project_env=eng.project.env)
    with _project_lock(store), env_secrets(Path(eng.root)):
        if dry_run:
            fd, name = tempfile.mkstemp(prefix="blast-audit-dry-run-", suffix=".jsonl")
            os.close(fd)
            logfile = Path(name)
        else:
            logfile = formal
            for record in _unapplied(formal):  # planned, not written: no model call
                other = (task is not None and record.get("task") != task) or (lead and record.get("task"))
                if other or (record["failures"] >= MAX_ATTEMPTS and not retry_held):
                    continue
                applied = _write(eng, store, formal, record, record["failures"], out,
                                 replayed=True, trigger=trigger)
                if applied is None:
                    continue
                for d in record.get("decisions") or []:
                    out["results"] += [{"id": i, "action": d["action"], "reason_code": d.get("reason_code")}
                                       for i in d["ids"] if i in applied]
        out["log"] = str(logfile)

        wanted = (PENDING, "held") if retry_held else (PENDING,)
        unwritten = set() if dry_run else unwritten_ids(store)
        rows = [r for r in store.records() if r["status"] in wanted and r["id"] not in unwritten
                and not (r["status"] == "held" and r["reason"] == LOCAL)]  # a person's to settle
        task_of = lambda r: (r.get("source") or {}).get("task")  # noqa: E731
        if task is not None:
            rows = [r for r in rows if task_of(r) == task]
        elif lead:
            rows = [r for r in rows if task_of(r) is None]
        rows = rows[:limit] if limit is not None else rows

        groups: Dict[Tuple[Optional[str], Optional[str]], List[Dict[str, Any]]] = {}
        for r in rows:
            groups.setdefault((task_of(r), _repo_of(eng, r)), []).append(r)
        for (tid, repo), members in groups.items():
            state = _task_state(eng, tid) if tid else None
            if tid and not dry_run and (state is None or state.get("run") != "closed"):
                out["skipped"].append(f"{tid} is not closed: {len(members)} candidate(s) left")
                continue
            if repo is None:
                out["errors"].append(f"{tid or 'lead'}: no git checkout to read")
                continue
            outcome = ((state or {}).get("outcome") or "OPEN") if tid else LEAD
            diff = _final_diff(eng, tid, state or {}) if tid else None
            for batch in engine.batches(members):
                _batch(eng, store, engine, logfile, out, batch, task=tid, repo=repo, outcome=outcome,
                       diff=diff, dry_run=dry_run, trigger=trigger)
        if not dry_run and eng.project_id:
            try:
                index.rebuild(Path(eng.root), eng.project_id)
            except Exception:  # the next reader builds it
                log.warning("audit: %s: memory index not rebuilt", eng.project_id, exc_info=True)
    return out


def _batch(eng: Any, store: StagingStore, engine: AuditEngine, logfile: Path, out: Dict[str, Any],
           batch: List[Dict[str, Any]], *, task: Optional[str], repo: str, outcome: str, diff: Optional[str],
           dry_run: bool, trigger: str) -> None:
    ids, started = [c["id"] for c in batch], time.time()
    offered = _nearby(eng, batch)
    record: Dict[str, Any] = {
        "run_id": "a_" + uuid.uuid4().hex[:12], "ts": started, "trigger": trigger, "project": eng.project_id,
        "task": task, "outcome": outcome, "model": engine.model, "candidate_ids": ids,
    }
    cost = 0.0
    try:
        head = record["repo_commit"] = resolve_commit(Path(repo))  # asked and checked at the same commit
        engine.commit = head
        answer = engine.review(Path(repo), build_prompt(batch, offered, outcome, head, diff))
        cost = answer["cost_usd"]
        with export(Path(repo), head) as (copy, _):
            checked = check_batch(answer["text"], batch, offered, copy, outcome=outcome)
        error = checked["error"]
    except AuditError as e:
        cost, error = e.cost_usd, str(e)
    out["cost_usd"] += cost
    record.update(cost_usd=cost, seconds=round(time.time() - started, 1))
    if error:
        _append(logfile, {**record, "state": "error", "error": error})
        out["errors"].append(f"{task or 'lead'}: {error}")
        _failed(store, ids, dry_run)
        return

    by_id = {c["id"]: c for c in batch}
    accepted, refused = [], []
    for d in checked["accepted"]:
        if d["action"] not in ("drop", "hold") and _holds_secret(d, [by_id[i] for i in d["ids"]]):
            refused += d["ids"]
            checked["rejected"].append({"ids": d["ids"], "reason": "the memory would hold a credential"})
        else:
            accepted.append(d)
    record.update(
        decisions=accepted, rejected=checked["rejected"], error=None,
        # what was judged: the log outlives the candidates, which are pruned
        candidates=[{k: c.get(k) for k in ("id", "category", "summary", "tags", "source", "excerpt")}
                    for c in batch],
        offered=offered)
    _append(logfile, {**record, "state": "planned"})
    written = True
    if not dry_run:
        for i in refused:
            store.decide(i, "held", reason="credential")
        written = _write(eng, store, logfile, record, 0, out, trigger=trigger) is not None
    decided = {i: d for d in accepted for i in d["ids"]}
    for i in ids:
        d = decided.get(i) if written else None
        out["results"].append({"id": i, "action": d["action"] if d else "held" if i in refused else "pending",
                               "reason_code": d.get("reason_code") if d else None})
    _failed(store, [i for i in ids if i not in decided and i not in refused], dry_run)
