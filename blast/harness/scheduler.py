"""Coordinate decision scans, capacity reservations, and agent lifecycle.

One OS lock owns scheduling per BLAST_HOME. Periodic scans recover board changes;
poke() and run completion wake the scan early. stop() terminates and reaps runs.

The server creates a Scheduler, subscribes role specs, and calls start(); CLI rounds
use run_once(). Flow: scan -> decision candidates -> reserve -> worker -> runner.
Candidates are snapshots, not a queue; the board is revalidated before execution.
"""
from __future__ import annotations

import contextlib
import logging
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple, Union

from ..agents import runner as agent_runner
from ..agents.runner import LiveRuns, RoleSpec, RunAssignment, log_run
from ..agents.runs import Alive, active_runs, pid_alive, reconcile_runs
from ..core import BlastEngine
from ..core.plans import DEFAULT_HARNESS_AUTHOR
from ..core.projects import list_projects
from .admit import Gate, budget_gate, run_gates, throttle_gate
from .calls import DEFERRED, DENIED, SKIPPED, AgentCall, Effect, run_entries
from .decision import (
    DEFAULT_AGENT_ROLES,
    BlockIntent,
    DecisionConfig,
    RunIntent,
    decide,
)
from .scheduling import (
    BILLING_BACKOFF_INITIAL,
    BILLING_BACKOFF_MAX,
    Lease,
    SchedulerAlreadyRunning,
    SchedulerLock,
    Slots,
    Throttle,
    fair_order,
)
log = logging.getLogger("blast.agents")

Key = Tuple[str, str]  # (project_id, task_id)
RunKey = Tuple[str, str, Optional[str]]  # (project_id, task_id, step_id); None for coordinator runs
Handler = Callable[[Dict[str, Any]], None]
AssignmentRunner = Callable[..., Dict[str, Any]]


def _intent_is_active(task_state: Dict[str, Any], intent: RunIntent | BlockIntent, *,
                      now: Optional[float] = None, alive: Alive = pid_alive) -> bool:
    entries = task_state.get("entries") or []
    if intent.step is not None:
        step = intent.step
        return bool(active_runs(entries, now, alive, step_id=step.step_id,
                                plan=step.plan))
    return bool(active_runs(entries, now, alive))


@dataclass(frozen=True)
class CandidateAssignment:
    """Ephemeral work derived from a board snapshot; only accepted work is recorded."""
    project: str
    task: str
    cwd: str
    spec: Optional[RoleSpec]
    intent: Union[RunIntent, BlockIntent]

    @property
    def key(self) -> RunKey:
        step = self.intent.step
        return self.project, self.task, step.step_id if step is not None else None

    @property
    def work(self) -> Dict[str, Any]:
        return self.intent.to_work()


@dataclass(frozen=True)
class Refusal:
    """Why a candidate did not start: ``outcome`` is deferred | denied | skipped | error."""
    outcome: str
    reason: str

    def effect(self, role: Optional[str]) -> Effect:
        if self.outcome == "error":
            return Effect(outcome="error", name=role, data={"error": self.reason, "reason": self.reason})
        return Effect.refusal(self.outcome, self.reason, name=role)


def _refused(refusal: Refusal, project: str, task: str, role: str) -> AgentCall:
    """A call that is already resolved to the effect of a request that did not start."""
    call = AgentCall((project, task, role))
    call.set_result(refusal.effect(role))
    return call


_REFUSAL_RANK = {DEFERRED: 0, DENIED: 1, "error": 2, SKIPPED: 3}


def _is_billing_error(out: Dict[str, Any]) -> bool:
    return out.get("billing_error") is True


