"""Stopping an agent reply must not warn; a real upstream break must."""
import io
import logging
import ssl
from types import SimpleNamespace

import pytest

from blast.extract.proxy import _ProxyHandler


class _Resp:
    status = 200
    headers = {"Content-Type": "text/event-stream"}

    def __init__(self, reads):
        self.reads = list(reads)

    def read1(self, n):
        item = self.reads.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        pass


class _BadWfile:
    def write(self, data):
        raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol (_ssl.c:2427)")

    def flush(self):
        pass


def _handler(resp, wfile):
    captured = []
    h = object.__new__(_ProxyHandler)
    h.command, h.path = "POST", "/v1/messages?beta=true"
    h.headers = {}
    h.rfile = io.BytesIO(b"")
    h.wfile = wfile
    h.close_connection = False
    h.send_response = lambda *a, **k: None
    h.send_header = lambda *a, **k: None
    h.end_headers = lambda: None
    h.server = SimpleNamespace(
        upstream="http://up", upstream_timeout=1,
        opener=SimpleNamespace(open=lambda req, timeout=None: resp),
        extractor=SimpleNamespace(capture=lambda **kw: captured.append(kw)))
    return h, captured


def test_client_tls_hard_close_is_silent_and_still_captured(caplog):
    h, captured = _handler(_Resp([b"data: a\n\n", b"data: b\n\n"]), _BadWfile())
    with caplog.at_level(logging.DEBUG, logger="blast.extract.proxy"):
        h._forward()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(captured) == 1
    assert h.close_connection


@pytest.mark.parametrize("exc", [ssl.SSLEOFError(8, "EOF"), OSError("reset by upstream")])
def test_upstream_read_break_still_warns_and_is_captured(caplog, exc):
    h, captured = _handler(_Resp([b"data: a\n\n", exc]), io.BytesIO())
    with caplog.at_level(logging.DEBUG, logger="blast.extract.proxy"):
        h._forward()
    warns = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warns) == 1 and "upstream read broke" in warns[0].getMessage()
    assert len(captured) == 1
