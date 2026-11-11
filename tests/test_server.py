import json
import threading
import urllib.error
import urllib.request

import numpy as np
import pytest

from blast import BlastEngine, EmbeddingUnavailable, LocalEmbedder, RemoteEmbedder
from blast import embeddings
from blast.server import MAX_TEXTS
from fakes import BrokenEmbedder, FakeEmbedder, SlowEmbedder


@pytest.fixture
def server(start_server):
    return start_server(FakeEmbedder("served-model"))


def _post(url, raw: bytes, ctype="application/json"):
    req = urllib.request.Request(url + "/embed", data=raw, headers={"Content-Type": ctype})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_health(server, tmp_path):
    assert RemoteEmbedder(server.url).health() == {
        "status": "ok", "model": "served-model", "dim": 64, "blast_home": str(tmp_path),
    }


def test_no_embed_mode(start_server):
    srv = start_server(None)
    with pytest.raises(EmbeddingUnavailable, match="503"):
        RemoteEmbedder(srv.url).health()
    status, body = _post(srv.url, b'{"texts": ["x"]}')
    assert status == 503 and "error" in body


def test_auto_skips_server_without_model(monkeypatch, start_server):
    monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
    monkeypatch.setattr(embeddings, "DEFAULT_URL", start_server(None).url)
    assert isinstance(embeddings.default_embedder(), LocalEmbedder)


def test_dashboard_serves_while_model_loads(start_server):
    slow = SlowEmbedder()
    srv = start_server(slow, wait=False)
    health = RemoteEmbedder(srv.url).health(timeout=1)
    assert (health["status"], health["model"], health["dim"]) == ("loading", "slow-model", None)
    with embeddings._DIRECT.open(srv.url + "/api/state", timeout=1) as r:
        assert r.status == 200

    result = {}
    t = threading.Thread(target=lambda: result.update(vec=RemoteEmbedder(srv.url).encode(["hello"])))
    t.start()
    t.join(0.3)
    assert t.is_alive()  # /embed waits for the load instead of failing
    slow.release()
    t.join(5)
    assert result["vec"].shape == (1, 64)
    assert RemoteEmbedder(srv.url).health()["status"] == "ok"


def test_auto_picks_server_while_loading(monkeypatch, start_server):
    slow = SlowEmbedder()
    srv = start_server(slow, wait=False)
    monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
    monkeypatch.setattr(embeddings, "DEFAULT_URL", srv.url)
    try:
        assert isinstance(embeddings.default_embedder(), RemoteEmbedder)  # don't load a 2nd copy
    finally:
        slow.release()


def test_failed_model_load_keeps_dashboard(start_server, monkeypatch):
    srv = start_server(BrokenEmbedder())
    status, body = _post(srv.url, b'{"texts": ["x"]}')
    assert status == 503 and "not in the local cache" in body["error"]
    with pytest.raises(EmbeddingUnavailable, match="503"):
        RemoteEmbedder(srv.url).health()
    with embeddings._DIRECT.open(srv.url + "/api/state", timeout=1) as r:
        assert r.status == 200
    monkeypatch.delenv("BLAST_EMBED_URL", raising=False)
    monkeypatch.setattr(embeddings, "DEFAULT_URL", srv.url)
    assert isinstance(embeddings.default_embedder(), LocalEmbedder)


def test_requires_json_content_type(server):
    status, body = _post(server.url, b'{"texts": ["x"]}', ctype="text/plain")
    assert status == 415 and "error" in body


def test_remote_matches_local_vectors(server):
    texts = ["tensor alignment", "camera timeout", ""]
    remote = RemoteEmbedder(server.url)
    assert remote.model_id == "served-model"
    np.testing.assert_allclose(remote.encode(texts), FakeEmbedder().encode(texts), atol=1e-6)


def test_engine_over_server(server, tmp_path):
    engine = BlastEngine(str(tmp_path), embedder=RemoteEmbedder(server.url), project="")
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
