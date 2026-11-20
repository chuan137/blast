"""Reconcile auto tasks toward their work items: task handlers, admission, capacity and runs.

One OS lock owns scheduling per BLAST_HOME. Periodic scans recover board changes;
poke() and run completion wake the scan early. stop() terminates and reaps runs.

The server creates a Scheduler, subscribes role specs, and calls start(); CLI rounds use
run_once(). A scan is the reconciler of docs/design/work-items.md (Control loop), per open
auto task:

    running = running item keys on the board | item keys this scheduler reserved
    stop runs whose item is dropped
    if idle(task, running): apply(task, task_handler(task).on_idle(task, why_idle(task)))
    for item in ready(task, running): start_item(task, item, running)   # adds the key it reserves
    for question in comments_due(task, running): start_comment(task, question, running)

and per open task that is not auto (driven by hand), only its questions: finish its dead runs, then
start the comment turns due (``_tend_questions``). Its items are never started (an item a person
resolves on such a task is left ready) and its task handler is never called.

Nothing is queued in memory: ready items are a query over the board, and every run is
revalidated against the board under its lock when it is claimed. Besides item runs, an explicit
caller may run a role on a task with no item (``submit`` without ``item``; ``run_once`` on a task
driven by hand): an ad hoc run, keyed ``adhoc:<role>`` so it never collides with an item key.

A comment turn (docs/design/question-thread-plan.md) answers a person's comment (an ``open``
reply) on an item that waits for a person (asked, awaiting approval, or a legacy ``human`` item), in
that item's session: a run keyed by the item, in its role (a ``human`` item: its asker's; with no
subscribed spec, the directing role), through the same reservation and claim as an item run. It
resumes a session other runs of that role on the task may resume too, so it starts only while no
run of the role is live on the task, and no run of the role starts while it is (``_role_live``,
``_comment_live``).
"""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from ..agents import runner as agent_runner
from ..agents.runner import LiveRuns, RoleSpec, RunAssignment, log_run
from ..agents.prompting import item_work
from ..agents.runs import HOST, Alive, pid_alive, reconcile_runs, run_is_active, running_keys
from ..agents.traits import default_role_traits
from ..core import BlastEngine
from ..core.common import MSG
from ..core.items import (DEFAULT_HARNESS_AUTHOR, blocked_by_tasks, HUMAN_REPLY, HUMAN_ROLE, Item, RoleTraits, comment_responder,
                          comment_work, comments_due, idle, is_auto_task, is_comment_run, item_state, items_of,
                          ready, why_idle)
from ..core.projects import list_projects
from ..core.runs import pair_runs
from .admit import (
    DEFER,
    DENY,
    SKIP,
    ItemGate,
    comment_gates,
    item_budget_gate,
    item_gates,
    item_throttle_gate,
    role_traits,
    run_item_gates,
)
from .calls import DEFERRED, DENIED, SKIPPED, AgentCall, Effect, run_entries
from .handlers import Close, TaskHandler, Wait, task_handler
from .worktree import WorktreeError, task_cwd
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
RunKey = Tuple[str, str, Optional[str]]  # (project_id, task_id, item key); "adhoc:<role>" for an ad hoc run
Handler = Callable[[Dict[str, Any]], None]
AssignmentRunner = Callable[..., Dict[str, Any]]

ADHOC = "adhoc:"  # item keys never contain ':', so an ad hoc run key never collides with one
HANDLER_STEP = "task_handler"  # HARNESS_STEP name of a task handler error
WORKTREE_STEP = "worktree"     # HARNESS_STEP name of a task worktree that could not be made
DROPPED = "dropped"  # AGENT_FINISHED outcome of a run whose item was dropped while it ran


def adhoc_key(role: str) -> str:
    return f"{ADHOC}{role}"


def is_item_key(key: Any) -> bool:
    return isinstance(key, str) and ":" not in key


class HandlerError(ValueError):
    """A task handler result that breaks the rules of docs/design/work-items.md (Task handler)."""


def check_batch(result: Any) -> Union[List[Item], Close]:
    """The handler result as ``apply`` writes it, or HandlerError: ``Close``, or a non-empty batch
    of items in which ``after`` names only items of the same batch and at least one item is a
    root (no ``after``)."""
    if isinstance(result, Close):
        return result
    if isinstance(result, (str, bytes, Mapping)) or not isinstance(result, Iterable):
        raise HandlerError(f"a task handler returns items or Close, not {type(result).__name__}")
    items = list(result)
    if not items:
        raise HandlerError("a task handler returned no items: it must add items or close the task")
    bad = [it for it in items if not isinstance(it, Item)]
    if bad:
        raise HandlerError(f"a task handler returns Item values, got {bad[0]!r}")
    keys = {it.key for it in items}
    for it in items:
        outside = [a for a in it.after if a not in keys]
        if outside:
            raise HandlerError(f"item {it.key!r} waits for {', '.join(outside)}, which are not in the batch")
    if not any(not it.after for it in items):
        raise HandlerError("the batch has no root: at least one item must wait for nothing")
    return items


