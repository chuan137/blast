"""The restricted auth proxy against a local fake provider, with synthetic logins only."""
import http.client
import json
import logging
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blast.agents.auth_gateway import (BASE_URL, TOKEN, UPSTREAM, VIRTUAL_HOST, AuthGateway,
                                       CredentialError, codex_credentials, run_auth_gateway)

MODEL = "synthetic-model"
BODY = {"model": MODEL, "stream": True, "input": "hello"}


class Provider(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self):
        self.seen = []
        self.accept = {"host-token-1"}
        self.reply = None  # (status, headers, body) overrides the stream
        self.hold = None  # keep the stream open after its first event until set
        self.closed = threading.Event()  # the gateway hung up on a held stream
        self.truncate = False
        self.on_reject = lambda: None
        super().__init__(("127.0.0.1", 0), ProviderHandler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/backend-api/codex/responses"


class ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        p = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        p.seen.append((self.path, dict(self.headers), body))
        self.close_connection = True
        if self.headers["Authorization"].removeprefix("Bearer ") not in p.accept:
            p.on_reject()
            return self.plain(401, {}, b"denied host-token-leak")
        if p.reply:
            return self.plain(*p.reply)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Set-Cookie", "session=host-secret")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.chunk(b"data: first\n\n")
        if p.truncate:
            return
        if p.hold:
            while not p.hold.is_set():
                self.connection.settimeout(0.05)
                try:
                    if not self.connection.recv(1):
                        break
                except TimeoutError:
                    continue
                except OSError:
                    break
            if not p.hold.is_set():
                p.closed.set()
                return
        self.chunk(b"data: last\n\n")
        self.wfile.write(b"0\r\n\r\n")

    def chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))

    def plain(self, status, headers, body):
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def provider():
    server = Provider()
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server
    if server.hold:
        server.hold.set()
    server.shutdown()
    server.server_close()


def login(path, token="host-token-1", **extra):
    path.write_text(json.dumps({"tokens": {"access_token": token, "account_id": "synthetic-account",
                                           "refresh_token": "synthetic-refresh"}, **extra}))
    return path


@pytest.fixture
def auth(tmp_path):
    return login(tmp_path / "auth.json")


@contextmanager
def gateway_for(provider, auth, **options):
    with run_auth_gateway("run-1", codex_credentials(auth), [MODEL],
                          upstream=provider.url, **options) as gateway:
        yield gateway