class Scheduler:
    def __init__(self, home: Path, *, interval: float = 1.0,
                 alive: Alive = pid_alive,
                 runner: AssignmentRunner = agent_runner.run,
                 throttle: Optional[Throttle] = None,
                 decision_roles: Optional[Iterable[str]] = None,
                 budget_usd: Optional[float] = None) -> None:
        if not callable(alive):
            raise TypeError("alive must be callable and accept a process ID")
        if not callable(runner):
            raise TypeError("runner must be callable and execute a run assignment")
        self.home = Path(home).expanduser().resolve()
        self.interval = interval
        self.alive = alive
        self.live = LiveRuns()
        self.specs: Dict[str, RoleSpec] = {}
        self.handlers: Dict[str, Optional[Handler]] = {}
        self.slots = Slots()
        self.throttle = throttle or Throttle()
        self._decision_roles = frozenset(decision_roles) if decision_roles is not None else None
        # Spending cap for this scheduler's runs (None: no cap). Reaching it defers new runs;
        # raising it (set ``budget_usd``, then poke()) resumes them.
        self.budget_usd = budget_usd
        self._spent = 0.0
        # Tasks a flow drives: scan skips them (explicit submit() still runs them), so a flow
        # and the scan loop never both dispatch the same step.
        self._owned: Dict[Key, int] = {}
        self._gates: Tuple[Gate, ...] = (
            throttle_gate(self.throttle),
            budget_gate(lambda: self.budget_usd, lambda: self.spent_usd),
        )
        # All roles share one execution engine; RoleSpec supplies each role's command.
        self._runner = runner
        self._workers: Set[threading.Thread] = set()
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._scheduler_lock = SchedulerLock(self.home)
        self._leases: Dict[RunKey, Lease] = {}
        self._project_cursor: Optional[str] = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def spent_usd(self) -> float:
        """Cost of the runs this scheduler has finished."""
        with self._lock:
            return self._spent

    def subscribe(self, spec: RoleSpec, handler: Optional[Handler] = None) -> "Scheduler":
        """Schedule work for ``spec``; ``handler`` receives its assignment-run result."""
        self.specs[spec.name] = spec
        self.handlers[spec.name] = handler
        return self

    def poke(self) -> None:
        """Scan now (call after writing to a board yourself)."""
        self._wake.set()

    def _ensure_scheduler_lock(self) -> None:
        """Hold an OS lock for this scheduler's lifetime; the kernel releases it on crash."""
        self._scheduler_lock.acquire()

    def _release_scheduler_lock(self) -> None:
        self._scheduler_lock.release()

    def _release_scheduler_lock_if_idle(self) -> None:
        if not self._stop.is_set():
            return
        current = threading.current_thread()
        with self._lock:
            scheduler_active = self._thread is not None and self._thread.is_alive() and self._thread is not current
            workers_active = any(worker.is_alive() and worker is not current for worker in self._workers)
        if not workers_active and not scheduler_active:
            self._release_scheduler_lock()

    def run_once(self, project: str, task: str, spec: RoleSpec, *, cwd: Optional[str] = None) -> Dict[str, Any]:
        """Run one explicitly requested assignment through the scheduler decision."""
        self.subscribe(spec)
        if self._decision_roles is None:
            # Requesting one role must not mark other available roles as missing.
            self._decision_roles = DEFAULT_AGENT_ROLES | frozenset(self.specs)
        self._ensure_scheduler_lock()
        try:
            project_record = next((p for p in list_projects(self.home) if p.id == project), None)
            if project_record is None:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": f"unknown project {project!r}"}
            if cwd is None and not project_record.roots:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": f"project {project} has no root directory (blast project add-root)"}
            effect = self.submit(project, task, spec.name, cwd=cwd).result()
            if effect.refused or not effect.raw:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": "nothing to do", "outcome": effect.outcome, "reason": effect.reason}
            return dict(effect.raw)
        finally:
            self.stop()

    def submit(self, project: str, task: str, role: str, *, cwd: Optional[str] = None,
               model: Optional[str] = None, step: Optional[str] = None) -> AgentCall:
        """Start ``role`` on ``task`` if scheduler decision would, and return its call.

        The call resolves to an ``Effect`` when the run ends; a failed run is an Effect, not
        an exception. A request that cannot start is also an Effect, already resolved, with
        the outcome saying why and ``data["reason"]`` the detail:

        ``deferred``  not now: no capacity, billing backoff, budget spent. Asking again may work.
        ``denied``    a guard refuses this step as it stands (retries exhausted); the plan step is blocked.
        ``skipped``   nothing to run: no matching intent, a stale assignment, a missing task, stopping.
        ``error``     the candidate could not be applied.

        Explicit calls go through the same decision, reservation and revalidation as ``scan``.
        """
        if role not in self.specs:
            raise KeyError(f"no role {role!r} subscribed")
        self._ensure_scheduler_lock()
        with self._scan_lock:
            if self._stop.is_set():
                return _refused(Refusal(SKIPPED, "scheduler is stopping"), project, task, role)
            if not self.throttle.is_open():
                return _refused(Refusal(DEFERRED, "billing backoff"), project, task, role)

            def wanted(intent: Union[RunIntent, BlockIntent]) -> bool:
                if isinstance(intent, BlockIntent):
                    return intent.step.role == role and (step is None or intent.step.step_id == step)
                return (intent.role == role and (model is None or intent.model == model)
                        and (step is None or (intent.step is not None and intent.step.step_id == step)))

            # Blocks for any step are applied, as scan would; only the wanted ones explain the answer.
            candidates = [c for c in self._candidates(project_id=project, task_id=task, cwd_override=cwd,
                                                      include_owned=True)
                          if isinstance(c.intent, BlockIntent) or wanted(c.intent)]
            refusals: List[Tuple[CandidateAssignment, Refusal]] = []
            calls = self._dispatch(candidates, once=True, refusals=refusals)
            if calls:
                return calls[0]
            explained = [r for c, r in refusals if wanted(c.intent)]
            if not explained:
                return _refused(Refusal(SKIPPED, f"nothing for {role} to run on {task} (no due step, or already running)"),
                                project, task, role)
            return _refused(min(explained, key=lambda r: _REFUSAL_RANK.get(r.outcome, 9)), project, task, role)

    def launch(self, project: str, task: str, intent: RunIntent, *,
               cwd: Optional[str] = None) -> AgentCall:
        """Run exactly ``intent`` (from ``decision_for``): no step selection, but the same
        revalidation against the board, admission gates and capacity reservation as ``scan``.

        Like ``submit`` it always returns a call; a refusal is a resolved call whose Effect is
        ``deferred``, ``denied`` or ``skipped`` with ``data["reason"]``. An intent the board has
        since moved past (another run started it, a new plan, retries now exhausted) is
        ``skipped`` as a stale assignment: read the board again and decide again.
        """
        role = intent.role
        if role not in self.specs:
            raise KeyError(f"no role {role!r} subscribed")
        self._ensure_scheduler_lock()
        with self._scan_lock:
            if self._stop.is_set():
                return _refused(Refusal(SKIPPED, "scheduler is stopping"), project, task, role)
            if not self.throttle.is_open():
                return _refused(Refusal(DEFERRED, "billing backoff"), project, task, role)
            record = next((p for p in list_projects(self.home) if p.id == project), None)
            root = cwd if cwd is not None else next(iter(record.roots), None) if record else None
            if root is None:
                return _refused(Refusal(SKIPPED, f"project {project} unknown or has no root directory"),
                                project, task, role)
            board = BlastEngine(str(self.home), project=project)
            try:
                reconcile_runs(board, task, alive=self.alive)   # dead runs must not count as active
            except Exception as exc:  # noqa: BLE001
                log.warning("project %s task %s: cannot reconcile runs: %s", project, task, exc)
            candidate = CandidateAssignment(project=project, task=task,
                                            cwd=str(Path(root).expanduser().resolve()),
                                            spec=self.specs[role], intent=intent)
            launched = self._try_launch(candidate)
            return _refused(launched, project, task, role) if isinstance(launched, Refusal) else launched

    @contextlib.contextmanager
    def own(self, project: str, task: str):
        """While held, ``scan`` leaves ``task`` alone: a flow is driving it (see blast.flows)."""
        key = (project, task)
        with self._lock:
            self._owned[key] = self._owned.get(key, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._owned[key] -= 1
                if self._owned[key] <= 0:
                    del self._owned[key]
            self._wake.set()

    def is_owned(self, project: str, task: str) -> bool:
        with self._lock:
            return (project, task) in self._owned

    def decision_for(self, project: str, task: str):
        """The decision (next_steps + roles/retry gates) for one task, from the current board."""
        state = BlastEngine(str(self.home), project=project).get_blackboard_state()["tasks"].get(task)
        return self._decision(state, task) if state is not None else None

    def block(self, project: str, task: str, intent: BlockIntent) -> None:
        """Write the BLOCKED a denied step calls for, if the board still says so."""
        self._apply_block(project, task, intent)

    def scan(self, *, project_id: Optional[str] = None, task_id: Optional[str] = None,
             cwd_override: Optional[str] = None, once: bool = False) -> List[Key]:
        """Discover, reserve, revalidate and dispatch decision candidates."""
        self._ensure_scheduler_lock()
        with self._scan_lock:
            if not self.specs or self._stop.is_set() or not self.throttle.is_open():
                return []
            candidates = self._candidates(project_id=project_id, task_id=task_id,
                                          cwd_override=cwd_override)
            return [call.key[:2] for call in self._dispatch(candidates, once=once)]

    def _dispatch(self, candidates: List[CandidateAssignment], *, once: bool,
                  refusals: Optional[List[Tuple[CandidateAssignment, Refusal]]] = None) -> List[AgentCall]:
        calls: List[AgentCall] = []
        for candidate in fair_order(candidates, lambda item: item.project, self._project_cursor):
            if self._stop.is_set() or not self.throttle.is_open():
                break
            call = self._try_launch(candidate)
            if isinstance(call, Refusal):
                if refusals is not None:
                    refusals.append((candidate, call))
            elif call is not None:
                calls.append(call)
                self._project_cursor = candidate.project
                if once:
                    break
        return calls

    def _candidates(self, *, project_id: Optional[str], task_id: Optional[str],
                    cwd_override: Optional[str], include_owned: bool = False) -> List[CandidateAssignment]:
        candidates: List[CandidateAssignment] = []
        for project in list_projects(self.home):
            if (project_id is not None and project.id != project_id) or self._stop.is_set():
                continue
            root = cwd_override if cwd_override is not None else next(iter(project.roots), None)
            if root is None:
                continue
            cwd = str(Path(root).expanduser().resolve())
            try:
                board = BlastEngine(str(self.home), project=project.id)
                tasks = board.get_blackboard_state()["tasks"]
            except Exception as exc:  # noqa: BLE001 - one broken board must not stop the others
                log.warning("project %s: cannot read board: %s", project.id, exc)
                continue

            for task, state in tasks.items():
                if task_id is not None and task != task_id:
                    continue
                if not include_owned and self.is_owned(project.id, task):
                    continue
                try:
                    if reconcile_runs(board, task, alive=self.alive):
                        state = board.get_blackboard_state()["tasks"].get(task)
                        if state is None:
                            continue
                except Exception as exc:  # noqa: BLE001 - a broken task must not stop other projects
                    log.warning("project %s task %s: cannot reconcile runs: %s", project.id, task, exc)
                    continue
                decision = self._decision(state, task)
                for intent in (*decision.blocks, *decision.runs):
                    if self._is_active(state, intent):
                        continue
                    role = None if isinstance(intent, BlockIntent) else intent.role
                    spec = self.specs.get(role) if role is not None else None
                    if isinstance(intent, RunIntent) and spec is None:
                        continue
                    candidates.append(CandidateAssignment(
                        project=project.id, task=task, cwd=cwd, spec=spec,
                        intent=intent,
                    ))
        return candidates

    def _decision(self, state: Dict[str, Any], task: Optional[str] = None):
        roles = self._decision_roles if self._decision_roles is not None else frozenset(self.specs)
        return decide(
            state,
            DecisionConfig(roles=roles,
                         retry_limits={name: spec.max_attempts for name, spec in self.specs.items()}),
            task_id=task,
        )

    def _is_active(self, state: Dict[str, Any], intent: Union[RunIntent, BlockIntent]) -> bool:
        return _intent_is_active(state, intent, alive=self.alive)

    def _reserve(self, candidate: CandidateAssignment) -> bool:
        spec = candidate.spec
        if spec is None:
            return False
        lease = self.slots.try_acquire(candidate.key, spec.name, candidate.cwd,
                                       spec.max_running, spec.max_per_cwd)
        if lease is None:
            return False
        with self._lock:
            self._leases[candidate.key] = lease
        return True

    def _try_launch(self, candidate: CandidateAssignment) -> Union[AgentCall, Refusal]:
        """Apply a candidate; return the call if an agent execution was submitted, else why not."""
        try:
            intent = candidate.intent
            if isinstance(intent, BlockIntent):
                self._apply_block(candidate.project, candidate.task, intent)
                # A call is an agent submission, not a successful board write.
                return Refusal(DENIED, intent.reason)
            return self._launch_run(candidate, intent)
        except Exception as exc:
            log.warning("project %s task %s: could not apply candidate: %s",
                        candidate.project, candidate.task, exc)
            self._wake.set()
            return Refusal("error", f"{type(exc).__name__}: {exc}")

    def _apply_block(self, project_id: str, task_id: str, intent: BlockIntent) -> None:
        # block_step supplies the latest task state while holding the board lock.
        def validate_block(task_state: Dict[str, Any]) -> bool:
            current_decision = self._decision(task_state, task_id)
            if intent not in current_decision.blocks:
                return False
            return not self._is_active(task_state, intent)

        eng = BlastEngine(str(self.home), project=project_id)
        blocked_id = eng.block_step(
            task_id, intent.step.step_id, intent.reason,
            author=DEFAULT_HARNESS_AUTHOR, validate=validate_block,
        )
        if blocked_id is not None:
            log.info("task %s: wrote BLOCKED %s", task_id, blocked_id)
            self._wake.set()

    def _launch_run(self, candidate: CandidateAssignment, intent: RunIntent) -> Union[AgentCall, Refusal]:
        project_id, task_id, spec = candidate.project, candidate.task, candidate.spec
        if spec is None:
            raise RuntimeError("run intent has no subscribed role specification")
        if not self._reserve(candidate):
            return Refusal(DEFERRED, f"no capacity for {spec.name} (slots full, or this step is already running)")

        submitted = False
        try:
            # Check now to avoid a stale worker; runner repeats this under the board
            # lock when claiming the run, before it creates the child process.
            def validate_run(task_state: Dict[str, Any]) -> bool:
                current_decision = self._decision(task_state, task_id)
                if intent not in current_decision.runs:
                    return False
                return not self._is_active(task_state, intent)

            eng = BlastEngine(str(self.home), project=project_id)
            task_state = eng.get_blackboard_state()["tasks"].get(task_id)
            if task_state is None:
                return Refusal(SKIPPED, f"task {task_id} not found")
            if not validate_run(task_state):
                log.info("project %s task %s: selected assignment became stale", project_id, task_id)
                return Refusal(SKIPPED, "stale assignment")
            verdict = run_gates(self._gates, intent, task_state)
            if not verdict.allowed:
                log.info("project %s task %s: %s %s (%s)", project_id, task_id, spec.name,
                         verdict.kind, verdict.reason)
                return Refusal(DENIED if verdict.kind == "deny" else DEFERRED,
                               verdict.reason or verdict.kind)

            step = intent.step
            assignment = RunAssignment(task=task_id, cwd=candidate.cwd, work=intent.to_work(),
                                       plan_id=step.plan if step else None,
                                       step_id=step.step_id if step else None,
                                       model=intent.model)
            # Capacity is already reserved: start a dedicated worker, not a queued job.
            call = AgentCall(candidate.key, assignment)
            worker = threading.Thread(
                target=self._run_assignment,
                args=(project_id, spec, assignment, candidate.key, validate_run,
                      self.handlers.get(spec.name), call),
                name=f"blast-{spec.name}-{task_id}",
                daemon=True,
            )
            with self._lock:
                self._workers.add(worker)
            try:
                worker.start()
            except BaseException:
                with self._lock:
                    self._workers.discard(worker)
                raise
            submitted = True
            return call
        finally:
            # After submission the worker owns cleanup; otherwise release here.
            if not submitted:
                self._release_reservation(candidate.key)

    def _run_assignment(
        self, project_id: str, spec: RoleSpec, assignment: RunAssignment, key: RunKey,
        validate: Callable[[Dict[str, Any]], bool], handler: Optional[Handler],
        call: AgentCall,
    ) -> None:
        task_id = assignment.task
        out: Dict[str, Any] = {
            "project": project_id, "task": task_id, "role": spec.name, "ran": False,
        }
        try:
            out = self._runner(
                self.home, project_id, assignment, spec, live=self.live, validate=validate,
            )
            log_run(out)
            cost = out.get("cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                with self._lock:
                    self._spent += cost
            delay = self.throttle.observe(
                billing_error=out.get("billing_error") is True, outcome=out.get("outcome"),
            )
            if delay is not None:
                log.warning("billing error: pausing dispatch for %.0fs", delay,
                            extra={"role": spec.name, "topic": f"{project_id}:{task_id}"})
        except Exception as exc:  # noqa: BLE001
            log.exception("%s %s:%s: run failed", spec.name, project_id, task_id)
            out = {**out, "ok": False, "outcome": "error", "error": str(exc)}
        finally:
            # Keep the worker tracked through notification so shutdown waits for it.
            if handler is not None:
                try:
                    handler(out)
                except Exception:  # noqa: BLE001
                    log.exception("%s handler failed", spec.name)
            self._resolve(call, project_id, task_id, out)
            with self._lock:
                self._workers.discard(threading.current_thread())
            self._release_reservation(key)
            self._release_scheduler_lock_if_idle()

    def _resolve(self, call: AgentCall, project_id: str, task_id: str, out: Dict[str, Any]) -> None:
        """Resolve ``call`` with the run's Effect; reading the board must not leave it pending."""
        try:
            entries: Any = ()
            if out.get("started"):
                board = BlastEngine(str(self.home), project=project_id).get_blackboard_state(task_id)
                entries = run_entries(board["entries"], out["started"])
            effect = Effect.from_run(out, entries)
        except Exception:  # noqa: BLE001
            log.exception("%s %s:%s: could not read run effect", out.get("role"), project_id, task_id)
            effect = Effect.from_run(out)
        call.set_result(effect)

    def _release_reservation(self, key: RunKey) -> None:
        with self._lock:
            lease = self._leases.pop(key, None)
        if lease is not None:
            self.slots.release(lease)
        self._wake.set()

    def run(self) -> None:
        """Watch until stop(). Blocking."""
        self._ensure_scheduler_lock()
        try:
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    self.scan()
                except Exception:  # noqa: BLE001
                    log.exception("scan failed")
                self._wake.wait(self.interval)
        finally:
            self._release_scheduler_lock_if_idle()

    def start(self) -> "Scheduler":
        self._ensure_scheduler_lock()
        if self._thread is not None and self._thread.is_alive():
            return self
        self._thread = threading.Thread(target=self.run, name="blast-scheduler", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            self._thread = None
            self._release_scheduler_lock()
            raise
        return self

    def running(self) -> Dict[RunKey, Tuple[str, str]]:
        return self.slots.snapshot()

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
            threads = set(self._workers)
        deadline = time.monotonic() + timeout
        for th in threads:
            try:
                th.join(max(0.0, deadline - time.monotonic()))
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(max(0.0, deadline - time.monotonic()))
        self._release_scheduler_lock_if_idle()
