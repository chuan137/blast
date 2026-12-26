"""Event bus: named, append-only channels that producers publish to and consumers follow.

The extractor publishes what it captures, the pipeline follows that channel and publishes
what it decided and wrote, and anything else (the dashboard, a script, another agent) can
follow either. Same shape as the rest of blast: files under ``$BLAST_HOME``, ``flock`` for
writers, no broker.

    $BLAST_HOME/bus/<channel>.jsonl     one event per line
    $BLAST_HOME/bus/cursors/<name>.json where a consumer has got to (see ``Cursor``)

An event is ``{"id", "channel", "type", "data", "source", "ts"}``. Its ``id`` is the byte
offset just past its line: unique, increasing, and usable directly as a resume point, so
``read(channel, since=event.id)`` returns exactly the events after it.

Two implementations with one interface (``publish``, ``read``, ``subscribe``):

    LocalBus    reads and writes the files; any process on this machine, no server needed
    RemoteBus   the same over blast-server: POST to publish, server-sent events to follow

blast-server serves the bus of its home (see blast/server.py):

    GET  /api/bus                         {"channels": [{"name", "bytes"}, ...]}
    GET  /api/bus/<channel>               text/event-stream, one SSE message per event:
                                          id = event id, event = event type, data = event JSON
         ?since=<id>|end                  where to start (default: Last-Event-ID, else end)
         ?types=a,b                       only these event types
         ?follow=0                        send what is there, then close
         ?keepalive=<secs>                comment line after this much silence (default 15)
    POST /api/bus/<channel>               {"type", "data"?, "source"?} -> the event

``open_bus(home, url)`` picks one: a URL (or ``$BLAST_BUS_URL``) gives a RemoteBus,
otherwise the LocalBus of the home.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple, Union

from .sse import SSEDecoder

log = logging.getLogger("blast.bus")

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
MAX_EVENT_BYTES = 1024 * 1024
POLL_SECS = 0.2
BUS_URL_ENV = "BLAST_BUS_URL"

Types = Optional[Iterable[str]]


class BusError(ValueError):
    """Bad channel or type name, unserializable data, or a resume point that is not an event id."""


@dataclass(frozen=True)
class Event:
    id: int
    channel: str
    type: str
    data: Dict[str, Any] = field(default_factory=dict)
    source: Optional[str] = None
    ts: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "channel": self.channel, "type": self.type, "data": self.data,
                "source": self.source, "ts": self.ts}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Event":
        return cls(id=int(d["id"]), channel=d["channel"], type=d["type"], data=d.get("data") or {},
                   source=d.get("source"), ts=float(d.get("ts") or 0.0))


def check_channel(channel: str) -> str:
    if not isinstance(channel, str) or not CHANNEL_RE.match(channel):
        raise BusError(f"bad channel name {channel!r} (lowercase letters, digits, '.', '_', '-'; max 64)")
    return channel


def check_type(type_: str) -> str:
    if not isinstance(type_, str) or not TYPE_RE.match(type_):
        raise BusError(f"bad event type {type_!r} (letters, digits, '.', '_', ':', '-'; max 64)")
    return type_


def _type_set(types: Types) -> Optional[frozenset]:
    if types is None:
        return None
    if isinstance(types, str):
        types = [t for t in types.split(",") if t]
    s = frozenset(types)
    return s or None


class LocalBus:
    """The bus of one blast home, read and written directly. Thread- and process-safe."""

    def __init__(self, home: Union[str, Path], poll: float = POLL_SECS):
        self.home = Path(home)
        self.dir = self.home / "bus"
        self.poll = poll
        self._cond = threading.Condition()

    def __repr__(self) -> str:
        return f"LocalBus({str(self.home)!r})"

    def path(self, channel: str) -> Path:
        return self.dir / f"{check_channel(channel)}.jsonl"

    def channels(self) -> List[Dict[str, Any]]:
        if not self.dir.is_dir():
            return []
        return [{"name": p.stem, "bytes": p.stat().st_size}
                for p in sorted(self.dir.glob("*.jsonl")) if CHANNEL_RE.match(p.stem)]

    def head(self, channel: str) -> int:
        """The id to pass as ``since`` to get only events published from now on."""
        try:
            return self.path(channel).stat().st_size
        except FileNotFoundError:
            return 0

    def publish(self, channel: str, type: str, data: Optional[Dict[str, Any]] = None,
                source: Optional[str] = None) -> Event:
        path = self.path(channel)
        check_type(type)
        if data is not None and not isinstance(data, dict):
            raise BusError("event data must be a JSON object")
        rec = {"channel": channel, "type": type, "data": data or {}, "source": source, "ts": time.time()}
        try:
            line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        except (TypeError, ValueError) as e:
            raise BusError(f"event data is not JSON-serializable: {e}")
        if len(line) > MAX_EVENT_BYTES:
            raise BusError(f"event larger than {MAX_EVENT_BYTES} bytes")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0, os.SEEK_END)
                f.write(line)
                f.flush()
                end = f.tell()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        with self._cond:
            self._cond.notify_all()
        return Event(id=end, channel=channel, type=type, data=rec["data"], source=source, ts=rec["ts"])

    def read(self, channel: str, since: int = 0, types: Types = None,
             limit: Optional[int] = None) -> Tuple[List[Event], int]:
        """(events after ``since``, the id to continue from). Never blocks.

        ``types`` filters what is returned, but the returned position still moves past
        the events it skipped. A line still being written is left for the next read.
        """
        path = self.path(channel)
        wanted = _type_set(types)
        since = int(since or 0)
        if since < 0:
            raise BusError("since must be >= 0")
        try:
            f = open(path, "rb")
        except FileNotFoundError:
            if since:
                raise BusError(f"channel {channel} has no event {since}")
            return [], 0
        out: List[Event] = []
        with f:
            size = os.fstat(f.fileno()).st_size
            if since > size:
                raise BusError(f"channel {channel} has no event {since} (it holds {size} bytes)")
            if since:
                f.seek(since - 1)
                if f.read(1) != b"\n":
                    raise BusError(f"{since} is not an event id on channel {channel}")
            pos = since
            for raw in f:
                if not raw.endswith(b"\n"):
                    break  # partial line: a writer is mid-append
                pos += len(raw)
                try:
                    rec = json.loads(raw)
                except ValueError:
                    log.warning("bus %s: skipping unreadable line ending at %d", channel, pos)
                    continue
                if wanted is not None and rec.get("type") not in wanted:
                    continue
                rec["id"] = pos
                rec.setdefault("channel", channel)
                out.append(Event.from_dict(rec))
                if limit is not None and len(out) >= limit:
                    break
        return out, pos

    def wait(self, channel: str, pos: int, timeout: float) -> bool:
        """Block until the channel holds more than ``pos`` bytes; False on timeout.
        Wakes at once for this process's own publishes, else polls (other processes)."""
        deadline = time.monotonic() + timeout
        while True:
            if self.head(channel) > pos:
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            with self._cond:
                self._cond.wait(min(self.poll, left))

    def subscribe(self, channel: str, since: Optional[int] = None, types: Types = None,
                  stop: Optional[threading.Event] = None, timeout: Optional[float] = None) -> Iterator[Event]:
        """Follow a channel: yield events after ``since`` (None = from now on) as they arrive.

        Ends when ``stop`` is set, or after ``timeout`` seconds without any new event.
        """
        pos = self.head(channel) if since is None else int(since)
        quiet_since = time.monotonic()
        while stop is None or not stop.is_set():
            events, nxt = self.read(channel, pos, types)
            if nxt != pos:
                quiet_since = time.monotonic()
            for ev in events:
                yield ev
                if stop is not None and stop.is_set():
                    return
            pos = nxt
            if timeout is not None and time.monotonic() - quiet_since >= timeout:
                return
            self.wait(channel, pos, 0.5 if timeout is None else max(0.01, min(0.5, timeout)))


