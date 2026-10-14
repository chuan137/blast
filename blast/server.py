"""Blast embedding server: keeps one model loaded and serves embeddings over
local HTTP, so short-lived agent processes don't each pay the model load.

    uv run blast-embed-server                 # 127.0.0.1:8765
    uv run blast-embed-server --port 9000

API (JSON):
    GET  /health  -> {"status": "ok", "model": str, "dim": int}
    POST /embed   {"texts": [str, ...]}
                  -> {"model": str, "dim": int, "embeddings": [[float, ...], ...]}
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict

from .embeddings import DEFAULT_MODEL, Embedder, EmbeddingUnavailable, LocalEmbedder

log = logging.getLogger("blast.server")

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_TEXTS = 512


class EmbedServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128  # default 5 drops bursts of parallel agents (1s SYN retry)

    def __init__(self, address, embedder: Embedder):
        self.embedder = embedder
        self.encode_lock = threading.Lock()  # one encode at a time on the model
        self.dim = int(embedder.encode(["warmup"]).shape[1])  # load before serving
        super().__init__(address, _Handler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


class _Handler(BaseHTTPRequestHandler):
    server: EmbedServer
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, body: Dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code: int, message: str) -> None:
        self._send(code, {"error": message})

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, {"status": "ok", "model": self.server.embedder.model_id, "dim": self.server.dim})
        else:
            self._error(404, "not found")

    def do_POST(self) -> None:
        if self.path != "/embed":
            return self._error(404, "not found")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            return self._error(413, f"body larger than {MAX_BODY_BYTES} bytes")
        try:
            body = json.loads(self.rfile.read(length) or b"null")
        except json.JSONDecodeError:
            return self._error(400, "invalid JSON")
        texts = body.get("texts") if isinstance(body, dict) else None
        if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
            return self._error(400, 'expected {"texts": [string, ...]}')
        if len(texts) > MAX_TEXTS:
            return self._error(413, f"at most {MAX_TEXTS} texts per request")

        started = time.perf_counter()
        try:
            with self.server.encode_lock:
                vecs = self.server.embedder.encode(texts) if texts else []
        except EmbeddingUnavailable as e:
            return self._error(503, str(e))
        except Exception as e:  # keep serving other clients
            log.exception("encode failed")
            return self._error(500, f"encode failed: {e}")
        log.debug("embedded %d text(s) in %.1f ms", len(texts), (time.perf_counter() - started) * 1e3)

        self._send(200, {
            "model": self.server.embedder.model_id,
            "dim": self.server.dim,
            "embeddings": [v.tolist() for v in vecs],
        })

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)


def make_server(embedder: Embedder, host: str = "127.0.0.1", port: int = 8765) -> EmbedServer:
    return EmbedServer((host, port), embedder)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: localhost only)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("-v", "--verbose", action="store_true", help="log every request")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log.info("loading %s ...", args.model)
    started = time.perf_counter()
    try:
        server = make_server(LocalEmbedder(args.model), args.host, args.port)
    except EmbeddingUnavailable as e:
        log.error("cannot load model: %s", e)
        sys.exit(1)
    except OSError as e:
        log.error("cannot bind %s:%d: %s", args.host, args.port, e)
        sys.exit(1)
    log.info("model ready in %.1fs (dim=%d); serving on %s", time.perf_counter() - started, server.dim, server.url)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        log.info("stopped")


if __name__ == "__main__":
    main()
