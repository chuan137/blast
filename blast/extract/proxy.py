"""Capture proxy: sits between an agent and its model API, passes every byte through
unchanged (streams included), and hands each finished call to an ``Extractor``.

The blast-lib version of proxy/logger_proxy.py + wrap_agent.sh, on the standard library
only (no FastAPI, uvicorn or httpx), so it ships with the package:

    blast wrap -- claude              # proxy on a free port, ANTHROPIC_BASE_URL -> it
    blast wrap -- codex               # OPENAI_BASE_URL instead
    blast learn proxy --port 9787           # long-running, for agents you start yourself

Requests leave through urllib, so HTTPS_PROXY / NO_PROXY and the system CA store apply
as for any Python client. The proxy asks the upstream for an uncompressed reply
(``Accept-Encoding: identity``) so the extractor can read it; the agent cannot tell.
"""
from __future__ import annotations

import json
import logging
import os
import random
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .extractor import Extractor

log = logging.getLogger("blast.extract.proxy")

ANTHROPIC_URL = "https://api.anthropic.com"
OPENAI_URL = "https://api.openai.com"
DEFAULT_PORT = 9787
UPSTREAM_TIMEOUT = 600.0
TICK_SECS = 5.0
SESSION_HEADER = "X-Claude-Code-Session-Id"  # used as the session id when the client sends it

HOP_BY_HOP = frozenset({"host", "content-length", "connection", "keep-alive", "proxy-connection",
                        "proxy-authorization", "proxy-authenticate", "te", "trailer", "trailers",
                        "transfer-encoding", "upgrade", "accept-encoding"})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Pass redirects back to the agent untouched instead of following them here."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class CaptureProxy(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, upstream: str, extractor: Extractor, timeout: float = UPSTREAM_TIMEOUT):
        self.upstream = upstream.rstrip("/")
        self.extractor = extractor
        self.upstream_timeout = timeout
        self.opener = urllib.request.build_opener(_NoRedirect())  # env proxies still apply
        self._stop = threading.Event()
        super().__init__(address, _ProxyHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def handle_error(self, request, client_address) -> None:
        # The agent dropping an idle keep-alive connection is routine; socketserver's default
        # would dump a traceback onto the terminal the agent owns.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            log.debug("client %s disconnected: %s", client_address, exc)
        else:
            log.error("error handling request from %s", client_address, exc_info=True)

    def serve_forever(self, *args: Any, **kwargs: Any) -> None:
        threading.Thread(target=self._tick, name="blast-extract-tick", daemon=True).start()
        super().serve_forever(*args, **kwargs)

    def _tick(self) -> None:
        while not self._stop.wait(TICK_SECS):
            self.extractor.flush_idle()

    def server_close(self) -> None:
        self._stop.set()
        super().server_close()


class _ProxyHandler(BaseHTTPRequestHandler):
    server: CaptureProxy
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:
        self._forward()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

    def _read_body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass  # trailers
                    return bytes(out)
                out += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _forward(self) -> None:
        srv = self.server
        body = self._read_body()
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        headers["Accept-Encoding"] = "identity"
        req = urllib.request.Request(srv.upstream + self.path, headers=headers, method=self.command,
                                     data=body if (body or self.command in ("POST", "PUT", "PATCH")) else None)
        started = time.time()
        try:
            resp = srv.opener.open(req, timeout=srv.upstream_timeout)
            status = resp.status
        except urllib.error.HTTPError as e:  # 4xx/5xx/3xx: still a reply to pass through
            resp, status = e, e.code
        except (urllib.error.URLError, OSError) as e:
            msg = json.dumps({"type": "error", "error": {"type": "proxy_error",
                                                         "message": f"blast learn proxy: upstream: {e}"}})
            data = msg.encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        captured = False
        chunks: List[bytes] = []
        client_gone = False
        try:
            self.send_response(status)
            for k, v in resp.headers.items():
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            read = getattr(resp, "read1", None) or resp.read
            while True:
                chunk = read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                try:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    client_gone = True  # agent hung up (interrupt): stop reading upstream too
                    break
            if not client_gone:
                srv.extractor.capture(method=self.command, path=self.path, status=status, request=body,
                                      response=b"".join(chunks), session_id=self.headers.get(SESSION_HEADER),
                                      started=started, ended=time.time())
                captured = True
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            client_gone = True
        except OSError as e:  # upstream dropped mid-stream
            log.warning("upstream stream broke on %s %s: %s", self.command, self.path, e)
            client_gone = True
        finally:
            resp.close()
            if not captured:
                srv.extractor.capture(method=self.command, path=self.path, status=status, request=body,
                                      response=b"".join(chunks), session_id=self.headers.get(SESSION_HEADER),
                                      started=started, ended=time.time())
        if client_gone:
            self.close_connection = True


def start_proxy(extractor: Extractor, upstream: str, host: str = "127.0.0.1", port: int = 0) -> CaptureProxy:
    """A running proxy (in a daemon thread); ``port=0`` picks a free port."""
    proxy = CaptureProxy((host, port), upstream, extractor)
    threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.2},
                     name="blast-extract-proxy", daemon=True).start()
    return proxy


