"""Run one externally assigned agent process, record it, wait, and record its outcome.

    start   BlastEngine.start_run: under the board's LOCK_EX, launch the assigned
            process (new process group) and append AGENT_STARTED
    wait    until the process exits, or kill its whole process group at the timeout
    finish  BlastEngine.finish_run: append AGENT_FINISHED with the outcome

The scheduler selects work and enforces its concurrency limits before calling this
runner. The board lock orders writes; it does not assign or reserve tasks.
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

from ..core import BlastEngine
from ..core.runs import DEFAULT_TIMEOUT, Alive, pid_alive
from .policy import DEFAULT_MAX_ATTEMPTS, REVIEWER, open_work

log = logging.getLogger("blast.agents")

# Phrases in the Claude Code result text that indicate a retriable capacity problem
# (billing/credits exhausted, rate limits). Stored in AGENT_FINISHED data so attempt
# counting can skip them.
_BILLING_PHRASES = ("out of credits", "credit balance", "billing", "payment", "usage limit",
                    "quota exceeded", "insufficient credits", "account has run out",
                    "5-hour limit", "hour limit", "rate limit", "resets ", "too many requests")
RUN_RESULT_MAX_CHARS = 1200


class _CostFilter(logging.Filter):
    """Inject run metadata onto every blast.agents LogRecord so the format string can reference it."""
    def filter(self, record: logging.LogRecord) -> bool:
        for attr, default in (("cost_usd", "-"), ("elapsed", "-"), ("role", "-"), ("topic", "-")):
            if not hasattr(record, attr):
                setattr(record, attr, default)
        return True


log.addFilter(_CostFilter())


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


@dataclass(frozen=True)
class RunAssignment:
    """Work already selected and approved by the scheduler."""
    task: str
    cwd: str
    work: Dict[str, Any]
    plan_entry_id: Optional[str] = None
    step_id: Optional[str] = None
    model: Optional[str] = None


@dataclass
class RoleSpec:
    """How to run one role: its identity, how to start its process, and its limits."""
    name: str
    author: str
    command: Callable[[RunContext], List[str]]
    env: Callable[[RunContext], Dict[str, str]] = field(default=lambda ctx: dict(os.environ))
    timeout: float = DEFAULT_TIMEOUT
    max_running: int = 1           # across all projects, enforced by the dispatcher
    max_per_cwd: int = 1           # per working directory, enforced by the dispatcher
    max_attempts: int = DEFAULT_MAX_ATTEMPTS          # runs per piece of work before giving up until the board moves
    max_rounds_per_session: int = 50
    resume: bool = True            # resume the role's last good session on the task; the planner starts fresh
    model: Optional[str] = None    # the role's default model (None: Claude Code's own); a plan step may name another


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
            # Preserve stderr alongside the parsed JSON so callers can log it when result is empty.
            if stderr and not res.get("result"):
                res = {**res, "result": stderr[-2000:]}
            return res, False
    except (TypeError, ValueError):
        pass
    return {"is_error": True, "subtype": f"exit_{proc.returncode}",
            "result": (stderr or stdout or "")[-2000:]}, False


def _brief(e: Dict[str, Any]) -> str:
    """One written entry, as the server log shows it: `RESOLVE_TASK t2.4 RESOLVED`."""
    act, eid = e.get("action"), e.get("entry_id")
    if act == "STEP_START":
        return f"STEP_START {e.get('step')} ({e.get('role')})"
    tag = {"DECIDER_CHECK": e.get("verdict"), "RESOLVE_TASK": e.get("status"), "PLAN": e.get("decision"),
           "CRITIQUE": e.get("critique_type"), "REPORT": e.get("step"), "BLOCKED": e.get("step")}.get(act)
    return f"{act} {eid}" + (f" {tag}" if tag else "")


def run_assignment(
    home: Path,
    project: str,
    assignment: RunAssignment,
    spec: RoleSpec,
    *,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    live: Optional[LiveRuns] = None,
) -> Dict[str, Any]:
    """Execute scheduler-approved work and record the process lifecycle.

    This function does not choose or validate the assignment and does not write
    scheduler state such as STEP_START. AGENT_STARTED and AGENT_FINISHED are durable
    board records; callers may use the returned result as a prompt to rescan.
    """
    home = Path(home)
    task = assignment.task
    cwd = str(Path(assignment.cwd).expanduser().resolve())
    work = assignment.work
    out: Dict[str, Any] = {"project": project, "task": task, "role": spec.name, "ran": False}
    eng = BlastEngine(str(home), project=project)
    box: Dict[str, Any] = {}

    def launch(t: Dict[str, Any], tasks: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        sess = eng.last_run_session(task, spec.name, cwd, entries=t["entries"]) if spec.resume else None
        resume = sess is not None and sess[1] < spec.max_rounds_per_session
        sid = sess[0] if resume else str(uuid.uuid4())
        ctx = RunContext(home=home, project=project, task=task, role=spec.name, author=spec.author,
                         cwd=cwd, work=work, session_id=sid, resume=resume, model=assignment.model)
        try:
            proc = popen(spec.command(ctx), cwd=cwd, env=spec.env(ctx), stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        except OSError as e:
            raise SpawnFailed(str(e)) from e
        box.update(proc=proc, ctx=ctx)
        fields: Dict[str, Any] = {"pid": proc.pid, "session_id": sid, "resumed": resume,
                                  "work": {"kind": work.get("kind")}}
        if work.get("entry"):
            fields["work"]["entry_id"] = work["entry"].get("entry_id")
        if work.get("failed"):
            fields["work"]["failed"] = list(work["failed"])
        model = assignment.model or spec.model
        if model:
            fields["model"] = model
        return fields

    try:
        started = eng.start_run(task, spec.name, launch, timeout=spec.timeout, author=spec.author,
                                cwd=cwd, plan_entry_id=assignment.plan_entry_id, step_id=assignment.step_id)
    except SpawnFailed as e:
        return {**out, "ok": False, "outcome": "error", "subtype": "spawn_failed", "result": str(e)}
    except BaseException:
        if "proc" in box:
            kill_group(box["proc"], signal.SIGKILL)
            box["proc"].wait()
        raise

    ctx = box["ctx"]
    proc = box["proc"]
    log.info("run %s: started pid=%s", started["entry_id"], started.get("pid"),
             extra={"role": _who(spec.name, started.get("model")), "topic": f"{project}:{task}"})
    key = (project, task, assignment.step_id, started["entry_id"])
    if live is not None:
        live.add(key, proc)
        if live.abandoning.is_set():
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
    elif not res.get("is_error"):
        outcome = "ok"
    else:
        outcome = "error"
    sid = res.get("session_id") or ctx.session_id
    cost = res.get("total_cost_usd")
    seconds = round(time.time() - t0, 1)
    result_text = str(res.get("result") or "")
    billing = outcome == "error" and any(p in result_text.lower() for p in _BILLING_PHRASES)
    usage, models = _usage(res), _models(res)
    finished = eng.finish_run(task, started["entry_id"], outcome, session_id=sid, cost_usd=cost,
                              data={"subtype": res.get("subtype"), "seconds": seconds,
                                    "returncode": proc.returncode,
                                    **({"result": (
                                        result_text[:RUN_RESULT_MAX_CHARS - len("\n[truncated]")] + "\n[truncated]"
                                        if len(result_text) > RUN_RESULT_MAX_CHARS
                                        else result_text
                                    )} if result_text else {}),
                                    **({"usage": usage} if usage else {}),
                                    **({"models": models} if models else {}),
                                    **({"billing_error": True} if billing else {})})
    try:
        wrote = [_brief(e) for e in eng.run_entries(task, started["entry_id"])]
    except Exception:  # noqa: BLE001 - only for the log
        wrote = []
    return {**out, "ran": True, "ok": outcome == "ok", "outcome": outcome, "work": started.get("work"),
            "model": started.get("model"),
            "started": started["entry_id"], "finished": finished, "session_id": sid, "resumed": ctx.resume,
            "subtype": res.get("subtype"), "cost_usd": cost or 0.0, "seconds": seconds,
            "usage": usage, "models": models, "result": res.get("result"), "wrote": wrote}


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
    manager_enabled: bool = True,
    expected_step: Optional[str] = None,
    reserved_steps: Optional[Any] = None,
) -> Dict[str, Any]:
    """Transitional adapter: choose work using the legacy policy, then run it.

    The scheduler migration will replace this entry point with ``run_assignment``.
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

    tasks = eng.get_blackboard_state()["tasks"]
    task_state = tasks.get(task)
    if task_state is None:
        return {**out, "skipped": f"unknown task {task!r}"}
    candidate = None
    if task_state.get("auto"):
        candidate = open_work(task_state, spec.name, max_attempts=spec.max_attempts,
                              reviewer_enabled=reviewer_enabled, alive=alive, tasks=tasks,
                              auto_only=auto_only, manager_enabled=manager_enabled,
                              reserved_steps=reserved_steps)
        if candidate is None:
            return {**out, "skipped": "nothing to do"}
    candidate_step = (candidate.get("step") or {}).get("id") if candidate else None
    if expected_step is not None and candidate_step != expected_step:
        return {**out, "skipped": "step is no longer due"}
    step_spec = (candidate or {}).get("step")
    plan_entry_id = (candidate or {}).get("plan_entry")

    box: Dict[str, Any] = {}

    def launch(t: Dict[str, Any], tasks: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        work = open_work(t, spec.name, max_attempts=spec.max_attempts,
                         reviewer_enabled=reviewer_enabled, alive=alive, tasks=tasks, auto_only=auto_only,
                         manager_enabled=manager_enabled, reserved_steps=reserved_steps)
        if work is None:
            return None
        current_step = (work.get("step") or {}).get("id")
        if candidate is not None and (current_step != candidate_step or work.get("plan_entry") != plan_entry_id):
            return None
        sess = eng.last_run_session(task, spec.name, run_cwd, entries=t["entries"]) if spec.resume else None
        resume = sess is not None and sess[1] < spec.max_rounds_per_session
        sid = sess[0] if resume else str(uuid.uuid4())
        ctx = RunContext(home=home, project=project, task=task, role=spec.name, author=spec.author,
                         cwd=run_cwd, work=work, session_id=sid, resume=resume,
                         model=(work.get("step") or {}).get("model"))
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
        if work.get("failed"):
            fields["work"]["failed"] = list(work["failed"])
        model = ctx.model or spec.model
        if model:
            fields["model"] = model
        return fields

    try:
        started = eng.start_run(task, spec.name, launch, timeout=spec.timeout, author=spec.author,
                                cwd=run_cwd, plan_entry_id=plan_entry_id, step_id=candidate_step)
    except SpawnFailed as e:
        return {**out, "ok": False, "outcome": "error", "subtype": "spawn_failed", "result": str(e)}
    except BaseException:
        if "proc" in box:  # spawned, but AGENT_STARTED was not written: don't leave it running
            kill_group(box["proc"], signal.SIGKILL)
            box["proc"].wait()
        raise
    if started is None:
        return {**out, "skipped": "nothing to do"}

    # For step runs, write STEP_START now (right after AGENT_STARTED, before the process does any work)
    ctx = box["ctx"]
    if step_spec is not None:
        plan_entries = [e for e in eng.get_blackboard_state(task)["entries"]
                        if e.get("action") == "PLAN" and e.get("decision") == "plan"]
        if plan_entries:
            plan_e = plan_entries[-1]
            stages = plan_e.get("stages") or []
            stage_index = next((i for i, s in enumerate(stages)
                                for st in s.get("steps", []) if st.get("id") == step_spec["id"]), 0)
            stage = stages[stage_index] if stage_index < len(stages) else {}
            try:
                eng.start_step(task, step_spec["id"], plan_entry_id=plan_e["entry_id"],
                                stage_id=stage.get("id", "s1"), stage_index=stage_index,
                                role=step_spec.get("role", spec.name), model=step_spec.get("model"),
                                author=spec.author)
            except Exception:  # noqa: BLE001 - if STEP_START fails, don't abort the run
                log.warning("run %s: could not write STEP_START for step %s", started["entry_id"],
                            step_spec.get("id"), exc_info=True)

    proc = box["proc"]
    log.info("run %s: started pid=%s", started["entry_id"], started.get("pid"),
             extra={"role": _who(spec.name, started.get("model")), "topic": f"{project}:{task}"})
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
    elif not res.get("is_error") and eng.run_made_progress(task, started["entry_id"]):
        outcome = "ok"
    else:
        outcome = "error"
    sid = res.get("session_id") or ctx.session_id
    cost = res.get("total_cost_usd")
    seconds = round(time.time() - t0, 1)
    result_text = str(res.get("result") or "")
    billing = outcome == "error" and any(p in result_text.lower() for p in _BILLING_PHRASES)
    usage, models = _usage(res), _models(res)
    finished = eng.finish_run(task, started["entry_id"], outcome, session_id=sid, cost_usd=cost,
                              data={"subtype": res.get("subtype"), "seconds": seconds,
                                    "returncode": proc.returncode,
                                    **({"result": (
                                        result_text[:RUN_RESULT_MAX_CHARS - len("\n[truncated]")] + "\n[truncated]"
                                        if len(result_text) > RUN_RESULT_MAX_CHARS
                                        else result_text
                                    )} if result_text else {}),
                                    **({"usage": usage} if usage else {}),
                                    **({"models": models} if models else {}),
                                    **({"billing_error": True} if billing else {})})
    try:
        wrote = [_brief(e) for e in eng.run_entries(task, started["entry_id"])]
    except Exception:  # noqa: BLE001 - only for the log
        wrote = []
    return {**out, "ran": True, "ok": outcome == "ok", "outcome": outcome, "work": started.get("work"),
            "model": started.get("model"),
            "started": started["entry_id"], "finished": finished, "session_id": sid, "resumed": ctx.resume,
            "subtype": res.get("subtype"), "cost_usd": cost or 0.0, "seconds": seconds,
            "usage": usage, "models": models, "result": res.get("result"), "wrote": wrote}


def _usage(res: Dict[str, Any]) -> Dict[str, int]:
    """Token counts of a run from Claude Code's JSON result: ``in`` (uncached input), ``cache_write``,
    ``cache_read`` and ``out``. Empty when the result carries none."""
    u = res.get("usage")
    if not isinstance(u, dict):
        return {}
    keys = (("in", "input_tokens"), ("cache_write", "cache_creation_input_tokens"),
            ("cache_read", "cache_read_input_tokens"), ("out", "output_tokens"))
    return {k: int(u[src]) for k, src in keys if isinstance(u.get(src), (int, float)) and not isinstance(u.get(src), bool)}


def _models(res: Dict[str, Any]) -> Dict[str, float]:
    """The models Claude Code actually used and what each cost (``modelUsage`` of its JSON result):
    the configured ``--model`` may not be the one that ran."""
    mu = res.get("modelUsage")
    if not isinstance(mu, dict):
        return {}
    return {str(m): round(float(v.get("costUSD") or 0), 4) for m, v in mu.items() if isinstance(v, dict)}


def _who(role: Any, model: Optional[str]) -> str:
    """`planner[opus]`: the role and the model it ran on (none when Claude Code picks)."""
    return f"{role}[{model}]" if model else f"{role}"


def _error_detail(result: str) -> str:
    """Best single-line summary of a Claude Code error result string."""
    text = result.strip()
    # Try each line: if it parses as JSON and has a message field, use that.
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                msg = (obj.get("error") or {}).get("message") or obj.get("message") or obj.get("result")
                if msg:
                    return str(msg)
        except ValueError:
            pass
        return line  # last non-empty line as fallback
    return text[:200]


def log_run(out: Dict[str, Any]) -> None:
    role = _who(out.get("role"), out.get("model"))
    topic = f"{out.get('project')}:{out.get('task')}"
    if not out.get("ran"):
        if out.get("subtype") == "spawn_failed":
            log.error("could not start: %s", out.get("result"),
                      extra={"role": role, "topic": topic})
        elif out.get("skipped") and out["skipped"] != "nothing to do":
            log.info("skipped (%s)", out["skipped"],
                     extra={"role": role, "topic": topic})
        return
    # The run as the board and the dashboard show it: AGENT_STARTED..AGENT_FINISHED, and every
    # entry it wrote in between. Why it was started comes last.
    work = out.get("work") or {}
    why = work.get("kind", "?") + (f" {work['entry_id']}" if work.get("entry_id") else "")
    wrote = ", ".join(out.get("wrote") or []) or "nothing"
    outcome = out.get("outcome")
    cost = out.get("cost_usd") or 0.0
    fields = {"role": role, "topic": topic,
              "cost_usd": f"${cost:.4f}", "elapsed": f"{out.get('seconds') or 0:.0f}s"}
    _log = log.error if outcome not in ("ok", "skipped", None) else log.info
    u = out.get("usage") or {}
    tokens = (f" tokens in={u.get('in', 0)} cache_write={u.get('cache_write', 0)} "
              f"cache_read={u.get('cache_read', 0)} out={u.get('out', 0)}") if u else ""
    _log("run %s..%s: %s, wrote %s (%s, session %s %s)%s",
         out.get("started"), out.get("finished"), outcome,
         wrote, why, (out.get("session_id") or "")[:8],
         "resumed" if out.get("resumed") else "new",
         tokens + (f" models={','.join(out['models'])}" if out.get("models") else ""),
         extra=fields)
    if outcome not in ("ok", "skipped", None) and out.get("result"):
        log.error("error detail: %s", _error_detail(str(out["result"])),
                  extra={"role": role, "topic": topic})


__all__ = ["LiveRuns", "RoleSpec", "RunAssignment", "RunContext", "SpawnFailed", "kill_group", "log_run",
           "run_assignment", "run_round", "REVIEWER"]
