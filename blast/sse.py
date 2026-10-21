"""Server-sent events: one decoder for every SSE stream blast reads or writes.

Used both for the model APIs' streams the extractor captures (Anthropic, OpenAI) and
for blast's own event bus (``/api/bus/<channel>``).

    encode(data, event=None, id=None)   one message, ready to write to the socket
    SSEDecoder().feed(line)             incremental: a message whenever a blank line ends one
    iter_messages(text)                 every message in a complete stream
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Iterator, List, Optional


@dataclass
class SSEMessage:
    data: str
    event: Optional[str] = None
    id: Optional[str] = None
    retry: Optional[int] = None


def encode(data: str, event: Optional[str] = None, id: Optional[str] = None) -> bytes:
    """One SSE message. Multi-line data becomes several ``data:`` lines, as the spec requires."""
    out: List[str] = []
    if id is not None:
        out.append(f"id: {id}")
    if event is not None:
        out.append(f"event: {event}")
    for line in data.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        out.append(f"data: {line}")
    return ("\n".join(out) + "\n\n").encode("utf-8")


class SSEDecoder:
    """Feed lines (with or without their line ending); get a message at each blank line.

    Comment lines (``: keepalive``) and messages without data are dropped, except that an
    ``id:`` alone still moves ``last_id`` forward, as in the browser's EventSource.
    """

    def __init__(self) -> None:
        self.last_id: Optional[str] = None
        self._data: List[str] = []
        self._event: Optional[str] = None
        self._id: Optional[str] = None
        self._retry: Optional[int] = None

    def feed(self, line: str) -> Optional[SSEMessage]:
        line = line.rstrip("\r\n")
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value
        elif field == "id" and "\0" not in value:
            self._id = value
        elif field == "retry" and value.isdigit():
            self._retry = int(value)
        return None

    def flush(self) -> Optional[SSEMessage]:
        """The message still open at the end of a stream that lacks its final blank line."""
        return self._dispatch()

    def _dispatch(self) -> Optional[SSEMessage]:
        if self._id is not None:
            self.last_id = self._id
        msg = None
        if self._data:
            msg = SSEMessage("\n".join(self._data), self._event, self._id, self._retry)
        self._data, self._event, self._id, self._retry = [], None, None, None
        return msg


def iter_lines_messages(lines: Iterable[str]) -> Iterator[SSEMessage]:
    dec = SSEDecoder()
    for line in lines:
        msg = dec.feed(line)
        if msg is not None:
            yield msg
    tail = dec.flush()
    if tail is not None:
        yield tail


def iter_messages(text: str) -> Iterator[SSEMessage]:
    """Every message of a complete stream; CRLF, CR and LF line endings all work."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return iter_lines_messages(text.split("\n"))
