"""Reconcile auto tasks toward their work items: task handlers, admission, capacity and runs.

One OS lock owns scheduling per BLAST_HOME. Periodic scans recover board changes;
poke() and run completion wake the scan early. stop() terminates and reaps runs.

The server creates a Scheduler, subscribes role specs, and calls start(); CLI rounds use
run_once(). A scan is the reconciler of docs/design/work-items.md (Control loop), per open
auto task:

    running = running item keys on the board | item keys this scheduler reserved
    stop runs whose item is dropped
    close the ready containers (role-less items: report them with what their branch returned)
    if idle(task, running): apply(task, reconcile_idle(task, why_idle(task)))
    for item in ready(task, running): start_item(task, item, running)   # a parent that yielded resumes
    for question in comments_due(task, running): start_comment(task, question, running)

A task that is not auto is left alone. A parent whose yielded children have all settled is ready again
and starts with its session resumed and ``{child_key: form}`` as the yield's return (``yield_return``);
that start is no attempt. A task that closes drops the items still ``staged``.

Nothing is queued in memory: ready items are a query over the board, and every run is
revalidated against the board under its lock when it is claimed. Besides item runs, an explicit
caller may run one item (``submit``, ``run_once``); there is no item-less run.

A comment turn (docs/design/question-thread-plan.md) answers a person's comment (an ``open``
reply) on an item that waits for a person (a ``human`` item), in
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
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from ..agents import runner as agent_runner
from ..agents.runner import LiveRuns, RoleSpec, RunAssignment, log_run
from ..agents.runtimes import CODEX_SRT_MODEL, is_codex_srt
from ..agents.prompting import item_work
from ..agents.runs import HOST, Alive, pid_alive, reconcile_runs, run_is_active, running_keys
from ..agents.traits import default_role_traits
from ..core import BlastEngine
from ..core.common import MSG
from ..core.gittree import run_directory
from ..core.delegation import run_start
from ..core.worktree_lock import is_cwd_exclusively_locked, write_holds
from ..core.items import (DEFAULT_HARNESS_AUTHOR, STAGED, Why, blocked_by_tasks, Item, RoleTraits, branch_returns,
                          comment_due, comment_responder, comment_work, folded, held, HUMAN_ROLE, idle, is_comment_run, is_runnable_task,
                          item_state, items_of, ready, why_idle)
from ..core.items import board as items_board
from ..policy import resolve_isolation
from ..setup.fleet import FleetDef, FleetError, builtin_coding_fleet, load_project_fleet
from ..setup.projects import list_projects, load_project, project_form_defaults
from ..core.runs import pair_runs
from .admit import (
    DEFER,
    DENY,
    SKIP,
    ItemGate,
    comment_gates,
    dirty_tree_verdict,
    item_budget_gate,
    item_gates,
    item_throttle_gate,
    role_traits,
    run_item_gates,
)
from .calls import DEFERRED, DENIED, SKIPPED, AgentCall, Effect, run_entries
from ..agents import PLANNER
from .handlers import Close, Result, Wait, Wake, reconcile_idle as default_reconcile_idle, reconcile_stops
from .worktree import WorktreeError, task_cwd
from .scheduling import (
    BILLING_BACKOFF_INITIAL,
    BILLING_BACKOFF_MAX,
    Lease,
    SchedulerAlreadyRunning,
    SchedulerLock,
    Slots,
    Throttle,
    parse_reset,
    fair_order,
)
log = logging.getLogger("blast.agents")


def _tlog(level: int, project: Any, task: Any, msg: str, *args: Any) -> None:
    """A scheduler line about one task, shaped like the runner's (``harness blast:t29 ...``): the
    server's format prints ``role`` and ``topic`` from these fields."""
    log.log(level, msg, *args, extra={"role": "harness", "topic": f"{project}:{task}"})

Key = Tuple[str, str]  # (project_id, task_id)
RunKey = Tuple[str, str, Optional[str]]  # (project_id, task_id, item key)
Handler = Callable[[Dict[str, Any]], None]
AssignmentRunner = Callable[..., Dict[str, Any]]

HANDLER_STEP = "task_handler"  # failure key of a task handler error
WORKTREE_STEP = "worktree"     # failure key of a task worktree that could not be made
DROPPED = "dropped"  # AGENT_FINISHED outcome of a run whose item was dropped while it ran


BUDDY_HOLDS_TREE = "Buddy is writing documents in the working tree"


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


def _item_model(state: Dict[str, Any], item: Item, default: Optional[str]) -> Optional[str]:
    """Keep isolation across retries, even when project settings change or the server restarts."""
    model = (state.get("models") or {}).get(item.role) or default
    if is_codex_srt(model):
        return model
    _, previous = run_start(state["entries"], item.key)
    # Older failed preparations recorded the isolation policy without the model.
    # Bare codex-srt fails closed until an explicit isolated model is selected.
    if previous and not previous.get("model") and _recorded_isolated(previous):
        return CODEX_SRT_MODEL
    return model


def _recorded_isolated(start: Dict[str, Any]) -> bool:
    policy = start.get("sandbox_policy") or {}
    return policy.get("isolation") == "srt" or (policy.get("blast_home") or {}).get("mode") == "isolated"


def _canonical_model(model: Optional[str]) -> Optional[str]:
    """``codex-srt[:m]`` read as ``codex[:m]``: the isolation travels apart from the model."""
    return "codex" + model[len(CODEX_SRT_MODEL):] if is_codex_srt(model) else model


