"""Restricted host auth proxy: one loopback HTTP server, bearer and model list per run.

The child holds only a short-lived bearer. The host login is read here, per request, and
added on the way to one fixed upstream. It is never written or refreshed: after a 401 the
file is read once more, in case its owner has updated it, and nothing else is tried.

    with run_auth_gateway(run_id, credentials, models=("m",), wire=wire) as gateway:
        env.update(gateway.env())      # base URL and bearer, for this child only

The server accepts one ``POST`` path (the wire's), either directly or in the absolute form an
HTTP proxy receives (``http://blast-auth.test/<path>``), and nothing else; the wire says whether
a query string is ignored. Only the headers the wire names are forwarded, and no upstream error detail is
returned or logged: not an error body, and not an error event inside the stream.
"""
from __future__ import annotations
import base64

import http.client
import json
import logging
import re
import secrets
import select
import socket
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Collection, Iterator, Optional
from urllib.parse import urlsplit

from .wire import DEFAULT_WIRE, Credential, CredentialError, Wire

log = logging.getLogger(__name__)

VIRTUAL_HOST = "blast-auth.test"  # destination name when a sandbox routes HTTP to the port
BASE_URL = "BLAST_MODEL_BASE_URL"
TOKEN = "BLAST_MODEL_TOKEN"
MAX_BODY = 16 * 2 ** 20
TTL = 3600.0
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 300.0  # longest silence from the upstream
CLIENT_TIMEOUT = 30.0
KUBE_PORT = 443  # the one port a CONNECT tunnel may ask for and dial
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_HEADER_VALUE = re.compile(r"[\x21-\x7e]+")
MAX_EVENT = 16 * 2 ** 20
_EVENT_NAME = re.compile(r"[A-Za-z0-9_.]{1,100}")
_FAMILY_PATTERN = re.compile(r"claude-(?:haiku|sonnet|opus)-\*")
_CLAUDE_WIRE_MODEL = re.compile(r"claude-[a-z0-9][a-z0-9._-]*")


def __getattr__(name: str):
    """What the wire module defines (loaders, wire objects, the default upstream), for callers
    that import it from here."""
    from . import wire
    if name == "UPSTREAM":
        return wire.DEFAULT_WIRE.upstream
    if name.startswith("_") or not hasattr(wire, name):
        raise AttributeError(name)
    return getattr(wire, name)


