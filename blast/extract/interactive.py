"""Opt-in capture of an interactive Claude Code session from its transcript, driven by its hooks
(``blast hook capture`` on Stop and SessionEnd).

Only the hook's own session is read: its transcript and its subagents' files, under the approved
transcript root. A turn is published once the next prompt follows it (a Stop hook can make the agent
go on), the last one at SessionEnd. The state file keeps read offsets and every published turn id, never
text: each call reads again from the first turn not yet published. An id is noted as pending before its
publish, so a call that died in between asks the bus whether the turn arrived.

A scheduled run that silences the hook (``BLAST_CAPTURE=native|off``) leaves its turns unread; the runner
then lists as published (``mark_collected``) the ones a later resume of the session must not send: all of
an ``off`` run's, and of a ``native`` run's those it did publish itself. The rest of a ``native`` run's are
owed: the state keeps the run that wrote each, and when the hook sends one it restores that run's identity
and marks it as the runner's (``collector``), so the pipeline reads it.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..bus import Bus
from .extractor import CHANNEL
from .native import EXTRACTOR, ClaudeTranscript, Identity, _id

log = logging.getLogger("blast.extract.interactive")

NO_CAPTURE_ENV = "BLAST_NO_CAPTURE"  # the same switch scheduled runs honour (blast.agents.runner)
STATE_DIR = "capture"  # in the blast home
COLLECTOR = "runner"  # marks the turns that are their scheduled run's only copy: the pipeline reads them
IDENTITY_FIELDS = ("run_id", "project", "cwd", "task", "item")  # who a turn belongs to
LINE_LIMIT = 8 << 20
HEAD_BYTES = 256


def transcript_root(env: Mapping[str, str]) -> Path:
    return Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def session_files(path: str, session_id: str, root: Path) -> List[Path]:
    """The files of ``session_id`` that may be read: [] unless ``path`` is its transcript under ``root``."""
    root = root.resolve()

    def approved(p: Path) -> bool:
        return p.is_file() and p.resolve().is_relative_to(root)

    main = Path(path).resolve()
    if main.name != f"{session_id}.jsonl" or not approved(main):
        return []
    own = main.with_suffix("") / "subagents"  # not resolved: a link out of this session's directory fails
    return [main, *(p for p in sorted(own.glob("agent-*.jsonl")) if approved(p) and p.resolve().parent == own)]


def _find(session_id: str, env: Mapping[str, str]) -> List[Path]:
    """The files of a session known only by its id."""
    sid, root = _id(session_id), transcript_root(env)
    if not sid or ":" in sid:
        return []
    return [f for main in sorted(root.glob(f"*/{sid}.jsonl")) for f in session_files(str(main), sid, root)]


def transcript_sizes(session_id: str, env: Mapping[str, str]) -> Dict[str, int]:
    """Where each file of the session ends now: what a run about to resume it did not write."""
    return {str(f): f.stat().st_size for f in _find(session_id, env)}


def mark_collected(session_id: str, *, state_dir: Path, env: Mapping[str, str],
                   since: Mapping[str, int], messages: Optional[set] = None,
                   run: Optional[Identity] = None) -> None:
    """List the turns that begin past ``since`` as published, without publishing them. With
    ``messages`` (reply ids: a native run's published ones), only the turns holding one of them; the
    others are owed to ``run``, the run that wrote them (required with ``messages``). Those, and earlier
    turns the hook has not sent yet, stay its to send."""
    ids: set = set()
    owed: Dict[str, Dict[str, Any]] = {}
    origin = {k: getattr(run, k) for k in IDENTITY_FIELDS} if run else {}
    for file in _find(session_id, env):
        adapter = ClaudeTranscript(Identity(run_id=session_id))
        for start, _, line in _lines(file, since.get(str(file), 0)):
            adapter.feed_at(line.decode("utf-8", "replace"), start)
        held = adapter.message_ids()
        for turn in adapter.turns():
            tid = turn["turn_id"]
            if messages is None or held[tid] & messages:
                ids.add(tid)
            elif turn["transcript"] or turn["tools"]:  # what the runner would have published
                owed[tid] = origin
    if not ids and not owed:
        return
    with _state(state_dir, session_id) as state_path:
        state = _load(state_path)
        _save(state_path, {**state, "published": sorted(ids | set(state.get("published") or [])),
                           "owed": {**owed, **(state.get("owed") or {})}})


def _lines(path: Path, offset: int) -> Iterator[Tuple[int, int, bytes]]:
    """(start, end, line) per whole line from ``offset``; a half-written last line is left for later,
    an oversized one is passed over."""
    with open(path, "rb") as f:
        f.seek(offset)
        while True:
            start = f.tell()
            line = f.readline(LINE_LIMIT)
            oversized = False
            while line and not line.endswith(b"\n") and len(line) >= LINE_LIMIT:
                oversized, line = True, f.readline(LINE_LIMIT)
            if not line.endswith(b"\n"):
                return
            yield start, f.tell(), b"" if oversized else line


def _head(path: Path, size: int) -> str:
    with open(path, "rb") as f:
        return hashlib.sha1(f.read(min(size, HEAD_BYTES))).hexdigest()


def _resume_at(path: Path, mark: Dict[str, Any]) -> int:
    """The saved offset, or 0 when the file was replaced or rewritten since."""
    offset = mark.get("offset") or 0
    st = path.stat()
    if st.st_ino != mark.get("inode") or st.st_size < offset or _head(path, offset) != mark.get("head"):
        return 0
    return offset


def _save(path: Path, state: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _state(state_dir: Path, sid: str) -> Iterator[Path]:
    """The session's state file, locked: two writers of one session must not interleave."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / f"{sid}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield state_dir / f"{sid}.json"


def _load(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _on_bus(bus: Bus) -> set:
    events, _ = bus.read(CHANNEL, types=["turn.extracted"])
    return {e.data.get("turn_id") for e in events if e.data.get("extractor") == EXTRACTOR}


def collect(hook: Mapping[str, Any], *, bus: Bus, state_dir: Path, project: str = "",
            env: Optional[Mapping[str, str]] = None) -> int:
    """Publish the finished turns of the session a hook names; returns how many were published."""
    env = os.environ if env is None else env
    if str(env.get(NO_CAPTURE_ENV, "")).strip().lower() in ("1", "true", "yes"):
        return 0
    if env.get("BLAST_COLLECTED"):  # a scheduled run the runner collects itself (blast.agents.collect)
        return 0
    sid, path = _id(hook.get("session_id")), hook.get("transcript_path")
    if not sid or ":" in sid or not isinstance(path, str):
        return 0
    files = session_files(path, sid, transcript_root(env))
    if not files:
        log.warning("interactive capture: transcript of session %s is missing or not approved", sid)
        return 0
    final = hook.get("hook_event_name") == "SessionEnd"
    identity = Identity(run_id=sid, project=project, cwd=str(hook.get("cwd") or ""),
                        task=env.get("BLAST_TASK") or None, item=env.get("BLAST_ITEM") or None)
    with _state(state_dir, sid) as state_path:  # two hooks of one session must not both publish a turn
        state = _load(state_path)
        marks, done = state.get("files") or {}, set(state.get("published") or [])
        pending = set(state.get("pending") or [])  # a publish was started and not recorded as done
        owed = dict(state.get("owed") or {})

        def save() -> None:
            _save(state_path, {"files": marks, "published": sorted(done), "pending": sorted(pending),
                               "owed": {k: v for k, v in owed.items() if k not in done}})

        if pending:  # the bus says which of them arrived
            done |= pending & _on_bus(bus)
            pending.clear()
        sent = 0
        for file in files:
            offset = _resume_at(file, marks.get(file.name) or {})
            adapter, end = ClaudeTranscript(identity), offset
            for start, end, line in _lines(file, offset):
                adapter.feed_at(line.decode("utf-8", "replace"), start)
            starts, waiting = adapter.starts(), []
            for turn in adapter.turns():
                tid = turn["turn_id"]
                if tid in done:
                    continue
                # a script's turn, not a person's; an owed one is a scheduled run's only copy and still goes out
                if tid not in owed and str(turn.get("entrypoint", "")).startswith("sdk"):
                    continue
                if not (final or adapter.closed(tid)):
                    waiting.append(starts[tid])
                    continue
                if tid in owed:  # the run's only copy: no proxy captured it
                    origin = owed[tid]  # this hook's run may be a later one, of another task
                    kept = {k: v for k, v in turn.items() if k not in IDENTITY_FIELDS}
                    turn = {**kept, **{k: v for k, v in origin.items() if v is not None}, "collector": COLLECTOR}
                pending.add(tid)
                save()  # before publishing: a run that dies next leaves a record to check against the bus
                try:
                    bus.publish(CHANNEL, "turn.extracted", turn, source=EXTRACTOR)
                except Exception as e:  # noqa: BLE001 - read it again next time
                    log.warning("interactive capture: cannot publish %s: %s", tid, e)
                    waiting.append(starts[tid])
                    continue
                pending.discard(tid)
                done.add(tid)
                sent += 1
            offset = min([end, *waiting])
            marks[file.name] = {"offset": offset, "inode": file.stat().st_ino, "head": _head(file, offset)}
        save()
    return sent


__all__ = ["STATE_DIR", "collect", "mark_collected", "session_files", "transcript_root", "transcript_sizes"]