def _last_message(entries: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return next((r for r in reversed(entries) if r.get("kind") == MSG), None)


def turn_work(task: Mapping[str, Any]) -> Dict[str, Any]:
    """What an ad hoc run is given: one turn on the task, about its latest message."""
    return {"kind": "turn", "entry": _last_message(task.get("entries") or [])}


def _kill_group_of(pid: Any) -> None:
    """SIGKILL the process group led by ``pid`` (runs are started in a new session), never our own."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return
    try:
        if os.getpgid(pid) != pid or pid == os.getpgrp():
            return
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


@dataclass(frozen=True, eq=False)
class Candidate:
    """A ready item found by a scan. ``running`` is shared by every candidate of the task, so a
    reservation made for one is seen by the gates of the next."""
    project: str
    task: str
    cwd: str
    item: Item
    state: Dict[str, Any] = field(repr=False)
    running: Set[str] = field(repr=False)
    comment: bool = False  # a comment turn on ``item``, a question (``comments_due``)


@dataclass(frozen=True)
class Refusal:
    """Why a run did not start: ``outcome`` is deferred | denied | skipped | error."""
    outcome: str
    reason: str

    def effect(self, role: Optional[str], item: Optional[str] = None) -> Effect:
        if self.outcome == "error":
            return Effect(outcome="error", name=role, data={"error": self.reason, "reason": self.reason},
                          item=item)
        return Effect.refusal(self.outcome, self.reason, name=role, item=item)


def _refused(refusal: Refusal, project: str, task: str, role: str, item: Optional[str] = None) -> AgentCall:
    """A call that is already resolved to the effect of a request that did not start."""
    call = AgentCall((project, task, item if item is not None else adhoc_key(role)))
    call.set_result(refusal.effect(role, item))
    return call


def _is_billing_error(out: Dict[str, Any]) -> bool:
    return out.get("billing_error") is True


class Scheduler:
    def __init__(self, home: Path, *, interval: float = 1.0,
                 alive: Alive = pid_alive,
                 runner: AssignmentRunner = agent_runner.run,
                 throttle: Optional[Throttle] = None,
                 agent_roles: Optional[Iterable[str]] = None,
                 budget_usd: Optional[float] = None,
                 handlers: Optional[Mapping[str, TaskHandler]] = None) -> None:
        """``agent_roles``: the roles that count as having an agent for the roles gate (default:
        the subscribed ones). ``handlers``: task kind -> TaskHandler (default: the registry
        ``blast.harness.handlers.TASK_HANDLERS``, read at each call)."""
        if not callable(alive):
            raise TypeError("alive must be callable and accept a process ID")
        if not callable(runner):
            raise TypeError("runner must be callable and execute a run assignment")
        self.home = Path(home).expanduser().resolve()
        self.interval = interval
        self.on_scan: Optional[Callable[[], None]] = None  # called after every scan (the server's heartbeat)
        self.alive = alive
        self.live = LiveRuns()
        self.specs: Dict[str, RoleSpec] = {}
        self.handlers: Dict[str, Optional[Handler]] = {}
        self.task_handlers = handlers
        self.slots = Slots()
        self.throttle = throttle or Throttle()
        self._agent_roles = frozenset(agent_roles) if agent_roles is not None else None
        # Spending cap for this scheduler's runs (None: no cap). Reaching it defers new runs;
        # raising it (set ``budget_usd``, then poke()) resumes them.
        self.budget_usd = budget_usd
        self._spent = 0.0
        # Tasks a flow drives: scan skips them (explicit submit() still runs them), so a flow
        # and the scan loop never both dispatch work on the same task.
        self._owned: Dict[Key, int] = {}
        # (project, task) -> the id of the task's last record when its handler returned Wait:
        # the scan leaves the task alone until a newer record lands.
        self._waiting: Dict[Tuple[str, str], Optional[str]] = {}
        # (project, task, item) -> the reason it was last deferred: a deferral is logged only
        # when its reason changes, not on every scan while the same gate holds it back.
        self._deferred: Dict[RunKey, str] = {}
        # Deferring gates that read process state; appended after the item gates.
        self._limit_gates: Tuple[ItemGate, ...] = (
            item_throttle_gate(self.throttle),
            item_budget_gate(lambda: self.budget_usd, lambda: self.spent_usd),
        )
        # All roles share one execution engine; RoleSpec supplies each role's command.
        self._runner = runner
        self._workers: Set[threading.Thread] = set()
        # ``_lock`` guards _leases, _workers, _spent and _owned. ``_leases`` is also the set of
        # runs this scheduler has reserved or launched and not yet released: a key is added when
        # its Slots lease is taken (before the worker starts) and removed after the run's
        # AGENT_FINISHED, so it covers the gap before AGENT_STARTED is on the board.
        self._lock = threading.Lock()
        # Serialises scans and explicit starts, so reservations are made one at a time.
        self._scan_lock = threading.Lock()
        self._scheduler_lock = SchedulerLock(self.home)
        self._leases: Dict[RunKey, Lease] = {}
        self._comments: Set[RunKey] = set()  # the reserved runs that are comment turns (guarded by _lock)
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

    # -- roles and gates ----------------------------------------------------------------------

    def roles(self) -> Dict[str, RoleTraits]:
        """Every role ``add`` accepts and the gates know: the built-in roles
        (``default_role_traits``, which the agents' ``blast bb report`` also uses), overridden by
        the subscribed specs (``writes``, ``directs``)."""
        out = default_role_traits()
        out.update(role_traits(self.specs))
        return out

    def _item_gates(self) -> Sequence[ItemGate]:
        """The deterministic gates (deps, roles, retry, writer, session), re-run under the board lock."""
        agents = self._agent_roles if self._agent_roles is not None else frozenset(self.specs)
        limits = {name: spec.max_attempts for name, spec in self.specs.items()}
        return item_gates(self.roles(), agents, limits, default_role=self._director_role())

    def _director_role(self) -> Optional[str]:
        """The subscribed role that directs (``RoleSpec.directs``; the first by name if several): it
        answers a question no item asked, such as one a person added. None when no such role is
        subscribed: those questions are then never due."""
        return next((name for name in sorted(self.specs) if self.specs[name].directs), None)

    def _gates(self) -> Tuple[ItemGate, ...]:
        return (*self._item_gates(), *self._limit_gates)

    def _reserved(self, project: str, task: str, *, but: Optional[str] = None) -> Set[str]:
        """Item keys of ``task`` this scheduler has reserved or launched, minus ``but``."""
        with self._lock:
            return {key[2] for key in self._leases
                    if key[:2] == (project, task) and is_item_key(key[2]) and key[2] != but}

    def _running(self, project: str, task: str, entries: Sequence[Dict[str, Any]], *,
                 but: Optional[str] = None) -> Set[str]:
        """Running item keys: active runs on the board, plus this scheduler's reservations
        (excluding ``but``, a run validating its own claim)."""
        return running_keys(entries, alive=self.alive) | self._reserved(project, task, but=but)

    # -- explicit runs --------------------------------------------------------------------------

    def run_once(self, project: str, task: str, spec: RoleSpec, *, cwd: Optional[str] = None,
                 item: Optional[str] = None) -> Dict[str, Any]:
        """Run ``spec`` once on ``task`` and return the runner's result.

        ``item`` names the work item to run. Without it, on an auto task the first ready item of
        the role runs ("nothing to do" when there is none); on a task driven by hand the role
        takes one ad hoc turn."""
        self.subscribe(spec)
        self._ensure_scheduler_lock()
        try:
            project_record = next((p for p in list_projects(self.home) if p.id == project), None)
            if project_record is None:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": f"unknown project {project!r}"}
            if cwd is None and not project_record.roots:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": f"project {project} has no root directory (blast project add-root)"}
            if item is None:
                state = BlastEngine(str(self.home), project=project).get_blackboard_state()["tasks"].get(task)
                if state is not None and is_auto_task(state):
                    running = self._running(project, task, state["entries"])
                    item = next((it.key for it in ready(state, running) if it.role == spec.name), None)
                    if item is None:
                        return {"project": project, "task": task, "role": spec.name, "ran": False,
                                "skipped": "nothing to do", "outcome": SKIPPED,
                                "reason": f"no ready {spec.name} item on {task}"}
            effect = self.submit(project, task, spec.name, cwd=cwd, item=item).result()
            if effect.refused or not effect.raw:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": "nothing to do", "outcome": effect.outcome, "reason": effect.reason}
            return dict(effect.raw)
        finally:
            self.stop()

    def submit(self, project: str, task: str, role: str, *, item: Optional[str] = None,
               cwd: Optional[str] = None, model: Optional[str] = None) -> AgentCall:
        """Start work item ``item`` of ``task`` (its role must be ``role``), or without ``item``
        an ad hoc run of ``role`` on the task (``model``: its model; an item runs on its own).

        The call resolves to an ``Effect`` when the run ends; a failed run is an Effect, not
        an exception. A request that cannot start is also an Effect, already resolved, with
        the outcome saying why and ``data["reason"]`` the detail:

        ``deferred``  not now: no capacity, another writer running, billing backoff, budget spent.
        ``denied``    a gate refuses the item as it stands (no agent, retries exhausted); it is blocked.
        ``skipped``   nothing to run: the item is not ready (running, done, waiting ...), a missing
                      task or item, a stale assignment, stopping.
        ``error``     the request could not be applied.

        Item runs go through the same gates, reservation and revalidation as ``scan``.
        """
        if role not in self.specs:
            raise KeyError(f"no role {role!r} subscribed")
        self._ensure_scheduler_lock()
        with self._scan_lock:
            if self._stop.is_set():
                return _refused(Refusal(SKIPPED, "scheduler is stopping"), project, task, role, item)
            if not self.throttle.is_open():
                return _refused(Refusal(DEFERRED, "billing backoff"), project, task, role, item)
            record = next((p for p in list_projects(self.home) if p.id == project), None)
            root = cwd if cwd is not None else next(iter(record.roots), None) if record else None
            if root is None:
                return _refused(Refusal(SKIPPED, f"project {project} unknown or has no root directory"),
                                project, task, role, item)
            if cwd is None:
                state = BlastEngine(str(self.home), project=project).get_blackboard_state()["tasks"].get(task) or {}
                cwd = self._task_cwd(project, task, state, root)
                if cwd is None:
                    return _refused(Refusal("error", f"task {task}: its worktree could not be made"),
                                    project, task, role, item)
            cwd = str(Path(cwd).expanduser().resolve())
            try:
                if item is not None:
                    started = self._submit_item(project, task, role, item, cwd)
                else:
                    started = self._start_adhoc(project, task, self.specs[role], cwd, model)
            except Exception as exc:  # noqa: BLE001 - a refusal, not a crash of the caller
                log.warning("project %s task %s: could not start %s: %s", project, task, role, exc)
                started = Refusal("error", f"{type(exc).__name__}: {exc}")
            return _refused(started, project, task, role, item) if isinstance(started, Refusal) else started

    def start_item(self, project: str, task: Dict[str, Any], item: Item, running: Set[str], *,
                   cwd: Optional[str] = None) -> AgentCall:
        """Start ``item`` of ``task`` (a task state from the board): gates, reservation, launch.
        ``running`` is the set of running item keys; the item's key is added to it when its
        slot is reserved. A refusal is a resolved call (see ``submit``)."""
        self._ensure_scheduler_lock()
        role, task_id = item.role, task["task"]
        with self._scan_lock:
            if self._stop.is_set():
                return _refused(Refusal(SKIPPED, "scheduler is stopping"), project, task_id, role, item.key)
            if cwd is None:
                record = next((p for p in list_projects(self.home) if p.id == project), None)
                root = next(iter(record.roots), None) if record else None
                if root is None:
                    return _refused(Refusal(SKIPPED, f"project {project} unknown or has no root directory"),
                                    project, task_id, role, item.key)
                cwd = self._task_cwd(project, task_id, task, root)
                if cwd is None:
                    return _refused(Refusal("error", f"task {task_id}: its worktree could not be made"),
                                    project, task_id, role, item.key)
            started = self._try_start(project, task, item, running, str(Path(cwd).expanduser().resolve()))
            return _refused(started, project, task_id, role, item.key) if isinstance(started, Refusal) else started

    def apply(self, project: str, task: str, result: Any) -> bool:
        """Write a task handler's result: items go to ``add_items`` (as the task handler), a
        ``Close`` resolves the task. A result that breaks the batch rules, or that the board
        rejects, or that adds nothing new (the task would stay idle), writes one HARNESS_STEP
        error instead, and the scan skips the task until a newer record lands. True when the
        result was written."""
        eng = BlastEngine(str(self.home), project=project)
        try:
            if isinstance(result, Wait):
                log.info("project %s task %s: task handler waits: %s", project, task, result.reason)
                return False
            checked = check_batch(result)
            if isinstance(checked, Close):
                eng.resolve_task(task, checked.summary, status=checked.status, learnings=checked.learnings,
                                 author=DEFAULT_HARNESS_AUTHOR)
                log.info("project %s task %s: task handler closed it %s", project, task, checked.status)
                return True
            written = eng.add_items(task, checked, roles=self.roles(), author=DEFAULT_HARNESS_AUTHOR,
                                    from_handler=True)
            if not written:
                raise HandlerError("the result adds nothing new, so the task would stay idle")
            log.info("project %s task %s: task handler added %s", project, task, ", ".join(written))
            return True
        except Exception as exc:  # noqa: BLE001 - recorded on the board, the scan goes on
            self._handler_error(eng, task, f"{type(exc).__name__}: {exc}")
            return False

    def _handler_error(self, eng: BlastEngine, task: str, detail: str) -> None:
        log.warning("task %s: task handler error: %s", task, detail)
        try:
            eng.record_harness_step(task, HANDLER_STEP, "error", author=DEFAULT_HARNESS_AUTHOR, detail=detail)
        except Exception:  # noqa: BLE001
            log.exception("task %s: could not record the task handler error", task)

    def _task_cwd(self, project: str, task: str, state: Mapping[str, Any], root: str) -> Optional[str]:
        """Where the task's items run (``worktree.task_cwd``), or None when its worktree cannot be
        made: one HARNESS_STEP error is recorded, and the scan skips the task until a newer record."""
        try:
            return task_cwd(root, task, state)
        except (WorktreeError, OSError) as exc:
            entries = state.get("entries") or []
            last = entries[-1] if entries else {}
            if not (last.get("action") == "HARNESS_STEP" and last.get("name") == WORKTREE_STEP):
                log.warning("project %s task %s: %s", project, task, exc)
                try:
                    BlastEngine(str(self.home), project=project).record_harness_step(
                        task, WORKTREE_STEP, "error", author=DEFAULT_HARNESS_AUTHOR, detail=str(exc))
                except Exception:  # noqa: BLE001
                    log.exception("task %s: could not record the worktree error", task)
            return None

    @staticmethod
    def _handler_failed(state: Mapping[str, Any]) -> bool:
        """The task's latest record is a task handler error: skip it until something newer lands."""
        entries = state.get("entries") or []
        last = entries[-1] if entries else {}
        return (last.get("action") == "HARNESS_STEP" and last.get("name") == HANDLER_STEP
                and last.get("outcome") == "error")

    def _on_idle(self, project: str, task: str, state: Dict[str, Any]) -> None:
        """Call the task's handler and apply its result; a missing or raising handler is a
        handler error."""
        try:
            handler = task_handler(state, self.task_handlers)
        except KeyError:
            self._handler_error(BlastEngine(str(self.home), project=project), task,
                                f"no task handler for kind {state.get('kind')!r}")
            return
        try:
            result = handler.on_idle(state, why_idle(state))
        except Exception as exc:  # noqa: BLE001
            self._handler_error(BlastEngine(str(self.home), project=project), task,
                                f"{type(exc).__name__}: {exc}")
            return
        if isinstance(result, Wait):
            entries = state.get("entries") or []
            self._waiting[(project, task)] = entries[-1].get("id") if entries else None
        self.apply(project, task, result)

    def _is_waiting(self, project: str, task: str, state: Mapping[str, Any]) -> bool:
        """The handler returned Wait and no record landed on the task since."""
        key = (project, task)
        if key not in self._waiting:
            return False
        entries = state.get("entries") or []
        last = entries[-1].get("id") if entries else None
        if last == self._waiting[key]:
            return True
        del self._waiting[key]
        return False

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

    # -- the scan -------------------------------------------------------------------------------

    def scan(self, *, project_id: Optional[str] = None, task_id: Optional[str] = None,
             cwd_override: Optional[str] = None, once: bool = False) -> List[Key]:
        """Reconcile every open auto task (stop dropped runs, call idle tasks' handlers) and start
        their ready items. Returns (project, task) per run started."""
        self._ensure_scheduler_lock()
        with self._scan_lock:
            if not self.specs or self._stop.is_set():
                return []
            candidates = self._reconcile(project_id=project_id, task_id=task_id, cwd_override=cwd_override)
            return [call.key[:2] for call in self._dispatch(candidates, once=once)]

    def _dispatch(self, candidates: List[Candidate], *, once: bool) -> List[AgentCall]:
        calls: List[AgentCall] = []
        for candidate in fair_order(candidates, lambda c: c.project, self._project_cursor):
            if self._stop.is_set() or not self.throttle.is_open():
                break
            call = self._try_start(candidate.project, candidate.state, candidate.item, candidate.running,
                                   candidate.cwd, comment=candidate.comment)
            if isinstance(call, AgentCall):
                calls.append(call)
                self._project_cursor = candidate.project
                if once:
                    break
        return calls

    def _reconcile(self, *, project_id: Optional[str], task_id: Optional[str],
                   cwd_override: Optional[str]) -> List[Candidate]:
        candidates: List[Candidate] = []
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
                if self.is_owned(project.id, task):
                    continue
                if is_auto_task(state) and state.get("status") == "EXPLORING" and blocked_by_tasks(task, tasks):
                    continue  # a task that blocks this one is not resolved yet: nothing of it starts
                try:
                    if is_auto_task(state):
                        tended = self._tend(project.id, board, task, state)
                        manual = False
                    else:
                        tended = self._tend_questions(project.id, board, task, state)
                        manual = True
                except Exception as exc:  # noqa: BLE001 - a broken task must not stop other projects
                    log.warning("project %s task %s: cannot reconcile: %s", project.id, task, exc)
                    continue
                if tended is None:
                    continue
                state, running = tended
                items = [] if manual else ready(state, running)   # a task not run by the planner: questions only
                questions = comments_due(state, running, self._director_role())
                if not items and not questions:
                    continue
                where = self._task_cwd(project.id, task, state, cwd) if state.get("worktree") else cwd
                if where is None:
                    continue
                candidates.extend(Candidate(project.id, task, where, item, state, running) for item in items)
                candidates.extend(Candidate(project.id, task, where, q, state, running, comment=True)
                                  for q in questions)
        return candidates

    def _tend(self, project: str, board: BlastEngine, task: str,
              state: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Set[str]]]:
        """One task's reconcile step; returns its fresh state and running set, or None when it is
        not an open auto task."""
        def reload() -> Optional[Dict[str, Any]]:
            return board.get_blackboard_state()["tasks"].get(task)

        if reconcile_runs(board, task, alive=self.alive):
            state = reload()
        if state is None or not is_auto_task(state) or state["status"] != "EXPLORING":
            return None
        if self._stop_dropped(project, board, task, state):
            state = reload()
            if state is None:
                return None
        running = self._running(project, task, state["entries"])
        if idle(state, running) and not self._handler_failed(state) and not self._is_waiting(project, task, state):
            self._on_idle(project, task, state)
            state = reload()
            if state is None or state["status"] != "EXPLORING":
                return None
            running = self._running(project, task, state["entries"])
        return state, running

    def _tend_questions(self, project: str, board: BlastEngine, task: str,
                        state: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Set[str]]]:
        """The reconcile step of an open task that is not auto (driven by hand): only what its
        threads need. Nothing else of the task is run, and its task handler is never called. Only
        a task with a person's comment (an ``open`` reply, or any reply on a ``human`` item) is touched: its dead runs are finished (a crashed
        comment turn gets its AGENT_FINISHED) and runs of dropped items stopped. Returns its fresh
        state and running set, or None when there is nothing to do."""
        entries = state.get("entries") or ()
        humans = {k for k, it in items_of(entries).items() if it.role == HUMAN_ROLE}
        if state.get("status") != "EXPLORING" or not any(
                r.get("action") == HUMAN_REPLY and (r.get("open") or r.get("item") in humans) for r in entries):
            return None

        def reload() -> Optional[Dict[str, Any]]:
            return board.get_blackboard_state()["tasks"].get(task)

        if reconcile_runs(board, task, alive=self.alive):
            state = reload()
        if state is None or is_auto_task(state) or state["status"] != "EXPLORING":
            return None
        if self._stop_dropped(project, board, task, state):
            state = reload()
            if state is None:
                return None
        return state, self._running(project, task, state["entries"])

    def _stop_dropped(self, project: str, board: BlastEngine, task: str, state: Dict[str, Any]) -> int:
        """Stop every unfinished run whose item is dropped: kill its process group and finish the
        run ``dropped``. A run this scheduler started is killed through ``live`` and its runner
        records the finish; any other is finished here. Returns how many runs were stopped."""
        entries = state["entries"]
        items = items_of(entries)
        stopped = 0
        for run in pair_runs(entries):
            started = run["started"]
            key = started.get("item")
            if run["finished"] is not None or key not in items or item_state(state, key) != "dropped":
                continue
            stopped += 1
            log.info("project %s task %s: item %s was dropped; stopping run %s",
                     project, task, key, started.get("id"))
            if self.live.stop((project, task, started.get("id")), DROPPED):
                continue
            if run_is_active(run, alive=self.alive) and started.get("host", HOST) == HOST:
                _kill_group_of(started.get("pid"))
            board.finish_run(task, started["id"], DROPPED,
                             data={"subtype": DROPPED, "result": f"Stopped: item {key} was dropped."})
        return stopped

    # -- starting runs --------------------------------------------------------------------------

    def _submit_item(self, project: str, task: str, role: str, key: str, cwd: str) -> Union[AgentCall, Refusal]:
        board = BlastEngine(str(self.home), project=project)
        state = board.get_blackboard_state()["tasks"].get(task)
        if state is None:
            return Refusal(SKIPPED, f"task {task} not found")
        try:
            if reconcile_runs(board, task, alive=self.alive):   # dead runs must not count as running
                state = board.get_blackboard_state()["tasks"][task]
        except Exception as exc:  # noqa: BLE001
            log.warning("project %s task %s: cannot reconcile runs: %s", project, task, exc)
        item = items_of(state["entries"]).get(key)
        if item is None:
            return Refusal(SKIPPED, f"task {task} has no item {key!r}")
        if item.role != role:
            return Refusal(SKIPPED, f"item {key} is for {item.role}, not {role}")
        return self._try_start(project, state, item, self._running(project, task, state["entries"]), cwd)

    def _try_start(self, project: str, state: Dict[str, Any], item: Item, running: Set[str],
                   cwd: str, *, comment: bool = False) -> Union[AgentCall, Refusal]:
        """Start an item (``comment``: a comment turn on question ``item``); return the call if an
        agent run was submitted, else why not."""
        try:
            if comment:
                return self._start_comment(project, state, item, running, cwd)
            return self._start_item(project, state, item, running, cwd)
        except Exception as exc:
            log.warning("project %s task %s: could not start item %s: %s",
                        project, state.get("task"), item.key, exc)
            self._wake.set()
            return Refusal("error", f"{type(exc).__name__}: {exc}")

    def _defer(self, project: str, task: str, key: str, reason: str) -> Refusal:
        """A deferral, logged only when its reason changed since the key was last deferred."""
        if self._deferred.get((project, task, key)) != reason:
            self._deferred[(project, task, key)] = reason
            log.info("project %s task %s: item %s deferred (%s)", project, task, key, reason)
        return Refusal(DEFERRED, reason)

    def _start_item(self, project: str, state: Dict[str, Any], item: Item, running: Set[str],
                    cwd: str) -> Union[AgentCall, Refusal]:
        task = state["task"]
        verdict = run_item_gates(self._gates(), item, state, frozenset(running))
        if verdict.kind == SKIP:
            return Refusal(SKIPPED, f"item {item.key}: {verdict.reason or 'not ready'}")
        if verdict.kind == DEFER:
            return self._defer(project, task, item.key, verdict.reason or "deferred")
        self._deferred.pop((project, task, item.key), None)
        if verdict.kind == DENY:
            self._block(project, task, item, verdict.reason or "denied")
            return Refusal(DENIED, verdict.reason or "denied")
        spec = self.specs.get(item.role)
        if spec is None:
            return Refusal(SKIPPED, f"no subscribed agent runs {item.role}")
        live = self._comment_live(project, task, spec.name, state["entries"], but=item.key)
        if live is not None:
            return self._defer(project, task, item.key, f"{spec.name} comment turn on {live} is running")
        key: RunKey = (project, task, item.key)
        if not self._reserve(key, spec, cwd):
            return Refusal(DEFERRED, f"no capacity for {spec.name} (slots full, or this item is already running)")
        running.add(item.key)
        submitted = False
        try:
            # The runner calls this under the board lock when it claims the run, before it
            # creates the child process: the item must still be ready, and pass the
            # deterministic gates, given what runs then (excluding its own reservation).
            def validate_run(t: Dict[str, Any]) -> bool:
                if t.get("status") != "EXPLORING" or items_of(t["entries"]).get(item.key) != item:
                    return False
                others = self._running(project, task, t["entries"], but=item.key)
                return (run_item_gates(self._item_gates(), item, t, frozenset(others)).allowed
                        and self._comment_live(project, task, spec.name, t["entries"], but=item.key) is None)

            assignment = RunAssignment(task=task, cwd=cwd, work=item_work(item, state), item=item.key,
                                       model=item.model or (state.get("models") or {}).get(item.role))
            call = self._launch(project, spec, assignment, key, validate_run)
            submitted = True
            return call
        finally:
            # After submission the worker owns cleanup; otherwise release here.
            if not submitted:
                running.discard(item.key)
                self._release_reservation(key)

    # Single flight per session: a comment turn resumes a session that other runs of its role on the
    # task may resume too (the planner's is shared by the task's planner items, and a root's is the
    # item's own), and two processes must never resume one session at once. So a comment turn starts
    # only while no run of its role is live on the task, and no run of that role starts on the task
    # while a comment turn is live.

    def _comment_live(self, project: str, task: str, role: str, entries: Sequence[Dict[str, Any]], *,
                      but: Optional[str] = None) -> Optional[str]:
        """The key of a comment turn of ``role`` live on the task (reserved here, or an active run on
        the board), other than one on ``but``; None when there is none."""
        with self._lock:
            for key in self._comments:
                lease = self._leases.get(key)
                if key[:2] == (project, task) and key[2] != but and lease is not None and lease.role == role:
                    return key[2]
        for run in pair_runs(entries):
            s = run["started"]
            if (s.get("role") == role and is_comment_run(s) and s.get("item") != but
                    and run_is_active(run, alive=self.alive)):
                return s.get("item")
        return None

    def _role_live(self, project: str, task: str, role: str, entries: Sequence[Dict[str, Any]], *,
                   but: Optional[str] = None) -> Optional[str]:
        """What of ``role`` is live on the task (a reservation here, or an active run on the board),
        other than on key ``but``: its item key, ``adhoc:<role>`` for a run with no item; None."""
        with self._lock:
            for key, lease in self._leases.items():
                if key[:2] == (project, task) and key[2] != but and lease.role == role:
                    return key[2] or adhoc_key(role)
        for run in pair_runs(entries):
            s = run["started"]
            if s.get("role") == role and s.get("item") != but and run_is_active(run, alive=self.alive):
                return s.get("item") or adhoc_key(role)
        return None

    def _comment_spec(self, entries: Sequence[Dict[str, Any]], key: str) -> Optional[RoleSpec]:
        """The spec that answers comments on item ``key``: its role's (a ``human`` item: its asker's),
        else the directing role's (``_director_role``)."""
        director = self._director_role()
        role = comment_responder(entries, key, director)
        spec = self.specs.get(role) if role else None
        return spec if spec is not None else self.specs.get(director) if director else None

    def _start_comment(self, project: str, state: Dict[str, Any], root: Item, running: Set[str],
                       cwd: str) -> Union[AgentCall, Refusal]:
        """A comment turn on ``root``, an item that waits for a person: its comment gates (due, task,
        session, then throttle and budget), single flight per session (``_role_live``), a reservation
        keyed by the item in the answering role, and a claim that re-runs the deterministic checks
        under the board lock. Never denied: a comment turn that cannot run waits for a later scan."""
        task, entries = state["task"], state["entries"]
        spec = self._comment_spec(entries, root.key)
        if spec is None:
            return Refusal(SKIPPED, f"item {root.key}: no subscribed agent answers its comments")
        gates = comment_gates(self._director_role())
        verdict = run_item_gates((*gates, *self._limit_gates), root, state, frozenset(running))
        if verdict.kind == SKIP:
            return Refusal(SKIPPED, f"item {root.key}: {verdict.reason or 'no comment turn due'}")
        if verdict.kind != "allow":
            return self._defer(project, task, root.key, verdict.reason or "deferred")
        live = self._role_live(project, task, spec.name, entries, but=root.key)
        if live is not None:
            return self._defer(project, task, root.key, f"a {spec.name} run is live on {task} ({live})")
        self._deferred.pop((project, task, root.key), None)
        key: RunKey = (project, task, root.key)
        if not self._reserve(key, spec, cwd):
            return Refusal(DEFERRED, f"no capacity for {spec.name} (slots full, or this item is already running)")
        with self._lock:
            self._comments.add(key)
        running.add(root.key)
        submitted = False
        try:
            def validate_run(t: Dict[str, Any]) -> bool:
                if t.get("status") != "EXPLORING" or items_of(t["entries"]).get(root.key) != root:
                    return False
                others = self._running(project, task, t["entries"], but=root.key)
                return (run_item_gates(gates, root, t, frozenset(others)).allowed
                        and self._role_live(project, task, spec.name, t["entries"], but=root.key) is None)

            items = items_of(entries)
            owner = items.get(root.by or "") if root.role == "human" else root
            assignment = RunAssignment(task=task, cwd=cwd, work=comment_work(state, root.key),
                                       item=root.key,
                                       model=(owner.model if owner else None) or (state.get("models") or {}).get(owner.role if owner else ""))
            call = self._launch(project, spec, assignment, key, validate_run)
            submitted = True
            return call
        finally:
            if not submitted:
                running.discard(root.key)
                self._release_reservation(key)

    def _block(self, project: str, task: str, item: Item, reason: str) -> None:
        """BLOCKED for a denied item, if a gate still denies it on the board under the lock."""
        def validate_block(t: Dict[str, Any]) -> bool:
            fresh = items_of(t["entries"]).get(item.key)
            if fresh is None:
                return False
            others = self._running(project, task, t["entries"])
            return run_item_gates(self._item_gates(), fresh, t, frozenset(others)).kind == DENY

        eng = BlastEngine(str(self.home), project=project)
        blocked_id = eng.block_item(task, item.key, reason, author=DEFAULT_HARNESS_AUTHOR,
                                    validate=validate_block)
        if blocked_id is not None:
            log.info("task %s: wrote BLOCKED %s for item %s", task, blocked_id, item.key)
            self._wake.set()

    def _start_adhoc(self, project: str, task: str, spec: RoleSpec, cwd: str,
                     model: Optional[str]) -> Union[AgentCall, Refusal]:
        """An ad hoc run of ``spec`` on ``task``: no item, only the deferring gates, one at a time
        per role and task."""
        board = BlastEngine(str(self.home), project=project)
        if board.get_blackboard_state()["tasks"].get(task) is None:
            return Refusal(SKIPPED, f"task {task} not found")
        try:
            reconcile_runs(board, task, alive=self.alive)   # dead runs must not count as active
        except Exception as exc:  # noqa: BLE001
            log.warning("project %s task %s: cannot reconcile runs: %s", project, task, exc)
        state = board.get_blackboard_state()["tasks"][task]
        verdict = run_item_gates(self._limit_gates, None, state, frozenset())  # type: ignore[arg-type]
        if not verdict.allowed:
            return Refusal(DEFERRED, verdict.reason or "deferred")

        def validate_run(t: Dict[str, Any]) -> bool:
            # one at a time per role and task, and never beside a comment turn in the role
            if t.get("status") != "EXPLORING" or self._comment_live(project, task, spec.name, t["entries"]):
                return False
            return not any(
                run["started"].get("role") == spec.name and run["started"].get("item") is None
                and run_is_active(run, alive=self.alive) for run in pair_runs(t["entries"]))

        if state.get("status") != "EXPLORING":
            return Refusal(SKIPPED, f"task {task} is {state.get('status')}")
        if not validate_run(state):
            return Refusal(SKIPPED, f"{spec.name} is already running on {task}")
        key: RunKey = (project, task, adhoc_key(spec.name))
        if not self._reserve(key, spec, cwd):
            return Refusal(DEFERRED, f"no capacity for {spec.name} (slots full, or it is already running on {task})")
        submitted = False
        try:
            assignment = RunAssignment(task=task, cwd=cwd, work=turn_work(state), model=model)
            call = self._launch(project, spec, assignment, key, validate_run)
            submitted = True
            return call
        finally:
            if not submitted:
                self._release_reservation(key)

    def _reserve(self, key: RunKey, spec: RoleSpec, cwd: str) -> bool:
        lease = self.slots.try_acquire(key, spec.name, cwd, spec.max_running, spec.max_per_cwd)
        if lease is None:
            return False
        with self._lock:
            self._leases[key] = lease
        return True

    def _launch(self, project: str, spec: RoleSpec, assignment: RunAssignment, key: RunKey,
                validate: Callable[[Dict[str, Any]], bool]) -> AgentCall:
        """Start the worker of a reserved run. Capacity is already reserved: a dedicated worker,
        not a queued job."""
        call = AgentCall(key, assignment)
        worker = threading.Thread(
            target=self._run_assignment,
            args=(project, spec, assignment, key, validate, self.handlers.get(spec.name), call),
            name=f"blast-{spec.name}-{assignment.task}",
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
        return call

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
            # Releasing the lease wakes the scan, which rescans the task the run worked on.
            self._release_reservation(key)
            self._release_scheduler_lock_if_idle()

    def _resolve(self, call: AgentCall, project_id: str, task_id: str, out: Dict[str, Any]) -> None:
        """Resolve ``call`` with the run's Effect; reading the board must not leave it pending."""
        item = call.key[2] if is_item_key(call.key[2]) else None
        try:
            entries: Any = ()
            if out.get("started"):
                board = BlastEngine(str(self.home), project=project_id).get_blackboard_state(task_id)
                entries = run_entries(board["entries"], out["started"])
            effect = Effect.from_run(out, entries, item=item)
        except Exception:  # noqa: BLE001
            log.exception("%s %s:%s: could not read run effect", out.get("role"), project_id, task_id)
            effect = Effect.from_run(out, item=item)
        call.set_result(effect)

    def _release_reservation(self, key: RunKey) -> None:
        with self._lock:
            lease = self._leases.pop(key, None)
            self._comments.discard(key)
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
                if self.on_scan is not None:
                    try:
                        self.on_scan()
                    except Exception:  # noqa: BLE001
                        log.exception("on_scan failed")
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


__all__ = [
    "ADHOC", "BILLING_BACKOFF_INITIAL", "BILLING_BACKOFF_MAX", "Candidate", "DROPPED", "HANDLER_STEP",
    "WORKTREE_STEP", "HandlerError", "Refusal", "RunKey", "Scheduler", "SchedulerAlreadyRunning", "adhoc_key",
    "check_batch", "is_item_key", "item_work", "turn_work",
]
