"""The restricted auth proxy against a local fake provider, with synthetic logins only."""
import http.client
import importlib
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blast.agents.auth_gateway import (BASE_URL, TOKEN, UPSTREAM, VIRTUAL_HOST, AuthGateway,
                                       CredentialError, codex_credentials, run_auth_gateway)

MODEL = "synthetic-model"
BODY = {"model": MODEL, "stream": True, "input": "hello"}


def event(kind, **data):
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode()


FIRST, LAST = event("synthetic.first"), event("synthetic.last")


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
        self.events = None  # raw stream pieces sent instead of FIRST and LAST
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
        if p.events is not None:
            for piece in p.events:
                self.chunk(piece)
            self.wfile.write(b"0\r\n\r\n")
            return
        self.chunk(FIRST)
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
        self.chunk(LAST)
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
        assert response.read1() == FIRST
        provider.hold.set()
        assert response.read() == LAST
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


# -- P3: CONNECT tunnels to the run's allowed Kubernetes API host only --------------------------------
# Assumed interface (lookups fail with a "not implemented" message until it exists): ``run_auth_gateway(...,
# kube_hosts=[host])`` allows ``CONNECT host:443``; the tunnel dials ``auth_gateway.KUBE_PORT`` (443 in
# production; these tests point it at a local echo target, so nothing leaves the machine).

KUBE_HOST = "localhost"  # the allowed host; it resolves locally, so no external name is looked up


def need_kube_option():
    import inspect

    import blast.agents.auth_gateway as gateway_module

    if "kube_hosts" not in inspect.signature(gateway_module.AuthGateway.__init__).parameters:
        pytest.fail("not implemented: AuthGateway(kube_hosts=...) (P3 CONNECT tunnel)")
    return gateway_module


@pytest.fixture
def echo_target(monkeypatch):
    """A local TCP target standing in for the apiserver's :443: it answers ``pong:`` plus the first four bytes."""
    gateway_module = importlib.import_module("blast.agents.auth_gateway")
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(10)

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                conn.sendall(b"pong:" + conn.recv(4))

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(gateway_module, "KUBE_PORT", server.getsockname()[1], raising=False)
    yield server.getsockname()[1]
    server.close()


def open_connect(gateway, target, token=None):
    """A raw CONNECT through the gateway; returns the socket, a reader and the status code."""
    sock = socket.create_connection(gateway.server_address, timeout=10)
    auth = f"Authorization: Bearer {gateway.token if token is None else token}\r\n" if token != "" else ""
    sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n".encode())
    reader = sock.makefile("rb")
    status = int(reader.readline().split()[1])
    while reader.readline() not in (b"\r\n", b""):
        pass
    return sock, reader, status


def test_an_allowed_connect_tunnels_bytes_both_ways(provider, auth, echo_target):
    need_kube_option()
    with gateway_for(provider, auth, kube_hosts=[KUBE_HOST]) as gateway:
        sock, reader, status = open_connect(gateway, f"{KUBE_HOST}:443")
        assert status == 200, status
        sock.sendall(b"ping")
        assert reader.read(len(b"pong:ping")) == b"pong:ping"
        sock.close()
    assert provider.seen == []  # the tunnel never touches the model upstream


@pytest.mark.parametrize("target", ["example.test:443", f"{KUBE_HOST}:80", f"{KUBE_HOST}:8443"])
def test_a_connect_outside_the_allowlist_is_refused(provider, auth, echo_target, target):
    need_kube_option()
    with gateway_for(provider, auth, kube_hosts=[KUBE_HOST]) as gateway:
        sock, _, status = open_connect(gateway, target)
        sock.close()
    assert 400 <= status < 500, (target, status)


def test_a_connect_without_the_bearer_is_401(provider, auth, echo_target):
    need_kube_option()
    with gateway_for(provider, auth, kube_hosts=[KUBE_HOST]) as gateway:
        sock, _, status = open_connect(gateway, f"{KUBE_HOST}:443", token="")
        sock.close()
    assert status == 401, status


def test_accepts_the_proxy_form_of_the_virtual_host(provider, auth):
    with gateway_for(provider, auth) as gateway:
        status, text, _ = call(gateway, path=f"http://{VIRTUAL_HOST}/v1/responses")
        assert status == 200 and LAST.decode() in text


