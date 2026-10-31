"""One agent run: claim the task on the board, spawn the process, wait, record the outcome.

    claim   BlastEngine.start_run: under the board's LOCK_EX, check no run is active,
            re-check the role is due, Popen (new process group), append AGENT_STARTED
    wait    until the process exits, or kill its whole process group at the timeout
    finish  BlastEngine.finish_run: append AGENT_FINISHED with the outcome

The process group is always killed before AGENT_FINISHED is written, so nothing the
agent started (``bash``, ``blast bb``) can write to the board after its run is closed.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..core import BlastEngine, RunConflictError
from ..runs import DEFAULT_TIMEOUT, DOMAIN_ACTIONS, Alive, last_session, pid_alive
from .policy import REVIEWER, open_work

log = logging.getLogger("blast.agents")


@dataclass
class RunContext:
    """Everything a role needs to build its command and environment for one run."""
    home: Path
    project: str
    task: str
    role: str
    author: str
    cwd: str
    work: Dict[str, Any]
    session_id: str
    resume: bool
    model: Optional[str] = None  # the plan step's model, if the task is a step that names one


@dataclass
class RoleSpec:
    """How to run one role: its identity, how to start its process, and its limits."""
    name: str
    author: str
    command: Callable[[RunContext], List[str]]
    env: Callable[[RunContext], Dict[str, str]] = field(default=lambda ctx: dict(os.environ))
    timeout: float = DEFAULT_TIMEOUT
    max_running: int = 1           # across all projects, enforced by the dispatcher
    max_per_cwd: int = 1           # per working directory, enforced atomically by start_run
    max_attempts: int = 2          # runs per piece of work before giving up until the board moves
    max_rounds_per_session: int = 50
    resume: bool = True            # resume the role's last good session on the task; the planner starts fresh


class LiveRuns:
    """Processes started by this runner and not yet reaped, so a server can kill them on shutdown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: Dict[Any, subprocess.Popen] = {}
        self.abandoning = threading.Event()

    def add(self, key: Any, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs[key] = proc

    def discard(self, key: Any) -> None:
        with self._lock:
            self._procs.pop(key, None)

    def kill_all(self, sig: int = signal.SIGTERM) -> int:
        with self._lock:
            procs = list(self._procs.values())
        for p in procs:
            kill_group(p, sig)
        return len(procs)

    def __len__(self) -> int:
        with self._lock:
            return len(self._procs)


class SpawnFailed(Exception):
    """The agent process could not be started (claude not installed, bad cwd, ...)."""


def kill_group(proc: subprocess.Popen, sig: int = signal.SIGKILL) -> None:
    """Signal the process group led by ``proc`` (it was started with start_new_session)."""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    except OSError:
        try:
            proc.send_signal(sig)
        except OSError:
            pass


def _wait(proc: subprocess.Popen, timeout: float) -> Tuple[Dict[str, Any], bool]:
    """(the CLI's JSON result or an is_error stand-in, timed_out). Never raises for the child's
    sake, and leaves no member of the process group running."""
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_group(proc, signal.SIGKILL)
        stdout, stderr = proc.communicate()
    kill_group(proc, signal.SIGKILL)  # stragglers the leader left behind
    if timed_out:
        return {"is_error": True, "subtype": "timeout", "result": ""}, True
    try:
        res = json.loads(stdout or "")
        if isinstance(res, dict):
            return res, False
    except (TypeError, ValueError):
        pass
    return {"is_error": True, "subtype": f"exit_{proc.returncode}",
            "result": (stderr or stdout or "")[-2000:]}, False


def _progressed(eng: BlastEngine, task: str, started_id: str) -> bool:
    """Did any domain entry land on the task after the run's AGENT_STARTED?"""
    entries = eng.get_blackboard_state(task)["entries"]
    idx = next((i for i, e in enumerate(entries) if e.get("entry_id") == started_id), None)
    return idx is not None and any(e.get("action") in DOMAIN_ACTIONS for e in entries[idx + 1:])


def run_round(
    home: Path,
    project: str,
    task: str,
    spec: RoleSpec,
    *,
    cwd: Optional[str] = None,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    live: Optional[LiveRuns] = None,
    reviewer_enabled: bool = True,
    alive: Alive = pid_alive,
    auto_only: bool = False,
) -> Dict[str, Any]:
    """Run one ``spec.name`` turn on ``project``/``task`` if the task is open for it. Blocking.

    ``cwd`` defaults to the project's first root. Returns
    ``{"project", "task", "role", "ran", "skipped"?, "outcome"?, "ok"?, ...}``; never
    raises for an agent failure (spawn failure, timeout, bad output).
    """
    home = Path(home)
    out: Dict[str, Any] = {"project": project, "task": task, "role": spec.name, "ran": False}
    eng = BlastEngine(str(home), project=project)
    root = cwd or (eng.project.roots[0] if eng.project and eng.project.roots else None)
    if not root:
        return {**out, "skipped": f"project {project} has no root directory (blast project add-root)"}
    run_cwd = str(Path(root).expanduser().resolve())

    box: Dict[str, Any] = {}

    def launch(t: Dict[str, Any], tasks: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        work = open_work(t, spec.name, max_attempts=spec.max_attempts,
                         reviewer_enabled=reviewer_enabled, alive=alive, tasks=tasks, auto_only=auto_only)
        if work is None:
            return None
        sess = last_session(t["entries"], spec.name, run_cwd) if spec.resume else None
        resume = sess is not None and sess[1] < spec.max_rounds_per_session
        sid = sess[0] if resume else str(uuid.uuid4())
        ctx = RunContext(home=home, project=project, task=task, role=spec.name, author=spec.author,
                         cwd=run_cwd, work=work, session_id=sid, resume=resume,
                         model=(t.get("plan_link") or {}).get("model"))
        try:
            proc = popen(spec.command(ctx), cwd=run_cwd, env=spec.env(ctx), stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        except OSError as e:
            raise SpawnFailed(str(e)) from e
        box.update(proc=proc, ctx=ctx)
        fields: Dict[str, Any] = {"pid": proc.pid, "session_id": sid, "resumed": resume}
        if work.get("entry"):
            fields["work"] = {"kind": work["kind"], "entry_id": work["entry"].get("entry_id")}
        else:
            fields["work"] = {"kind": work["kind"]}
        if work.get("stuck"):
            fields["work"]["stuck"] = list(work["stuck"])
        if ctx.model:
            fields["model"] = ctx.model
        return fields

    try:
        started = eng.start_run(task, spec.name, launch, timeout=spec.timeout, author=spec.author,
                                cwd=run_cwd, max_per_cwd=spec.max_per_cwd, alive=alive)
    except RunConflictError as e:
        return {**out, "skipped": str(e)}
    except SpawnFailed as e:
        return {**out, "ok": False, "outcome": "error", "subtype": "spawn_failed", "result": str(e)}
    except BaseException:
        if "proc" in box:  # spawned, but AGENT_STARTED was not written: don't leave it running
            kill_group(box["proc"], signal.SIGKILL)
            box["proc"].wait()
        raise
    if started is None:
        return {**out, "skipped": "nothing to do"}

    proc, ctx = box["proc"], box["ctx"]
    key = (project, task, spec.name)
    if live is not None:
        live.add(key, proc)
        if live.abandoning.is_set():  # shutdown began between Popen and add: kill_all missed it
            kill_group(proc, signal.SIGKILL)
    t0 = time.time()
    try:
        res, timed_out = _wait(proc, spec.timeout)
    finally:
        if live is not None:
            live.discard(key)

    if timed_out:
        outcome = "timeout"
    elif live is not None and live.abandoning.is_set() and proc.returncode != 0:
        outcome = "abandoned"
    elif not res.get("is_error") and _progressed(eng, task, started["entry_id"]):
        outcome = "ok"
    else:
        outcome = "error"
    sid = res.get("session_id") or ctx.session_id
    cost = res.get("total_cost_usd")
    seconds = round(time.time() - t0, 1)
    finished = eng.finish_run(task, started["entry_id"], outcome, session_id=sid, cost_usd=cost,
                              data={"subtype": res.get("subtype"), "seconds": seconds,
                                    "returncode": proc.returncode})
    return {**out, "ran": True, "ok": outcome == "ok", "outcome": outcome, "work": started.get("work"),
            "started": started["entry_id"], "finished": finished, "session_id": sid, "resumed": ctx.resume,
            "subtype": res.get("subtype"), "cost_usd": cost or 0.0, "seconds": seconds,
            "result": res.get("result")}


def log_run(out: Dict[str, Any]) -> None:
    where = f"{out.get('project')}:{out.get('task')}"
    if not out.get("ran"):
        if out.get("subtype") == "spawn_failed":
            log.error("%s %s: could not start: %s", out.get("role"), where, out.get("result"))
        elif out.get("skipped") and out["skipped"] != "nothing to do":
            log.info("%s %s: skipped (%s)", out.get("role"), where, out["skipped"])
        return
    log.info("%s %s: %s %s session=%s %s $%.4f %.0fs", out.get("role"), where, out.get("outcome"),
             (out.get("work") or {}).get("entry_id") or (out.get("work") or {}).get("kind"),
             (out.get("session_id") or "")[:8], "resumed" if out.get("resumed") else "new",
             out.get("cost_usd") or 0, out.get("seconds") or 0)


__all__ = ["LiveRuns", "RoleSpec", "RunContext", "SpawnFailed", "kill_group", "log_run", "run_round",
           "REVIEWER"]
