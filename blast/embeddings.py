"""Embedding backends for Blast.

An embedder turns texts into L2-normalized float32 vectors and names the model
that produced them (``model_id``). Blast stores that id with every event so
vectors from different models are never compared with each other.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import urllib.error
import urllib.request
from typing import Optional, Protocol, Sequence, runtime_checkable

import numpy as np

DEFAULT_MODEL = os.environ.get("BLAST_EMBED_MODEL", "all-MiniLM-L6-v2")
DEFAULT_URL = "http://127.0.0.1:8765"

# The embed server is local: never route it through http_proxy/https_proxy.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class EmbeddingUnavailable(RuntimeError):
    """No working embedding backend (model not installed, server down, ...)."""


@runtime_checkable
class Embedder(Protocol):
    model_id: str

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        """Return an (n, dim) float32 array of L2-normalized vectors."""
        ...


@contextlib.contextmanager
def _quiet_model_loading():
    """Hide transformers' "Loading weights" progress bar, then restore the
    caller's setting (it is process-global)."""
    try:
        from transformers.utils import logging as hf_logging
    except ImportError:
        yield
        return
    was_enabled = hf_logging.is_progress_bar_enabled()
    hf_logging.disable_progress_bar()
    try:
        yield
    finally:
        if was_enabled:
            hf_logging.enable_progress_bar()


class LocalEmbedder:
    """Runs sentence-transformers in this process. The model loads on first use,
    so code paths that never embed (e.g. the blackboard) never pay for it."""

    def __init__(self, model_name: str = DEFAULT_MODEL):
        self.model_id = model_name
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    try:
                        from sentence_transformers import SentenceTransformer
                    except ImportError as e:
                        raise EmbeddingUnavailable(
                            "sentence-transformers is not installed (run ./setup.sh)"
                        ) from e
                    self._model = self._open(SentenceTransformer)
        return self._model

    def _open(self, SentenceTransformer):
        # Cache first: loading by name otherwise sends an "is there a newer
        # revision?" request to huggingface.co for every model file, on every
        # process start. Only go online if the model isn't cached yet.
        try:
            with _quiet_model_loading():
                return SentenceTransformer(self.model_id, local_files_only=True)
        except Exception as cached_err:
            if os.environ.get("HF_HUB_OFFLINE", "").lower() in ("1", "true", "yes"):
                raise EmbeddingUnavailable(
                    f"{self.model_id} is not in the local cache and HF_HUB_OFFLINE is set"
                ) from cached_err
            try:
                return SentenceTransformer(self.model_id)  # first use: download
            except Exception as e:
                raise EmbeddingUnavailable(f"cannot load {self.model_id}: {e}") from e

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        model = self._load()
        vecs = model.encode(
            list(texts), normalize_embeddings=True, show_progress_bar=False
        )
        return np.asarray(vecs, dtype=np.float32)


class RemoteEmbedder:
    """Client for a running ``blast-server``. The model stays loaded in
    the server, so each call costs milliseconds instead of a model load."""

    # Long enough to sit out a model load the server is still doing (~20-30s).
    def __init__(self, url: str = DEFAULT_URL, timeout: float = 120.0):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self._model_id: Optional[str] = None

    def _request(self, path: str, body: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.url + path, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with _DIRECT.open(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise EmbeddingUnavailable(f"embed server {self.url}{path}: HTTP {e.code} {detail}") from e
        except (urllib.error.URLError, OSError) as e:
            raise EmbeddingUnavailable(f"embed server {self.url} unreachable: {e}") from e

    def health(self, timeout: Optional[float] = None) -> dict:
        return self._request("/health", timeout=timeout)

    @property
    def model_id(self) -> str:
        if self._model_id is None:
            self._model_id = self.health()["model"]
        return self._model_id

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        resp = self._request("/embed", {"texts": list(texts)})
        if self._model_id is not None and resp["model"] != self._model_id:
            raise EmbeddingUnavailable(
                f"embed server switched model {self._model_id} -> {resp['model']}"
            )
        self._model_id = resp["model"]
        return np.asarray(resp["embeddings"], dtype=np.float32)


def default_embedder() -> Embedder:
    """Pick the embedding backend.

    BLAST_EMBED_URL=local  -> always embed in-process
    BLAST_EMBED_URL=<url>  -> always use that server (error if it is down)
    unset                  -> use the server on DEFAULT_URL if it answers
                              quickly, otherwise embed in-process
    """
    setting = os.environ.get("BLAST_EMBED_URL", "").strip()
    if setting.lower() == "local":
        return LocalEmbedder()
    if setting:
        return RemoteEmbedder(setting)
    remote = RemoteEmbedder(DEFAULT_URL)
    try:
        remote._model_id = remote.health(timeout=0.3)["model"]
        return remote
    except EmbeddingUnavailable:
        return LocalEmbedder()