@pytest.mark.parametrize("kwargs, expected", [
    (dict(token="wrong"), 401),
    (dict(method="GET"), 405),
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
    ((200, {"Content-Type": "application/json"}, FIRST), 502),
    ((200, {}, b"<html>host-token-1</html>\n\n" + FIRST), 502),
    ((200, {}, b'{"detail":"host-token-1"}\n\n'), 502),
    ((200, {}, b'data: {"detail":"host-token-1"}\n\n'), 502),
    ((200, {}, event("error", message="host-token-1")), 502),
    ((200, {}, FIRST.rstrip()), 502),
    ((200, {}, b": ping\n\n"), 502),
])
def test_upstream_errors_are_not_forwarded(provider, auth, reply, expected):
    provider.reply = reply
    with gateway_for(provider, auth) as gateway:
        status, text, headers = call(gateway)
    assert status == expected and "host-token" not in text and "Location" not in headers
    assert headers.get("Retry-After") == reply[1].get("Retry-After")
    assert len(provider.seen) == 1


@pytest.mark.parametrize("first", [FIRST, FIRST.split(b"\n", 1)[1]])
def test_missing_content_type_checks_first_event_and_redacts_rest(provider, auth, first):
    provider.reply = (200, {}, b": ping\r\n\r\n" + first.replace(b"\n", b"\r\n") +
                      LAST + event("error", message="host-token-1"))
    with gateway_for(provider, auth) as gateway:
        status, text, headers = call(gateway)
    assert status == 200 and headers["Content-Type"] == "text/event-stream"
    assert text.startswith((first + LAST).decode())
    assert "upstream_error" in text and "host-token" not in text


SECRET = "host-secret-detail"


@pytest.mark.parametrize("bad, code", [
    (event("error", message=SECRET), "upstream_error"),
    (event("error", code="rate_limit_exceeded", message=SECRET), "rate_limit_exceeded"),
    (event("response.failed", response={"error": {"code": "context_length_exceeded",
                                                  "message": SECRET}}), "context_length_exceeded"),
    (event("response.failed", response={"error": {"code": SECRET, "message": SECRET}}),
     "upstream_error"),
    (event("response.completed", response={"error": {"message": SECRET}}), "upstream_error"),
    (f'data: {{"error": {{"message": "{SECRET}"}}}}\n\n'.encode(), "upstream_error"),
    (f'event: error\ndata: {{"detail": "{SECRET}"}}\n\n'.encode(), "upstream_error"),
    (f"data: {SECRET}\n\n".encode(), "upstream_error"),
    (f'data: ["{SECRET}"]\n\n'.encode(), "upstream_error"),
])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_error_events_are_replaced_and_end_the_stream(provider, auth, caplog, bad, code, newline):
    caplog.set_level(logging.DEBUG)
    raw = (FIRST + bad + LAST).replace(b"\n", newline)
    # split anywhere, including inside a line ending and the sensitive value
    provider.events = [raw[i:i + 7] for i in range(0, len(raw), 7)]
    with gateway_for(provider, auth) as gateway:
        status, text, _ = call(gateway)
    assert status == 200 and text.startswith(FIRST.decode())
    assert SECRET not in text and SECRET not in caplog.text and LAST.decode() not in text
    failed = json.loads(text.removeprefix(FIRST.decode()).split("data: ", 1)[1])
    assert failed["type"] == "response.failed" and failed["response"]["error"]["code"] == code


def test_only_checked_fields_of_an_event_are_forwarded(provider, auth):
    provider.events = [f": {SECRET}\n\nid: {SECRET}\nevent: {SECRET} x\n".encode(),
                       f'data: {{"note": "{SECRET}", "note": "kept"}}\n\n'.encode(),
                       b"data: [DONE]\n\n", f'data: {{"unfinished": "{SECRET}"}}'.encode()]
    with gateway_for(provider, auth) as gateway:
        status, text, _ = call(gateway)
    assert status == 200 and SECRET not in text
    assert text == ':\n\ndata: {"note": "kept"}\n\ndata: [DONE]\n\n'


def test_an_oversized_event_ends_the_stream(provider, auth, monkeypatch):
    monkeypatch.setattr("blast.agents.auth_gateway.MAX_EVENT", 100)
    provider.events = [b"data: " + b"x" * 200]
    with gateway_for(provider, auth) as gateway:
        assert "upstream_error" in call(gateway)[1]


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
        assert response.read1() == FIRST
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