def _item_isolation(state: Dict[str, Any], item: Item, model: Optional[str],
                    role_isolation: Optional[str] = None, remembered: bool = False,
                    project_isolation: Optional[str] = None) -> str:
    """The isolation an item runs under, kept apart from its model: its own, its role's, the old
    ``codex-srt`` spelling, or what its last start recorded (a retry or restart never drops it)."""
    _, previous = run_start(state["entries"], item.key)
    # An old stored setting or run still spelled codex-srt: it stays isolated (fail closed, never trusted).
    history = remembered or is_codex_srt(model) or bool(
        previous and (is_codex_srt(previous.get("model")) or _recorded_isolated(previous)))
    return resolve_isolation(model, history=history, item=item.isolation, role=role_isolation,
                             project=project_isolation)




def _same_item(on_board: Optional[Item], item: Item) -> bool:
    """``item`` (as the fold reads it) is the item the ITEM record wrote. ``staged`` is the record's
    state at creation: a ``next`` that activated the item cleared it in the fold only; ``final`` a
    WAKE sets on a director in the fold only."""
    return on_board is not None and replace(on_board, staged=False, final=False) == replace(item, staged=False,
                                                                                            final=False)


def _last_message(entries: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return next((r for r in reversed(entries) if r.get("kind") == MSG), None)


def _takeaway(task: Mapping[str, Any], key: str, rets: Mapping[str, Any]) -> Any:
    """The summary a closed container's REPORT carries (docs/design/branch-routing-and-waterfall.md
    §3.3A): the takeaway of its terminal child, the one of ``rets`` (``branch_returns``) that reported
    last, so the main timeline and ``bb show`` read the thread's outcome; a plain line when no child
    has a summary."""
    at = {r.get("id"): i for i, r in enumerate(task.get("entries") or ())}
    items = folded(task)
    ends = sorted((k for k in rets if (rets[k] or {}).get("summary")),
                  key=lambda k: at.get((items.get(k) or {}).get("result"), -1))
    if not ends:
        return f"{key} is complete."
    s = rets[ends[-1]]["summary"]
    return {"title": s.get("title") or f"{key} is complete.", "points": list(s.get("points") or [])} \
        if isinstance(s, Mapping) else str(s)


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
    call = AgentCall((project, task, item))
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
                 reconcile_idle: Optional[Callable[[Mapping[str, Any], Why], Result]] = None,
                 spec_resolver: Optional[Callable[[str, FleetDef], Dict[str, RoleSpec]]] = None) -> None:
        """``agent_roles``: the roles that count as having an agent for the roles gate (default:
        the subscribed ones). ``reconcile_idle``: what an idle task needs, ``(task, why) -> Result`` (default:
        ``blast.harness.handlers.reconcile_idle``). ``spec_resolver``: optional
        ``(project_id, fleet) -> {role: RoleSpec}`` for per-task fleet resolution."""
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
        self._spec_resolver = spec_resolver
        # The server's default runs per item (settings.json ``max_attempts``; None: each item's own); a task's
        # own setting wins over it.
        self.max_attempts: Optional[int] = None
        self.handlers: Dict[str, Optional[Handler]] = {}
        self._reconcile_idle_custom = reconcile_idle is not None
        self._reconcile_idle_fn = reconcile_idle or default_reconcile_idle
        # (project, task, step) -> id of the task's last record when that step failed: the scan skips the
        # task until a newer record lands. In memory only; nothing is written to the board for it.
        self._failed: Dict[Tuple[str, str, str], Optional[str]] = {}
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
        self._isolated: Set[Tuple[str, str, str]] = set()  # items run isolated here (guarded by _lock)
        self._project_cursor: Optional[str] = None
        self._run_seen: Dict[Key, str] = {}  # last seen ``run`` per task: a paused -> running flip clears the throttle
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

    def respec(self, specs: Iterable[RoleSpec], *, max_attempts: Any = ...) -> None:
        """Swap in new specs for the roles already subscribed (an unknown name is ignored, a role is never
        added or removed here). Runs in flight keep the spec they started with; the next run, and the next
        slot check, use the new one. ``max_attempts``: the server's default attempt limit (None: each item's own)."""
        for spec in specs:
            if spec.name in self.specs:
                self.specs[spec.name] = spec
        if max_attempts is not ...:
            self.max_attempts = max_attempts
        self.poke()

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

    def _fleet_for(self, project: Optional[str] = None, task: Optional[str] = None) -> FleetDef:
        if project:
            if task:
                board = BlastEngine(str(self.home), project=project)
                snapshot = board.task_fleet_snapshot(task) if task in board.task_ids() else None
                if snapshot is not None:
                    return snapshot[0]
            return load_project_fleet(self.home, project)
        return builtin_coding_fleet()

    def _specs_for(self, project: Optional[str] = None, task: Optional[str] = None) -> Dict[str, RoleSpec]:
        fleet = self._fleet_for(project, task)
        if self._spec_resolver is not None and project:
            return self._spec_resolver(project, fleet)
        return self.specs

    def roles(self, project: Optional[str] = None, task: Optional[str] = None) -> Dict[str, RoleTraits]:
        """Every role ``add`` accepts and the gates know: the project's fleet roles (or built-in
        roles when unbound), overridden by the active specs (``writes``, ``directs``)."""
        out = self._fleet_for(project, task).role_traits() if project else default_role_traits()
        for name, traits in role_traits(self._specs_for(project, task)).items():
            # a spec says nothing about yields_to: the fleet's stays
            out[name] = replace(traits, yields_to=out[name].yields_to if name in out else None)
        return out

    def _item_gates(self, project: Optional[str] = None, task: Optional[str] = None) -> Sequence[ItemGate]:
        """The deterministic gates (deps, roles, retry, writer, session), re-run under the board lock."""
        specs = self._specs_for(project, task)
        agents = self._agent_roles if self._agent_roles is not None else frozenset(specs)
        fleet = self._fleet_for(project, task) if project else None
        return item_gates(
            self.roles(project, task), agents, lambda: self.max_attempts,
            default_role=self._director_role(project, task),
            director_roles=fleet.director_roles() if fleet else None,
            halt_rules=fleet.halt_rules() if fleet else None,
        )

    def _director_role(self, project: Optional[str] = None, task: Optional[str] = None) -> Optional[str]:
        """The subscribed role that directs (``RoleSpec.directs``; prefers the project fleet's
        configured director, else the first by name): it answers a question no item asked, such as
        one a person added. None when no such role is subscribed."""
        specs = self._specs_for(project, task)
        if project:
            preferred = self._fleet_for(project, task).director
            if preferred in specs and specs[preferred].directs:
                return preferred
        return next((name for name in sorted(specs) if specs[name].directs), None)

    def _gates(self, project: Optional[str] = None, task: Optional[str] = None) -> Tuple[ItemGate, ...]:
        return (*self._item_gates(project, task), *self._limit_gates)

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
        the role runs ("nothing to do" when there is none); a task driven by hand has nothing to run."""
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
                if state is not None and is_runnable_task(state):
                    running = self._running(project, task, state["entries"])
                    fleet = self._fleet_for(project, task)
                    item = next((it.key for it in ready(
                        state, running, director_roles=fleet.director_roles(), halt_rules=fleet.halt_rules()
                    ) if it.role == spec.name), None)
                    if item is None:
                        return {"project": project, "task": task, "role": spec.name, "ran": False,
                                "skipped": "nothing to do", "outcome": SKIPPED,
                                "reason": f"no ready {spec.name} item on {task}"}
            if item is None:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": "nothing to do", "outcome": SKIPPED,
                        "reason": f"{task} is not running: there is no item to run"}
            effect = self.submit(project, task, spec.name, cwd=cwd, item=item).result()
            if effect.refused or not effect.raw:
                return {"project": project, "task": task, "role": spec.name, "ran": False,
                        "skipped": "nothing to do", "outcome": effect.outcome, "reason": effect.reason}
            return dict(effect.raw)
        finally:
            self.stop()

    def submit(self, project: str, task: str, role: str, *, item: Optional[str] = None,
               cwd: Optional[str] = None, model: Optional[str] = None) -> AgentCall:
        """Start work item ``item`` of ``task`` (its role must be ``role``), (``model`` is
        unused: an item runs on its own).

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
        if role not in self._specs_for(project, task):
            raise KeyError(f"no role {role!r} subscribed")
        self._ensure_scheduler_lock()
        with self._scan_lock:
            if self._stop.is_set():
                return _refused(Refusal(SKIPPED, "scheduler is stopping"), project, task, role, item)
            if not self.throttle.is_open():
                return _refused(Refusal(DEFERRED, "billing backoff"), project, task, role, item)
            record = next((p for p in list_projects(self.home) if p.id == project), None)
            root = run_directory(record.roots if record else (), task, False, cwd)
            if root is None:
                return _refused(Refusal(SKIPPED, f"project {project} unknown or has no root directory"),
                                project, task, role, item)
            if cwd is None:
                state = BlastEngine(str(self.home), project=project).get_blackboard_state()["tasks"].get(task) or {}
                cwd = self._task_cwd(project, task, state, root)
                if cwd is None:
                    return _refused(Refusal("error", f"task {task}: its worktree could not be made"),
                                    project, task, role, item)
            else:
                cwd = root
            try:
                if item is None:
                    started = Refusal(SKIPPED, "no item named: a run is always of a work item")
                else:
                    started = self._submit_item(project, task, role, item, cwd)
            except Exception as exc:  # noqa: BLE001 - a refusal, not a crash of the caller
                _tlog(logging.WARNING, project, task, "could not start %s: %s", role, exc)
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
        rejects, or that adds nothing new (the task would stay idle), is logged as a handler error
        instead, and the scan skips the task until a newer record lands. True when the
        result was written."""
        eng = BlastEngine(str(self.home), project=project)
        try:
            if isinstance(result, Wait):
                _tlog(logging.INFO, project, task, "task handler waits: %s", result.reason)
                return False
            if isinstance(result, Wake):
                fleet = self._fleet_for(project, task)

                def current(t: Dict[str, Any]) -> bool:
                    # Re-evaluate the exact trigger after racing board writes.
                    if self._reconcile_idle_custom:
                        return True
                    opts = dict(director_roles=fleet.director_roles(), halt_rules=fleet.halt_rules())
                    handler = default_reconcile_idle if idle(t, **opts) else reconcile_stops
                    proposal = handler(t, role=result.role, **opts)
                    return (isinstance(proposal, Wake) and proposal.role == result.role
                            and proposal.why == result.why and proposal.final == result.final)

                wid = eng.wake_director(task, result.role, result.why, final=result.final,
                                        summary=result.summary or None, author=DEFAULT_HARNESS_AUTHOR, validate=current)
                if wid is None:
                    return False
                _tlog(logging.INFO, project, task, "task handler woke %s (%s)", result.role,
                      result.why.get("kind"))
                return True
            checked = check_batch(result)
            if isinstance(checked, Close):
                self._drop_staged(eng, task, "the task closes")
                eng.resolve_task(task, checked.summary, outcome=checked.outcome, learnings=checked.learnings,
                                 author=DEFAULT_HARNESS_AUTHOR)
                _tlog(logging.INFO, project, task, "task handler closed it %s", checked.outcome)
                return True
            written = eng.add_items(task, checked, roles=self.roles(project, task), author=DEFAULT_HARNESS_AUTHOR,
                                    from_handler=True)
            if not written:
                raise HandlerError("the result adds nothing new, so the task would stay idle")
            _tlog(logging.INFO, project, task, "task handler added %s", ", ".join(written))
            return True
        except Exception as exc:  # noqa: BLE001 - recorded on the board, the scan goes on
            self._handler_error(eng, project, task, f"{type(exc).__name__}: {exc}")
            return False

    def _fail(self, eng: BlastEngine, project: str, task: str, step: str) -> None:
        """Remember that ``step`` failed on ``task`` as the board stands (its last record)."""
        try:
            entries = eng.get_blackboard_state(task).get("entries") or []
        except Exception:  # noqa: BLE001
            entries = []
        self._failed[(project, task, step)] = entries[-1].get("id") if entries else None

    def _handler_error(self, eng: BlastEngine, project: str, task: str, detail: str) -> None:
        _tlog(logging.WARNING, project, task, "task handler error: %s", detail)
        self._fail(eng, project, task, HANDLER_STEP)

    def _task_cwd(self, project: str, task: str, state: Mapping[str, Any], root: str) -> Optional[str]:
        """Where the task's items run (``worktree.task_cwd``), or None when its worktree cannot be
        made: the error is logged once per board state."""
        try:
            return task_cwd(root, task, state)
        except (WorktreeError, OSError) as exc:
            entries = state.get("entries") or []
            last = entries[-1].get("id") if entries else None
            key = (project, task, WORKTREE_STEP)
            if not (key in self._failed and self._failed[key] == last):
                _tlog(logging.WARNING, project, task, "%s", exc)
                self._failed[key] = last
            return None

    def _handler_failed(self, project: str, task: str, state: Mapping[str, Any]) -> bool:
        """The task handler failed on the board as it stands: skip the task until something newer lands."""
        key = (project, task, HANDLER_STEP)
        if key not in self._failed:
            return False
        entries = state.get("entries") or []
        return self._failed[key] == (entries[-1].get("id") if entries else None)

    def _reconcile_idle(self, project: str, task: str, state: Dict[str, Any]) -> None:
        """Call the task's handler and apply its result; a missing or raising handler is a
        handler error."""
        try:
            if self._reconcile_idle_custom:
                result = self._reconcile_idle_fn(state, why_idle(state))
            else:
                fleet = self._fleet_for(project, task)
                default_dir = fleet.director if fleet.director != "none" else (self._director_role(project, task) or fleet.director_roles()[0])
                result = default_reconcile_idle(state, why_idle(state), role=default_dir,
                                         director_roles=fleet.director_roles(), halt_rules=fleet.halt_rules())
        except Exception as exc:  # noqa: BLE001
            self._handler_error(BlastEngine(str(self.home), project=project), project, task,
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
            if (not self.specs and self._spec_resolver is None) or self._stop.is_set():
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
                log.warning("cannot read board: %s", exc, extra={"role": "harness", "topic": project.id})
                continue

            for task, state in tasks.items():
                self._note_run_state(project.id, task, state)
                if task_id is not None and task != task_id:
                    continue
                if self.is_owned(project.id, task):
                    continue
                try:
                    if not (is_runnable_task(state) or held(state)) or blocked_by_tasks(task, tasks):
                        # External sessions can work on drafts, even with no scheduler dispatch.
                        for run in pair_runs(state["entries"]):
                            started = run["started"]
                            if not started.get("external") or run["finished"] is not None:
                                continue
                            if state["run"] == "closed" or item_state(state, started["item"]) == "dropped":
                                board.finish_run(task, started["id"], DROPPED)
                            elif not run_is_active(run):
                                board.expire_claim(task, started["id"])
                        continue
                    tended = self._reconcile_task(project.id, board, task, state)
                except Exception as exc:  # noqa: BLE001 - a broken task must not stop other projects
                    _tlog(logging.WARNING, project.id, task, "cannot reconcile: %s", exc)
                    continue
                if tended is None:
                    continue
                state, running = tended
                fleet = self._fleet_for(project.id, task)
                items = ready(state, running, director_roles=fleet.director_roles(), halt_rules=fleet.halt_rules())
                d_role = self._director_role(project.id, task)
                questions = [it for k, it in items_of(state["entries"]).items()
                             if comment_due(state, k, running, d_role)]
                if not items and not questions:
                    continue
                where = self._task_cwd(project.id, task, state, cwd) if state.get("worktree") else cwd
                if where is None:
                    continue
                candidates.extend(Candidate(project.id, task, where, item, state, running) for item in items)
                candidates.extend(Candidate(project.id, task, where, q, state, running, comment=True)
                                  for q in questions)
        return candidates

    def _note_run_state(self, project: str, task: str, state: Dict[str, Any]) -> None:
        """A person resuming a paused task (paused -> running) retries now: clear the billing backoff."""
        now = state.get("run")
        before = self._run_seen.get((project, task))
        self._run_seen[(project, task)] = now
        if before == "paused" and now == "running" and self.throttle.reset():
            _tlog(logging.INFO, project, task, "resumed: billing backoff cleared")

    def _runner_holds(self, project: str, task: str) -> Callable[[Dict[str, Any]], bool]:
        """Whether a run of ``task`` is still held by this server's runner (it will finish it)."""
        return lambda started: self.live.owns((project, task, started.get("id")))

    def _reconcile_task(self, project: str, board: BlastEngine, task: str,
              state: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Set[str]]]:
        """One task's reconcile step; returns its fresh state and running set, or None when it is
        not an open runnable task. An idle task gets ``reconcile_idle``; a busy one whose branch stopped
        gets ``reconcile_stops`` (docs/design/branch-routing-and-waterfall.md §3.3B), when a director
        role is subscribed."""
        def reload() -> Optional[Dict[str, Any]]:
            return board.get_blackboard_state()["tasks"].get(task)

        if reconcile_runs(board, task, alive=self.alive, owned=self._runner_holds(project, task)):
            state = reload()
        if state is None or not (is_runnable_task(state) or held(state)):
            return None  # draft or closed; a paused task is tended (dead runs, drops) but starts nothing
        if self._stop_dropped(project, board, task, state):
            state = reload()
            if state is None:
                return None
        if self._close_containers(project, board, task, state):
            state = reload()
            if state is None or state["run"] == "closed":
                return None
        running = self._running(project, task, state["entries"])
        task = state["task"]
        fleet = self._fleet_for(project, task)
        d_roles = fleet.director_roles()
        h_rules = fleet.halt_rules()
        if idle(state, running, director_roles=d_roles, halt_rules=h_rules) and not self._handler_failed(project, task, state) and not self._is_waiting(project, task, state):
            self._reconcile_idle(project, task, state)
            state = reload()
            if state is None or state["run"] == "closed":
                return None
            running = self._running(project, task, state["entries"])
        elif self._director_role(project, task) is not None and not idle(state, running, director_roles=d_roles, halt_rules=h_rules) \
                and not self._handler_failed(project, task, state):
            # a branch stopped while others run: wake the director now, not when the task drains
            default_dir = fleet.director if fleet.director != "none" else (self._director_role(project, task) or fleet.director_roles()[0])
            wake = reconcile_stops(state, sorted(running), role=default_dir,
                                 director_roles=d_roles, halt_rules=h_rules)
            if wake is not None and self.apply(project, task, wake):
                state = reload()
                if state is None or state["run"] == "closed":
                    return None
                running = self._running(project, task, state["entries"])
        return state, running

    def _drop_staged(self, eng: BlastEngine, task: str, why: str, *, scope: bool = False,
                     parent: Optional[str] = None) -> List[str]:
        """DROP the ``staged`` items nothing activated: of the whole task (it closes), or with ``scope`` of
        the container ``parent`` (``None``: the top level) that closed. Returns the keys dropped."""
        state = eng.get_blackboard_state()["tasks"].get(task) or {}
        entries = state.get("entries") or []
        keys = [k for k, it in items_of(entries).items()
                if item_state(state, k) == STAGED and (not scope or it.parent == parent)]
        if keys and eng.drop_items(task, keys, f"never activated: {why}", author=DEFAULT_HARNESS_AUTHOR):
            return keys
        return []

    def _close_containers(self, project: str, board: BlastEngine, task: str, state: Dict[str, Any]) -> int:
        """Close the ready containers (items with no role: no agent runs them): everything they hold
        is done or dropped and its branch ended (``ready_containers``), so the harness reports each one
        with its terminal child's takeaway as summary (``_takeaway``) and what its branch returned (the
        filled results of the children that ended it, ``branch_returns``), drops the staged items left in it
        and so activates its ``next``. Closing one may ready its own container, so repeats until none
        is left. Returns how many were closed."""
        closed = 0
        for _ in range(32):  # nesting is bounded (ItemLimits.depth)
            running = self._running(project, task, state["entries"])
            found = items_board(state, running).ready_containers()
            if not found:
                break
            done_here = 0
            for it in found:
                try:
                    self._drop_staged(board, task, f"{it.key} is complete", scope=True, parent=it.key)
                    fresh = board.get_blackboard_state()["tasks"][task]
                    rets = branch_returns(fresh, it.key)
                    board.report_item(task, it.key, _takeaway(fresh, it.key, rets),
                                      roles=self.roles(project, task), author=DEFAULT_HARNESS_AUTHOR, returns=rets)
                    done_here += 1
                except Exception as exc:  # noqa: BLE001 - a broken container must not stop the task's scan
                    _tlog(logging.WARNING, project, task, "cannot close container %s: %s", it.key, exc)
            if not done_here:
                break
            closed += done_here
            state = board.get_blackboard_state()["tasks"][task]
        return closed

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
            _tlog(logging.INFO, project, task, "item %s was dropped; stopping run %s", key, started.get("id"))
            if self.live.stop((project, task, started.get("id")), DROPPED):
                continue
            if not started.get("external") and run_is_active(run, alive=self.alive) and started.get("host", HOST) == HOST:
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
            if reconcile_runs(board, task, alive=self.alive,   # dead runs must not count as running
                              owned=self._runner_holds(project, task)):
                state = board.get_blackboard_state()["tasks"][task]
        except Exception as exc:  # noqa: BLE001
            _tlog(logging.WARNING, project, task, "cannot reconcile runs: %s", exc)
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
            _tlog(logging.WARNING, project, state.get("task"), "could not start item %s: %s", item.key, exc)
            self._wake.set()
            return Refusal("error", f"{type(exc).__name__}: {exc}")

    def _defer(self, project: str, task: str, key: str, reason: str) -> Refusal:
        """A deferral, logged only when its reason changed since the key was last deferred."""
        if self._deferred.get((project, task, key)) != reason:
            self._deferred[(project, task, key)] = reason
            _tlog(logging.INFO, project, task, "item %s deferred (%s)", key, reason)
        return Refusal(DEFERRED, reason)

    def _start_item(self, project: str, state: Dict[str, Any], item: Item, running: Set[str],
                    cwd: str) -> Union[AgentCall, Refusal]:
        task = state["task"]
        verdict = run_item_gates(self._gates(project, task), item, state, frozenset(running))
        if verdict.kind == SKIP:
            return Refusal(SKIPPED, f"item {item.key}: {verdict.reason or 'not ready'}")
        if verdict.kind == DEFER:
            return self._defer(project, task, item.key, verdict.reason or "deferred")
        self._deferred.pop((project, task, item.key), None)
        if verdict.kind == DENY:
            self._block(project, task, item, verdict.reason or "denied")
            return Refusal(DENIED, verdict.reason or "denied")
        spec = self._specs_for(project, task).get(item.role)
        if spec is None:
            return Refusal(SKIPPED, f"no subscribed agent runs {item.role}")
        live = self._comment_live(project, task, spec.name, state["entries"], but=item.key)
        if live is not None:
            return self._defer(project, task, item.key, f"{spec.name} comment turn on {live} is running")
        if is_cwd_exclusively_locked(self.home, cwd):
            return self._defer(project, task, item.key, BUDDY_HOLDS_TREE)
        key: RunKey = (project, task, item.key)
        settings = load_project(self.home, project)
        if not self._reserve(key, spec, cwd, settings.max_running):
            return Refusal(DEFERRED, f"no capacity for {spec.name} (slots full, or this item is already running)")
        running.add(item.key)
        submitted = False
        try:
            # after the reservation: a writer that reported has then either left its slot or is on the board
            if spec.writes:
                why = self._tree_held(project, task, cwd)
                if why is not None:
                    return self._defer(project, task, item.key, why)
                writes = lambda role: bool(getattr(self.roles(project, task).get(role), "writes", False))
                dirty = dirty_tree_verdict(cwd, item.key, state, writes)
                if not dirty.allowed:
                    self._block_dirty(project, task, item, dirty.reason or "dirty worktree", cwd, writes)
                    return Refusal(DENIED, dirty.reason or "dirty worktree")
            # the runner runs ``assignment.model or spec.model``: resolve isolation on that same model
            default_model = settings.models.get(item.role) or spec.model
            model = _item_model(state, item, default_model)
            role_iso = getattr(self._fleet_for(project, task).roles.get(item.role), "isolation", None)
            try:
                isolation = self._isolation(project, task, state, item, model, role_iso)
            except ValueError as exc:
                return Refusal("error", str(exc))
            if isolation == "srt":
                model = _canonical_model(model)
            # The runner calls this under the board lock when it claims the run, before it
            # creates the child process: the item must still be ready, and pass the
            # deterministic gates, given what runs then (excluding its own reservation).
            def validate_run(t: Dict[str, Any]) -> bool:
                if t.get("run") == "closed" or not _same_item(items_of(t["entries"]).get(item.key), item):
                    return False
                if (_canonical_model(_item_model(t, item, default_model)) != model
                        or self._isolation(project, task, t, item, model, role_iso, quiet=True) != isolation):
                    return False
                # The start is the observation cursor. Rebuild stale director prompts
                # before they could consume results or guide requests they never saw.
                if spec.directs and any(
                    r.get("action") in ("REPORT", "BLOCKED") or
                    (r.get("action") == "ITEM" and r.get("parent") and r.get("role") == spec.name)
                    for r in t["entries"][len(state["entries"]):]
                ):
                    return False
                others = self._running(project, task, t["entries"], but=item.key)
                return (run_item_gates(self._item_gates(project, task), item, t, frozenset(others)).allowed
                        and self._comment_live(project, task, spec.name, t["entries"], but=item.key) is None)

            fleet = self._fleet_for(project, task)
            fleet, digest = BlastEngine(str(self.home), project=project).pin_task_fleet(task, fleet)
            role_def = fleet.roles.get(spec.name)
            if role_def is None:
                return Refusal("error", f"role {spec.name!r} is missing from the task's pinned fleet")
            spec = self._specs_for(project, task).get(spec.name)
            if spec is None:
                return Refusal("error", f"role {item.role!r} has no runner in the task's pinned fleet")
            work = item_work(item, state, form_defaults=project_form_defaults(self.home, project),
                             templates=fleet.templates())
            assignment = RunAssignment(task=task, cwd=cwd, work=work, item=item.key,
                                       model=model, effort=settings.efforts.get(spec.name),
                                       fleet_digest=digest, prompt_hash=role_def.prompt_hash,
                                       form_version=role_def.form_version, isolation=isolation)
            call = self._launch(project, spec, assignment, key, validate_run)
            submitted = True
            return call
        finally:
            # After submission the worker owns cleanup; otherwise release here.
            if not submitted:
                running.discard(item.key)
                self._release_reservation(key)

    def _tree_held(self, project: str, task: str, cwd: str) -> Optional[str]:
        """Why another task keeps writers off ``cwd``: a writing item of it that ran there still waits
        for its delegate or yield children (docs/design/form-role-fields.md §3.5). A task that is
        closed, draft or paused holds nothing. The task's own holds are ``writer_gate``'s."""
        for other in list_projects(self.home):
            try:
                tasks = BlastEngine(str(self.home), project=other.id).get_blackboard_state()["tasks"]
                for tid, state in tasks.items():
                    if (other.id, tid) == (project, task) or not is_runnable_task(state) or held(state):
                        continue
                    items = folded(state)
                    if not any(it.get("delegating") or it.get("yielding") for it in items.values()):
                        continue
                    roles = self.roles(other.id, tid)
                    for holder, _ in write_holds(items, lambda r: bool(getattr(roles.get(r), "writes", False)),
                                                 self._fleet_for(other.id, tid).halt_rules()):
                        where = (run_start(state["entries"], holder)[1] or {}).get("cwd")
                        if where and str(Path(where).resolve()) == cwd:
                            return f"writer {holder} of {other.id}/{tid} holds the working tree while it waits"
            except Exception as exc:  # noqa: BLE001 - one broken board must not stop the others
                log.warning("cannot read board: %s", exc, extra={"role": "harness", "topic": other.id})
        return None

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
        other than on key ``but``: its item key; None."""
        with self._lock:
            for key, lease in self._leases.items():
                if key[:2] == (project, task) and key[2] != but and lease.role == role:
                    return key[2]
        for run in pair_runs(entries):
            s = run["started"]
            if s.get("role") == role and s.get("item") != but and run_is_active(run, alive=self.alive):
                return s.get("item")
        return None

    def _comment_spec(self, project: str, task: str, entries: Sequence[Dict[str, Any]], key: str) -> Optional[RoleSpec]:
        """The spec that answers comments on item ``key``: its role's (a ``human`` item: its asker's),
        else the directing role's (``_director_role``)."""
        specs = self._specs_for(project, task)
        director = self._director_role(project, task)
        role = comment_responder(entries, key, director)
        spec = specs.get(role) if role else None
        return spec if spec is not None else specs.get(director) if director else None

    def _start_comment(self, project: str, state: Dict[str, Any], root: Item, running: Set[str],
                       cwd: str) -> Union[AgentCall, Refusal]:
        """A comment turn on ``root``, an item that waits for a person: its comment gates (due, task,
        session, then throttle and budget), single flight per session (``_role_live``), a reservation
        keyed by the item in the answering role, and a claim that re-runs the deterministic checks
        under the board lock. Never denied: a comment turn that cannot run waits for a later scan."""
        task, entries = state["task"], state["entries"]
        spec = self._comment_spec(project, task, entries, root.key)
        if spec is None:
            return Refusal(SKIPPED, f"item {root.key}: no subscribed agent answers its comments")
        gates = comment_gates(self._director_role(project, task))
        verdict = run_item_gates((*gates, *self._limit_gates), root, state, frozenset(running))
        if verdict.kind == SKIP:
            return Refusal(SKIPPED, f"item {root.key}: {verdict.reason or 'no comment turn due'}")
        if verdict.kind != "allow":
            return self._defer(project, task, root.key, verdict.reason or "deferred")
        live = self._role_live(project, task, spec.name, entries, but=root.key)
        if live is not None:
            return self._defer(project, task, root.key, f"a {spec.name} run is live on {task} ({live})")
        if is_cwd_exclusively_locked(self.home, cwd):
            return self._defer(project, task, root.key, BUDDY_HOLDS_TREE)
        self._deferred.pop((project, task, root.key), None)
        key: RunKey = (project, task, root.key)
        settings = load_project(self.home, project)
        # The turn answers for the item that asked: it keeps that item's isolation.
        asker = items_of(entries).get(root.by) if root.role == HUMAN_ROLE and root.by else None
        source = asker or root
        default_model = ((state.get("models") or {}).get(spec.name) or settings.models.get(spec.name)
                         or spec.model)
        model = _item_model(state, source, default_model)
        role_iso = getattr(self._fleet_for(project, task).roles.get(source.role), "isolation", None)
        try:
            isolation = self._isolation(project, task, state, source, model, role_iso)
        except ValueError as exc:
            return Refusal("error", str(exc))
        if isolation == "srt":
            model = _canonical_model(model)
        if not self._reserve(key, spec, cwd, settings.max_running):
            return Refusal(DEFERRED, f"no capacity for {spec.name} (slots full, or this item is already running)")
        with self._lock:
            self._comments.add(key)
        running.add(root.key)
        submitted = False
        try:
            def validate_run(t: Dict[str, Any]) -> bool:
                if t.get("run") == "closed" or not _same_item(items_of(t["entries"]).get(root.key), root):
                    return False
                if (_canonical_model(_item_model(t, source, default_model)) != model
                        or self._isolation(project, task, t, source, model, role_iso, quiet=True) != isolation):
                    return False
                others = self._running(project, task, t["entries"], but=root.key)
                return (run_item_gates(gates, root, t, frozenset(others)).allowed
                        and self._role_live(project, task, spec.name, t["entries"], but=root.key) is None)

            fleet = self._fleet_for(project, task)
            fleet, digest = BlastEngine(str(self.home), project=project).pin_task_fleet(task, fleet)
            role_def = fleet.roles.get(spec.name)
            if role_def is None:
                return Refusal("error", f"role {spec.name!r} is missing from the task's pinned fleet")
            spec = self._specs_for(project, task).get(spec.name)
            if spec is None:
                return Refusal("error", f"role {role_def.name!r} has no runner in the task's pinned fleet")
            work = comment_work(state, root.key, templates=fleet.templates(), shared_fields=fleet.shared_fields,
                                form_defaults=project_form_defaults(self.home, project))
            assignment = RunAssignment(task=task, cwd=cwd, work=work,
                                       item=root.key,
                                       model=model, effort=settings.efforts.get(spec.name),
                                       fleet_digest=digest, prompt_hash=role_def.prompt_hash,
                                       form_version=role_def.form_version, isolation=isolation)
            call = self._launch(project, spec, assignment, key, validate_run)
            submitted = True
            return call
        finally:
            if not submitted:
                running.discard(root.key)
                self._release_reservation(key)

    def _isolation(self, project: str, task: str, state: Dict[str, Any], item: Item, model: Optional[str],
                   role_iso: Optional[str], quiet: bool = False) -> Optional[str]:
        # The task pins its fleet; the project may since have declared the role's isolation none.
        # That is an explicit downgrade of a pinned or recorded srt: refused like any other.
        """``_item_isolation`` that also remembers an isolated item for this server's lifetime: after
        a restart the recorded start policy says it. ``quiet``: a conflict is None, not an error."""
        mark = (project, task, item.key)
        try:
            try:
                now = load_project_fleet(self.home, project).roles.get(item.role)
            except FleetError as exc:  # the project's own declaration is contradictory: say why, start nothing
                raise ValueError(f"project fleet for {item.role!r} cannot load: {exc}") from exc
            with self._lock:
                remembered = mark in self._isolated
            out = _item_isolation(state, item, model, role_iso, remembered, now.isolation if now else None)
        except ValueError:
            if quiet:
                return None
            raise
        if out == "srt":
            with self._lock:
                self._isolated.add(mark)
        return out

    def _block(self, project: str, task: str, item: Item, reason: str) -> None:
        """BLOCKED for a denied item, if a gate still denies it on the board under the lock."""
        def validate_block(t: Dict[str, Any]) -> bool:
            fresh = items_of(t["entries"]).get(item.key)
            if fresh is None:
                return False
            others = self._running(project, task, t["entries"])
            return run_item_gates(self._item_gates(project, task), fresh, t, frozenset(others)).kind == DENY

        eng = BlastEngine(str(self.home), project=project)
        blocked_id = eng.block_item(task, item.key, reason, author=DEFAULT_HARNESS_AUTHOR,
                                    validate=validate_block)
        if blocked_id is not None:
            _tlog(logging.INFO, project, task, "wrote BLOCKED %s for item %s", blocked_id, item.key)
            self._wake.set()

    def _block_dirty(self, project: str, task: str, item: Item, reason: str, cwd: str,
                     writes: Callable[[Optional[str]], bool]) -> None:
        """BLOCKED for a writer whose worktree is dirty with uncommitted changes from another run.

        Like ``_block`` but validates the dirty-tree condition at board-lock time (``dirty_tree_verdict``),
        since the condition cannot be expressed as a pure item gate (it reads the filesystem).
        Only writes the BLOCKED entry when the dirty condition still holds under the lock — if the
        worktree was cleaned between the check and the board write, the block is skipped."""
        def validate_block(t: Dict[str, Any]) -> bool:
            fresh = items_of(t["entries"]).get(item.key)
            if fresh is None:
                return False
            # Re-evaluate the dirty condition at board-lock time.
            return not dirty_tree_verdict(cwd, item.key, t, writes).allowed

        eng = BlastEngine(str(self.home), project=project)
        blocked_id = eng.block_item(task, item.key, reason, author=DEFAULT_HARNESS_AUTHOR,
                                    validate=validate_block)
        if blocked_id is not None:
            _tlog(logging.INFO, project, task, "wrote BLOCKED %s for item %s (dirty worktree)",
                  blocked_id, item.key)
            self._wake.set()

    def _reserve(self, key: RunKey, spec: RoleSpec, cwd: str, project_limit: Optional[int] = None) -> bool:
        lease = self.slots.try_acquire(key, spec.name, cwd, spec.max_running, spec.max_per_cwd,
                                       project_limit=project_limit, shared_cwd=spec.writes)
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
            billing = _is_billing_error(out)
            now = datetime.now().astimezone()
            reset_after, reset_at = (billing and parse_reset(out.get("result"), now)) or (None, None)
            delay = self.throttle.observe(
                billing_error=billing, outcome=out.get("outcome"), reset_after=reset_after,
            )
            if delay is not None:
                hint = "" if reset_at is None else " (reset at %s)" % (
                    reset_at.astimezone(now.tzinfo).isoformat(timespec="seconds"))
                log.warning("billing error: pausing dispatch for %.0fs%s", delay, hint,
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

    def stop(self, timeout: float = 30.0, grace: float = 0.0) -> None:
        """Stop scanning and starting runs. With ``grace`` > 0, wait up to that many seconds for live runs
        to finish naturally (they record their real outcome); then SIGKILL the survivors, which record
        ``abandoned``. Then join the workers within ``timeout``. ``grace=0`` kills at once."""
        self._stop.set()
        self._wake.set()
        if grace > 0:
            self.live.draining.set()
            end = time.monotonic() + grace
            while len(self.live) and time.monotonic() < end:
                time.sleep(0.05)
        self.live.abandoning.set()
        n = self.live.kill_all(signal.SIGKILL)
        if n:
            log.info("stopping: killed %d agent run(s)", n, extra={"role": "harness", "topic": "-"})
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
    "BILLING_BACKOFF_INITIAL", "BILLING_BACKOFF_MAX", "Candidate", "DROPPED", "HANDLER_STEP",
    "WORKTREE_STEP", "HandlerError", "Refusal", "RunKey", "Scheduler", "SchedulerAlreadyRunning",
    "check_batch", "is_item_key", "item_work",
]