def open_request(gateway, body=BODY, token=None, method="POST", path="/v1/responses", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", gateway.server_address[1], timeout=10)
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    conn.request(method, path, body=raw, headers={
        "Authorization": f"Bearer {token or gateway.token}", **(headers or {})})
    return conn, conn.getresponse()


def call(gateway, **kwargs):
    conn, response = open_request(gateway, **kwargs)
    try:
        return response.status, response.read().decode(), dict(response.getheaders())
    finally:
        conn.close()


def test_streams_with_host_headers_only(provider, auth, caplog):
    caplog.set_level(logging.DEBUG)
    before = auth.read_bytes()
    provider.hold = threading.Event()
    with gateway_for(provider, auth) as gateway:
        assert gateway.env() == {BASE_URL: gateway.url, TOKEN: gateway.token}
        conn, response = open_request(gateway, headers={
            "chatgpt-account-id": "client-account", "Cookie": "client=1", "X-Extra": "client"})
        # the first event arrives while the provider is still holding the stream open
        assert response.read1() == b"data: first\n\n"
        provider.hold.set()
        assert response.read() == b"data: last\n\n"
        assert response.getheader("Set-Cookie") is None
        conn.close()
        path, headers, body = provider.seen[0]
        assert path == "/backend-api/codex/responses" and json.loads(body) == BODY
        assert headers["Authorization"] == "Bearer host-token-1"
        assert headers["chatgpt-account-id"] == "synthetic-account"
        assert not {"Cookie", "X-Extra"} & headers.keys()
        assert gateway.token not in str(provider.seen)
    assert auth.read_bytes() == before
    assert "host-token-1" not in caplog.text and gateway.token not in caplog.text


def test_accepts_the_proxy_form_of_the_virtual_host(provider, auth):
    with gateway_for(provider, auth) as gateway:
        status, text, _ = call(gateway, path=f"http://{VIRTUAL_HOST}/v1/responses")
        assert status == 200 and "data: last" in text


@pytest.mark.parametrize("kwargs, expected", [
    (dict(token="wrong"), 401),
    (dict(method="GET"), 405),
    (dict(method="CONNECT", path="chatgpt.com:443"), 405),
    (dict(method="TRACE"), 501),
    (dict(path="/v1/models"), 404),
    (dict(path="/v1/responses?next=1"), 404),
    (dict(path="http://example.test/v1/responses"), 403),
    (dict(path=f"https://{VIRTUAL_HOST}/v1/responses"), 403),
    (dict(headers={"Host": "chatgpt.com"}), 403),
    (dict(headers={"Content-Encoding": "gzip"}), 415),
    (dict(headers={"Transfer-Encoding": "chunked"}), 411),
    (dict(body=b"x" * 201), 413),
    (dict(body=b"not json"), 400),
    (dict(body=b"[]"), 400),
    (dict(body={"model": "other", "stream": True}), 403),
    (dict(body={"model": [MODEL], "stream": True}), 403),
    (dict(body={"model": MODEL, "stream": False}), 400),
])
def test_rejects_before_reaching_the_upstream(provider, auth, kwargs, expected):
    with gateway_for(provider, auth, max_body=200) as gateway:
        assert call(gateway, **kwargs)[0] == expected
    assert provider.seen == []


def test_duplicate_keys_cannot_change_the_checked_model(provider, auth):
    raw = b'{"model": "other", "model": "synthetic-model", "stream": true}'
    with gateway_for(provider, auth) as gateway:
        assert call(gateway, body=raw)[0] == 200
    assert b"other" not in provider.seen[0][2]


def test_upstream_is_fixed(auth):
    for url in ("https://example.test/v1/responses", "http://10.0.0.1/", UPSTREAM + "/x"):
        with pytest.raises(ValueError, match="upstream is fixed"):
            AuthGateway("run-1", codex_credentials(auth), [MODEL], upstream=url)
    with pytest.raises(ValueError, match="models"):
        AuthGateway("run-1", codex_credentials(auth), MODEL)


@pytest.mark.parametrize("reply, expected", [
    ((302, {"Location": "http://example.test/"}, b""), 502),
    ((500, {}, b"host-token-1 in an error page"), 500),
    ((429, {"Retry-After": "7"}, b"host-token-1"), 429),
    ((200, {"Content-Type": "text/html"}, b"host-token-1"), 502),
])
def test_upstream_errors_are_not_forwarded(provider, auth, reply, expected):
    provider.reply = reply
    with gateway_for(provider, auth) as gateway:
        status, text, headers = call(gateway)
    assert status == expected and "host-token" not in text and "Location" not in headers
    assert headers.get("Retry-After") == reply[1].get("Retry-After")
    assert len(provider.seen) == 1


@pytest.mark.parametrize("content", [
    None, "not json", "{}", '{"OPENAI_API_KEY": "synthetic-paid-key"}',
    '{"tokens": {"access_token": "a\\nb", "account_id": "c"}}',
])
def test_unusable_login_fails_without_a_fallback(provider, auth, content):
    auth.unlink() if content is None else auth.write_text(content)
    with pytest.raises(CredentialError):
        codex_credentials(auth)()
    with gateway_for(provider, auth) as gateway:
        status, text, _ = call(gateway)
    assert status == 502 and "host Codex login" in text and "synthetic-paid-key" not in text
    assert provider.seen == []


def concurrently(gateway, count):
    results = [None] * count

    def one(i):
        results[i] = call(gateway)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return results


@pytest.mark.parametrize("updated", [True, False])
def test_concurrent_401_reads_the_login_once_more(provider, auth, updated):
    count = 8
    provider.accept = {"host-token-2"}
    # every request is rejected with the stale token before the owner rewrites the file
    barrier = threading.Barrier(count, action=lambda: updated and login(auth, "host-token-2"), timeout=5)
    provider.on_reject = barrier.wait
    before = auth.read_bytes()
    with gateway_for(provider, auth) as gateway:
        results = concurrently(gateway, count)
    if updated:
        assert [r[0] for r in results] == [200] * count
        assert len(provider.seen) == 2 * count
    else:
        assert [r[0] for r in results] == [401] * count
        assert all("log in again" in r[1] and "leak" not in r[1] for r in results)
        assert len(provider.seen) == count and auth.read_bytes() == before


def test_a_second_401_is_not_retried_again(provider, auth):
    provider.accept = set()
    provider.on_reject = lambda: login(auth, f"host-token-{len(provider.seen) + 1}")
    with gateway_for(provider, auth) as gateway:
        assert call(gateway)[0] == 401
    assert len(provider.seen) == 2


def test_runs_do_not_share_credentials(provider, auth):
    with gateway_for(provider, auth) as first, gateway_for(provider, auth) as second:
        assert first.token != second.token
        assert call(second, token=first.token)[0] == 401
        first.revoke()
        assert_dead(first)
        assert call(second)[0] == 200
    assert len(provider.seen) == 1


def assert_dead(gateway):
    with pytest.raises((OSError, http.client.HTTPException)):
        call(gateway)


def test_revoke_cuts_an_open_stream(provider, auth):
    provider.hold = threading.Event()
    with gateway_for(provider, auth) as gateway:
        conn, response = open_request(gateway)
        assert response.read1() == b"data: first\n\n"
        gateway.revoke()
        with pytest.raises((OSError, http.client.HTTPException)):
            response.read()
        conn.close()
        assert provider.closed.wait(5)
        assert_dead(gateway)
    assert len(provider.seen) == 1


def test_leaving_the_context_closes_streams_and_the_port(provider, auth):
    provider.hold = threading.Event()
    started = time.monotonic()
    with gateway_for(provider, auth) as gateway:
        conn, response = open_request(gateway)
        response.read1()
        idle = socket.create_connection(gateway.server_address)
    assert time.monotonic() - started < 5
    assert provider.closed.wait(5)
    idle.close()
    conn.close()
    with pytest.raises(OSError):
        socket.create_connection(gateway.server_address, timeout=1)


def test_expired_bearer_is_rejected_and_its_stream_cut(provider, auth):
    provider.hold = threading.Event()
    with gateway_for(provider, auth, ttl=0.5) as gateway:
        conn, response = open_request(gateway)
        response.read1()
        with pytest.raises((OSError, http.client.HTTPException)):
            response.read()
        conn.close()
        assert provider.closed.wait(5)
        assert call(gateway)[0] == 401


def test_client_disconnect_cancels_the_upstream(provider, auth):
    provider.hold = threading.Event()
    with gateway_for(provider, auth) as gateway:
        conn, response = open_request(gateway)
        response.read1()
        response.close()
        conn.close()
        assert provider.closed.wait(5)


@pytest.mark.parametrize("fault", ["truncate", "silence"])
def test_a_broken_upstream_stream_is_not_completed(provider, auth, fault):
    if fault == "truncate":
        provider.truncate = True
    else:
        provider.hold = threading.Event()
    with gateway_for(provider, auth, idle_timeout=0.3) as gateway:
        conn, response = open_request(gateway)
        with pytest.raises(http.client.IncompleteRead):
            response.read()
        conn.close()
