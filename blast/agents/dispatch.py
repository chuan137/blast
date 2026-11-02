"""Watch every project's blackboard and start agent runs for the roles subscribed to it.

    d = Dispatcher(home)
    d.subscribe(reviewer_spec())
    d.start()          # background thread; d.stop() kills live runs and records them abandoned

A scan replays each ``projects/<id>/blackboard.jsonl`` and, per subscribed role with a free
slot, starts ``run_round`` in a thread for each task open for that role (TaskOpen). Scans run
when a board's ``(st_mtime_ns, st_size)`` changes (agents write through the ``blast`` CLI), when
``poke()`` is called (the server's own writes), when one of our runs finishes (a slot frees up),
and every ``rescan_secs`` (a manual run whose process died, or timed out, frees its task
without writing to the board).

Limits: ``spec.max_running`` across all projects and ``spec.max_per_cwd`` per working directory
are enforced here. The board records runs and serializes writes; it does not enforce scheduling.
"""
from __future__ import annotations

import logging
import re
import signal
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..core import BlastEngine
from ..core.plans import (
    BLOCKED, DEFAULT_HARNESS_AUTHOR, current_stage_steps, is_parent, next_step, plan_status,
)
from ..core.projects import Project, list_projects
from ..core.runs import Alive, pair_runs, pid_alive
from .policy import DEFAULT_MAX_ATTEMPTS, MANAGER, REVIEWER, open_work, step_failed
from .runner import RUN_RESULT_MAX_CHARS, LiveRuns, RoleSpec, _BILLING_PHRASES, log_run, run_round

log = logging.getLogger("blast.agents")

Key = Tuple[str, str]  # (project_id, task_id)
RunKey = Tuple[str, str, Optional[str]]  # (project_id, task_id, step_id); None for coordinator runs
Handler = Callable[[Dict[str, Any]], None]

# Phrases in the Claude Code result text that indicate a billing/credits problem.
# Re-exported here for the backoff check; the canonical definition is in runner.py.
BILLING_BACKOFF_INITIAL = 300.0    # 5 min first pause
BILLING_BACKOFF_MAX = 3600.0       # 1 hr ceiling


def _is_billing_error(out: Dict[str, Any]) -> bool:
    result = str(out.get("result") or "").lower()
    return out.get("outcome") == "error" and any(p in result for p in _BILLING_PHRASES)


def _parse_reset_seconds(result: str) -> Optional[float]:
    """Parse 'resets H:MMam/pm (Timezone)' from the error text and return seconds until then.

    Returns None if the pattern isn't found or the time is in the past."""
    m = re.search(r'resets\s+(\d{1,2}):(\d{2})\s*(am|pm)', result, re.IGNORECASE)
    if not m:
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2)), m.group(3).lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    now = datetime.now()
    reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    delta = (reset - now).total_seconds()
    if delta < 0:
        delta += 86400  # wraps past midnight
    return delta if delta > 0 else None


