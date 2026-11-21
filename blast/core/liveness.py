"""Whether a blast-server is there to run auto tasks: one small file, $BLAST_HOME/server.json.

The server writes it at start and the scheduler refreshes ``heartbeat`` on every scan; the CLI
reads it to say, instead of "the scheduler starts X on its next scan", that nothing will."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

FILE = "server.json"
STALE_AFTER = 60.0  # seconds without a scan before the server counts as gone


def path(home: Path) -> Path:
    return Path(home) / FILE


def write(home: Path, *, agents: bool, started: Optional[float] = None, info: Optional[dict] = None) -> None:
    """Record this process as the server (atomic replace). ``info``: what is fixed at start (the flags that
    pin settings, the read-only server and environment values); the heartbeat carries it on."""
    now = time.time()
    data = {"pid": os.getpid(), "started": started if started is not None else now, "heartbeat": now,
            "agents": agents}
    if info:
        data["info"] = info
    p = path(home)
    tmp = p.with_name(FILE + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, p)


def beat(home: Path) -> None:
    """Refresh the heartbeat of this process's record; leave another process's record alone."""
    try:
        data = json.loads(path(home).read_text(encoding="utf-8"))
        if data.get("pid") != os.getpid():
            return
        write(home, agents=bool(data.get("agents")), started=data.get("started"), info=data.get("info"))
    except (OSError, ValueError):
        pass


def clear(home: Path) -> None:
    try:
        data = json.loads(path(home).read_text(encoding="utf-8"))
        if data.get("pid") == os.getpid():
            path(home).unlink()
    except (OSError, ValueError):
        pass


def source_mtime() -> float:
    """Newest mtime of the installed blast package's source."""
    root = Path(__file__).resolve().parent.parent
    newest = 0.0
    for p in root.rglob("*.py"):
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            pass
    return newest


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # PermissionError: exists, another user's
        return True
    return True


def problem(home: Path, now: Optional[float] = None) -> Optional[str]:
    """None when a live, current server with agents will run auto tasks; else one line naming the fix."""
    now = time.time() if now is None else now
    try:
        data = json.loads(path(home).read_text(encoding="utf-8"))
        pid, started, beat_at = int(data["pid"]), float(data["started"]), float(data["heartbeat"])
        agents = bool(data.get("agents"))
    except (OSError, ValueError, KeyError, TypeError):
        return "no blast-server is running, so no auto task runs: start blast-server."
    if not _alive(pid):
        return f"blast-server (pid {pid}) is gone, so no auto task runs: start blast-server."
    if not agents:
        return f"blast-server (pid {pid}) runs with --no-agents, so no auto task runs: restart blast-server without it."
    if now - beat_at > STALE_AFTER:
        return (f"blast-server (pid {pid}) has not scanned for {int(now - beat_at)}s, so auto tasks do not run: "
                f"restart blast-server.")
    if started < source_mtime():
        return f"blast-server (pid {pid}) runs older code than the installed blast source: restart blast-server."
    return None


def status(home: Path, now: Optional[float] = None) -> dict:
    """What server.json says, for the dashboard: ``running`` (a live pid, scanned recently), pid, started,
    heartbeat, stale, and ``info`` (the start-time facts; {} when no live server wrote them)."""
    now = time.time() if now is None else now
    try:
        data = json.loads(path(home).read_text(encoding="utf-8"))
        pid, started, beat_at = int(data["pid"]), float(data["started"]), float(data["heartbeat"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"running": False, "pid": None, "started": None, "heartbeat": None, "stale": False, "info": {}}
    stale = now - beat_at > STALE_AFTER
    running = _alive(pid) and not stale
    return {"running": running, "pid": pid, "started": started, "heartbeat": beat_at, "stale": stale,
            "info": data.get("info") or {} if running else {}}
