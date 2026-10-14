import json
import threading
import urllib.error
import urllib.request

import numpy as np
import pytest

from blast import BlastEngine, EmbeddingUnavailable, LocalEmbedder, RemoteEmbedder
from blast import embeddings
from blast.server import MAX_TEXTS, make_server
from fakes import FakeEmbedder


@pytest.fixture
def server():
    srv = make_server(FakeEmbedder("served-model"), port=0)  # port 0 = any free port
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _post(url, raw: bytes):
    req = urllib.request.Request(url + "/embed", data=raw, headers={"Content-Type": "application/json"})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_health(server):
    assert RemoteEmbedder(server.url).health() == {"status": "ok", "model": "served-model", "dim": 64}


def test_remote_matches_local_vectors(server):
    texts = ["tensor alignment", "camera timeout", ""]
    remote = RemoteEmbedder(server.url)
    assert remote.model_id == "served-model"
    np.testing.assert_allclose(remote.encode(texts), FakeEmbedder().encode(texts), atol=1e-6)


def test_engine_over_server(server, tmp_path):
    engine = BlastEngine(str(tmp_path), embedder=RemoteEmbedder(server.url))
    engine.push_event("tensor alignment must be 64 bytes")
    engine.push_event("grpc port 8443")
    top = engine.query_events("tensor alignment", top_k=1)[0]
    assert top["summary"] == "tensor alignment must be 64 bytes"


def test_concurrent_clients(server):
    remote = RemoteEmbedder(server.url)
    errors = []

    def work(i):
        try:
            assert remote.encode([f"text {i}"] * 4).shape == (4, 64)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


@pytest.mark.parametrize(
    "raw,code",
    [
        (b"not json", 400),
        (b'{"nope": 1}', 400),
        (b'{"texts": "not a list"}', 400),
        (b'{"texts": [1, 2]}', 400),
        (json.dumps({"texts": ["x"] * (MAX_TEXTS + 1)}).encode(), 413),
    ],
)
def test_bad_requests(server, raw, code):
    status, body = _post(server.url, raw)
    assert status == code and "error" in body


def test_unknown_path(server):
    with pytest.raises(EmbeddingUnavailable, match="404"):
        RemoteEmbedder(server.url)._request("/nope")


def test_backend_failure_returns_503(server, monkeypatch):
    def broken(texts):
        raise EmbeddingUnavailable("model gone")

    monkeypatch.setattr(server.embedder, "encode", broken)
    with pytest.raises(EmbeddingUnavailable, match="503"):
        RemoteEmbedder(server.url).encode(["x"])


def test_unreachable_server_raises():
    remote = RemoteEmbedder("http://127.0.0.1:9", timeout=1)  # discard port: nothing listens
    with pytest.raises(EmbeddingUnavailable, match="unreachable"):
        remote.encode(["x"])


class TestDefaultEmbedder:
    def test_env_local(self, monkeypatch):
        monkeypatch.setenv("BLAST_EMBED_URL", "local")
        assert isinstance(embeddings.default_embedder(), LocalEmbedder)

    def test_env_url_is_strict(self, monkeypatch):
        monkeypatch.setenv("BLAST_EMBED_URL", "http://127.0.0.1:9")
        emb = embeddings.default_embedder()
        assert isinstance(emb, RemoteEmbedder)  # no silent fallback
        with pytest.raises(EmbeddingUnavailable):
            emb.encode(["x"])

    def test_auto_uses_running_server(self, monkeypatch, server):
        monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
        monkeypatch.setattr(embeddings, "DEFAULT_URL", server.url)
        emb = embeddings.default_embedder()
        assert isinstance(emb, RemoteEmbedder) and emb.model_id == "served-model"

    def test_auto_falls_back_to_local(self, monkeypatch):
        monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
        monkeypatch.setattr(embeddings, "DEFAULT_URL", "http://127.0.0.1:9")
        assert isinstance(embeddings.default_embedder(), LocalEmbedder)