@pytest.mark.skipif(not os.environ.get("BLAST_TEST_CODEX"), reason="set BLAST_TEST_CODEX to codex")
@pytest.mark.parametrize("fails", [False, True])
def test_codex_cli_through_the_gateway(provider, auth, tmp_path, fails):
    """A real Codex with an empty home: a stale login is read again, errors stay on the host."""
    item = {"type": "message", "id": "m1", "role": "assistant",
            "content": [{"type": "output_text", "text": "SMOKE-REPLY"}]}
    provider.accept = {"host-token-2"}
    provider.on_reject = lambda: login(auth, "host-token-2")
    provider.events = [event("response.created", response={"id": "r1"})]
    provider.events += [event("response.failed", response={
        "id": "r1", "error": {"code": "server_error", "message": SECRET}})] if fails else [
        event("response.output_item.done", output_index=0, item=item),
        event("response.completed", response={"id": "r1", "output": [item], "usage": {
            "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}})]
    for name in ("home", "codex", "work"):
        (tmp_path / name).mkdir()
    with gateway_for(provider, auth) as gateway:
        config = ['model_provider="blast"', 'model_providers.blast.name="blast"',
                  f'model_providers.blast.base_url="{gateway.url}"',
                  'model_providers.blast.wire_api="responses"',
                  f'model_providers.blast.env_key="{TOKEN}"',
                  'model_providers.blast.requires_openai_auth=false',
                  'model_providers.blast.stream_max_retries=0']
        result = subprocess.run(
            [os.environ["BLAST_TEST_CODEX"], "exec", "--skip-git-repo-check", "-s", "read-only",
             "-m", MODEL, *(a for c in config for a in ("-c", c)), "say hi"],
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"),
                 "CODEX_HOME": str(tmp_path / "codex"), TOKEN: gateway.token},
            cwd=tmp_path / "work", capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL)
    output = result.stdout + result.stderr
    assert len(provider.seen) == 2
    assert SECRET not in output and gateway.token not in output
    assert not (tmp_path / "codex" / "auth.json").exists()
    if fails:
        assert result.returncode != 0 and "upstream reported an error" in output
    else:
        assert result.returncode == 0 and "SMOKE-REPLY" in result.stdout


# -- the Claude wire: Messages API through the same gateway, synthetic login only ----------------
# The Claude symbols (``claude_credentials``, ``ANTHROPIC_WIRE``, the ``wire=`` option) are looked up
# by name, so a missing one fails the case with its name instead of breaking collection of this file.
# Assumed signatures: ``claude_credentials(path=None, *, env=None) -> () -> Credential`` (``.access_token``),
# ``run_auth_gateway(run_id, credentials, models, *, wire=ANTHROPIC_WIRE, upstream=...)``.

CLAUDE_MODEL = "claude-opus-5-5"
OAUTH = "synthetic-oauth-1"
CLAUDE_BODY = {"model": CLAUDE_MODEL, "stream": True, "max_tokens": 16,
               "messages": [{"role": "user", "content": "hello"}]}
CLAUDE_FIRST = event("message_start", message={"id": "msg_1", "role": "assistant"})
CLAUDE_LAST = event("message_stop")


def need(name):
    import blast.agents.auth_gateway as gateway_module

    found = getattr(gateway_module, name, None)
    if found is None:
        pytest.fail(f"not implemented: blast.agents.auth_gateway.{name} (Claude wire)")
    return found


def claude_login(path, token=OAUTH, mode=0o600):
    path.write_text(token + "\n")
    path.chmod(mode)
    return path


def claude_url(provider):
    return f"http://127.0.0.1:{provider.server_address[1]}/v1/messages"


@pytest.fixture
def claude_token(tmp_path):
    return claude_login(tmp_path / "oauth-token")


@contextmanager
def claude_gateway(provider, token_file, **options):
    credentials = need("claude_credentials")(token_file)
    with run_auth_gateway("run-1", credentials, [CLAUDE_MODEL], upstream=claude_url(provider),
                          wire=need("ANTHROPIC_WIRE"), **options) as gateway:
        yield gateway


def lower_keys(headers):
    return {key.lower(): value for key, value in headers.items()}


def claude_error(text):
    match = re.search(r"event: error\r?\ndata: (.*?)\r?\n", text)
    assert match, text
    body = json.loads(match.group(1))
    assert body["type"] == "error" and isinstance(body["error"]["type"], str), body
    return body


def test_claude_messages_stream_with_the_host_token_only(provider, claude_token, caplog):
    caplog.set_level(logging.DEBUG)
    provider.accept = {OAUTH}
    provider.events = [CLAUDE_FIRST, CLAUDE_LAST]
    with claude_gateway(provider, claude_token) as gateway:
        conn, response = open_request(gateway, body=CLAUDE_BODY, path="http://blast-auth.test/v1/messages?beta=true",
                                      headers={"anthropic-version": "2023-06-01",
                                               "anthropic-beta": "prompt-caching-2024-07-31",
                                               "x-api-key": "client-key", "Cookie": "client=1",
                                               "X-Extra": "client"})
        status, text = response.status, response.read().decode()
        conn.close()
    assert status == 200 and CLAUDE_FIRST.decode() in text and CLAUDE_LAST.decode() in text
    (path, headers, body), = provider.seen
    headers = lower_keys(headers)
    assert path == "/v1/messages" and json.loads(body) == CLAUDE_BODY
    assert headers["authorization"] == f"Bearer {OAUTH}"
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["anthropic-beta"] == "prompt-caching-2024-07-31"
    assert not {"cookie", "x-extra", "x-api-key"} & headers.keys()
    assert gateway.token not in str(provider.seen)
    assert OAUTH not in caplog.text and gateway.token not in caplog.text


@pytest.mark.parametrize("path", [
    "/v1/responses",
    "http://blast-auth.test/v1/responses",
    "/v1/messages/count_tokens?beta=true",
    "http://blast-auth.test/v1/messages/count_tokens",
])
def test_claude_gateway_refuses_every_other_endpoint(provider, claude_token, path):
    provider.accept = {OAUTH}
    with claude_gateway(provider, claude_token) as gateway:
        status, _, _ = call(gateway, body=CLAUDE_BODY, path=path)
    assert 400 <= status < 500
    assert provider.seen == []


def test_claude_gateway_still_checks_the_model_list(provider, claude_token):
    provider.accept = {OAUTH}
    with claude_gateway(provider, claude_token) as gateway:
        status, _, _ = call(gateway, body={**CLAUDE_BODY, "model": "claude-haiku-5-5"},
                            path="/v1/messages?beta=true")
    assert status == 403 and provider.seen == []


@pytest.mark.parametrize("fault", ["http 500", "error event"])
def test_claude_upstream_failures_reach_the_client_as_an_error_event(provider, claude_token, fault):
    provider.accept = {OAUTH}
    if fault == "http 500":
        provider.reply = (500, {}, f"{OAUTH} {SECRET}".encode())
    else:
        provider.events = [CLAUDE_FIRST, event("error", error={"type": "overloaded_error", "message": SECRET}),
                           CLAUDE_LAST]
    with claude_gateway(provider, claude_token) as gateway:
        _, text, _ = call(gateway, body=CLAUDE_BODY, path="/v1/messages?beta=true")
    error = claude_error(text)
    assert isinstance(error["error"]["message"], str)
    assert OAUTH not in text and SECRET not in text and CLAUDE_LAST.decode() not in text


@pytest.mark.parametrize("case", ["missing", "empty env", "empty file", "wider than 0600", "group readable"])
def test_claude_login_refuses_unusable_sources_without_echoing_them(tmp_path, case):
    loader = need("claude_credentials")
    path, env = tmp_path / "oauth-token", {}
    if case == "empty env":
        env = {"CLAUDE_CODE_OAUTH_TOKEN": ""}
    elif case == "empty file":
        claude_login(path, token="")
    elif case == "wider than 0600":
        claude_login(path, mode=0o644)
    elif case == "group readable":
        claude_login(path, mode=0o640)
    with pytest.raises(ValueError) as info:
        loader(path, env=env)()
    assert OAUTH not in str(info.value) and "synthetic-oauth" not in str(info.value)


def test_claude_login_reads_the_project_env_or_a_0600_file(tmp_path):
    loader = need("claude_credentials")
    assert loader(None, env={"CLAUDE_CODE_OAUTH_TOKEN": OAUTH})().access_token == OAUTH
    assert loader(claude_login(tmp_path / "token"))().access_token == OAUTH


def test_claude_login_is_read_per_request_and_never_written(provider, claude_token):
    provider.accept = {OAUTH}
    provider.events = [CLAUDE_FIRST, CLAUDE_LAST]
    before = claude_token.read_bytes()
    with claude_gateway(provider, claude_token) as gateway:
        assert call(gateway, body=CLAUDE_BODY, path="/v1/messages?beta=true")[0] == 200
    assert claude_token.read_bytes() == before
