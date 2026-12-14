"""Read an agent process's two pipes (docs/design/agent-runtime.md, "Process and event contracts").

``drain`` is the only reader of both pipes: it reads them together until the process is done or
the timeout, keeps a bounded tail of each and hands every whole stdout line to ``on_line`` and every
stderr chunk to ``on_stderr``, both of which run on the reading thread and so must be cheap (event
decoding). Anything that may be slow or
fail (a collector) goes behind a ``LineSink``, which has its own thread and drops rather than blocks.
"""
from __future__ import annotations

import logging
import os
import selectors
import subprocess
import threading
import time
from collections import deque
from typing import Callable, Deque, Optional, Tuple

log = logging.getLogger("blast.agents")

CHUNK = 65536
STDOUT_LIMIT = 64 << 20  # a whole single-object result has to fit
EVENT_TAIL = 64 << 10    # stdout kept when its lines are decoded as they arrive
STDERR_LIMIT = 256 << 10
LINE_LIMIT = 8 << 20     # a longer line is not an event: it is skipped
DRAIN_GRACE = 5.0        # after the group is killed, for a process that left the group and holds a pipe
SINK_LIMIT = 16 << 20    # characters waiting for a slow collector
SINK_STOP_TIMEOUT = 5.0


class _Tail:
    """The last ``limit`` bytes written."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.size = 0
        self.chunks: Deque[bytes] = deque()

    def write(self, data: bytes) -> None:
        self.chunks.append(data)
        self.size += len(data)
        while self.size - len(self.chunks[0]) >= self.limit:
            self.size -= len(self.chunks.popleft())

    def text(self) -> str:
        return b"".join(self.chunks)[-self.limit:].decode("utf-8", "replace").replace("\r\n", "\n")


class _Lines:
    """Whole lines out of arbitrary chunks; a partial line waits for the next one."""

    def __init__(self, on_line: Callable[[str], None], limit: int,
                 on_skip: Optional[Callable[[], None]] = None) -> None:
        self.on_line, self.limit, self.on_skip = on_line, limit, on_skip
        self.partial = bytearray()
        self.skipping = False  # inside a line that already went over the limit

    def write(self, data: bytes) -> None:
        *whole, rest = data.split(b"\n")
        for piece in whole:
            self._add(piece)
            self.close()
        self._add(rest)

    def _add(self, piece: bytes) -> None:
        if not self.skipping:
            self.partial += piece
            if len(self.partial) > self.limit:
                log.warning("agent output line over %d bytes skipped", self.limit)
                self.partial.clear()
                self.skipping = True
                if self.on_skip:
                    self.on_skip()

    def close(self) -> None:
        """End the current line (also the unterminated last one)."""
        if self.partial and not self.skipping:
            self.on_line(self.partial.decode("utf-8", "replace"))
        self.partial.clear()
        self.skipping = False


def drain(proc: subprocess.Popen, timeout: float, *, kill: Callable[[subprocess.Popen], None],
          on_line: Optional[Callable[[str], None]] = None, stdout_limit: int = STDOUT_LIMIT,
          line_limit: int = LINE_LIMIT, on_skip: Optional[Callable[[], None]] = None,
          on_stderr: Optional[Callable[[bytes], None]] = None) -> Tuple[str, str, bool]:
    """(stdout, stderr, timed_out) once ``proc`` has exited and both pipes are closed. At
    ``timeout`` it is ``kill``-ed and what it had written is still read. ``on_skip`` is called for
    each stdout line over ``line_limit``, which never reaches ``on_line``."""
    out, err = _Tail(stdout_limit), _Tail(STDERR_LIMIT)
    lines = _Lines(on_line, line_limit, on_skip) if on_line else None
    deadline = time.monotonic() + timeout
    timed_out = False
    with selectors.DefaultSelector() as sel:
        for stream, tail, consume in ((proc.stdout, out, lines.write if lines else None),
                                      (proc.stderr, err, on_stderr)):
            if stream is not None:
                sel.register(stream.fileno(), selectors.EVENT_READ, (tail, consume))

        def read_until(end: float) -> bool:
            """False when ``end`` passed with a pipe still open."""
            while sel.get_map():
                left = end - time.monotonic()
                if left <= 0:
                    return False
                for key, _ in sel.select(min(left, 1.0)):
                    data = os.read(key.fd, CHUNK)
                    if not data:
                        sel.unregister(key.fd)
                        continue
                    tail, consume = key.data
                    tail.write(data)
                    if consume:
                        consume(data)
            return True

        done = read_until(deadline)
        if done:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                done = False
        if not done:
            timed_out = True
            kill(proc)
            read_until(time.monotonic() + DRAIN_GRACE)
            proc.wait()
    if lines:
        lines.close()
    return out.text(), err.text(), timed_out


class LineSink:
    """Hands lines to ``collect`` on its own thread. ``offer`` never blocks: past ``limit``
    queued characters, lines are dropped and counted. A ``collect`` that raises loses that line only."""

    def __init__(self, collect: Callable[[str], None], limit: int = SINK_LIMIT) -> None:
        self.collect, self.limit = collect, limit
        self.dropped = 0
        self.failed = 0
        self._lines: Deque[str] = deque()
        self._size = 0
        self._closed = False
        self._abandoned = False
        self._ready = threading.Condition()
        self._thread = threading.Thread(target=self._loop, name="agent-collector", daemon=True)
        self._thread.start()

    def offer(self, line: str) -> None:
        with self._ready:
            if self._closed or self._size + len(line) > self.limit:
                self.dropped += 1
                return
            self._lines.append(line)
            self._size += len(line)
            self._ready.notify()

    def close(self, timeout: float = SINK_STOP_TIMEOUT) -> None:
        """Deliver what is queued for ``timeout`` s, then drop the rest. Returns only once ``collect``
        is not running and never will again, so what it uses may be cleaned up. A call already running
        cannot be interrupted and is waited for: ``collect`` must bound its own I/O."""
        with self._ready:
            self._closed = True
            self._ready.notify()
        self._thread.join(timeout)
        with self._ready:
            self._abandoned = True
            self.dropped += len(self._lines)
            self._lines.clear()
        if self._thread.is_alive():
            log.warning("agent output collector still running after %ss; waiting for it", timeout)
            self._thread.join()
        if self.dropped or self.failed:
            log.warning("agent output collector: %d lines dropped, %d failed", self.dropped, self.failed)

    def _loop(self) -> None:
        while True:
            with self._ready:
                self._ready.wait_for(lambda: self._lines or self._closed or self._abandoned)
                if self._abandoned or not self._lines:
                    return
                line = self._lines.popleft()
                self._size -= len(line)
            try:
                self.collect(line)
            except Exception:
                self.failed += 1
                if self.failed == 1:
                    log.exception("agent output collector failed")
