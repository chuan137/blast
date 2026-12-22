"""Capture proxy: sits between an agent and its model API, passes every byte through
unchanged (streams included), and hands each finished call to an ``Extractor``.

The blast-lib version of proxy/logger_proxy.py + wrap_agent.sh, on the standard library
only (no FastAPI, uvicorn or httpx), so it ships with the package:

    blast wrap -- claude              # proxy on a free port as HTTPS_PROXY, api.anthropic.com intercepted
    blast wrap --no-forward -- claude # ANTHROPIC_BASE_URL -> the proxy instead (no Remote Control)
    blast wrap -- codex               # OPENAI_BASE_URL -> the proxy
    blast learn proxy --port 9787           # long-running, for agents you start yourself

Requests leave through urllib, so HTTPS_PROXY / NO_PROXY and the system CA store apply
as for any Python client. The proxy asks the upstream for an uncompressed reply
(``Accept-Encoding: identity``) so the extractor can read it; the agent cannot tell.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import random
import select
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from .extractor import Extractor

log = logging.getLogger("blast.extract.proxy")

ANTHROPIC_URL = "https://api.anthropic.com"
OPENAI_URL = "https://api.openai.com"
DEFAULT_PORT = 9787
UPSTREAM_TIMEOUT = 600.0
TICK_SECS = 5.0
AGENT_HEADER = "x-claude-code-agent-id"  # set by Claude Code on a subagent's calls only
SESSION_HEADER = "X-Claude-Code-Session-Id"  # used as the session id when the client sends it

HOP_BY_HOP = frozenset({"host", "content-length", "connection", "keep-alive", "proxy-connection",
                        "proxy-authorization", "proxy-authenticate", "te", "trailer", "trailers",
                        "transfer-encoding", "upgrade", "accept-encoding"})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Pass redirects back to the agent untouched instead of following them here."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def inherited_wrap_proxy(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The HTTPS_PROXY of ``env`` (default: the process') when it is an outer ``blast wrap``'s
    capture proxy: BLAST_SESSION_ID set and the proxy a loopback address. Else None."""
    env = os.environ if env is None else env
    if not env.get("BLAST_SESSION_ID"):
        return None
    for var in ("HTTPS_PROXY", "https_proxy"):
        url = env.get(var)
        if url and (urlsplit(url if "//" in url else "//" + url).hostname
                    in ("127.0.0.1", "localhost", "::1")):
            return url
    return None


def _upstream_proxy_handlers() -> list:
    """Opener handlers for the upstream connection: the environment's proxies, minus an inherited
    outer wrap proxy (whose throwaway CA Python does not trust), with one log line saying so."""
    outer = inherited_wrap_proxy()
    if outer is None:
        return []
    log.warning("HTTPS_PROXY %s is another blast wrap's capture proxy (session %s): the upstream "
                "connection ignores it and goes direct", outer, os.environ.get("BLAST_SESSION_ID"))
    proxies = {k: v for k, v in urllib.request.getproxies_environment().items() if v != outer}
    return [urllib.request.ProxyHandler(proxies)]


class CaptureProxy(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, upstream: str, extractor: Extractor, timeout: float = UPSTREAM_TIMEOUT):
        self.upstream = upstream.rstrip("/")
        self.extractor = extractor
        self.upstream_timeout = timeout
        # env proxies still apply, except one that is an outer blast wrap's capture proxy
        self.opener = urllib.request.build_opener(_NoRedirect(), *_upstream_proxy_handlers())
        self.tls: Optional[ssl.SSLContext] = None  # set by enable_forward(): CONNECT to upstream is intercepted
        self.ca_path: Optional[Path] = None
        self._stop = threading.Event()
        super().__init__(address, _ProxyHandler)

    @property
    def upstream_host(self) -> str:
        return urlsplit(self.upstream).hostname or ""

    def enable_forward(self, workdir: Path) -> Path:
        """Also act as an HTTPS forward proxy: CONNECTs to the upstream host are answered with
        a certificate from a per-run CA (returned, for the agent to trust) and captured; other
        CONNECTs are tunnelled untouched."""
        self.ca_path, cert, key = make_certs(Path(workdir), self.upstream_host)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        ctx.set_alpn_protocols(["http/1.1"])
        self.tls = ctx
        return self.ca_path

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


