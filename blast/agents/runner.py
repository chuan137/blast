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
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Set, Tuple

from . import isolation
from ..core import BlastEngine, report_commit, telemetry
from ..setup import config
from ..core.delegation import run_start
from ..policy.home_policy import ISOLATED
from ..core.items import COMMENT, ItemRejected, items_of, start_sources
from ..policy import PermissionSnapshot, resolve, profile_capabilities, resolve_isolation, role_profile_name
from ..core.runs import AGENT_STARTED, RUN_ID_ENV, item_gits, pair_runs, turn_of
from ..core.worktree_lock import CwdLocked, cwd_tree_lock
from . import collect, compaction, gitsnap, ledger, procio, progress, proxycost, review
from . import usage as usage_ledger
from ..extract import interactive
from ..extract.native import Identity
from .limits import DEFAULT_MAX_ATTEMPTS
from .runs import DEFAULT_TIMEOUT, external_writer, last_session, lost_session
from .runtimes import ClaudeRuntime, EventDecoder, is_codex_srt, runtime_for
from .skills import role_skills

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
    work: Mapping[str, Any]
    session_id: str
    resume: bool
    model: Optional[str] = None  # the work item's model, if the item names one
    item: Optional[str] = None   # the work item key (``BLAST_ITEM``)
    effort: Optional[str] = None
    run_id: Optional[str] = None  # this run's AGENT_STARTED id (``BLAST_RUN_ID``)
    skill_dirs: Tuple[str, ...] = ()  # the role's skill directories (``RoleDef.skill_dirs``)
    scratch: Optional[Path] = None
    extra_reads: Tuple[Path, ...] = ()  # under SRT: granted read-only paths (``isolation.prepare``)
    plugin: Optional[Path] = None  # under SRT: the run root's copy of the role plugin (``isolation.prepare``)
    collect: Optional[collect.Plan] = None  # set at spawn: the run is collected natively
    # Set at spawn when the run's capture hook is silenced: its environment and the transcript's ends.
    quieted: Optional[Tuple[Mapping[str, str], Dict[str, int]]] = None
    capture_off: bool = False  # set at spawn: nothing of the run is to be collected (recorded on its start)
    increment: Optional[Mapping[str, Any]] = None  # a review's diff since its last one (``review.increment``)
    seen: Optional[Set[Tuple[str, str]]] = None  # what the resumed session read in full (``ledger.seen``)
    rebuild: bool = False  # a fresh run in place of a session that could not be resumed: send everything
    compacted: bool = False  # the resumed session was compacted: send this item's task and materials again
    compacted_at: float = 0.0  # what the session was sent before this time no longer counts as read
    disclosed: List[Dict[str, Any]] = field(default_factory=list)  # filled by the prompt builder
    preview: bool = False  # generate launch artifacts in memory
    # Prompt assembly runs inside the board lock. Reuse its snapshot without reopening the board.
    board_state: Optional[Mapping[str, Any]] = field(default=None, repr=False, compare=False)
    policy: Optional[PermissionSnapshot] = None  # the run's permissions (``policy.resolve``, as its runtime records it)


@dataclass(frozen=True)
class RunAssignment:
    """Work already selected and approved by the scheduler."""
    task: str
    cwd: str
    work: Mapping[str, Any]
    item: Optional[str] = None  # the work item key
    model: Optional[str] = None
    effort: Optional[str] = None
    fleet_digest: Optional[str] = None
    prompt_hash: Optional[str] = None
    form_version: Optional[int] = None
    isolation: Optional[str] = None  # none | srt, chosen apart from the model; None: not said (role or marker decide)

    def __post_init__(self) -> None:
        object.__setattr__(self, "work", _freeze(self.work))


def _was_isolated(entries, item: str) -> bool:
    """The item's last start was isolated: a retry or turn may not run it trusted."""
    _, previous = run_start(entries, item)
    policy = (previous or {}).get("sandbox_policy") or {}
    return policy.get("isolation") == "srt" or (policy.get("blast_home") or {}).get("mode") == "isolated"


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass
class RoleSpec:
    """How to run one role: its identity, how to start its process, and its limits."""
    name: str
    author: str
    command: Callable[[RunContext], List[str]]
    env: Callable[[RunContext], Dict[str, str]] = field(default=lambda ctx: dict(os.environ))
    timeout: float = DEFAULT_TIMEOUT
    max_running: int = 1           # per project, enforced by the scheduler
    max_per_cwd: int = 1           # per working directory, enforced by the scheduler
    max_attempts: int = DEFAULT_MAX_ATTEMPTS          # runs per piece of work before giving up until the board moves
    max_rounds_per_session: int = 50
    warm_start: bool = True        # a non-continuation start picks up the role's last good session on the task
    resume_within: Optional[float] = None  # ...only if it finished at most this many seconds ago (None: any age;
    #                                        automatic continuations then use CONTINUATION_TTL)
    model: Optional[str] = None    # the role's default model (None: Claude Code's own); a work item may name another
    writes: bool = False           # the role changes the working tree (one writing item runs at a time)
    directs: Optional[str] = None  # the task kind the role directs (set: a director role)
    effort: Optional[str] = None
    freeze_diff: bool = False      # the files its diff changed are frozen for the later writers of its container
    skill_dirs: Tuple[str, ...] = ()  # where the role's skills live (``RoleDef.skill_dirs``)


