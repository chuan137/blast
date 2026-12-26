"""Buddy's background pipeline (docs/design/buddy-pipeline.md §3.1): Signal -> Gate -> Runner.

    boards, git ─► BuddySignalScanner (no model) ─► buddy.signals
                   BuddyGate / RulesBuddyGate    ─► buddy.events  gate.decided
                   BuddyRunner.patrol            ─► tasks/<T>/buddy.jsonl

Two watermarks per task: ``gate_seq`` (here, in ``projects/<P>/buddy_state.json``) is how far the board was
scanned and gated; ``board_seq`` (in the thread) is how far the model has read it. A dropped signal moves
only ``gate_seq``, so the next turn still gets every record.

Signals are ``attention`` (a block, a card waiting for a person, a drained task), ``anomaly`` and
``doc_drift``. The kept ones are queued in ``deferred``, one batch per task and lane, and the bus cursor
moves on; a batch runs as one turn, ``COOLDOWN_SECS`` after the task's last one unless it is urgent, and
waits longer while the tree is taken.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from ..bus import BusError, Cursor, LocalBus
from ..core.items import (DIRECTOR_ROLES, DONE, DROPPED, board, drained_waiting, folded, items_of, run_cost,
                          stored_state)
from ..setup.projects import Project, list_projects, load_project
from ..core.runs import item_gits
from ..setup.settings import RUN_CLOSED, RUN_RUNNING, read_settings
from ..pipeline.engines import EngineError, LLMEngine, engine_from_spec, parse_json
from . import buddy
from .runs import running_keys

log = logging.getLogger("blast.buddy")

SIGNALS = "buddy.signals"
EVENTS = "buddy.events"
CONSUMER = "buddy"
DEFAULT_GATE = "claude:haiku"
MODES = tuple(buddy.MODE_KINDS)
DEBOUNCE_SECS = 1.5
POLL_SECS = 0.5
HEALTH_SECS = 60.0
STALL_SECS = 1800.0
RETRY_SECS = 2.0
RETRY_MAX_SECS = 60.0
EMITTED_MAX = 2000
BUDGET_SHARE = 0.8
REPEATS = 3  # failures of one item that make a retry loop
COOLDOWN_SECS = 180.0  # between two background turns of one task
URGENT = ("blocked", "waiting_human")  # the attention that does not wait out the cooldown
TODOS_RE = re.compile(r"^human-todos(-\d+)?$")  # a person's own list is no question
DOC_RE = re.compile(r"^docs/.+\.md$")

GATE_SYSTEM = """You route the signals of a task board to Buddy, the task's adviser. Decide whether this signal \
is worth a full turn of a large model. Drop routine steps that went as planned.
Modes: "digest" (sum up what happened for the person), "inspect" (check a problem or a risk), "maintain_docs" \
(update the project documents under docs/).
Answer with JSON only: {"keep": bool, "mode": "digest|inspect|maintain_docs", "focus": "<one sentence: what to \
check or which document to update>", "reason": "<20 words at most>"}"""


# -- batches ----------------------------------------------------------------------------

def _subkind(signal: Mapping[str, Any]) -> Optional[str]:
    return (signal.get("facts") or {}).get("subkind")


def _post_merge(signal: Mapping[str, Any]) -> bool:
    return (signal.get("facts") or {}).get("phase") == "post_merge"


def _lane(signal: Mapping[str, Any]) -> str:
    """Which of its task's batches a gated signal joins: a looping item has a turn of its own, and a
    ``post_merge`` turn reads the main checkout, so neither is mixed with the others."""
    if _subkind(signal) == "retry_loop":
        return f"retry:{signal['facts'].get('item')}"
    if _post_merge(signal):
        return "post_merge"
    return "maintain_docs" if (signal.get("verdict") or {}).get("mode") == "maintain_docs" else "inspect"


def _urgent(signal: Mapping[str, Any]) -> bool:
    return _subkind(signal) in URGENT or _post_merge(signal)


def _merge(batches: Dict[Tuple[str, str], Dict[str, Any]], batch: Dict[str, Any]) -> None:
    have = batches.setdefault((batch["task"], batch["lane"]), batch)
    if have is not batch:
        have["signals"] += batch["signals"]
        have["attempts"] = max(have["attempts"], batch["attempts"])
        have["next_try_at"] = min(have["next_try_at"], batch["next_try_at"])


def _find(s: Mapping[str, Any], task: str, lane: str) -> Optional[Dict[str, Any]]:
    return next((d for d in s["deferred"] if (d["task"], d["lane"]) == (task, lane)), None)


# -- project state ----------------------------------------------------------------------

class PipelineState:
    """``projects/<P>/buddy_state.json``; every change under ``buddy_state.lock``."""

    def __init__(self, project: Project) -> None:
        self.path = Path(project.dir) / "buddy_state.json"
        self.lock = self.path.with_suffix(".lock")

    def read(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        out = {"gate_seq": {}, "start_seq": {}, "emitted_keys": [], "deferred": [], "last_turn_at": {}, **data}
        batches: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for d in out["deferred"]:
            if "signal" in d:  # an entry of one signal, as written before batches
                sig = d["signal"]
                d = {"task": sig["task"], "lane": _lane(sig), "signals": [sig],
                     "attempts": d["attempts"], "next_try_at": d["next_try_at"]}
            _merge(batches, d)
        out["deferred"] = list(batches.values())
        return out

    @contextmanager
    def edit(self) -> Iterator[Dict[str, Any]]:
        with open(self.lock, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            data = self.read()
            yield data
            data["emitted_keys"] = data["emitted_keys"][-EMITTED_MAX:]
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)

    def advance(self, task: str, seq: int) -> None:
        with self.edit() as s:
            s["gate_seq"][task] = max(seq, s["gate_seq"].get(task, 0))


# -- stage 0: the scanner ---------------------------------------------------------------

def _git_changed(cwd: str) -> List[str]:
    """The uncommitted and untracked paths of the checkout; [] when it is not git."""
    try:
        done = subprocess.run(["git", "-C", cwd, "status", "--porcelain", "-z", "--untracked-files=all"],
                              capture_output=True, text=True, env=buddy.git_env(os.environ), timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [entry[3:] for entry in done.stdout.split("\0") if len(entry) > 3] if done.returncode == 0 else []


def _changed_files(entries: List[Dict[str, Any]]) -> List[str]:
    """What the task's runs changed (``item_gits``)."""
    paths = (f.get("path") if isinstance(f, dict) else f
             for g in item_gits(entries).values() for f in g.get("files") or [])
    return list(dict.fromkeys(p for p in paths if isinstance(p, str)))