# Agent hung up on the proxy's side of the connection (a TLS peer that closes without
# close_notify raises SSLEOFError). Only for wfile writes; never swallow ssl.SSLError wholesale.
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError, ssl.SSLZeroReturnError)


class _ProxyHandler(BaseHTTPRequestHandler):
    server: CaptureProxy
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:
        self._forward()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

    def do_CONNECT(self) -> None:
        srv = self.server
        host, _, port = self.path.rpartition(":")
        host = host.strip("[]")
        if srv.tls is not None and host == srv.upstream_host:
            self.send_response(200, "Connection Established")
            self.end_headers()
            try:
                conn = srv.tls.wrap_socket(self.connection, server_side=True)
            except (ssl.SSLError, OSError) as e:
                log.warning("TLS handshake with the agent for %s failed: %s", host, e)
                self.close_connection = True
                return
            _ProxyHandler(conn, self.client_address, srv)  # serves the tunnel's requests until it closes
            self.close_connection = True
            return
        try:
            upstream = socket.create_connection((host, int(port or 443)), timeout=30)
        except (OSError, ValueError) as e:
            self.send_error(502, f"blast proxy: cannot reach {self.path}: {e}")
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        _pipe(self.connection, upstream)
        self.close_connection = True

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
            # name the host that refused, not this proxy's own port (which is what the client sees)
            why = getattr(e, "reason", None) or e
            msg = json.dumps({"type": "error", "error": {
                "type": "proxy_error", "message": f"blast learn proxy: upstream {srv.upstream} unreachable: {why}"}})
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
                try:
                    chunk = read(65536)
                except (OSError, http.client.HTTPException) as e:  # upstream dropped mid-stream (IncompleteRead on a cut chunk)
                    log.warning("upstream read broke on %s %s: %s", self.command, self.path, e)
                    client_gone = True
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                try:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                except _CLIENT_GONE:
                    client_gone = True  # agent hung up (interrupt): stop reading upstream too
                    break
            if not client_gone:
                srv.extractor.capture(method=self.command, path=self.path, status=status, request=body,
                                      response=b"".join(chunks), session_id=self.headers.get(SESSION_HEADER), agent_id=self.headers.get(AGENT_HEADER),
                                      started=started, ended=time.time())
                captured = True
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except _CLIENT_GONE:
            client_gone = True
        except (OSError, http.client.HTTPException) as e:  # header/trailer write or other unexpected failure
            log.warning("stream broke on %s %s: %s", self.command, self.path, e)
            client_gone = True
        finally:
            resp.close()
            if not captured:
                srv.extractor.capture(method=self.command, path=self.path, status=status, request=body,
                                      response=b"".join(chunks), session_id=self.headers.get(SESSION_HEADER), agent_id=self.headers.get(AGENT_HEADER),
                                      started=started, ended=time.time())
        if client_gone:
            self.close_connection = True


def _pipe(a: socket.socket, b: socket.socket) -> None:
    """Copy bytes both ways between two sockets until either side closes."""
    a.settimeout(None)
    b.settimeout(None)
    socks = [a, b]
    try:
        while True:
            readable, _, broken = select.select(socks, [], socks, 60)
            if broken:
                return
            for s in readable:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        return
    finally:
        b.close()


def make_certs(workdir: Path, host: str) -> "tuple[Path, Path, Path]":
    """A throwaway CA and a leaf certificate for ``host`` signed by it, made with the
    ``openssl`` command: (CA cert, leaf cert, leaf key)."""
    workdir.mkdir(parents=True, exist_ok=True)
    ca_key, ca_csr, ca = workdir / "ca.key", workdir / "ca.csr", workdir / "ca.pem"
    key, csr, cert = workdir / "leaf.key", workdir / "leaf.csr", workdir / "leaf.pem"
    ca_ext, leaf_ext = workdir / "ca.ext", workdir / "leaf.ext"
    ca_ext.write_text("basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
                      "subjectKeyIdentifier=hash\n")
    try:
        san = f"IP:{ipaddress.ip_address(host)}"
    except ValueError:
        san = f"DNS:{host}"
    leaf_ext.write_text(f"basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
                        f"extendedKeyUsage=serverAuth\nsubjectAltName={san}\n"
                        f"authorityKeyIdentifier=keyid\n")

    def run(*argv: str) -> None:
        subprocess.run(["openssl", *argv], check=True, capture_output=True)

    run("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", str(ca_key), "-out", str(ca_csr),
        "-subj", "/CN=blast wrap capture CA")
    run("x509", "-req", "-in", str(ca_csr), "-signkey", str(ca_key), "-days", "7",
        "-extfile", str(ca_ext), "-out", str(ca))
    run("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(csr),
        "-subj", f"/CN={host}")
    run("x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key), "-set_serial",
        str(random.getrandbits(63)), "-days", "7", "-extfile", str(leaf_ext), "-out", str(cert))
    return ca, cert, key