def new_session_id() -> str:
    return f"session_{int(time.time())}_{random.randrange(1 << 16):04x}"


def agent_upstream(cmd: Sequence[str]) -> "tuple[str, str, str]":
    """(upstream URL, base-URL env var, path suffix) for the agent ``cmd`` starts."""
    name = Path(cmd[0]).name if cmd else ""
    if name.startswith("codex"):
        return OPENAI_URL, "OPENAI_BASE_URL", "/v1"
    return ANTHROPIC_URL, "ANTHROPIC_BASE_URL", ""


def wrap(cmd: Sequence[str], extractor: Extractor, *, upstream: Optional[str] = None, port: int = 0,
         env: Optional[Dict[str, str]] = None) -> int:
    """Run an agent with its model traffic going through a capture proxy; its exit code.

    Starts the proxy, points the agent's base-URL variable at it, runs the agent in the
    foreground (it keeps the terminal), and on exit closes open turns and stops the proxy.
    """
    default_up, var, suffix = agent_upstream(cmd)
    proxy = start_proxy(extractor, upstream or default_up, port=port)
    child_env = dict(os.environ if env is None else env)
    child_env[var] = proxy.url + suffix
    child_env["BLAST_SESSION_ID"] = extractor.session_id
    no_proxy = [h for h in child_env.get("NO_PROXY", child_env.get("no_proxy", "")).split(",") if h]
    for h in ("127.0.0.1", "localhost"):
        if h not in no_proxy:
            no_proxy.append(h)
    child_env["NO_PROXY"] = child_env["no_proxy"] = ",".join(no_proxy)
    extractor.session_started(proxy=proxy.url, upstream=proxy.upstream, command=list(cmd[:1]))
    log.info("capturing %s via %s (session %s)", cmd[0], proxy.url, extractor.session_id)
    rc = 1
    try:
        proc = subprocess.Popen(list(cmd), env=child_env)
        while True:
            try:
                rc = proc.wait()
                break
            except KeyboardInterrupt:  # the agent got the same SIGINT; let it decide
                continue
    finally:
        proxy.shutdown()
        proxy.server_close()
        extractor.close()
        extractor.session_ended(returncode=rc)
    return rc


def serve(extractor: Extractor, upstream: str, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> None:
    """Run a proxy in the foreground until SIGINT/SIGTERM."""
    proxy = CaptureProxy((host, port), upstream, extractor)
    def on_term(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_term)
    extractor.session_started(proxy=proxy.url, upstream=proxy.upstream)
    log.info("capture proxy on %s -> %s (session %s)", proxy.url, proxy.upstream, extractor.session_id)
    try:
        proxy.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        proxy.server_close()
        extractor.close()
        extractor.session_ended()


__all__ = ["ANTHROPIC_URL", "OPENAI_URL", "CaptureProxy", "agent_upstream", "new_session_id", "serve",
           "start_proxy", "wrap"]
