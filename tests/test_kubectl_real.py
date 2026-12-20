"""Opt-in (``BLAST_TEST_KUBECTL=<path to a real kubectl>``): a real kubectl reaches a local TLS stand-in
apiserver through the auth gateway, using only the run kubeconfig that ``kube.write`` produces. No cluster and no
external network: the apiserver is a local socket and the gateway dials it on ``KUBE_PORT``."""
from __future__ import annotations

import http.server
import json
import os
import ssl
import subprocess
import threading
from pathlib import Path

import pytest

from blast.agents import auth_gateway, kube

pytestmark = pytest.mark.unit
KUBECTL = os.environ.get("BLAST_TEST_KUBECTL")


@pytest.mark.skipif(not KUBECTL, reason="set BLAST_TEST_KUBECTL to a kubectl path")
def test_real_kubectl_reads_through_the_gateway(tmp_path, monkeypatch):
    key, crt = tmp_path / "key.pem", tmp_path / "crt.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt),
                    "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                   check=True, capture_output=True)

    class Api(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.headers.get("Authorization") == "Bearer run-token"
            body = json.dumps({"kind": "NamespaceList", "items": [{"metadata": {"name": "sci-agent"}}]} if ok
                              else {"kind": "Status", "code": 401}).encode()
            self.send_response(200 if ok else 401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(crt, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(auth_gateway, "KUBE_PORT", server.server_address[1])

    def no_login():
        raise AssertionError("the model credential is not used by a tunnel")

    access = kube.KubeAccess(tmp_path / "kubeconfig", Path(KUBECTL), ("localhost",),
                             (("ctx", {"server": "https://localhost",
                                       "certificate-authority-data": __import__("base64").b64encode(crt.read_bytes()).decode()},
                               "run-token"),), {"ctx": ("sci-agent", "sci-agent")})
    try:
        with auth_gateway.run_auth_gateway("run-k", no_login, ["m"], kube_hosts=["localhost"]) as gateway:
            kube.write(access, f"http://run:{gateway.token}@localhost:{gateway.server_address[1]}")
            env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "KUBECONFIG": str(access.config)}
            done = subprocess.run([KUBECTL, "get", "--raw", "/api/v1/namespaces", "--request-timeout=20s"],
                                  env=env, capture_output=True, text=True, timeout=60)
            assert done.returncode == 0, done.stderr
            assert "sci-agent" in done.stdout
            bad = access.config.read_text().replace(gateway.token, "wrong")
            access.config.write_text(bad)
            refused = subprocess.run([KUBECTL, "get", "--raw", "/api/v1/namespaces", "--request-timeout=20s"],
                                     env=env, capture_output=True, text=True, timeout=60)
            assert refused.returncode != 0
    finally:
        server.shutdown()