def _text_of(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def related_docs(refs: Any, root: str, changed: List[str]) -> List[str]:
    """The documents under ``docs/`` the task's refs name, and the design documents of ``root`` that name a
    module it changed."""
    named = [str(r.get("value", "")).split("#")[0] for r in refs or () if isinstance(r, Mapping)]
    out = [v for v in named if DOC_RE.match(v) and (Path(root) / v).is_file()]
    code = [p for p in changed if not p.startswith(("docs/", "tests/"))]
    if code:
        for doc in sorted(Path(root).glob("docs/design/*.md")):
            body = _text_of(doc)
            if any(p in body for p in code):
                out.append(doc.relative_to(root).as_posix())
    return list(dict.fromkeys(out))


class _Task:
    """One task as a scan reads it."""

    def __init__(self, project: Project, task: str) -> None:
        self.id = task
        self.records = buddy._records(project, task)
        self.t = buddy._task_of(project, task, self.records)
        self.entries = self.t["entries"]
        self.items = items_of(self.entries)
        self.closed = self.t.get("run") == RUN_CLOSED
        self.merge = self.t.get("merge")


def _task_ids(project: Project) -> List[str]:
    return sorted((f.parent.name for f in project.tasks_dir.glob("t*/board.jsonl")),
                  key=lambda t: (len(t), t))


class BuddySignalScanner:
    """Mechanical signals of a project's boards: ``attention``, ``anomaly`` and ``doc_drift``. Each has a
    ``signal_key``; a key in ``emitted_keys`` is not emitted again, whatever the thread forgot."""

    def __init__(self, *, stall_secs: float = STALL_SECS, clock: Callable[[], float] = time.time) -> None:
        self.stall_secs = stall_secs
        self.clock = clock

    def baseline(self, project: Project, task: str, *, startup: bool) -> None:
        """Where ``task`` is scanned from, saved at first sight: where its thread has read to, else the end of
        the board for a task found at startup and not running (history costs nothing), else the beginning."""
        state = PipelineState(project)
        if task in state.read()["gate_seq"]:
            return
        seq = buddy.board_cursor(project, task)
        if seq is None:
            old = startup and read_settings(project.dir, task).get("run") != RUN_RUNNING
            seq = len(buddy._records(project, task)) if old else 0
        with state.edit() as s:
            s["gate_seq"].setdefault(task, seq)
            s["start_seq"].setdefault(task, seq)

    def scan(self, project: Project, tasks: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """The new signals of ``tasks`` (default: all). Nothing is marked emitted: see ``emit``. Also closes
        the retry findings of the items that have passed (``_resolve_retries``)."""
        every = _task_ids(project)
        wanted = every if tasks is None else [t for t in every if t in tasks]
        for task in wanted:
            self.baseline(project, task, startup=True)
        state = PipelineState(project).read()
        loaded: Dict[str, _Task] = {}
        for task in every:
            try:
                loaded[task] = _Task(project, task)
            except (OSError, ValueError) as e:  # one broken board must not stop the scan
                log.warning("scan %s:%s: %s", project.id, task, e)
        out: List[Dict[str, Any]] = []
        for task in wanted:
            t = loaded.get(task)
            if t is None:
                continue
            try:
                self._resolve_retries(project, t)
                if not t.closed:
                    out += self._attention(project, t, state)
                    out += self._anomalies(project, t)
                out += self._doc_drift(project, t, state)
            except Exception:  # noqa: BLE001
                log.exception("scan %s:%s failed", project.id, task)
        out += [s for s in self._overlaps(project, loaded) if s["task"] in wanted]
        seen = set(state["emitted_keys"])
        return [s for s in out if s["signal_key"] not in seen]

    def _resolve_retries(self, project: Project, t: _Task) -> None:
        """A ``resolve`` record for each open ``retry:{item}`` finding whose item is done or dropped: a passing
        REPORT is no signal, so no model turn would say so. An item under review is not done yet."""
        looping = [k for k in (f.get("issue_key") for f in buddy.open_findings(project, t.id))
                   if k and k.startswith("retry:")]
        if not looping:
            return
        fit = folded(t.t)
        over = [k for k in looping if (it := fit.get(k[len("retry:"):])) and stored_state(it) in (DONE, DROPPED)]
        if over:
            buddy.append_buddy_turn(project, t.id, {"kind": "resolve", "issue_keys": over})

    def emit(self, project: Project, signals: List[Dict[str, Any]],
             publish: Optional[Callable[[Dict[str, Any]], Any]] = None) -> List[Dict[str, Any]]:
        """Mark ``signals`` emitted, publishing each; those another process emitted meanwhile are left out."""
        if not signals:
            return []
        out = []
        with PipelineState(project).edit() as s:
            for sig in signals:
                if sig["signal_key"] in s["emitted_keys"]:
                    continue
                if publish:
                    publish(sig)
                s["emitted_keys"].append(sig["signal_key"])
                out.append(sig)
        return out

    def _signal(self, project: Project, t: _Task, kind: str, key: str, facts: Dict[str, Any],
                from_seq: Optional[int] = None) -> Dict[str, Any]:
        if from_seq is None:
            gate = PipelineState(project).read()["gate_seq"].get(t.id, 0)
            from_seq = max(gate, buddy.board_cursor(project, t.id) or 0)
        return {"signal_key": key, "project": project.id, "task": t.id, "kind": kind,
                "from_seq": min(from_seq, len(t.records)), "to_seq": len(t.records), "facts": facts}

    def _attention(self, project: Project, t: _Task, state: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """What may need a person: a new block, a card that waits for one, a drained task."""
        def signal(sub: str, anchor: Any, **facts: Any) -> Dict[str, Any]:
            return self._signal(project, t, "attention", f"attention:{sub}:{project.id}:{t.id}:{anchor}",
                                {"subkind": sub, **facts})

        seen = max(state["gate_seq"].get(t.id, 0), buddy.board_cursor(project, t.id) or 0)
        out = [signal("blocked", r.get("id"), item=r.get("item"))
               for r in t.records[seen:] if r.get("action") == "BLOCKED"]
        if t.t.get("run") == RUN_RUNNING:
            b = board(t.t)
            out += [signal("waiting_human", k, item=k) for k in t.items
                    if not TODOS_RE.match(k) and b.on_person(k)]
        if not t.merge and drained_waiting(t.t, running_keys(t.entries), director_roles=DIRECTOR_ROLES):
            anchor = next((r.get("id") for r in reversed(t.entries) if r.get("action") == "REPORT"), None)
            out.append(signal("drained_waiting", anchor))
        return out

    def _anomaly(self, project: Project, t: _Task, sub: str, anchor: Any, facts: Dict[str, Any]) -> Dict[str, Any]:
        return self._signal(project, t, "anomaly", f"anomaly:{sub}:{project.id}:{t.id}:{anchor}",
                            {"subkind": sub, **facts})

    def _anomalies(self, project: Project, t: _Task) -> List[Dict[str, Any]]:
        out = []
        if t.t.get("run") == RUN_RUNNING and t.records:
            last = max(float(r.get("timestamp") or 0) for r in t.records)
            quiet = self.clock() - last
            if quiet > self.stall_secs and not self._waits(t):
                out.append(self._anomaly(project, t, "stalled", t.records[-1].get("id"),
                                         {"quiet_secs": int(quiet)}))
        failures: Dict[str, int] = {}
        for r in t.entries:
            key, action = r.get("item"), r.get("action")
            if key not in t.items:
                continue
            if action == "BLOCKED":
                failures[key] = failures.get(key, 0) + 1
            elif action == "REPORT" and (r.get("form") or {}).get("verdict") in ("fail", "redesign"):
                reviewed = t.items[key].parent or key
                failures[reviewed] = failures.get(reviewed, 0) + 1
        out += [self._anomaly(project, t, "retry_loop", f"{key}:{n}", {"item": key, "failures": n})
                for key, n in failures.items() if n >= REPEATS]
        cap = t.t.get("max_cost_usd")
        if cap:
            spent = run_cost(t.entries)
            fit = folded(t.t)
            if spent >= BUDGET_SHARE * cap and any(stored_state(fit.get(k, {})) not in (DONE, DROPPED)
                                                   for k in t.items):
                out.append(self._anomaly(project, t, "budget_high", f"{cap:g}",
                                         {"spent_usd": round(spent, 4), "max_cost_usd": cap}))
        return out

    @staticmethod
    def _waits(t: _Task) -> bool:
        b = board(t.t)
        return (any(b.on_person(k) for k in t.items)
                or drained_waiting(t.t, running_keys(t.entries), director_roles=DIRECTOR_ROLES))

    def _overlaps(self, project: Project, loaded: Mapping[str, _Task]) -> List[Dict[str, Any]]:
        """One signal, on the later task, for each pair of active worktrees changing the same files."""
        active = [(t, {p for p in _changed_files(t.entries) if not p.startswith("docs/")})
                  for t in loaded.values() if not t.closed and not t.merge and t.t.get("worktree")]
        out = []
        for i, (a, files_a) in enumerate(active):
            for b, files_b in active[i + 1:]:
                both = sorted(files_a & files_b)
                if both:
                    mark = hashlib.sha1("\n".join(both).encode()).hexdigest()[:12]
                    out.append(self._anomaly(project, b, "worktree_overlap", f"{a.id}:{mark}",
                                             {"other_task": a.id, "files": both[:20]}))
        return out

    def _doc_drift(self, project: Project, t: _Task, state: Mapping[str, Any]) -> List[Dict[str, Any]]:
        if t.closed or t.merge:
            # the first merge or end of the task past the start: an older one is history
            closing = next((r for r in t.records[state["start_seq"].get(t.id, 0):]
                            if (r.get("action") == "TASK_UPDATED" and (r.get("changes") or {}).get("merge"))
                            or r.get("action") == "RESOLVE_TASK"
                            or (r.get("action") == "REPORT" and r.get("close"))), None)
            if closing is None:
                return []
            phase, root = "post_merge", buddy.buddy_cwd(project, t.id, False)
            changed = _changed_files(t.entries)
            anchor = closing.get("id")
        else:
            if not t.t.get("worktree") or not drained_waiting(t.t, running_keys(t.entries),
                                                              director_roles=DIRECTOR_ROLES):
                return []
            phase, root = "pre_merge", buddy.buddy_cwd(project, t.id, True)
            changed = list(dict.fromkeys(_changed_files(t.entries) + _git_changed(root)))
            anchor = next((r.get("id") for r in reversed(t.entries) if r.get("action") == "REPORT"), None)
        # A plain reference can be background reading. Look for an outstanding status in
        # a task spec, or an untouched design document that names a changed module.
        refs = [r for r in t.t.get("refs") or [] if isinstance(r, Mapping)]
        specs = [r for r in refs if r.get("relation") == "spec"]
        linked = related_docs([], root, changed)
        stale = [d for d in linked if d not in changed]
        status_docs = related_docs(specs, root, [])
        if phase == "post_merge":
            status_docs += [d for d in related_docs(refs, root, []) + linked if d in changed]
        for doc in dict.fromkeys(status_docs):
            if doc in stale or (phase == "pre_merge" and doc in changed):
                continue
            if "[TODO]" in _text_of(Path(root) / doc):
                stale.append(doc)
        if not stale:
            return []
        return [self._signal(project, t, "doc_drift", f"doc_drift:{phase}:{project.id}:{t.id}:{anchor}",
                             {"phase": phase, "docs": stale})]


# -- stage 1: the gate ------------------------------------------------------------------

def _verdict(keep: bool, mode: str, focus: str, reason: str) -> Dict[str, Any]:
    return {"keep": keep, "mode": mode, "focus": focus, "reason": reason}


class RulesBuddyGate:
    """No model: every signal is kept, its kind names the mode."""

    name = "rules"

    def __call__(self, project: Project, signal: Mapping[str, Any]) -> Dict[str, Any]:
        facts = signal.get("facts") or {}
        if signal["kind"] in ("attention", "milestone"):  # "milestone": still on the bus of an upgrade
            focus = " ".join(str(v) for v in (facts.get("subkind"), facts.get("item")) if v)
            return _verdict(True, "inspect", f"attention {focus}", "attention")
        if signal["kind"] == "anomaly":
            return _verdict(True, "inspect", f"anomaly {facts.get('subkind')}", "anomaly")
        docs = ", ".join(facts.get("docs") or [])
        if facts.get("phase") == "pre_merge":
            return _verdict(True, "maintain_docs", f"update {docs} before the merge", "documents lag behind")
        return _verdict(True, "inspect", f"{docs} may be out of date; propose a task to update them",
                        "documents lag behind")


class BuddyGate:
    """A light model's verdict; the rules' when it gives none."""

    def __init__(self, engine: LLMEngine) -> None:
        self.engine = engine
        self.name = engine.name

    def prompt(self, project: Project, signal: Mapping[str, Any]) -> str:
        task = signal["task"]
        records = buddy._records(project, task)
        t = buddy._task_of(project, task, records)
        body, _ = buddy._delta(records, signal["from_seq"])
        parts = [f"<signal>\n{buddy._json(signal)}\n</signal>", f"<board_delta>\n{body}\n</board_delta>"]
        pulse = buddy._pulse(project, task)
        if pulse:
            parts.append(f"<project_pulse>\n{pulse}\n</project_pulse>")
        post_merge = (signal.get("facts") or {}).get("phase") == "post_merge"
        root = buddy.buddy_cwd(project, task, bool(t.get("worktree")) and not post_merge)
        docs = []
        for doc in related_docs(t.get("refs"), root, _changed_files(t["entries"])):
            lines = _text_of(Path(root) / doc).splitlines()
            heads = [line for line in lines if line.startswith("#") or re.match(r"\*\*\[\w+\]\*\*", line)]
            docs.append("\n".join([doc, *heads[:20]]))
        if docs:
            parts.append("<referenced_docs>\n" + "\n\n".join(docs) + "\n</referenced_docs>")
        return "\n\n".join(parts)

    def __call__(self, project: Project, signal: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            got = parse_json(self.engine.complete(GATE_SYSTEM, self.prompt(project, signal), max_tokens=300))
            if not isinstance(got, dict) or not isinstance(got.get("keep"), bool) or got.get("mode") not in MODES:
                raise ValueError(f"not a verdict: {got!r}")
        except (EngineError, ValueError) as e:
            log.warning("buddy gate %s: %s; using the rules", signal["signal_key"], e)
            return RulesBuddyGate()(project, signal)
        return _verdict(got["keep"], got["mode"], str(got.get("focus") or ""), str(got.get("reason") or ""))


Gate = Callable[[Project, Mapping[str, Any]], Dict[str, Any]]


def gate_from_spec(spec: str) -> Gate:
    """``rules``, or an engine spec (``claude:haiku``)."""
    return RulesBuddyGate() if spec == "rules" else BuddyGate(engine_from_spec(spec))


# -- the pipeline -----------------------------------------------------------------------

class BuddyPipeline:
    def __init__(self, runner: buddy.BuddyRunner, gate: Optional[Gate] = None, *,
                 scanner: Optional[BuddySignalScanner] = None, clock: Callable[[], float] = time.time) -> None:
        self.runner = runner
        self.home = runner.home
        self.gate = gate or gate_from_spec(DEFAULT_GATE)
        self.clock = clock
        self.scanner = scanner or BuddySignalScanner(clock=clock)
        self.bus = LocalBus(self.home)
        self.cursor = Cursor(self.home, CONSUMER, SIGNALS)

    def _publish(self, channel: str, type_: str, data: Dict[str, Any]) -> None:
        self.bus.publish(channel, type_, data, source="buddy")

    def scan(self, project: Project, tasks: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Stage 0: publish the new signals to ``buddy.signals``."""
        return self.scanner.emit(project, self.scanner.scan(project, tasks),
                                 lambda sig: self._publish(SIGNALS, "signal.detected", sig))

    def _stale(self, project: Project, signal: Mapping[str, Any]) -> bool:
        """Whether what ``signal`` reports needs no turn any more."""
        task, sub, key = signal["task"], _subkind(signal), (signal.get("facts") or {}).get("item")
        # a chat or an earlier turn has read that far
        if signal["kind"] in ("attention", "milestone") and (
                buddy.board_cursor(project, task) or 0) >= signal["to_seq"]:
            return True
        if sub not in ("waiting_human", "retry_loop"):
            return False
        t = buddy._task_of(project, task, buddy._records(project, task))
        if sub == "waiting_human":
            return key not in items_of(t["entries"]) or not board(t).on_person(key)
        it = folded(t).get(key)
        return it is None or stored_state(it) in (DONE, DROPPED)

    def enqueue(self, signal: Mapping[str, Any]) -> str:
        """Stage 1: gate one signal and put it in its task's batch: "none", "skipped" or "queued"."""
        project, task = load_project(self.home, signal["project"]), signal["task"]
        state = PipelineState(project)
        if not project.board_file(task).exists():
            return "none"
        if any(x["signal_key"] == signal["signal_key"] for d in state.read()["deferred"] for x in d["signals"]):
            return "queued"  # read from the bus again: it was gated before
        if self._stale(project, signal):
            state.advance(task, signal["to_seq"])
            return "none"
        verdict = self.gate(project, signal)
        state.advance(task, signal["to_seq"])
        self._publish(EVENTS, "gate.decided", {"signal_key": signal["signal_key"], "project": project.id,
                                               "task": task, **verdict})
        if not verdict["keep"]:
            return "skipped"
        # a digest sums up milestones, which what needs attention may not have
        if verdict["mode"] == "digest" or signal["kind"] == "attention":
            verdict = {**verdict, "mode": "inspect"}
        queued = {**signal, "verdict": verdict}
        lane = _lane(queued)
        with state.edit() as s:
            batch = _find(s, task, lane)
            if batch is None:
                due = self.clock() if _urgent(queued) else self._cooled_at(s, task)
                s["deferred"].append({"task": task, "lane": lane, "signals": [queued], "attempts": 0,
                                      "next_try_at": due})
            else:
                batch["signals"].append(queued)
                if _urgent(queued) and not batch["attempts"]:  # a busy tree keeps its backoff
                    batch["next_try_at"] = self.clock()
        return "queued"

    def _cooled_at(self, state: Mapping[str, Any], task: str) -> float:
        last = state["last_turn_at"].get(task)
        return self.clock() if last is None else max(self.clock(), last + COOLDOWN_SECS)

    def run_batch(self, project: Project, task: str, lane: str) -> str:
        """Stage 2, one turn for the batch of ``(task, lane)``: "none", "deferred" (not due, or the turn
        cannot run now), "done" or "failed". It leaves the queue only once it is handled."""
        state = PipelineState(project)
        batch = _find(state.read(), task, lane)
        if batch is None:
            return "none"
        if batch["next_try_at"] > self.clock():
            return "deferred"
        taken = [x["signal_key"] for x in batch["signals"]]
        live = [x for x in batch["signals"]
                if project.board_file(task).exists() and not self._stale(project, x)]
        keys = [x["signal_key"] for x in live]
        until = self._cooled_at(state.read(), task)
        if live and until > self.clock() and not any(map(_urgent, live)):
            with state.edit() as s:
                _find(s, task, lane)["next_try_at"] = until
            return "deferred"
        mode = "maintain_docs" if lane == "maintain_docs" else "inspect"
        outcome = "none"
        if live:
            focus = "; ".join(dict.fromkeys(x["verdict"]["focus"] for x in live if x["verdict"]["focus"]))
            facts = {"project": project.id, "task": task, "lane": lane, "signal_keys": keys,
                     "signals": [{k: x.get(k) for k in ("signal_key", "kind", "from_seq", "to_seq", "facts")}
                                 for x in live]}
            try:
                outcome = self.runner.patrol(project, task, mode, floor=min(x["from_seq"] for x in live),
                                             focus=focus, signal=facts)
            except Exception:  # noqa: BLE001 - one task's trouble must not stop the others
                log.exception("buddy batch %s:%s %s failed", project.id, task, lane)
                outcome = "failed"
        with state.edit() as s:
            batch = _find(s, task, lane)
            if batch is not None and outcome == "busy":
                batch["signals"] = [x for x in batch["signals"] if x["signal_key"] not in set(taken) - set(keys)]
                batch["next_try_at"] = self.clock() + min(RETRY_SECS * 2 ** batch["attempts"], RETRY_MAX_SECS)
                batch["attempts"] += 1
                outcome = "deferred"
            elif batch is not None:
                batch["signals"] = [x for x in batch["signals"] if x["signal_key"] not in taken]
                batch["attempts"] = 0
                if not batch["signals"]:
                    s["deferred"].remove(batch)
            if outcome in ("done", "silent", "failed"):
                s["last_turn_at"][task] = self.clock()
        if outcome != "none":
            self._publish(EVENTS, f"turn.{outcome}", {"signal_keys": keys, "project": project.id, "task": task,
                                                      "mode": mode})
        return outcome

    def process(self, signal: Mapping[str, Any]) -> str:
        """Both stages of one signal: ``enqueue``'s "none" or "skipped", else ``run_batch``'s outcome."""
        outcome = self.enqueue(signal)
        if outcome != "queued":
            return outcome
        queued = PipelineState(load_project(self.home, signal["project"])).read()["deferred"]
        lane = next(d["lane"] for d in queued
                    if any(x["signal_key"] == signal["signal_key"] for x in d["signals"]))
        return self.run_batch(load_project(self.home, signal["project"]), signal["task"], lane)

    def consume(self, stop: Optional[threading.Event] = None) -> None:
        """Queue the signals past the bus cursor, which then moves past them all."""
        try:
            events, _ = self.bus.read(SIGNALS, self.cursor.load() or 0)
        except BusError as e:  # the channel was cut or replaced: emitted_keys keeps it from repeating
            log.warning("buddy: %s; reading %s again", e, SIGNALS)
            events, _ = self.bus.read(SIGNALS, 0)
        for ev in events:
            if stop is not None and stop.is_set():
                return
            try:
                self.enqueue(ev.data)
            except Exception:  # noqa: BLE001 - one task's trouble must not stop the others
                log.exception("buddy signal %s failed", ev.data.get("signal_key"))
        if events:
            self.cursor.save(events[-1].id)

    def retry_deferred(self, stop: Optional[threading.Event] = None) -> None:
        """Run the queued batches that are due."""
        for project in list_projects(self.home):
            state = PipelineState(project)
            queued = state.read()["deferred"] if state.path.exists() else []
            # a document turn reads the board too and would cover what the inspection is for
            order = {"inspect": 0, "maintain_docs": 2}
            for d in sorted(queued, key=lambda d: order.get(d["lane"], 1)):
                if stop is not None and stop.is_set():
                    return
                try:
                    self.run_batch(project, d["task"], d["lane"])
                except Exception:  # noqa: BLE001
                    log.exception("buddy batch %s:%s %s failed", project.id, d["task"], d["lane"])

    def check(self, project: Project, task: str, mode: str = "inspect", focus: str = "") -> str:
        """One turn a person asked for: no signal, no gate. ``BuddyRunner.patrol``'s outcome."""
        return self.runner.patrol(project, task, mode, focus=focus)

    def pending(self) -> bool:
        """Whether a signal is unread on the bus or a queued batch is due."""
        now = self.clock()
        return self.bus.head(SIGNALS) != (self.cursor.load() or 0) or any(
            d["next_try_at"] <= now for p in list_projects(self.home) for d in PipelineState(p).read()["deferred"])


class BuddyPipelineWatcher:
    """Scans a task ``debounce`` after its board grows and every task each ``health`` seconds, then has the
    signals queued and the due batches run off the watching thread."""

    def __init__(self, pipeline: BuddyPipeline, *, debounce: float = DEBOUNCE_SECS, poll: float = POLL_SECS,
                 health: float = HEALTH_SECS, spawn: Optional[Callable[[Callable[[], None]], None]] = None) -> None:
        self.pipeline = pipeline
        self.debounce = debounce
        self.poll = poll
        self.health = health
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, name="blast-buddy-pipeline",
                                                           daemon=True).start())
        self._stamps: Optional[Dict[Tuple[str, str], Tuple[int, int]]] = None
        self._due: Dict[Tuple[str, str], float] = {}
        self._next_health = 0.0
        self._working = threading.Lock()  # one worker at a time
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _boards(self) -> Dict[Tuple[str, str], Tuple[int, int]]:
        out = {}
        for p in list_projects(self.pipeline.home):
            for board in p.tasks_dir.glob("t*/board.jsonl"):
                try:
                    st = board.stat()
                except OSError:
                    continue
                out[(p.id, board.parent.name)] = (st.st_mtime_ns, st.st_size)
        return out

    def tick(self, now: Optional[float] = None) -> None:
        now = self.pipeline.clock() if now is None else now
        first = self._stamps is None
        stamps = self._boards()
        for key, stamp in stamps.items():
            if first or self._stamps.get(key) != stamp:
                self.pipeline.scanner.baseline(load_project(self.pipeline.home, key[0]), key[1], startup=first)
                self._due.setdefault(key, now + self.debounce)  # not pushed back: PROGRESS never stops it
        self._stamps = stamps
        if first:
            self._next_health = now + self.health
        elif now >= self._next_health:
            self._next_health = now + self.health
            for key in stamps:
                self._due.setdefault(key, now)
        ready: Dict[str, List[str]] = {}
        for key, due in list(self._due.items()):
            if due <= now:
                del self._due[key]
                ready.setdefault(key[0], []).append(key[1])
        for pid, tasks in ready.items():
            try:
                self.pipeline.scan(load_project(self.pipeline.home, pid), tasks)
            except Exception:  # noqa: BLE001
                log.exception("buddy scan of %s failed", pid)
        if self.pipeline.pending() and self._working.acquire(blocking=False):
            self.spawn(self._work)

    def _work(self) -> None:
        try:
            self.pipeline.consume(self._stop)
            self.pipeline.retry_deferred(self._stop)
        except Exception:  # noqa: BLE001
            log.exception("buddy pipeline failed")
        finally:
            self._working.release()

    def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("buddy watcher tick failed")
            if self._stop.wait(self.poll):
                return

    def start(self) -> "BuddyPipelineWatcher":
        self._thread = threading.Thread(target=self._loop, name="blast-buddy-watcher", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