class LiveRuns:
    """Processes started by this runner and not yet reaped, so a server can kill them on shutdown.

    Shutdown has two phases. ``draining`` (grace window): live runs finish naturally and record their real
    outcome; a process spawned meanwhile is killed at once and recorded ``abandoned``. ``abandoning`` (set
    only when the live runs are about to be SIGKILLed): a non-zero exit is recorded ``abandoned``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: Dict[Any, subprocess.Popen] = {}
        self._stopped: Dict[Any, str] = {}  # key -> the outcome its run is to be finished with
        # Runs this runner will still finish: from AGENT_STARTED until its AGENT_FINISHED is written,
        # which outlives the process (git snapshot, proxy cost lookups). reconcile_runs skips them.
        self._owned: Set[Any] = set()
        self.abandoning = threading.Event()
        self.draining = threading.Event()

    def own(self, key: Any) -> None:
        with self._lock:
            self._owned.add(key)

    def release(self, key: Any) -> None:
        with self._lock:
            self._owned.discard(key)

    def owns(self, key: Any) -> bool:
        """True while this runner has run ``key`` and has not yet written its AGENT_FINISHED."""
        with self._lock:
            return key in self._owned

    def add(self, key: Any, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs[key] = proc

    def discard(self, key: Any) -> None:
        with self._lock:
            self._procs.pop(key, None)
            self._stopped.pop(key, None)

    def stop(self, key: Any, outcome: str) -> bool:
        """Kill the process group of run ``key``; its runner then finishes the run with
        ``outcome``. False when no such process is live here."""
        with self._lock:
            proc = self._procs.get(key)
            if proc is None:
                return False
            self._stopped[key] = outcome
        kill_group(proc, signal.SIGKILL)
        return True

    def stopped(self, key: Any) -> Optional[str]:
        with self._lock:
            return self._stopped.get(key)

    def kill_all(self, sig: int = signal.SIGTERM) -> int:
        with self._lock:
            procs = list(self._procs.values())
        for p in procs:
            kill_group(p, sig)
        return len(procs)

    def __len__(self) -> int:
        with self._lock:
            return len(self._procs)


# How old a session may be for an automatic continuation (a handoff or yield return) to resume it, when
# the role sets no ``resume_within``: past it the prompt cache is gone and reloading costs more than a fresh run.
CONTINUATION_TTL = 3600.0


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


def _wait(proc: subprocess.Popen, timeout: float,
          parse: Optional[Callable[[Optional[str], Optional[str], Optional[int]], Dict[str, Any]]] = None,
          *, decoder: Optional[EventDecoder] = None, collect: Optional[Callable[[str], None]] = None,
          lost: Optional[Callable[[], None]] = None,
          ) -> Tuple[Dict[str, Any], bool]:
    """Return (structured result, timed_out), always terminating and reaping the group.
    ``parse`` turns (stdout, stderr, returncode) into the result dict (the runtime's
    ``parse_result``; default: Claude's). A ``decoder`` (the runtime's, for one that streams events)
    reads stdout line by line instead and builds that dict itself; after a timeout it keeps what it
    had seen. ``collect`` gets every stdout line off the reading thread (``procio.LineSink``) and is
    no longer running when this returns; ``lost`` is called if a line never reached it (queue full,
    over the pipe reader's line limit) or made it raise."""
    sink = procio.LineSink(collect) if collect else None
    consumers = [c for c in (decoder.feed if decoder else None, sink.offer if sink else None) if c]

    def on_line(line: str) -> None:
        for consume in consumers:
            consume(line)

    skipped: List[bool] = []  # one entry per line the pipe reader gave up on

    try:
        stdout, stderr, timed_out = procio.drain(
            proc, timeout, kill=kill_group, on_line=on_line if consumers else None,
            on_skip=lambda: skipped.append(True),
            stdout_limit=procio.EVENT_TAIL if decoder else procio.STDOUT_LIMIT,
            on_stderr=decoder.feed_stderr if decoder else None)
    finally:
        _reap(proc)
        if sink:
            sink.close()
            if lost and (skipped or sink.dropped or sink.failed):
                lost()
    if timed_out:
        return {**(decoder.observed() if decoder else {}),
                "is_error": True, "subtype": "timeout", "result": ""}, True
    if decoder:
        return decoder.result(stdout, stderr, proc.returncode), False
    return (parse or ClaudeRuntime.parse_result)(stdout, stderr, proc.returncode), False


def _reap(proc: subprocess.Popen) -> None:
    """Stop stragglers, reap the leader, and close pipes even after a wait error."""
    try:
        kill_group(proc, signal.SIGKILL)
        proc.wait()
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


NO_CAPTURE_ENV = collect.NO_CAPTURE_ENV


def captured(cmd: List[str], env: Mapping[str, str]) -> List[str]:
    """``cmd`` run through ``blast wrap`` when it is Claude Code, so a scheduled session's turns reach
    the bus and the LTM pipeline the same way an interactive ``blast wrap -- claude`` session's do.

    wrap runs in the child's own process group (kill_group takes it and claude together), keeps
    claude's stdout (the JSON result the runner reads) and exit code, writes only to stderr, and
    publishes to the bus of the child's BLAST_HOME (or its BLAST_BUS_URL). Each run gets its own
    capture session id; the extractor records claude's session id beside it. Other commands (test
    fakes, codex), ``BLAST_NO_CAPTURE=1`` and ``BLAST_CAPTURE=native|off`` run as given."""
    if not cmd or Path(cmd[0]).name != "claude":
        return list(cmd)
    if shutil.which(cmd[0], path=env.get("PATH")) is None:
        return list(cmd)  # no claude to run: spawning it unwrapped fails at once (SpawnFailed), as it should
    if collect.mode(env) != collect.PROXY:
        return list(cmd)
    return [sys.executable, "-m", "blast.cli", "wrap", "--", *cmd]


def _cmd_prompt(cmd: List[str]) -> Optional[str]:
    """Extract the verbatim ``-p <prompt>`` argument from a built agent command, if present."""
    for i, arg in enumerate(cmd[:-1]):
        if arg in ("-p", "--print") and not cmd[i + 1].startswith("--"):
            return cmd[i + 1]
    return None


def _save_prompt(eng: BlastEngine, task: str, item: Optional[str], role: str, entries: List[Dict[str, Any]],
                 cmd: List[str], prompt_of: Callable[[List[str]], Optional[str]] = _cmd_prompt) -> Optional[str]:
    """Save the verbatim prompt from ``cmd`` into ``refs/<task>/<name>-<n>-prompt.md`` and return
    its relative ref path, or None if ``cmd`` carries no ``-p`` prompt or saving fails."""
    try:
        text = prompt_of(cmd)
        if not text:
            return None
        base = (item or role).replace("/", "_")
        n = sum(1 for e in entries if e.get("action") == AGENT_STARTED and e.get("item") == item) + 1
        rel = f"refs/{task}/{base}-{n}-prompt.md"
        path = eng.resolve_ref_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.rstrip("\n") + "\n", encoding="utf-8")
        return rel
    except Exception:
        log.exception("task %s item %s: failed to save prompt snapshot", task, item)
        return None