class RemoteBus:
    """The bus of a blast-server, over HTTP: POST to publish, SSE to read and follow."""

    def __init__(self, url: str, timeout: float = 10.0, keepalive: float = 2.0, retry: float = 1.0):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.keepalive = keepalive
        self.retry = retry
        # The bus server is local (or on the LAN); a corporate HTTP proxy must not sit in between.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __repr__(self) -> str:
        return f"RemoteBus({self.url!r})"

    def _channel_url(self, channel: str, **params: Any) -> str:
        q = {k: v for k, v in params.items() if v is not None}
        return f"{self.url}/api/bus/{check_channel(channel)}" + (f"?{urllib.parse.urlencode(q)}" if q else "")

    def channels(self) -> List[Dict[str, Any]]:
        with self._opener.open(f"{self.url}/api/bus", timeout=self.timeout) as r:
            return json.loads(r.read())["channels"]

    def publish(self, channel: str, type: str, data: Optional[Dict[str, Any]] = None,
                source: Optional[str] = None) -> Event:
        check_type(type)
        body = json.dumps({"type": type, "data": data or {}, "source": source}).encode()
        req = urllib.request.Request(self._channel_url(channel), data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                return Event.from_dict(json.loads(r.read())["event"])
        except urllib.error.HTTPError as e:
            raise BusError(_http_error(e)) from None

    def _stream(self, channel: str, since: Union[int, str], types: Types, follow: bool) -> Any:
        wanted = _type_set(types)
        url = self._channel_url(channel, since=since, follow=None if follow else 0,
                                types=",".join(sorted(wanted)) if wanted else None,
                                keepalive=self.keepalive if follow else None)
        req = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
        try:
            # Socket timeout well above the keepalive: a silent socket means a dead server.
            return self._opener.open(req, timeout=max(self.timeout, self.keepalive * 4))
        except urllib.error.HTTPError as e:
            raise BusError(_http_error(e)) from None

    def read(self, channel: str, since: int = 0, types: Types = None,
             limit: Optional[int] = None) -> Tuple[List[Event], int]:
        out: List[Event] = []
        pos = int(since or 0)
        with self._stream(channel, pos, types, follow=False) as r:
            dec = SSEDecoder()
            for raw in r:
                msg = dec.feed(raw.decode("utf-8"))
                if msg is None:
                    continue
                ev = Event.from_dict(json.loads(msg.data))
                out.append(ev)
                pos = ev.id
                if limit is not None and len(out) >= limit:
                    break
        return out, pos

    def subscribe(self, channel: str, since: Optional[int] = None, types: Types = None,
                  stop: Optional[threading.Event] = None, timeout: Optional[float] = None) -> Iterator[Event]:
        """Follow a channel over SSE, reconnecting (from the last event seen) when the
        connection drops. Ends when ``stop`` is set or after ``timeout`` quiet seconds."""
        pos: Union[int, str] = "end" if since is None else int(since)
        quiet_since = time.monotonic()
        backoff = self.retry

        def done() -> bool:
            if stop is not None and stop.is_set():
                return True
            return timeout is not None and time.monotonic() - quiet_since >= timeout

        while not done():
            try:
                with self._stream(channel, pos, types, follow=True) as r:
                    backoff = self.retry
                    dec = SSEDecoder()
                    for raw in r:
                        msg = dec.feed(raw.decode("utf-8"))
                        if msg is not None:
                            ev = Event.from_dict(json.loads(msg.data))
                            pos = ev.id
                            quiet_since = time.monotonic()
                            yield ev
                        if done():
                            return
                    if pos == "end" and dec.last_id is not None:
                        pos = int(dec.last_id)
            except BusError:
                raise
            except (OSError, socket.timeout, urllib.error.URLError) as e:
                log.debug("bus %s: stream dropped (%s); reconnecting", channel, e)
            if done():
                return
            if pos == "end":
                pos = self._head(channel)
            time.sleep(backoff)
            backoff = min(backoff * 2, 10.0)

    def _head(self, channel: str) -> Union[int, str]:
        try:
            for c in self.channels():
                if c["name"] == channel:
                    return int(c["bytes"])
            return 0
        except (OSError, ValueError, KeyError):
            return "end"


def _http_error(e: "urllib.error.HTTPError") -> str:
    try:
        return f"bus server {e.code}: {json.loads(e.read()).get('error')}"
    except Exception:  # noqa: BLE001
        return f"bus server {e.code}: {e.reason}"


Bus = Union[LocalBus, RemoteBus]


def open_bus(home: Optional[Union[str, Path]] = None, url: Optional[str] = None) -> Bus:
    """RemoteBus for ``url`` (else ``$BLAST_BUS_URL``), otherwise the LocalBus of the home.
    ``$BLAST_BUS_URL=local`` forces the LocalBus."""
    url = url or os.environ.get(BUS_URL_ENV, "").strip() or None
    if url and url.lower() != "local":
        return RemoteBus(url)
    from .setup.projects import default_home
    return LocalBus(default_home(str(home) if home else None))


class Cursor:
    """Where a named consumer has got to on a channel: ``bus/cursors/<name>.json`` in a home.

    A consumer saves the cursor after it has handled an event, so after a crash it handles
    that event again (at-least-once); handlers must be idempotent.
    """

    def __init__(self, home: Union[str, Path], name: str, channel: str):
        check_channel(name)
        self.channel = check_channel(channel)
        self.path = Path(home) / "bus" / "cursors" / f"{name}.json"

    def load(self) -> Optional[int]:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        return int(d["id"]) if d.get("channel") == self.channel and "id" in d else None

    def save(self, event_id: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"channel": self.channel, "id": int(event_id), "ts": time.time()}),
                       encoding="utf-8")
        os.replace(tmp, self.path)


__all__ = ["Bus", "BusError", "Cursor", "Event", "LocalBus", "RemoteBus", "open_bus", "check_channel",
           "check_type", "BUS_URL_ENV"]