class Dispatcher:
    def __init__(self, home: Path, *, interval: float = 1.0, rescan_secs: float = 30.0, auto_only: bool = True,
                 alive: Alive = pid_alive, runner: Callable[..., Dict[str, Any]] = run_round) -> None:
        self.home = Path(home)
        self.auto_only = auto_only  # only tasks tagged auto; False lets it work every open task
        self.interval = interval
        self.rescan_secs = rescan_secs
        self.alive = alive
        self.runner = runner
        self.live = LiveRuns()
        self.specs: Dict[str, RoleSpec] = {}
        self.handlers: Dict[str, Optional[Handler]] = {}
        self._lock = threading.Lock()
        self._running: Dict[RunKey, Tuple[str, str]] = {}
        self._threads: Set[threading.Thread] = set()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._billing_backoff: float = BILLING_BACKOFF_INITIAL  # current backoff interval, doubles on repeat
        self._billing_backoff_until: float = 0.0               # monotonic; 0 = not backing off

    def subscribe(self, spec: RoleSpec, handler: Optional[Handler] = None) -> "Dispatcher":
        """Run ``spec`` on tasks open for it; ``handler`` gets each run_round result."""
        self.specs[spec.name] = spec
        self.handlers[spec.name] = handler
        return self

    def poke(self) -> None:
        """Scan now (call after writing to a board yourself)."""
        self._wake.set()

    # -- scanning ------------------------------------------------------------------

    def _stamps(self) -> Dict[str, Tuple[int, int]]:
        out = {}
        for board in sorted((self.home / "projects").glob("*/blackboard.jsonl")):
            try:
                st = board.stat()
            except FileNotFoundError:
                continue
            out[str(board)] = (st.st_mtime_ns, st.st_size)
        return out

    @staticmethod
    def _cwd(p: Project) -> Optional[str]:
        return str(Path(p.roots[0]).expanduser().resolve()) if p.roots else None

    def scan(self) -> List[Key]:
        """Start runs for every (role, task) open now, within limits. Returns what was started."""
        started: List[Key] = []
        if not self.specs:
            return started
        remaining = self._billing_backoff_until - time.monotonic()
        if remaining > 0:
            return started
        reviewer_enabled = REVIEWER in self.specs
        reserved_this_scan: Dict[Key, Set[str]] = {}
        for p in list_projects(self.home):
            cwd = self._cwd(p)
            if cwd is None:
                continue
            try:
                eng = BlastEngine(str(self.home), project=p.id)
                tasks = eng.get_blackboard_state()["tasks"]
            except Exception as e:  # noqa: BLE001 - one broken board must not stop the others
                log.warning("project %s: cannot read board: %s", p.id, e)
                continue
            available = set(self.specs)
            for tid, t in tasks.items():  # board order: oldest declared first
                # Before dispatching: detect steps whose role has no running agent and
                # detect steps that exhausted their retries.
                if self.auto_only and is_parent(t) and t.get("status") == "EXPLORING":
                    self._block_failed_steps(eng, tid, t)
                    self._block_unstartable(eng, tid, t, available)
                for spec in self.specs.values():
                    while True:
                        if self._stop.is_set():
                            return started
                        if self._billing_backoff_until > time.monotonic():
                            return started
                        if not self._has_slot(spec, cwd):
                            break
                        with self._lock:
                            task_runs = {key[2] for key in self._running if key[:2] == (p.id, tid)}
                        if any(step is None for step in task_runs):
                            break
                        reserved_steps = ({step for step in task_runs if step is not None}
                                          | reserved_this_scan.get((p.id, tid), set()))
                        work = open_work(t, spec.name, max_attempts=spec.max_attempts,
                                         reviewer_enabled=reviewer_enabled, alive=self.alive, tasks=tasks,
                                         available_roles=set(self.specs), auto_only=self.auto_only,
                                         manager_enabled=MANAGER in self.specs,
                                         reserved_steps=reserved_steps)
                        if work is None:
                            break
                        step_id = (work.get("step") or {}).get("id")
                        if step_id is None and task_runs:
                            break
                        run_key = (p.id, tid, step_id)
                        with self._lock:
                            if run_key in self._running:
                                break
                            self._running[run_key] = (spec.name, cwd)
                        self._spawn(p.id, tid, spec, cwd, step_id=step_id,
                                    reserved_steps=reserved_steps)
                        started.append((p.id, tid))
                        if step_id is None:
                            break
                        reserved_this_scan.setdefault((p.id, tid), set()).add(step_id)
        return started

    def _block_failed_steps(self, eng: BlastEngine, tid: str, t: Dict[str, Any]) -> None:
        """Block current-stage steps whose role has exhausted its retry budget."""
        ps = plan_status(t)
        if not (ps["waiting"] or ps["unstarted"]) or not ps["plan"] or ps["stage_index"] is None:
            return
        entries = t.get("entries") or []
        stage_steps = current_stage_steps(ps["plan"], ps["stage_index"])
        for sid in ps["waiting"] + ps["unstarted"]:
            step = next((s for s in stage_steps if s["id"] == sid), None)
            if step is None:
                continue
            role_spec = self.specs.get(step["role"])
            max_attempts = role_spec.max_attempts if role_spec else DEFAULT_MAX_ATTEMPTS
            if not step_failed(t, sid, max_attempts=max_attempts, alive=self.alive):
                continue
            reason = self._failed_step_reason(entries, sid, ps["plan"]["entry_id"])
            try:
                eid = eng.block_step(tid, sid, reason, author=DEFAULT_HARNESS_AUTHOR)
                log.info("task %s: step %s exhausted retries — wrote BLOCKED %s", tid, sid, eid)
            except Exception as e:  # noqa: BLE001
                log.warning("task %s: could not block failed step %s: %s", tid, sid, e)

    @staticmethod
    def _failed_step_reason(entries: List[Dict[str, Any]], step_id: str, plan_entry: str) -> str:
        """The last result text for this step, or a clear fallback for legacy run records."""
        starts = [(i, e) for i, e in enumerate(entries)
                  if e.get("action") == "STEP_START" and e.get("step") == step_id
                  and e.get("plan_entry") in (None, plan_entry)]
        if starts:
            step_start_idx = starts[-1][0]
            for run in reversed(pair_runs(entries)):
                if (run["start_idx"] < step_start_idx
                        and run["finish_idx"] is not None
                        and run["finish_idx"] > step_start_idx):
                    finished = run["finished"] or {}
                    result = (finished.get("data") or {}).get("result")
                    if isinstance(result, str) and result.strip():
                        return f"Retries exhausted; last run output:\n{result[:RUN_RESULT_MAX_CHARS]}"
                    return f"Retries exhausted; {finished.get('summary') or 'last run had no recorded output'}"
        for run in reversed(pair_runs(entries, step_id=step_id, plan_entry=plan_entry)):
            if run["started"].get("step") != step_id or run["finish_idx"] is None:
                continue
            finished = run["finished"] or {}
            result = (finished.get("data") or {}).get("result")
            if isinstance(result, str) and result.strip():
                return f"Retries exhausted; last run output:\n{result[:RUN_RESULT_MAX_CHARS]}"
            return f"Retries exhausted; {finished.get('summary') or 'last run had no recorded output'}"
        return "Retries exhausted; no AGENT_FINISHED output was recorded."

    def _block_unstartable(self, eng: BlastEngine, tid: str, t: Dict[str, Any],
                           available: Set[str]) -> None:
        """Write BLOCKED for each unstarted current-stage step with no running role."""
        ps = plan_status(t)
        if not ps["unstarted"] or not ps["plan"] or ps["stage_index"] is None:
            return
        stage_steps = current_stage_steps(ps["plan"], ps["stage_index"])
        for sid in ps["unstarted"]:
            step = next((s for s in stage_steps if s["id"] == sid), None)
            if step is None or step["role"] in available:
                continue
            try:
                eid = eng.block_step(tid, sid, f"no agent for {step['role']}",
                                     author=DEFAULT_HARNESS_AUTHOR)
                log.info("task %s: no agent for %s — wrote BLOCKED %s", tid, step["role"], eid)
            except Exception as e:  # noqa: BLE001
                log.warning("task %s: could not block unstartable step %s: %s", tid, sid, e)

    def _has_slot(self, spec: RoleSpec, cwd: str) -> bool:
        with self._lock:
            mine = [c for r, c in self._running.values() if r == spec.name]
        return len(mine) < spec.max_running and mine.count(cwd) < spec.max_per_cwd

    def _spawn(self, project: str, task: str, spec: RoleSpec, cwd: str, *,
               step_id: Optional[str] = None, reserved_steps: Optional[Set[str]] = None) -> None:
        key = (project, task, step_id)

        def go() -> None:
            out: Dict[str, Any] = {"project": project, "task": task, "role": spec.name, "ran": False}
            try:
                out = self.runner(self.home, project, task, spec, cwd=cwd, live=self.live,
                                  reviewer_enabled=REVIEWER in self.specs, alive=self.alive,
                                  auto_only=self.auto_only, manager_enabled=MANAGER in self.specs,
                                  expected_step=step_id, reserved_steps=reserved_steps)
                log_run(out)
                if _is_billing_error(out):
                    result_text = str(out.get("result") or "")
                    parsed = _parse_reset_seconds(result_text)
                    delay = parsed if parsed is not None else self._billing_backoff
                    # Set backoff BEFORE finally wakes the dispatcher, so scan sees it immediately.
                    self._billing_backoff_until = time.monotonic() + delay
                    role_label = out.get("model") and f"{spec.name}[{out['model']}]" or spec.name
                    reset_at = time.strftime("%H:%M:%S", time.localtime(time.time() + delay))
                    if parsed is not None:
                        log.warning("billing error — retrying at %s (%.0fs, from error text)",
                                    reset_at, delay,
                                    extra={"role": role_label, "topic": f"{project}:{task}"})
                    else:
                        log.warning("billing error — pausing all dispatch for %.0fs (retry at ~%s)",
                                    delay, reset_at,
                                    extra={"role": role_label, "topic": f"{project}:{task}"})
                        self._billing_backoff = min(self._billing_backoff * 2, BILLING_BACKOFF_MAX)
                elif out.get("outcome") == "ok":
                    self._billing_backoff = BILLING_BACKOFF_INITIAL  # reset on success
            except Exception:  # noqa: BLE001
                log.exception("%s %s:%s: run failed", spec.name, project, task)
            finally:
                with self._lock:
                    self._running.pop(key, None)
                    self._threads.discard(threading.current_thread())
                self._wake.set()  # a slot freed up: rescan everything
            handler = self.handlers.get(spec.name)
            if handler is not None:
                try:
                    handler(out)
                except Exception:  # noqa: BLE001
                    log.exception("%s handler failed", spec.name)

        th = threading.Thread(target=go, name=f"blast-{spec.name}-{task}", daemon=True)
        with self._lock:
            self._threads.add(th)
        th.start()

    # -- lifecycle -----------------------------------------------------------------

    def run(self) -> None:
        """Watch until stop(). Blocking."""
        last: Optional[Dict[str, Tuple[int, int]]] = None
        last_scan = 0.0
        while not self._stop.is_set():
            poked = self._wake.is_set()
            self._wake.clear()
            cur = self._stamps()
            if poked or cur != last or time.monotonic() - last_scan >= self.rescan_secs:
                last, last_scan = cur, time.monotonic()
                try:
                    self.scan()
                except Exception:  # noqa: BLE001
                    log.exception("scan failed")
            self._wake.wait(self.interval)

    def start(self) -> "Dispatcher":
        self._thread = threading.Thread(target=self.run, name="blast-dispatch", daemon=True)
        self._thread.start()
        return self

    def running(self) -> Dict[RunKey, Tuple[str, str]]:
        with self._lock:
            return dict(self._running)

    def stop(self, timeout: float = 30.0) -> None:
        """Stop scanning, kill live runs' process groups, and wait for them to record
        AGENT_FINISHED (outcome ``abandoned``)."""
        self._stop.set()
        self._wake.set()
        self.live.abandoning.set()
        n = self.live.kill_all(signal.SIGKILL)
        if n:
            log.info("stopping: killed %d agent run(s)", n)
        with self._lock:
            threads = list(self._threads)
        deadline = time.monotonic() + timeout
        for th in threads:
            try:
                th.join(max(0.0, deadline - time.monotonic()))
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(max(0.0, deadline - time.monotonic()))