def _spawn(ctx: RunContext, spec: RoleSpec, popen: Callable[..., subprocess.Popen],
           cmd: Optional[List[str]] = None, isolated=None) -> subprocess.Popen:
    """Start the run's process: in its runtime's cwd (Codex: the scratch run dir) with the
    environment the runtime needs (Codex: its own CODEX_HOME), stdin closed. An isolated run takes
    neither the role's environment nor the runtime's: ``isolation`` builds all of it. The capture is
    chosen from the role's (host) environment either way; a natively collected run gets ``ctx.collect``."""
    try:
        rt = runtime_for(ctx.model or spec.model)
        ctx.collect = ctx.quieted = None
        host = spec.env(ctx)
        chosen = collect.mode(host)
        ctx.capture_off = chosen == collect.OFF
        built = spec.command(ctx) if cmd is None else cmd
        # An isolated run bypasses the capture proxy. A runtime that recovers usage only through that
        # proxy (``isolated_native``) is collected natively instead, unless the capture is off.
        native = chosen == collect.NATIVE or (
            bool(isolated) and chosen != collect.OFF and getattr(rt, "isolated_native", False))
        streaming = rt.streaming(built) if native else None
        if isolated:
            command, env = isolation.wrap(ctx, isolated, built if streaming is None else streaming)
        else:
            env = rt.prepare_env(ctx, host)
            env.pop(collect.COLLECTED_ENV, None)
            if chosen == collect.OFF:  # also quiets a ``blast hook capture`` in the agent's settings
                env[collect.NO_CAPTURE_ENV] = "1"
            if ctx.run_id:  # binds the process's board writes to this run (BlastEngine._check_run)
                env[RUN_ID_ENV] = ctx.run_id
            if streaming is not None:
                env[collect.COLLECTED_ENV] = collect.COLLECTOR
                command = streaming
            else:
                command = captured(built, env) if rt.wraps_capture else built
        if streaming is not None and ctx.run_id:
            ctx.collect = collect.Plan(prompt=rt.prompt_of(built) or "", turns=not isolated,
                                       bus_url=host.get(collect.BUS_URL_ENV))
        if not isolated and rt.wraps_capture and (chosen == collect.OFF or streaming is not None):
            ctx.quieted = (env, _transcript_sizes(ctx.session_id, env))
        return popen(command, cwd=rt.spawn_cwd(ctx), env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    except Exception as e:
        raise SpawnFailed(str(e)) from e


def _transcript_sizes(sid: Optional[str], env: Mapping[str, str]) -> Dict[str, int]:
    try:
        return interactive.transcript_sizes(sid or "", env)
    except OSError:
        log.warning("session %s: transcript not measured", sid, exc_info=True)
        return {}


def _mark_quieted(home: Path, ctx: RunContext, sids: Set[str], collector: Optional[collect.Collector]) -> None:
    """A run whose capture hook was silenced: keep the hook from sending its turns after a later resume.
    A natively collected run keeps from it only what was published."""
    if ctx.quieted is None:
        return
    env, since = ctx.quieted
    messages = None  # off: nothing of the run is ever sent
    if ctx.collect is not None:
        messages = collector.sent_messages if collector else set()
    for sid in filter(None, sids):
        try:
            interactive.mark_collected(sid, state_dir=Path(home) / interactive.STATE_DIR, env=env, since=since,
                                       messages=messages, run=_identity(ctx))
        except Exception:  # never touches the run
            log.exception("run %s: session %s not marked as collected", ctx.run_id, sid)


class _Choice(NamedTuple):
    """The session a run would resume, and the kind of turn that decided it."""
    sess: Optional[Tuple[str, int]]
    resume: bool
    cannot_resume: Optional[str]
    reply: Any
    comment: bool
    turn: bool
    yielded: bool
    handoff: bool


def _select_session(t: Mapping[str, Any], assignment: RunAssignment, spec: RoleSpec, rt: Any, cwd: str,
                    role_def: Any, now: Optional[float] = None,
                    home: Optional[Path] = None) -> _Choice:
    """``now``: the time the session ages are measured at (None: the present).
    ``home``: when given, enables the planner-over-threshold fresh-session mechanism."""
    work = assignment.work
    reply = work.get("reply") if assignment.item else None
    comment = is_comment(work) and reply is not None
    message = (work.get("why") or {}).get("kind") == "message"
    turn = comment or bool(not message and reply and reply.get("pending") and reply.get("ran"))
    yielded = work.get("yielded") is not None and not comment
    handoff = work.get("handoff") is not None and not comment
    cannot_resume = None
    by = work.get("by")
    fresh = bool(turn and reply.get("fresh"))
    if comment:  # a comment turn resumes the latest session of the asking item (by), else of its own item
        target = by or assignment.item
        sess = None if fresh else last_session(t["entries"], spec.name, cwd, item=target, failed=True,
                                                now=now, runtime=rt.name)
        if sess is None and by and not fresh:
            cannot_resume = (f"question {assignment.item}: the item that asked it ({by}) has no "
                             f"session of {spec.name} in {cwd} to resume; reply with fresh to start a new session")
        resume = sess is not None
    elif spec.directs and assignment.item and (turn or not (yielded or handoff)):
        # Continuations stay with their item. A new director turn may inherit an earlier session.
        sess = (None if fresh or not spec.warm_start
                else last_session(t["entries"], spec.name, cwd, item=assignment.item, failed=True,
                                  director=not turn, max_age=spec.resume_within, now=now, runtime=rt.name,
                                  skip_lost=not turn,
                                  model=(assignment.model or spec.model) if spec.resume_within is not None else None))
        resume = sess is not None
        # Planner-only: when the previous session's context exceeds the threshold, open a fresh session
        # instead of resuming (which would trigger /compact). config=off or threshold=0 disables this.
        if resume and sess is not None and spec.name == "planner" and home is not None:
            try:
                _values = config.values(config.read_config(home))
                _threshold = _values["session.compact_ctx_tokens"]
                if _values["session.compact"] and _threshold:
                    _entries = t.get("entries") or []
                    _ctx = compaction.last_ctx_tokens(_entries, sess[0], compaction.compacted_at(home, sess[0]))
                    if _ctx >= _threshold:
                        resume = False
            except Exception:
                pass  # config failures never block a run
    elif turn or yielded or handoff:  # a continuation (a reply turn, a resume after a yield or a delegation): the item's
        # latest session whatever its outcome, unless the reply asks for a fresh one. A person's reply resumes
        # it at any age; an automatic continuation only within the TTL, else it starts fresh.
        ttl = None if turn else CONTINUATION_TTL if spec.resume_within is None else spec.resume_within
        sess = None if fresh else last_session(t["entries"], spec.name, cwd, item=assignment.item, failed=True,
                                                max_age=ttl, now=now, runtime=rt.name, skip_lost=not turn)
        if sess is None and turn and not fresh:  # a person expects the session; a lost one after a yield
            # alone starts fresh, handed the return
            cannot_resume = (f"item {assignment.item} has no session of {spec.name} in {cwd} to resume; "
                             f"reply with fresh to start a new session")
        resume = sess is not None
    else:  # a reviewer only picks up its own item's session: another review's context is not its material
        own = assignment.item if profile_capabilities(role_def.profile_spec) == "reviewer" else None
        sess = (last_session(t["entries"], spec.name, cwd, item=own, max_age=spec.resume_within, now=now, runtime=rt.name,
                             model=(assignment.model or spec.model) if spec.resume_within is not None else None)
                if spec.warm_start else None)
        resume = sess is not None and sess[1] < spec.max_rounds_per_session
    return _Choice(sess, resume, cannot_resume, reply, comment, turn, yielded, handoff)


def _wants_isolation(t: Mapping[str, Any], assignment: RunAssignment, role_def: Any, model: Optional[str]) -> bool:
    on_board = items_of(t.get("entries") or []).get(assignment.item) if assignment.item else None
    # A stored old ``codex-srt`` model still counts as a recorded srt (fail closed); no new one is accepted.
    return resolve_isolation(
        model, history=is_codex_srt(model) or bool(
            assignment.item and _was_isolated(t.get("entries") or [], assignment.item)),
        item=on_board.isolation if on_board else None, role=role_def.isolation,
        assignment=assignment.isolation) == "srt"


def _compact_before_resume(eng: BlastEngine, home: Path, project: str, assignment: RunAssignment, spec: RoleSpec,
                           rt: Any, author: str, cwd: str, popen: Callable[..., subprocess.Popen],
                           live: Optional[LiveRuns]) -> Optional[Dict[str, Any]]:
    """Compact the session this run would resume when its context has reached the threshold. Runs before
    the claim, so never under the board lock. Returns ``{sid, selected_at, record}`` after a success; None
    when nothing was compacted. A failure of any kind leaves the run as it would have been."""
    task, work = assignment.task, assignment.work
    if rt.name != "claude" or is_comment(work):
        return None
    try:
        values = config.values(config.read_config(home))
        threshold = values["session.compact_ctx_tokens"]
        if not values["session.compact"] or not threshold or (
                live is not None and (live.draining.is_set() or live.abandoning.is_set())):
            return None
        t = eng.get_blackboard_state(task)
        snapshot = eng.task_fleet_snapshot(task)
        role_def = snapshot[0].roles.get(spec.name) if snapshot else None
        if role_def is None:  # a task that never ran has no session
            return None
        selected_at = time.time()
        choice = _select_session(t, assignment, spec, rt, cwd, role_def, now=selected_at, home=home)
        model = assignment.model or spec.model
        if not choice.resume or _wants_isolation(t, assignment, role_def, model):
            return None
        sid = choice.sess[0]
        entries = t.get("entries") or []
        before = compaction.last_ctx_tokens(entries, sid, compaction.compacted_at(home, sid))
        if before < threshold:
            return None
        ctx = RunContext(home=home, project=project, task=task, role=spec.name, author=author, cwd=cwd,
                         work=work, session_id=sid, resume=True, model=assignment.model, item=assignment.item,
                         effort=assignment.effort or spec.effort, skill_dirs=spec.skill_dirs, board_state=t)
        t0 = time.monotonic()
        proc = _spawn(ctx, spec, popen, cmd=rt.compact_command(sid, model))
        key = ("compact", project, task, sid)
        try:
            if live is not None:
                live.add(key, proc)
            res, timed_out = _wait(proc, values["session.compact_timeout"], rt.parse_compaction)
        finally:
            if live is not None:
                live.discard(key)
            _mark_quieted(eng.root, ctx, {sid}, None)
        if timed_out or not res.get("ok"):
            log.warning("task %s: session %s not compacted (%s); resuming it as it is", task, sid,
                        "timeout" if timed_out else f"exit {res.get('returncode')}: {res.get('error')}")
            return None
        compaction.mark(home, sid, time.time())
        record = {"before": res.get("before", before), "seconds": round(time.monotonic() - t0, 1),
                  **({"after": res["after"]} if "after" in res else {})}
        return {"sid": sid, "selected_at": selected_at, "record": record}
    except Exception:  # compaction never stops a run
        log.exception("task %s item %s: session not compacted", task, assignment.item)
        return None


def run(home: Path, project: str, assignment: RunAssignment, spec: RoleSpec, **kw: Any) -> Dict[str, Any]:
    """Execute scheduler-approved work (see ``_run``), tracking it as live on its cwd so overlapping
    runs in one worktree are recorded as ``shared``. The tree is held shared from before its first
    snapshot until the run is finished; nothing starts while Buddy writes there."""
    cwd = str(Path(assignment.cwd).expanduser().resolve())
    lock = cwd_tree_lock(Path(home), cwd, exclusive=False)
    try:
        lock.__enter__()
    except CwdLocked:
        return {"project": project, "task": assignment.task, "role": spec.name, "ran": False,
                "skipped": "cwd locked by buddy"}
    tok = _track(cwd, writes=spec.writes)
    try:
        # A claim could have taken the tree since scheduler admission. External writers
        # take this lock exclusively for admission, so none can start after this check.
        if spec.writes:
            held = external_writer(Path(home), cwd)
            if held:
                return {"project": project, "task": assignment.task, "role": spec.name,
                        "ran": False, "skipped": held}
        with ExitStack() as resources:
            return _run(home, project, assignment, spec, resources=resources, _tok=tok, **kw)
    finally:
        _untrack(tok)
        lock.__exit__(None, None, None)


def _run(
    home: Path,
    project: str,
    assignment: RunAssignment,
    spec: RoleSpec,
    *,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    live: Optional[LiveRuns] = None,
    validate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    resources: ExitStack,
    _tok: int = 0,
) -> Dict[str, Any]:
    """Execute scheduler-approved work and record the process lifecycle.

    This function does not choose or validate the assignment and does not write
    scheduler state. AGENT_STARTED and AGENT_FINISHED are durable
    board records; callers may use the returned result as a prompt to rescan.
    """
    home = Path(home)
    task = assignment.task
    cwd = str(Path(assignment.cwd).expanduser().resolve())
    work = assignment.work
    out: Dict[str, Any] = {"project": project, "task": task, "role": spec.name, "ran": False}
    eng = BlastEngine(str(home), project=project)
    box: Dict[str, Any] = {}
    rt = runtime_for(assignment.model or spec.model)  # the run's runtime: its sessions alone may be resumed
    author = rt.author(spec.author)

    compacted = _compact_before_resume(eng, home, project, assignment, spec, rt, author, cwd, popen, live)
    # Select as of the compaction's own choice: the time it took must not age the session out.
    selected_at = compacted["selected_at"] if compacted else None
    base = gitsnap.tree(cwd)

    def launch(t: Dict[str, Any], tasks: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        snapshot = eng.task_fleet_snapshot(task)
        if snapshot is None:
            snapshot = eng.pin_task_fleet(task, eng.fleet())
        fleet, fleet_digest = snapshot
        role_def = fleet.roles.get(spec.name)
        if role_def is None:
            raise SpawnFailed(f"role {spec.name!r} is missing from the task's pinned fleet")
        if assignment.fleet_digest is not None and assignment.fleet_digest != fleet_digest:
            raise SpawnFailed("task fleet snapshot changed before the agent run could start")
        if assignment.prompt_hash is not None and assignment.prompt_hash != role_def.prompt_hash:
            raise SpawnFailed("task role prompt changed before the agent run could start")
        if assignment.form_version is not None and assignment.form_version != role_def.form_version:
            raise SpawnFailed("task role form changed before the agent run could start")

        choice = _select_session(t, assignment, spec, rt, cwd, role_def, now=selected_at, home=home)
        sess, resume, cannot_resume = choice.sess, choice.resume, choice.cannot_resume
        reply, comment, turn = choice.reply, choice.comment, choice.turn
        yielded, handoff = choice.yielded, choice.handoff
        sid = sess[0] if resume else str(uuid.uuid4())
        if assignment.item and not comment:  # the item's git so far: this turn's diff accumulates onto it
            box["prev_git"] = item_gits(t["entries"]).get(assignment.item)
            box["turn_no"] = 1 + sum(1 for r in pair_runs(t["entries"], item=assignment.item)
                                     if r["finished"] is not None and not turn_of(r["started"].get("work")))
        increment = None
        if profile_capabilities(role_def.profile_spec) == "reviewer" and assignment.item and base and not comment:
            increment = review.increment(eng, t, cwd, task, assignment.item, base,
                                         [a.get("item") for a in work.get("after") or ()])
        ctx = RunContext(home=home, project=project, task=task, role=spec.name, author=author,
                         cwd=cwd, work=work, session_id=sid, resume=resume, model=assignment.model,
                         item=assignment.item, effort=assignment.effort or spec.effort,
                         run_id=t.get("run_id"), skill_dirs=spec.skill_dirs, increment=increment, board_state=t)
        fields: Dict[str, Any] = {"pid": None, "session_id": sid, "resumed": resume,
                                  "work": {"kind": work.get("kind")}, "fleet_digest": fleet_digest,
                                  "prompt_hash": role_def.prompt_hash, "form_version": role_def.form_version}
        model = assignment.model or spec.model
        if model:  # Keep the effective model even when isolation setup fails before spawn.
            fields["model"] = model
        isolate = False
        try:
            isolate = _wants_isolation(t, assignment, role_def, model)
            if isolate and not getattr(rt, "supports_srt", False):
                raise ValueError(f"isolation srt is unavailable for {rt.name} ({model!r})")
            decided = resolve(role_def, role_profile_name(role_def), "comment" if is_comment(work) else "normal",
                              "srt" if isolate else "none")
            policy = ctx.policy = rt.view(role_def, decided,
                                          bool(role_skills(home, project, spec.name, spec.skill_dirs)))
        except ValueError as exc:  # no policy, so nothing to launch or record
            box.update(ctx=ctx, spawn_error=SpawnFailed(f"{exc} (model {model!r})" if model and isolate else str(exc)))
            return fields
        fields["sandbox_policy"] = policy.snapshot()
        isolated = None
        if isolate:
            try:
                if is_comment(work):
                    raise ValueError("a comment turn needs the item's session, and an isolated run keeps none")
                if not ctx.item or turn:  # these expect a session; isolated runs have none
                    raise ValueError("no session to continue")
                enforced = isolation.enforcement(policy, rt.name)
            except ValueError as exc:
                box.update(ctx=ctx, spawn_error=SpawnFailed(
                    f"{rt.name} cannot enforce isolated for this role or continuation: {exc}"))
                return fields
            # Scratch and session data expire together. Never resume a trusted session here.
            ctx.resume = False
            fields["resumed"] = False
            if resume:
                ctx.session_id = fields["session_id"] = str(uuid.uuid4())
            try:
                isolated = isolation.prepare(resources, eng, ctx,
                                             model=assignment.model or spec.model, timeout=spec.timeout,
                                             runtime=rt)
                fields["sandbox_policy"] = {**isolated.record(fields["sandbox_policy"]), "enforcement": enforced}
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                box.update(ctx=ctx, spawn_error=SpawnFailed(str(exc)))
                return fields
        else:
            fields["sandbox_policy"].update(enforcement=isolation.enforcement(policy, rt.name),
                                            resources={"cwd": cwd})
        if ctx.resume:  # decided last: an isolated run never resumes, so it is sent everything
            ctx.compacted_at = compaction.compacted_at(home, sid)
            if ctx.compacted_at:
                ctx.compacted = compaction.must_resend(t.get("entries") or [], sid, assignment.item,
                                                       ctx.compacted_at)
            if compacted and compacted["sid"] == sid:
                fields["compact"] = compacted["record"]
            try:
                ctx.seen = ledger.seen(t.get("entries") or [], sid, since=ctx.compacted_at)
            except Exception:  # without the ledger nothing is shortened
                log.exception("task %s item %s: disclosure ledger not read", task, assignment.item)
        elif assignment.item and not comment:
            ctx.rebuild = lost_session(t.get("entries") or [], spec.name, assignment.item)
        if base:  # the tree before the process started, taken by the runner (never by the agent)
            fields["base_tree"] = base
            if t.get("worktree") and role_def.writes and not comment:
                fields["base_head"] = gitsnap.head(cwd)
        if work.get("entry"):
            fields["work"]["id"] = work["entry"].get("id")
        if turn:
            fields["work"]["reply"] = reply.get("reply")
        if work.get("yielded") is not None:
            fields["work"]["yielded"] = sorted(work["yielded"])
        if handoff:
            fields["work"]["handoff"] = sorted(work["handoff"])
        if assignment.item and not comment:  # the people's records this run answers (work.reply marks the attempt)
            pending = reply["reply"] if reply and reply.get("pending") else None
            sources = start_sources(t, assignment.item, reply=pending, resume=yielded)
            if sources:
                fields["work"]["from"] = sources
        if work.get("failed"):
            fields["work"]["failed"] = list(work["failed"])
        if cannot_resume is not None:  # fails fast: the turn lands in the thread as a failed run
            box.update(ctx=ctx, spawn_error=SpawnFailed(cannot_resume), subtype="resume_failed")
            return fields
        if rt.transcript_progress and not is_comment(work):  # before the process can write to its transcript
            try:
                box["progress_offset"] = progress.start_offset(cwd, sid, resume)
            except Exception:  # any probe failure only disables this run's progress notes
                log.exception("run: progress offset probe failed; progress notes disabled for this run")
        try:
            cmd = spec.command(ctx)
            proc = _spawn(ctx, spec, popen, cmd=cmd, isolated=isolated)
        except Exception as exc:
            fields["pid"] = None
            box.update(ctx=ctx, spawn_error=exc if isinstance(exc, SpawnFailed) else SpawnFailed(str(exc)))
            return fields
        if ctx.disclosed:
            fields["disclosed"] = ledger.record(t.get("entries") or [], ctx.disclosed)
        prompt_ref = _save_prompt(eng, task, assignment.item, spec.name, t.get("entries") or [], cmd,
                                  rt.prompt_of)
        if prompt_ref:
            fields["prompt_ref"] = prompt_ref
        try:
            box["sections"] = telemetry.prompt_sections(rt.prompt_of(cmd) or "")
        except Exception:  # telemetry never stops a run
            log.exception("task %s item %s: prompt sections not measured", task, assignment.item)
        box.update(proc=proc, ctx=ctx)
        if ctx.capture_off:  # the transcript scanner reads this (blast.extract.scan)
            fields["capture"] = collect.OFF
        fields["pid"] = proc.pid
        return fields

    try:
        if validate is not None or assignment.item is not None:
            started = eng.claim_run(
                task, spec.name, launch, timeout=spec.timeout, author=author, cwd=cwd,
                validate=validate or (lambda task_state: True),
                model=assignment.model, item=assignment.item,
            )
        else:
            started = eng.start_run(
                task, spec.name, launch, timeout=spec.timeout, author=author, cwd=cwd,
            )
    except BaseException:
        if "proc" in box:
            _reap(box["proc"])
        raise

    if started is None:
        return {**out, "skipped": "stale assignment"}

    if "spawn_error" in box:
        error = box["spawn_error"]
        subtype = box.get("subtype", "spawn_failed")
        finished = eng.finish_run(
            task, started["id"], "error",
            data={"subtype": subtype, "result": str(error)},
        )
        return {**out, "ok": False, "outcome": "error", "subtype": subtype,
                "result": str(error), "started": started["id"], "finished": finished,
                "session_id": box["ctx"].session_id, "resumed": box["ctx"].resume}

    key = (project, task, started["id"])
    if live is not None:
        live.own(key)
    try:
        return _execute(eng, box["ctx"], box["proc"], started, spec, live=live, base=base, tok=_tok,
                        prev_git=box.get("prev_git"), turn_no=box.get("turn_no", 1),
                        progress_offset=box.get("progress_offset"), sections=box.get("sections"))
    finally:
        if live is not None:
            live.release(key)


def _execute(
    eng: BlastEngine,
    ctx: RunContext,
    proc: subprocess.Popen,
    started: Dict[str, Any],
    spec: RoleSpec,
    *,
    live: Optional[LiveRuns],
    base: Optional[str] = None,
    tok: int = 0,
    prev_git: Optional[Dict[str, Any]] = None,
    turn_no: int = 1,
    progress_offset: Optional[int] = None,
    sections: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    project, task = ctx.project, ctx.task
    rt = runtime_for(ctx.model or spec.model)
    t0 = time.monotonic()
    key = (project, task, started["id"])
    sidecar = None
    stopped: Optional[str] = None
    collector: Optional[collect.Collector] = None
    log.info("run %s: started pid=%s", started["id"], started.get("pid"),
             extra={"role": _who(spec.name, started.get("model")), "topic": f"{project}:{task}"})
    try:
        if live is not None:
            live.add(key, proc)
            if live.abandoning.is_set() or live.draining.is_set():
                live.stop(key, "abandoned")
        sidecar = None
        if rt.transcript_progress and ctx.session_id and not is_comment(ctx.work) and progress_offset is not None:
            try:  # a note every ~10 minutes (Claude only); a failure here never touches the run
                sidecar = progress.Sidecar(eng, task, started["id"], author=ctx.author, item=ctx.item, cwd=ctx.cwd,
                                           sid=ctx.session_id, interval=progress.interval_from_env(),
                                           offset=progress_offset).start()
            except Exception:
                log.exception("run %s: progress sidecar not started", started["id"])
        collector = _collector(eng, ctx, rt)
        res: Dict[str, Any] = {}
        try:
            res, timed_out = _wait(proc, spec.timeout, rt.parse_result,
                                   decoder=rt.decoder(streaming=ctx.collect is not None,
                                                      requires_mcp=ctx.policy.tool_surface == "mcp"),
                                   collect=collector.feed if collector else None,
                                   lost=collector.lost if collector else None)
        except BaseException as e:
            _stop_sidecar(sidecar)
            log.exception("run %s: waiting failed", started["id"])
            eng.finish_run(task, started["id"], "error", session_id=ctx.session_id,
                           data={"subtype": "wait_failed", "result": str(e),
                                 "returncode": proc.returncode,
                                 "seconds": round(time.monotonic() - t0, 1),
                                 **_copy_transcripts(ctx, rt, started["id"])})
            raise
    finally:
        _stop_sidecar(sidecar)
        if collector is not None:  # also after a timeout, a kill or a failed wait: flush what was seen
            collector.close()
        _mark_quieted(eng.root, ctx, {ctx.session_id, res.get("session_id")}, collector)
        if live is not None:
            stopped = live.stopped(key)
            live.discard(key)

    if stopped is not None:
        outcome = stopped
    elif timed_out:
        outcome = "timeout"
    elif live is not None and live.abandoning.is_set() and proc.returncode != 0:
        outcome = "abandoned"
    elif is_comment(ctx.work):
        outcome = "ok" if comment_ok(proc.returncode, res) else "error"
    elif proc.returncode == 0 and not res.get("is_error"):
        outcome = "ok"
    else:
        outcome = "error"
    sid = res.get("session_id") or ctx.session_id
    cost = res.get("total_cost_usd")
    seconds = round(time.monotonic() - t0, 1)
    result_text = str(res.get("result") or "")
    billing = outcome == "error" and any(p in result_text.lower() for p in _BILLING_PHRASES)
    usage, models = _usage(res), _models(res)
    recovered = None
    session_usage = None
    if rt.cumulative_usage and usage:  # Codex: the thread's tokens so far; this run's are the growth
        session_usage = dict(usage)
        if ctx.resume and sid:
            prior = _prior_session_usage(eng, task, sid)
            if prior and _thread_grew(prior, usage):
                usage = {k: max(0, v - prior.get(k, 0)) for k, v in usage.items()}
    if rt.recovers_usage and cost is None and not usage:  # killed before Claude Code printed its result: ask what was captured
        recovered = proxycost.recover(eng.root, sid, started.get("timestamp") or time.time() - seconds, time.time(),
                                      project=project, run_id=started["id"])
        if recovered:
            cost, usage, models = recovered["cost_usd"], recovered["usage"], recovered["models"]
    proxy_usage = None
    last_ctx = recovered.get("last_ctx_tokens") if recovered else None
    first_call: Dict[str, int] = {}  # a recovered run's come with recovered_fields
    if rt.recovers_usage and recovered is None:  # the result may undercount what the session spent
        seen = proxycost.recover(eng.root, sid, started.get("timestamp") or time.time() - seconds, time.time(),
                                 project=project, run_id=started["id"])
        last_ctx = seen.get("last_ctx_tokens") if seen else None
        first_call = {k: seen[k] for k in ("first_call_in", "first_call_cr") if k in seen} if seen else {}
        proxy_usage = proxycost.fuller_usage(usage, seen)
        if proxy_usage:
            usage = proxy_usage
    if rt.cumulative_usage:  # Codex: no proxy; the thread's rollout records each call's context
        since = started.get("timestamp") or time.time() - seconds
        last_ctx = rt.last_ctx_tokens(ctx, sid, since)
        first_call = rt.first_call(ctx, sid, since)
    session_total = None
    if recovered is None and cost is not None:  # Claude's figure is the session's cumulative total
        session_total = float(cost)
        if ctx.resume and sid:
            prior = _prior_session_total(eng, task, sid)
            if prior > 0 and session_total >= prior:
                cost = round(session_total - prior, 7)
    estimate = None
    if rt.estimates_cost and cost is None and usage:  # Codex: price this run's tokens (an estimate)
        rates = rt.rates(ctx.model or spec.model, _rate_overrides(eng))
        cost = rt.estimate_cost(usage, rates)
        estimate = {"cost_estimated": True, "cost_rates": dict(zip(("input", "cached_input", "output"), rates))}
    git = None if is_comment(ctx.work) else _record_git(eng, ctx, started, base, _shared(tok),
                                                           prev_git=prev_git, turn_no=turn_no)  # a comment turn writes nothing
    copied = _copy_transcripts(ctx, rt, started["id"])  # before the finish: a scan then finds the copy
    finished = eng.finish_run(task, started["id"], outcome, session_id=sid, cost_usd=cost,
                              data={"subtype": res.get("subtype"), "seconds": seconds,
                                    "returncode": proc.returncode,
                                    **({"result": (
                                        result_text[:RUN_RESULT_MAX_CHARS - len("\n[truncated]")] + "\n[truncated]"
                                        if len(result_text) > RUN_RESULT_MAX_CHARS
                                        else result_text
                                    )} if result_text else {}),
                                    **({"usage": usage} if usage else {}),
                                    **({"models": models} if models else {}),
                                    **({"last_ctx_tokens": last_ctx} if last_ctx else {}),
                                    **first_call,
                                    **({"prompt_sections": sections} if sections else {}),
                                    **({"session_total_cost_usd": session_total} if session_total is not None else {}),
                                    **({"session_usage": session_usage} if session_usage else {}),
                                    **({"billing_error": True} if billing else {}),
                                    **(estimate or {}),
                                    **(proxycost.recovered_fields(recovered) if recovered else {}),
                                    **({"usage_from": seen.get("source", "proxy"), "api_calls": seen["calls"]} if proxy_usage else {}),
                                    **({"git": git} if git else {}),
                                    **copied})
    if outcome == "ok" and is_comment(ctx.work) and ctx.item:
        _write_comment_reply(eng, task, ctx.item, started["id"], result_text, spec.name)
    return {"project": project, "task": task, "role": spec.name,
            "ran": True, "ok": outcome == "ok", "outcome": outcome, "work": started.get("work"),
            "model": started.get("model"),
            "started": started["id"], "finished": finished, "session_id": sid, "resumed": ctx.resume,
            "subtype": res.get("subtype"), "cost_usd": cost or 0.0, "seconds": seconds,
            "usage": usage, "models": models, "result": res.get("result"),
            "billing_error": billing}


def _copy_transcripts(ctx: RunContext, rt: Any, run_id: str) -> Dict[str, Any]:
    """The ``transcript_copy`` of AGENT_FINISHED: an isolated run's sessions, copied out before its
    scratch goes (``isolation.copy_transcripts``). {} for any other run and when the capture is off."""
    if not getattr(ctx, "scratch", None) or ctx.capture_off:
        return {}
    return {"transcript_copy": isolation.copy_transcripts(ctx, rt, run_id)}


def _identity(ctx: RunContext, agent: str = "claude") -> Identity:
    """Whose turns and usage a natively collected run writes."""
    return Identity(run_id=ctx.run_id, agent=agent, project=ctx.project, cwd=ctx.cwd, task=ctx.task, item=ctx.item)


def _collector(eng: BlastEngine, ctx: RunContext, rt: Any) -> Optional[collect.Collector]:
    """The native collector of this run, or None; a failure to set it up never touches the run."""
    if ctx.collect is None:
        return None
    try:
        identity = _identity(ctx, rt.name)
        baseline = _codex_baseline(eng, ctx.task, ctx.session_id) if rt.cumulative_usage and ctx.resume else None
        return collect.Collector(Path(eng.root), identity, ctx.collect, resumed=ctx.resume, baseline=baseline)
    except Exception:
        log.exception("run %s: native collector not started", ctx.run_id)
        return None


def _codex_baseline(eng: BlastEngine, task: str, sid: str) -> Optional[Dict[str, int]]:
    """The thread's total before this run, in Codex's own counts: the larger of what the board and the
    usage records last saw (either can lag: a run may have been collected by only one of them)."""
    board = _prior_session_usage(eng, task, sid)
    totals = [{"input_tokens": board.get("in", 0) + board.get("cache_read", 0),
               "cached_input_tokens": board.get("cache_read", 0),
               "output_tokens": board.get("out", 0)}] if board else []
    seen = usage_ledger.last_total(Path(eng.root), sid)
    totals += [seen] if seen else []
    return max(totals, key=lambda t: t.get("input_tokens", 0) + t.get("output_tokens", 0), default=None)


def _stop_sidecar(sidecar: Any) -> None:
    """Stop and join the progress sidecar before the run is finished; never raises."""
    if sidecar is None:
        return
    try:
        sidecar.stop()
    except Exception:
        log.exception("progress sidecar did not stop cleanly")


def _rate_overrides(eng: Any) -> Dict[str, float]:
    """The Codex rates set in ``$BLAST_HOME/settings.json`` (``codex_rates.*``); {} when none is or it is unreadable."""
    root = getattr(eng, "root", None)
    if root is None:
        return {}
    try:
        return config.codex_rate_overrides(Path(root))
    except Exception:
        return {}


def _prior_session_total(eng: Any, task: str, sid: str) -> float:
    """What session ``sid`` had cost before this run: the highest ``session_total_cost_usd`` of its
    earlier AGENT_FINISHED on the task (any item), else the highest ``cost_usd`` (a
    proxy-recovered finish)."""
    try:
        entries = eng.get_blackboard_state(task).get("entries") or []
    except Exception:
        return 0.0
    best = 0.0
    for r in entries:
        if r.get("action") != "AGENT_FINISHED" or r.get("session_id") != sid:
            continue
        data = r.get("data") or {}
        v = data.get("session_total_cost_usd")
        if v is None:
            v = r.get("cost_usd")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            best = max(best, float(v))
    return best


def _prior_session_usage(eng: Any, task: str, sid: str) -> Dict[str, int]:
    """The cumulative tokens of session ``sid`` before this run (a runtime with ``cumulative_usage``,
    Codex): the ``session_usage`` of its latest earlier AGENT_FINISHED on the task, else {}."""
    try:
        entries = eng.get_blackboard_state(task).get("entries") or []
    except Exception:
        return {}
    for r in reversed(entries):
        if r.get("action") != "AGENT_FINISHED" or r.get("session_id") != sid:
            continue
        su = (r.get("data") or {}).get("session_usage")
        if isinstance(su, dict):
            return {k: int(v) for k, v in su.items() if isinstance(v, int) and not isinstance(v, bool)}
    return {}


_RESOLUTION = re.compile(r"<resolution>([\s\S]*?)</resolution>", re.I)


def comment_resolution(text: str) -> str:
    """The note of the last ``<resolution>`` tag in a comment turn's text: the agent's judgement that
    the person's reply answered the question. '' when there is none."""
    found = _RESOLUTION.findall(text or "")
    return found[-1].strip() if found else ""


def _write_comment_reply(eng: BlastEngine, task: str, key: str, started: str, text: str, role: str) -> None:
    """The comment turn's answer as an agent REPLY (``mode: comment``) on the board. A ``<resolution>``
    tag is cut out of the text and kept as the record's ``resolution``, a suggestion for the person's
    form: nothing is resolved or submitted for them. A refusal (the item was settled meanwhile) is
    logged and leaves the run's own result as the comment."""
    note = comment_resolution(text)
    body = _RESOLUTION.sub("", text).strip() or note
    try:
        eng.agent_comment(task, key, body, author=f"claude-{role}", started=started,
                          resolution=note or None, via=role)
    except (ItemRejected, ValueError):
        log.warning("comment turn on %s/%s: reply not written", task, key, exc_info=True)


def is_comment(work: Mapping[str, Any]) -> bool:
    """The work of a comment turn on a question (``core.items.comment_work``)."""
    return turn_of(work) == COMMENT


def comment_ok(returncode: Optional[int], res: Mapping[str, Any]) -> bool:
    """A comment turn succeeded: exit code 0, the JSON result parsed (``_wait`` marks one that did
    not ``is_error``), not ``is_error``, ``subtype`` ``success``, and a non-empty ``result``: the
    comment itself. Other runs only need the first three."""
    return (returncode == 0 and not res.get("is_error") and res.get("subtype") == "success"
            and bool(str(res.get("result") or "").strip()))


_ACTIVE: Dict[int, Dict[str, Any]] = {}  # in-process runs now going, by token
_ACTIVE_LOCK = threading.Lock()


def _track(cwd: str, writes: bool = True) -> int:
    """Register a run on ``cwd``; every other live *writing* run on the same cwd and this one are marked
    shared when this run writes too. A read-only run never changes the tree, so it never taints a diff."""
    with _ACTIVE_LOCK:
        tok = max(_ACTIVE, default=0) + 1
        mine = {"cwd": cwd, "shared": False, "writes": writes}
        if writes:
            for o in _ACTIVE.values():
                if o["cwd"] == cwd and o["writes"]:
                    o["shared"] = mine["shared"] = True
        _ACTIVE[tok] = mine
        return tok


def _shared(tok: int) -> bool:
    with _ACTIVE_LOCK:
        return bool((_ACTIVE.get(tok) or {}).get("shared"))


def _untrack(tok: int) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE.pop(tok, None)


def external_git(eng: BlastEngine, t: Dict[str, Any], started: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Capture a claim's cumulative evidence under the report lock, before the commit is published."""
    item = started["item"]
    entries = t["entries"]
    ctx = RunContext(home=Path(eng.root), project=eng.project.id, task=t["task"], item=item,
                     role=started["role"], author=started["author"], cwd=started["cwd"],
                     work=started.get("work") or {}, session_id=started["session_id"], resume=False)
    turn_no = 1 + sum(1 for r in pair_runs(entries, item=item)
                      if r["finished"] is not None and not turn_of(r["started"].get("work")))
    return _record_git(eng, ctx, started, started.get("base_tree"),
                       prev_git=item_gits(entries).get(item), turn_no=turn_no)


def _record_git(eng: BlastEngine, ctx: RunContext, started: Dict[str, Any], base: Optional[str],
                shared: bool = False, *, prev_git: Optional[Dict[str, Any]] = None,
                turn_no: int = 1) -> Optional[Dict[str, Any]]:
    """Harness-side git capture of the run's cwd: the item's cumulative tree pair and file summary
    for AGENT_FINISHED, its full diff in refs/<task>/<key>.diff (only when something changed), the
    trees pinned under refs/blast/. Nothing for a non-git cwd; never fails the run.

    ``prev_git`` is the item's git so far (``core.runs.item_gits``), None on its first turn
    (docs/design/step-outputs-and-diff.md, Multi-turn items):

    - first turn: this turn's snapshot, ``base`` to now;
    - contiguous turn (``prev_git["tree"] == base``, no other item touched cwd between turns) of an
      unmerged item: one snapshot from the item's first tree ``T_0`` to now;
    - disjoint turn (another item, say a yielded child, edited cwd in between) or an item already
      merged: this turn's own diff kept at refs/<task>/<key>.turn-<n>.diff and merged onto
      ``prev_git`` (``gitsnap.merge_snapshots``); a turn that changed nothing carries ``prev_git``
      forward. Either way ``turn_files`` counts the files this turn changed. A turn that changed any keeps its
      own patch as ``turn_diff_ref``, also when the cumulative diff is left empty."""
    try:
        post = None
        if started.get("base_head") and ctx.item and not started.get("external"):
            entries = eng.get_blackboard_state(ctx.task)["entries"]
            post = report_commit.reported_tree(ctx.cwd, ctx.task, started, entries)
        turn = gitsnap.snapshot(ctx.cwd, base, post_tree=post)
        if turn is None:
            return None
        turn_summary, turn_diff = turn
        name = (ctx.item or started["id"]).replace("/", "_")
        pin_as = ctx.item or started["id"]
        rel = f"refs/{ctx.task}/{name}.diff"

        def write(ref: str, text: str) -> None:
            path = eng.resolve_ref_path(ref)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        prev = prev_git if isinstance(prev_git, dict) and prev_git.get("base_tree") and prev_git.get("tree") else None
        n_turn = len(turn_summary["files"])
        if prev is not None and prev["tree"] == base and not prev.get("merged"):  # contiguous: T_0 -> T_n
            snap = gitsnap.snapshot(ctx.cwd, prev["base_tree"], post_tree=turn_summary["tree"])
            if snap is None:
                return None
            summary, diff = snap
        elif prev is not None:  # disjoint (or already merged): only this item's own changes
            if not n_turn:
                return {**prev, "turn_files": 0, "shared": shared or bool(prev.get("shared"))}
            prev_diff = ""
            if prev.get("diff_ref"):
                try:
                    prev_diff = eng.resolve_ref_path(prev["diff_ref"]).read_text(encoding="utf-8")
                except OSError:
                    prev_diff = ""
            turn_rel = f"refs/{ctx.task}/{name}.turn-{turn_no}.diff"
            write(turn_rel, turn_diff)
            summary, diff = gitsnap.merge_snapshots(prev, prev_diff, turn_summary, turn_diff)
            summary.update(merged=True, turn_diff_ref=turn_rel)
            gitsnap.pin_refs(ctx.cwd, ctx.task, pin_as, turn_summary["base_tree"], turn_summary["tree"], turn=turn_no)
            write(rel, diff)
            summary.update(diff_ref=rel, turn_files=n_turn, shared=shared or bool(prev.get("shared")))
            return summary
        else:  # the item's first turn
            summary, diff = turn_summary, turn_diff
        if n_turn:  # every changing turn keeps its own patch: a re-review reads those, not the cumulative diff
            turn_rel = f"refs/{ctx.task}/{name}.turn-{turn_no}.diff"
            write(turn_rel, turn_diff)
            summary["turn_diff_ref"] = turn_rel
        if summary["files"]:
            write(rel, diff)
            summary["diff_ref"] = rel
        summary["turn_files"] = n_turn
        summary["shared"] = shared
        gitsnap.pin_refs(ctx.cwd, ctx.task, pin_as, summary["base_tree"], summary["tree"])
        return summary
    except Exception:
        log.exception("run %s: git snapshot failed", started.get("id"))
        return None


def _thread_grew(prior: Mapping[str, int], now: Mapping[str, int]) -> bool:
    """Whether Codex's totals only grew since ``prior``. Its input includes the cached part, so uncached
    input (``in``) alone may shrink."""
    def raw(u: Mapping[str, int]) -> Tuple[int, int, int]:
        return u.get("in", 0) + u.get("cache_read", 0), u.get("cache_read", 0), u.get("out", 0)
    return all(a >= b for a, b in zip(raw(now), raw(prior)))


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
        if out.get("subtype") in ("spawn_failed", "resume_failed"):
            log.error("could not start: %s", out.get("result"),
                      extra={"role": role, "topic": topic})
        elif out.get("skipped") and out["skipped"] != "nothing to do":
            log.info("skipped (%s)", out["skipped"],
                     extra={"role": role, "topic": topic})
        return
    work = out.get("work") or {}
    why = work.get("kind", "?") + (f" {work['id']}" if work.get("id") else "")
    outcome = out.get("outcome")
    cost = out.get("cost_usd") or 0.0
    fields = {"role": role, "topic": topic,
              "cost_usd": f"${cost:.4f}", "elapsed": f"{out.get('seconds') or 0:.0f}s"}
    _log = log.error if outcome not in ("ok", "skipped", None) else log.info
    u = out.get("usage") or {}
    tokens = (f" tokens in={u.get('in', 0)} cache_write={u.get('cache_write', 0)} "
              f"cache_read={u.get('cache_read', 0)} out={u.get('out', 0)}") if u else ""
    _log("run %s..%s: %s (%s, session %s %s)%s",
         out.get("started"), out.get("finished"), outcome, why, (out.get("session_id") or "")[:8],
         "resumed" if out.get("resumed") else "new",
         tokens + (f" models={','.join(out['models'])}" if out.get("models") else ""),
         extra=fields)
    if outcome not in ("ok", "skipped", None) and out.get("result"):
        log.error("error detail: %s", _error_detail(str(out["result"])),
                  extra={"role": role, "topic": topic})


__all__ = ["LiveRuns", "RoleSpec", "RunAssignment", "RunContext", "SpawnFailed", "comment_ok", "is_comment",
           "kill_group", "log_run", "run"]