STOP_GRACE = 5.0  # seconds a signalled agent has to exit before wrap kills it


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


def _inherited_upstream(env: Dict[str, str], var: str, default: str, suffix: str = "") -> str:
    """The upstream to chain through: the agent's base-URL variable when set, otherwise
    ``default``. The agent's path ``suffix`` is dropped from it, since the agent adds that
    to every request itself."""
    existing = env.get(var, "").rstrip("/")
    if not existing:
        return default
    return existing[:-len(suffix)] if suffix and existing.endswith(suffix) else existing


def wrap(cmd: Sequence[str], extractor: Extractor, *, upstream: Optional[str] = None, port: int = 0,
         env: Optional[Dict[str, str]] = None, forward_dir: Optional[Path] = None) -> int:
    """Run an agent with its model traffic going through a capture proxy; its exit code.

    Starts the proxy, points the agent's base-URL variable at it, runs the agent in the
    foreground (it keeps the terminal), and on exit closes open turns and stops the proxy.
    SIGHUP (the terminal closed) and SIGTERM are passed on to the agent and end the same way.
    With ``forward_dir`` the proxy is the agent's HTTPS_PROXY instead, and the agent trusts a
    per-run CA made there (NODE_EXTRA_CA_CERTS); the base URL stays the real API's.

    If ``upstream`` is not given and the agent's base-URL env var is set, that URL is used as
    the upstream so the agent's own endpoint (gateway or local proxy) is kept (not with
    ``forward_dir``: the agent then keeps its base URL and never talks to our upstream setting).
    """
    default_up, var, suffix = agent_upstream(cmd)
    child_env = dict(os.environ if env is None else env)
    resolved_upstream = upstream or (default_up if forward_dir is not None
                                     else _inherited_upstream(child_env, var, default_up, suffix))
    proxy = start_proxy(extractor, resolved_upstream, port=port)
    if forward_dir is not None:
        ca = proxy.enable_forward(forward_dir)
        extra = child_env.get("NODE_EXTRA_CA_CERTS")
        if extra and Path(extra).is_file():  # keep the caller's extra CAs: trust both
            bundle = Path(forward_dir) / "ca-bundle.pem"
            bundle.write_bytes(Path(extra).read_bytes() + b"\n" + ca.read_bytes())
            ca = bundle
        child_env["NODE_EXTRA_CA_CERTS"] = str(ca)
        child_env["HTTPS_PROXY"] = child_env["https_proxy"] = proxy.url
    else:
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
    stop: List[int] = []  # the signal that asked us to end; the handler only records it, so repeats are harmless
    previous: Dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGHUP, signal.SIGTERM):
            if signal.getsignal(signum) != signal.SIG_IGN:  # under nohup the hangup stays ignored
                previous[signum] = signal.signal(signum, lambda num, _frame: stop.append(num))
    try:
        proc = subprocess.Popen(list(cmd), env=child_env)
        kill_at: Optional[float] = None
        while True:
            try:
                rc = proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if stop and kill_at is None:
                    proc.send_signal(stop[0])
                    kill_at = time.monotonic() + STOP_GRACE
                elif kill_at is not None and time.monotonic() > kill_at:
                    proc.kill()
            except KeyboardInterrupt:  # the agent got the same SIGINT; let it decide
                continue
    finally:
        # The child has left the foreground. Finish recording its session even
        # if another Ctrl-C arrives while the proxy's serving thread stops.
        on_main_thread = threading.current_thread() is threading.main_thread()
        if on_main_thread:
            previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            proxy.shutdown()
            proxy.server_close()
            extractor.close()
            extractor.session_ended(returncode=rc)
        finally:
            if on_main_thread:
                signal.signal(signal.SIGINT, previous_sigint)
            for signum, handler in previous.items():
                signal.signal(signum, handler)
    return 128 - rc if stop and rc < 0 else rc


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