class _Refused(Exception):
    def __init__(self, status: int, message: str, retry_after: str = "", event: bool = False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.event = event  # the wire's own error event is the body


def _kill(sock) -> None:
    # The base-class call: SSLSocket.shutdown drops the TLS state first, so a concurrent
    # reader would be handed raw ciphertext.
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


def _hung_up(sock) -> bool:
    try:
        return bool(select.select([sock], [], [], 0)[0]) and not sock.recv(1, socket.MSG_PEEK)
    except (OSError, ValueError):
        return True


class _Events:
    """Rebuild an SSE stream one whole event at a time. Only ``event`` and JSON ``data``
    survive; an error, or anything that cannot be checked for one, ends the stream."""

    def __init__(self, wire: Wire = DEFAULT_WIRE):
        self.wire = wire
        self.failed = False
        self.typed = False
        self._partial: list = []  # pieces of the unfinished line
        self._name = ""
        self._data: list = []
        self._size = 0

    def feed(self, chunk: bytes) -> bytes:
        """The events completed by ``chunk``, ready to send."""
        self._size += len(chunk)
        self._partial.append(chunk)
        out = []
        if b"\n" in chunk or b"\r" in chunk:
            lines = b"".join(self._partial).splitlines(keepends=True)
            # An unended line waits; so does a final CR, which may be half of a CRLF.
            self._partial = [] if lines[-1].endswith(b"\n") else [lines.pop()]
            for line in lines:
                out.append(self._line(line.rstrip(b"\r\n")))
                if self.failed:
                    break
        if self._size > MAX_EVENT and not self.failed:
            self.failed = True
            out.append(self.wire.failure(None))
        return b"".join(out)

    def _line(self, line: bytes) -> bytes:
        if line:
            name, _, value = line.partition(b":")
            value = value.removeprefix(b" ")
            if name == b"data":
                self._data.append(value)
            elif name == b"event":
                self._name = value.decode("utf-8", "replace")
            return b""  # comments and other fields are dropped
        name, data = self._name, b"\n".join(self._data)
        self._name, self._data, self._size = "", [], 0
        if not data:
            return b":\n\n"  # keeps an idle client waiting
        if data == b"[DONE]":
            return b"data: [DONE]\n\n"
        try:
            event = json.loads(data)
            kind = event.get("type")
            response = event.get("response")
            error = event.get("error")
            if error is None and isinstance(response, dict):
                error = response.get("error")
            if error is None and not {kind, name} & set(self.wire.error_events):
                self.typed = isinstance(kind, str) and bool(_EVENT_NAME.fullmatch(kind))
                head = b"event: %s\n" % name.encode() if _EVENT_NAME.fullmatch(name) else b""
                # Re-encoded, so the client reads the values checked here.
                return head + b"data: %s\n\n" % json.dumps(event).encode()
        except (ValueError, TypeError, AttributeError, RecursionError):
            error = None
            event = None
        self.failed = True
        code = (error.get("code") or error.get("type")) if isinstance(error, dict) else None
        if code is None and isinstance(event, dict):
            code = event.get("code")
        return self.wire.failure(code if isinstance(code, str) else None)


def _first_event(response: http.client.HTTPResponse, events: _Events) -> bytes:
    """Some streams omit Content-Type. Require a complete, typed SSE event
    before accepting one, using the same redaction and framing as the rest."""
    remaining = MAX_EVENT
    try:
        while remaining > 0:
            line = response.readline(remaining)
            remaining -= len(line)
            if not line.endswith(b"\n") or not line.startswith(
                    (b"event:", b"data:", b":", b"id:", b"retry:", b"\n", b"\r\n")):
                break
            ready = events.feed(line)
            if not ready or ready == b":\n\n":
                continue
            if events.typed and not events.failed:
                return ready
            break
    except (OSError, http.client.HTTPException):
        pass
    raise _Refused(502, "upstream reply is not an event stream")


class AuthGateway(ThreadingHTTPServer):
    daemon_threads = False  # server_close joins the handlers, so teardown is complete
    request_queue_size = 16

    def __init__(self, run_id: str, credentials: Callable[[], Credential], models: Collection[str],
                 *, wire: Wire = DEFAULT_WIRE, ttl: float = TTL, upstream: Optional[str] = None,
                 idle_timeout: float = IDLE_TIMEOUT,
                 max_body: int = MAX_BODY, kube_hosts: Collection[str] = ()):
        upstream = upstream or wire.upstream
        target = urlsplit(upstream)
        if upstream != wire.upstream and not (target.scheme == "http" and target.hostname in _LOOPBACK):
            raise ValueError("auth gateway upstream is fixed; only a loopback fake may replace it")
        if isinstance(models, str) or not models:
            raise ValueError("auth gateway needs a list of allowed models")
        self.wire = wire
        self.run_id = run_id
        self.credentials = credentials
        exact = []
        prefixes = []
        for entry in models:
            if not isinstance(entry, str) or not entry:
                raise ValueError("invalid model pattern in auth gateway allowlist")
            if "*" in entry:
                if not _FAMILY_PATTERN.fullmatch(entry):
                    raise ValueError("invalid model pattern in auth gateway allowlist")
                prefixes.append(entry[:-1])
            else:
                exact.append(entry)
        self.models = frozenset(exact)
        self._model_prefixes = tuple(prefixes)
        self.upstream = target
        self.idle_timeout = idle_timeout
        self.max_body = max_body
        self.kube_hosts = frozenset(h.lower() for h in kube_hosts)
        self.token = secrets.token_hex(32)
        self._expires = time.monotonic() + ttl
        self._revoked = threading.Event()
        self._lock = threading.Lock()
        self._clients: set = set()
        self._tls = ssl.create_default_context() if target.scheme == "https" else None
        super().__init__(("127.0.0.1", 0), _Handler)

    def allows_model(self, model: str) -> bool:
        """Whether ``model`` is permitted by exact match or an approved Claude family prefix."""
        return model in self.models or (
            bool(_CLAUDE_WIRE_MODEL.fullmatch(model))
            and any(model.startswith(prefix) for prefix in self._model_prefixes)
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}{self.wire.base_url_suffix}"

    def env(self) -> dict:
        """For the child only: keep the token out of argv, logs and recorded prompts."""
        return {BASE_URL: self.url, TOKEN: self.token}

    @property
    def dead(self) -> bool:
        return self._revoked.is_set() or time.monotonic() >= self._expires

    def revoke(self) -> None:
        """Reject the bearer from now on and cut every open connection."""
        with self._lock:
            self._revoked.set()
            for client in self._clients:
                _kill(client)

    def process_request(self, request, client_address) -> None:
        with self._lock:
            self._clients.add(request)
            if self._revoked.is_set():
                _kill(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request) -> None:
        with self._lock:
            self._clients.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request, client_address) -> None:
        # Exception text can quote a header, so only the type is logged.
        log.debug("auth gateway connection for %s failed: %s", self.run_id,
                  type(sys.exc_info()[1]).__name__)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = CLIENT_TIMEOUT
    server: AuthGateway

    def log_message(self, fmt, *args) -> None:
        pass  # the default quotes the request line

    def send_error(self, code, message=None, explain=None) -> None:
        self._refuse(_Refused(code, "request rejected"))

    def _refuse(self, refused: _Refused) -> None:
        self.close_connection = True
        if refused.event:
            body, kind = self.server.wire.failure(None), "text/event-stream"
        else:
            body, kind = json.dumps({"error": {"message": f"blast auth gateway: {refused}"}}).encode(), "application/json"
        self.send_response_only(refused.status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        if refused.retry_after:
            self.send_header("Retry-After", refused.retry_after)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        log.info("auth gateway refused a request of %s: %d %s", self.server.run_id,
                 refused.status, refused)

    def _authenticate(self, proxy: bool = False) -> None:
        supplied = self.headers.get_all("Authorization") or []
        if proxy and not supplied:  # a client's proxy-URL credentials (Basic, the run token as password)
            sent = self.headers.get_all("Proxy-Authorization") or []
            scheme, _, blob = sent[0].partition(" ") if len(sent) == 1 else ("", "", "")
            try:
                password = base64.b64decode(blob.strip(), validate=True).decode().partition(":")[2]
            except (ValueError, UnicodeDecodeError):
                password = ""
            supplied = [f"Bearer {password}"] if scheme.lower() == "basic" else []
        expected = f"Bearer {self.server.token}".encode()
        if (len(supplied) != 1
                or not secrets.compare_digest(expected, supplied[0].encode("utf-8", "replace"))
                or self.server.dead):
            raise _Refused(401, "invalid or revoked run credential")

    def _check_destination(self) -> None:
        port = self.server.server_address[1]
        local = {f"127.0.0.1:{port}", f"localhost:{port}"}
        virtual = {VIRTUAL_HOST, f"{VIRTUAL_HOST}:80"}
        hosts = self.headers.get_all("Host") or []
        if self.path.startswith("/"):
            path, netloc = self.path, hosts[0] if len(hosts) == 1 else ""
        else:
            target = urlsplit(self.path)
            netloc = target.netloc if target.scheme == "http" else ""
            path = target.path + ("?" + target.query if target.query else "")
        if netloc.lower() not in local | virtual:
            raise _Refused(403, "destination not allowed")
        if self.server.wire.ignore_query:
            path = path.partition("?")[0]
        if path != self.server.wire.path:
            raise _Refused(404, "path not allowed")

    def _body(self) -> bytes:
        lengths = self.headers.get_all("Content-Length") or []
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,12}", lengths[0])):
            raise _Refused(411, "one Content-Length is required")
        if self.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise _Refused(415, "encoded request bodies are not accepted")
        size = int(lengths[0])
        if size > self.server.max_body:
            raise _Refused(413, "request too large")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise _Refused(400, "incomplete request body")
        try:
            data = json.loads(raw)
            model = data["model"]
            stream = data["stream"]
        except (ValueError, KeyError, TypeError, RecursionError):
            raise _Refused(400, "expected a JSON object with model and stream") from None
        if not isinstance(model, str) or not self.server.allows_model(model):
            raise _Refused(403, "model not allowed for this run")
        if stream is not True:
            raise _Refused(400, "only streaming requests are accepted")
        # Re-encoded, so the upstream sees the values checked here even with duplicate keys.
        return json.dumps(data).encode()

    def do_POST(self) -> None:
        self.close_connection = True
        try:
            self._authenticate()
            self._check_destination()
            self._forward(self._body())
        except _Refused as refused:
            self._refuse(refused)

    def _other_method(self) -> None:
        self.close_connection = True
        try:
            self._authenticate()
            raise _Refused(405, "method not allowed")
        except _Refused as refused:
            self._refuse(refused)

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _other_method

    def do_CONNECT(self) -> None:
        """Tunnel bytes, undecrypted, to an allowed host on the Kubernetes port; nothing else."""
        self.close_connection = True
        gateway = self.server
        try:
            self._authenticate(proxy=True)
            host, sep, port = self.path.rpartition(":")
            if not sep or port != "443" or host.lower() not in gateway.kube_hosts:
                raise _Refused(403, "destination not allowed")
            try:
                upstream = socket.create_connection((host, KUBE_PORT), timeout=CONNECT_TIMEOUT)
            except OSError:
                raise _Refused(502, "upstream connection failed") from None
        except _Refused as refused:
            self._refuse(refused)
            return
        with gateway._lock:  # revoke() cuts every tracked socket, including this one
            gateway._clients.add(upstream)
            if gateway.dead:
                _kill(upstream)
        try:
            self.send_response_only(200)
            self.end_headers()
            self.wfile.flush()
            self._pipe(upstream)
        except OSError:
            pass
        finally:
            with gateway._lock:
                gateway._clients.discard(upstream)
            upstream.close()

    def _pipe(self, upstream: socket.socket) -> None:
        client = self.connection
        socks = [client, upstream]
        last = time.monotonic()
        while not self.server.dead:
            ready, _, _ = select.select(socks, [], [], 0.05)
            for sock in ready:
                other = upstream if sock is client else client
                data = self.rfile.read1(65536) if sock is client else sock.recv(65536)
                if not data:
                    return
                other.sendall(data)
                last = time.monotonic()
            if time.monotonic() - last > self.server.idle_timeout:
                return

    def _forward(self, body: bytes) -> None:
        """Send the request with the host login, once more if a 401 finds it updated."""
        gateway = self.server
        done = threading.Event()
        upstream: list = []  # the current upstream socket, for the watcher
        lock = threading.Lock()

        def watch() -> None:
            while not done.wait(0.05):
                if gateway.dead or _hung_up(self.connection):
                    with lock:
                        done.set()
                        for sock in upstream:
                            _kill(sock)
                    _kill(self.connection)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        conn = None
        try:
            credential = self._credential()
            for retry in (False, True):
                conn = self._connect()
                with lock:
                    upstream[:] = [conn.sock]
                    if done.is_set() or gateway.dead:
                        raise _Refused(401, "invalid or revoked run credential")
                response = self._send(conn, credential, body)
                if response.status != 401:
                    break
                conn.close()
                fresh = credential if retry else self._credential()
                if fresh == credential:
                    raise _Refused(401, "host login was rejected; log in again on the host")
                credential = fresh
            self._relay(response, done)
        finally:
            done.set()
            watcher.join()
            if conn is not None:
                conn.close()

    def _credential(self) -> Credential:
        try:
            return self.server.credentials()
        except CredentialError as exc:
            raise _Refused(502, str(exc)) from None

    def _connect(self) -> http.client.HTTPConnection:
        target = self.server.upstream
        if target.scheme == "https":
            conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=CONNECT_TIMEOUT,
                                               context=self.server._tls)
        else:
            conn = http.client.HTTPConnection(target.hostname, target.port, timeout=CONNECT_TIMEOUT)
        try:
            conn.connect()
        except OSError:
            conn.close()
            raise _Refused(502, "upstream connection failed") from None
        conn.sock.settimeout(self.server.idle_timeout)
        return conn

    def _send(self, conn, credential: Credential, body: bytes) -> http.client.HTTPResponse:
        try:
            wire = self.server.wire
            forwarded = {name: value for name in wire.forward_headers
                         if (value := self.headers.get(name)) is not None and _HEADER_VALUE.fullmatch(value)}
            conn.request("POST", self.server.upstream.path, body=body, headers={
                **forwarded, **wire.upstream_headers(credential),
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
                "User-Agent": "blast-auth-gateway",
            })
            return conn.getresponse()
        except TimeoutError:
            raise _Refused(504, "upstream timed out") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise _Refused(502, "upstream request failed") from None

    def _relay(self, response: http.client.HTTPResponse, cancelled: threading.Event) -> None:
        status = response.status
        if status != 200:
            retry_after = response.getheader("Retry-After", "")
            raise _Refused(status if status >= 400 else 502, f"upstream returned HTTP {status}",
                           retry_after if re.fullmatch(r"[0-9]{1,6}", retry_after) else "",
                           event=self.server.wire.http_errors_as_events)
        events = _Events(self.server.wire)
        first = b""
        content_type = response.getheader("Content-Type")
        if content_type is None:
            first = _first_event(response, events)
        elif content_type.partition(";")[0].strip().lower() != "text/event-stream":
            raise _Refused(502, "upstream reply is not an event stream")
        self.send_response_only(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        # A cut stream gets no terminating chunk, so the client cannot take it as complete.
        try:
            if first:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(first), first))
            while not events.failed and (chunk := response.read1(65536)):
                if cancelled.is_set() or self.server.dead:
                    return
                if ready := events.feed(chunk):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(ready), ready))
            if events.failed:
                log.info("auth gateway replaced an upstream error event of %s", self.server.run_id)
            elif cancelled.is_set() or self.server.dead or response.length:
                return
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, http.client.HTTPException):
            log.info("auth gateway stream of %s was cut", self.server.run_id)


@contextmanager
def run_auth_gateway(run_id: str, credentials: Callable[[], Credential],
                     models: Collection[str], **options) -> Iterator[AuthGateway]:
    """Serve one run. Leaving the context revokes the bearer and closes every connection."""
    server = AuthGateway(run_id, credentials, models, **options)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.revoke()
        server.shutdown()
        thread.join()
        server.server_close()
