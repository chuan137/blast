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

Limits: ``spec.max_running`` across all projects is enforced here; ``spec.max_per_cwd`` here
for our own runs and again atomically by ``BlastEngine.start_run`` against every runner's.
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
    DEFAULT_HARNESS_AUTHOR, current_stage_steps, is_parent, next_step, plan_status,
)
from ..projects import Project, list_projects
from ..runs import Alive, pid_alive
from .policy import MANAGER, REVIEWER, open_work
from .runner import LiveRuns, RoleSpec, _BILLING_PHRASES, log_run, run_round

log = logging.getLogger("blast.agents")

Key = Tuple[str, str]  # (project_id, task_id)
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
        self._running: Dict[Key, Tuple[str, str]] = {}  # (project, task) -> (role, cwd)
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
                # write a PLAN ask directly — no planner run needed.
                if self.auto_only and is_parent(t) and t.get("status") == "EXPLORING":
                    self._ask_if_unstartable(eng, tid, t, available)
                for spec in self.specs.values():
                    if self._stop.is_set():
                        return started
                    if self._billing_backoff_until > time.monotonic():
                        return started
                    if not self._has_slot(spec, cwd) or (p.id, tid) in self._running:
                        continue
                    if open_work(t, spec.name, max_attempts=spec.max_attempts,
                                 reviewer_enabled=reviewer_enabled, alive=self.alive, tasks=tasks,
                                 available_roles=set(self.specs),
                                 auto_only=self.auto_only, manager_enabled=MANAGER in self.specs) is None:
                        continue
                    self._spawn(p.id, tid, spec, cwd)
                    started.append((p.id, tid))
                    break  # one run per task
        return started

    def _ask_if_unstartable(self, eng: BlastEngine, tid: str, t: Dict[str, Any],
                             available: Set[str]) -> None:
        """Write a PLAN ask when every unstarted step in the current stage needs a role
        that has no running agent. Called once per scan per task — idempotent because the
        resulting 'ask' decision will make coordinator_due return None next scan."""
        from ..runs import active_runs
        ps = plan_status(t, {})
        if not ps["unstarted"] or ps["decision"] == "ask":
            return
        if active_runs(t.get("entries") or [], None, self.alive):
            return
        stage_steps = current_stage_steps(ps["plan"], ps["stage_index"]) if ps["plan"] and ps["stage_index"] is not None else []
        unstartable = [sid for sid in ps["unstarted"]
                       if next((s["role"] for s in stage_steps if s["id"] == sid), None) not in available]
        if not unstartable or len(unstartable) < len(ps["unstarted"]):
            return  # at least one step can be dispatched: wait
        missing_roles = sorted({
            s["role"] for s in stage_steps if s["id"] in unstartable
        })
        step_titles = {s["id"]: s.get("title", s["id"]) for s in stage_steps}
        lines = [f'- {sid} ({step_titles.get(sid, sid)})' for sid in unstartable]
        question = (
            f"The plan needs the following step(s) to run, but no agent for "
            f"{', '.join(missing_roles)} is running on this server:\n"
            + "\n".join(lines)
            + "\nPlease start the required agent(s), or do the work yourself and reply when done."
        )
        try:
            eng.record_plan(tid, "ask",
                            summary=f"Waiting for {', '.join(missing_roles)}: no agent running",
                            question=question, author=DEFAULT_HARNESS_AUTHOR)
            log.info("task %s: no agent for %s — wrote ask", tid, ", ".join(missing_roles))
        except Exception as e:  # noqa: BLE001
            log.warning("task %s: could not write ask for unstartable steps: %s", tid, e)

    def _has_slot(self, spec: RoleSpec, cwd: str) -> bool:
        with self._lock:
            mine = [c for r, c in self._running.values() if r == spec.name]
        return len(mine) < spec.max_running and mine.count(cwd) < spec.max_per_cwd

    def _spawn(self, project: str, task: str, spec: RoleSpec, cwd: str) -> None:
        key = (project, task)
        with self._lock:
            self._running[key] = (spec.name, cwd)

        def go() -> None:
            out: Dict[str, Any] = {"project": project, "task": task, "role": spec.name, "ran": False}
            try:
                out = self.runner(self.home, project, task, spec, cwd=cwd, live=self.live,
                                  reviewer_enabled=REVIEWER in self.specs, alive=self.alive,
                                  auto_only=self.auto_only, manager_enabled=MANAGER in self.specs)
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

    def running(self) -> Dict[Key, Tuple[str, str]]:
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
