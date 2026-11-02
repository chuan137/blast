"""Schedule assignments from every project's durable blackboard and run them.

    d = Dispatcher(home)
    d.subscribe(reviewer_spec())
    d.start()          # background thread; d.stop() kills live runs and records them abandoned

A scan replays each ``projects/<id>/blackboard.jsonl`` and selects eligible work through
the domain policy. A single advisory lock per BLAST_HOME prevents multiple dispatchers from
managing automatic runs at once. Planned-step assignments are revalidated and reserved by
writing STEP_START before the assignment-based agent runner is called.

Board changes, ``poke()``, run completion, and periodic rescans all trigger scans; durable
board replay, not notifications, is authoritative. Role capacity limits are enforced here.
"""
from __future__ import annotations

import errno
import fcntl
import logging
import re
import signal
import threading
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..core import BlastEngine
from ..core.plans import (
    BLOCKED, DEFAULT_HARNESS_AUTHOR, current_stage_steps, is_parent, plan_status,
)
from ..core.projects import Project, list_projects
from ..core.runs import Alive, pair_runs, pid_alive
from .policy import DEFAULT_MAX_ATTEMPTS, MANAGER, REVIEWER, open_work, step_failed
from . import runner as agent_runner
from .runner import RUN_RESULT_MAX_CHARS, LiveRuns, RoleSpec, RunAssignment, _BILLING_PHRASES, log_run

log = logging.getLogger("blast.agents")

Key = Tuple[str, str]  # (project_id, task_id)
RunKey = Tuple[str, str, Optional[str]]  # (project_id, task_id, step_id); None for coordinator runs
Handler = Callable[[Dict[str, Any]], None]

# Phrases in the Claude Code result text that indicate a billing/credits problem.
# Re-exported here for the backoff check; the canonical definition is in runner.py.
BILLING_BACKOFF_INITIAL = 300.0    # 5 min first pause
BILLING_BACKOFF_MAX = 3600.0       # 1 hr ceiling


class SchedulerAlreadyRunning(RuntimeError):
    """A different process already owns automatic scheduling for this BLAST_HOME."""


def _same_work(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    return left == right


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
                 alive: Alive = pid_alive, runner: Callable[..., Dict[str, Any]] = agent_runner.run) -> None:
        self.home = Path(home).expanduser().resolve()
        self.auto_only = auto_only  # only tasks tagged auto; False lets it work every open task
        self.interval = interval
        self.rescan_secs = rescan_secs
        self.alive = alive
        self.runner = runner
        self.live = LiveRuns()
        self.specs: Dict[str, RoleSpec] = {}
        self.handlers: Dict[str, Optional[Handler]] = {}
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._scheduler_lock_guard = threading.Lock()
        self._scheduler_lock_file: Optional[Any] = None
        self._running: Dict[RunKey, Tuple[str, str]] = {}
        self._threads: Set[threading.Thread] = set()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._billing_backoff: float = BILLING_BACKOFF_INITIAL  # current backoff interval, doubles on repeat
        self._billing_backoff_until: float = 0.0               # monotonic; 0 = not backing off

    def subscribe(self, spec: RoleSpec, handler: Optional[Handler] = None) -> "Dispatcher":
        """Schedule work for ``spec``; ``handler`` receives its assignment-run result."""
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

    def _ensure_scheduler_lock(self) -> None:
        """Hold an OS lock for this dispatcher's lifetime; the kernel releases it on crash."""
        with self._scheduler_lock_guard:
            if self._scheduler_lock_file is not None:
                return
            self.home.mkdir(parents=True, exist_ok=True)
            lock_file = open(self.home / ".scheduler.lock", "a+", encoding="utf-8")
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                lock_file.close()
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise SchedulerAlreadyRunning(
                        f"another scheduler already manages BLAST_HOME {self.home}"
                    ) from exc
                raise
            self._scheduler_lock_file = lock_file

    def _release_scheduler_lock(self) -> None:
        with self._scheduler_lock_guard:
            lock_file = self._scheduler_lock_file
            if lock_file is None:
                return
            self._scheduler_lock_file = None
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()

    def _release_scheduler_lock_if_idle(self) -> None:
        if not self._stop.is_set():
            return
        current = threading.current_thread()
        with self._lock:
            workers_active = any(thread.is_alive() and thread is not current for thread in self._threads)
            dispatcher_active = self._thread is not None and self._thread.is_alive() and self._thread is not current
        if not workers_active and not dispatcher_active:
            self._release_scheduler_lock()

    def scan(self) -> List[Key]:
        """Select, validate, reserve, and launch eligible assignments from a durable scan."""
        self._ensure_scheduler_lock()
        with self._scan_lock:
            return self._scan()

    def run_once(self, project: str, task: str, spec: RoleSpec, *, cwd: Optional[str] = None) -> Dict[str, Any]:
        """Run one explicitly requested assignment through the scheduler policy."""
        self.subscribe(spec)
        self._ensure_scheduler_lock()
        completed = threading.Event()
        result: Dict[str, Any] = {}

        def capture(out: Dict[str, Any]) -> None:
            result.update(out)
            completed.set()

        self.handlers[spec.name] = capture
        try:
            project_record = next((p for p in list_projects(self.home) if p.id == project), None)
            if project_record is None:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": f"unknown project {project!r}"}
            if cwd is None and not project_record.roots:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": f"project {project} has no root directory (blast project add-root)"}
            with self._scan_lock:
                started = self._scan(project_id=project, task_id=task, cwd_override=cwd, auto_only=False,
                                     max_assignments=1)
            if not started:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": "nothing to do"}
            completed.wait()
            return result
        except BaseException:
            self.stop()
            raise
        finally:
            self._stop.set()
            self._release_scheduler_lock_if_idle()

    def _scan(self, *, project_id: Optional[str] = None, task_id: Optional[str] = None,
              cwd_override: Optional[str] = None, auto_only: Optional[bool] = None,
              max_assignments: Optional[int] = None) -> List[Key]:
        started: List[Key] = []
        if not self.specs:
            return started
        require_auto = self.auto_only if auto_only is None else auto_only
        remaining = self._billing_backoff_until - time.monotonic()
        if remaining > 0:
            return started
        reviewer_enabled = REVIEWER in self.specs
        reserved_this_scan: Dict[Key, Set[str]] = {}
        for p in list_projects(self.home):
            if project_id is not None and p.id != project_id:
                continue
            project_cwd = (str(Path(cwd_override).expanduser().resolve())
                           if cwd_override is not None else self._cwd(p))
            if project_cwd is None:
                continue
            try:
                eng = BlastEngine(str(self.home), project=p.id)
                tasks = eng.get_blackboard_state()["tasks"]
            except Exception as e:  # noqa: BLE001 - one broken board must not stop the others
                log.warning("project %s: cannot read board: %s", p.id, e)
                continue
            available = set(self.specs)
            for tid, t in tasks.items():  # board order: oldest declared first
                if task_id is not None and tid != task_id:
                    continue
                # Before dispatching: detect steps whose role has no running agent and
                # detect steps that exhausted their retries.
                if require_auto and is_parent(t) and t.get("status") == "EXPLORING":
                    self._block_failed_steps(eng, tid, t)
                    self._block_unstartable(eng, tid, t, available)
                for spec in self.specs.values():
                    while True:
                        if self._stop.is_set():
                            return started
                        if self._billing_backoff_until > time.monotonic():
                            return started
                        if not self._has_slot(spec, project_cwd):
                            break
                        with self._lock:
                            task_runs = {key[2] for key in self._running if key[:2] == (p.id, tid)}
                        if any(step is None for step in task_runs):
                            break
                        reserved_steps = ({step for step in task_runs if step is not None}
                                          | reserved_this_scan.get((p.id, tid), set()))
                        work = open_work(t, spec.name, max_attempts=spec.max_attempts,
                                         reviewer_enabled=reviewer_enabled, alive=self.alive, tasks=tasks,
                                         available_roles=set(self.specs), auto_only=require_auto,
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
                            self._running[run_key] = (spec.name, project_cwd)

                        # The scan snapshot selected the candidate; accept only if a fresh
                        # board replay still presents that exact item as due.
                        try:
                            current_tasks = eng.get_blackboard_state()["tasks"]
                            current_task = current_tasks.get(tid)
                            current_work = (open_work(
                                current_task, spec.name, max_attempts=spec.max_attempts,
                                reviewer_enabled=reviewer_enabled, alive=self.alive, tasks=current_tasks,
                                available_roles=set(self.specs), auto_only=require_auto,
                                manager_enabled=MANAGER in self.specs, reserved_steps=reserved_steps,
                            ) if current_task is not None else None)
                        except Exception as e:  # noqa: BLE001 - a bad board must not launch stale work
                            self._release_reservation(run_key)
                            log.warning("project %s task %s: assignment revalidation failed: %s", p.id, tid, e)
                            break
                        if current_work is None or not _same_work(work, current_work):
                            self._release_reservation(run_key)
                            log.info("project %s task %s: selected assignment became stale", p.id, tid)
                            break

                        work = current_work
                        step_id = (work.get("step") or {}).get("id")
                        step = work.get("step") or {}
                        plan_entry_id = work.get("plan_entry")
                        assignment = RunAssignment(
                            task=tid, cwd=project_cwd, work=deepcopy(work), plan_entry_id=plan_entry_id,
                            step_id=step_id, model=step.get("model"),
                        )
                        if step_id is not None:
                            status = plan_status(current_task)
                            stage_index = status["stage_index"]
                            plan = status["plan"]
                            stages = (plan or {}).get("stages") or []
                            stage_record = (stages[stage_index] if stage_index is not None
                                            and 0 <= stage_index < len(stages) else None)
                            stage = (stage_record or {}).get("steps") or []
                            if not stage_record or not any(s.get("id") == step_id for s in stage):
                                self._release_reservation(run_key)
                                log.warning("project %s task %s: selected step %s is outside the current stage",
                                            p.id, tid, step_id)
                                break
                            try:
                                eng.start_step(
                                    tid, step_id, plan_entry_id=plan_entry_id,
                                    stage_id=stage_record["id"], stage_index=stage_index,
                                    role=spec.name, model=assignment.model, author=spec.author,
                                )
                            except Exception as e:  # noqa: BLE001 - rejected assignments must not launch
                                self._release_reservation(run_key)
                                log.warning("project %s task %s: could not reserve step %s: %s",
                                            p.id, tid, step_id, e)
                                break
                        try:
                            self._spawn(p.id, spec, assignment, run_key)
                        except Exception:
                            self._release_reservation(run_key)
                            log.exception("%s %s:%s: could not launch assignment", spec.name, p.id, tid)
                            break
                        started.append((p.id, tid))
                        if max_assignments is not None and len(started) >= max_assignments:
                            return started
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

    def _release_reservation(self, key: RunKey) -> None:
        with self._lock:
            self._running.pop(key, None)
        self._wake.set()

    def _spawn(self, project: str, spec: RoleSpec, assignment: RunAssignment, key: RunKey) -> None:
        task = assignment.task

        def go() -> None:
            out: Dict[str, Any] = {"project": project, "task": task, "role": spec.name, "ran": False}
            try:
                out = self.runner(self.home, project, assignment, spec, live=self.live)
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
            except Exception as exc:  # noqa: BLE001
                log.exception("%s %s:%s: run failed", spec.name, project, task)
                out = {**out, "ok": False, "outcome": "error", "error": str(exc)}
            finally:
                with self._lock:
                    self._running.pop(key, None)
                    self._threads.discard(threading.current_thread())
                self._wake.set()  # a slot freed up: rescan everything
                self._release_scheduler_lock_if_idle()
            handler = self.handlers.get(spec.name)
            if handler is not None:
                try:
                    handler(out)
                except Exception:  # noqa: BLE001
                    log.exception("%s handler failed", spec.name)

        th = threading.Thread(target=go, name=f"blast-{spec.name}-{task}", daemon=True)
        with self._lock:
            self._threads.add(th)
        try:
            th.start()
        except BaseException:
            with self._lock:
                self._threads.discard(th)
                self._running.pop(key, None)
            self._wake.set()
            raise

    # -- lifecycle -----------------------------------------------------------------

    def run(self) -> None:
        """Watch until stop(). Blocking."""
        self._ensure_scheduler_lock()
        try:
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
        finally:
            self._release_scheduler_lock_if_idle()

    def start(self) -> "Dispatcher":
        self._ensure_scheduler_lock()
        if self._thread is not None and self._thread.is_alive():
            return self
        self._thread = threading.Thread(target=self.run, name="blast-dispatch", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            self._thread = None
            self._release_scheduler_lock()
            raise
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
        self._release_scheduler_lock_if_idle()
