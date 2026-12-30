"""Unit tests for dynamic model discovery, alias resolution, proxy model syntax, and wire allowlists."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blast.agents.model_catalog import (
    discover_claude_aliases,
    discover_claude_models,
    discover_codex_best,
    discover_codex_default,
    discover_codex_models,
    discover_proxy_models,
    pick_best_claude_model,
    resolve_srt_model,
    wire_models_for,
)
from blast.core.items import model_allowed
from blast.policy.runtime_sandbox import (
    is_claude_full_model,
    is_proxy_model,
    model_refusal,
    strip_context_suffix,
)


def _serve_models(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_codex_discovery_filters_hidden_sorts_by_priority_and_prepends_default(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
    (home / "models_cache.json").write_text(json.dumps({
        "models": [
            {"slug": "gpt-6.2-sol", "visibility": "list", "priority": 3},
            {"slug": "gpt-secret", "visibility": "hide", "priority": 0},
            {"slug": "gpt-6.3-astra", "visibility": "list", "priority": 2},
            {"slug": "gpt-6.2-astra", "visibility": "list", "priority": 1},
            {"slug": "bad slug!", "visibility": "list", "priority": 0},
        ]
    }), encoding="utf-8")
    env = {"CODEX_HOME": str(home)}
    assert discover_codex_default(env) == "codex:gpt-6.3-astra"
    assert discover_codex_models(env) == [
        "codex:gpt-6.3-astra",
        "codex:gpt-6.2-astra",
        "codex:gpt-6.2-sol",
    ]


def test_codex_discovery_degrades_gracefully_on_missing_or_corrupt_files(tmp_path):
    missing = {"CODEX_HOME": str(tmp_path / "does-not-exist")}
    assert discover_codex_default(missing) is None
    assert discover_codex_models(missing) == []

    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "config.toml").write_text("not = [valid toml", encoding="utf-8")
    (corrupt / "models_cache.json").write_text("{broken", encoding="utf-8")
    assert discover_codex_default({"CODEX_HOME": str(corrupt)}) is None
    assert discover_codex_models({"CODEX_HOME": str(corrupt)}) == []


def test_claude_alias_and_model_discovery(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex"))
    env = {
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-latest[1m]",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-latest[1m]",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-latest",
    }
    assert discover_claude_aliases(env) == {
        "haiku": "claude-haiku-latest",
        "sonnet": "claude-sonnet-latest[1m]",
        "opus": "claude-opus-latest[1m]",
    }
    assert discover_claude_models(env, query_proxy=False) == [
        "claude-haiku-latest",
        "claude-sonnet-latest[1m]",
        "claude-opus-latest[1m]",
    ]
    assert resolve_srt_model("sonnet", env) == "claude-sonnet-latest[1m]"
    assert resolve_srt_model("opus", {}) == "opus"


def test_pick_best_claude_model_and_codex_best(tmp_path):
    candidates = [
        "claude-sonnet-4-5",
        "claude-sonnet-4-6[1m]",
        "claude-sonnet-4-8",
        "claude-sonnet-5-5",
        "claude-sonnet-latest",
        "claude-sonnet-latest[1m]",
        "claude-opus-latest[1m]",
    ]
    assert pick_best_claude_model("sonnet", candidates) == "claude-sonnet-latest[1m]"
    assert pick_best_claude_model("sonnet", ["claude-sonnet-4-5", "claude-sonnet-4-6[1m]", "claude-sonnet-5-5"]) == "claude-sonnet-5-5"
    assert pick_best_claude_model("sonnet", ["claude-sonnet-4-6", "claude-sonnet-4-6[1m]"]) == "claude-sonnet-4-6[1m]"
    assert pick_best_claude_model("sonnet", ["claude-sonnet-latest", "claude-sonnet-5-5"]) == "claude-sonnet-latest"
    assert pick_best_claude_model("haiku", candidates) is None

    empty = {"CODEX_HOME": str(tmp_path / "no-codex")}
    assert discover_codex_best(empty) is None

    cache_only = tmp_path / "cache-only"
    cache_only.mkdir()
    (cache_only / "models_cache.json").write_text(json.dumps({
        "models": [
            {"slug": "gpt-6.2-sol", "visibility": "list", "priority": 2},
            {"slug": "gpt-6.3-astra", "visibility": "list", "priority": 1},
        ]
    }), encoding="utf-8")
    assert discover_codex_best({"CODEX_HOME": str(cache_only)}) == "codex:gpt-6.3-astra"

    (cache_only / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
    assert discover_codex_best({"CODEX_HOME": str(cache_only)}) == "codex:gpt-6.2-sol"


def test_discover_claude_aliases_fills_missing_from_proxy():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            body = json.dumps({"data": [
                {"id": "claude-sonnet-4-6"},
                {"id": "claude-sonnet-latest[1m]"},
                {"id": "claude-haiku-5-5"},
                {"id": "claude-opus-5-5"},
            ]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _serve_models(Handler)
    try:
        env = {
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{srv.server_address[1]}/",
            "ANTHROPIC_AUTH_TOKEN": "tok-123",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-pinned[1m]",
        }
        assert discover_claude_aliases(env, query_proxy=True) == {
            "opus": "claude-opus-pinned[1m]",
            "sonnet": "claude-sonnet-latest[1m]",
            "haiku": "claude-haiku-5-5",
        }
    finally:
        srv.shutdown()
        srv.server_close()


def test_proxy_models_endpoint_success_error_timeout_and_non_loopback():
    seen = []

    class OkHandler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"data": [
                {"id": "claude-sonnet-latest[1m]"},
                {"id": "Fable"},
                {"id": "opus"},  # bare alias ignored
            ]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _serve_models(OkHandler)
    try:
        env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{srv.server_address[1]}/anthropic/",
               "ANTHROPIC_AUTH_TOKEN": "tok-123"}
        assert discover_proxy_models(env) == ["claude-sonnet-latest[1m]", "Fable"]
        assert seen == [("/anthropic/v1/models", "Bearer tok-123")]
    finally:
        srv.shutdown()
        srv.server_close()

    class ErrHandler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            self.send_response(500)
            self.end_headers()

    err_srv = _serve_models(ErrHandler)
    try:
        env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{err_srv.server_address[1]}/",
               "ANTHROPIC_AUTH_TOKEN": "tok-123"}
        assert discover_proxy_models(env) == []
    finally:
        err_srv.shutdown()
        err_srv.server_close()

    class SlowHandler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            time.sleep(0.5)
            self.send_response(200)
            self.end_headers()

    slow_srv = _serve_models(SlowHandler)
    try:
        env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{slow_srv.server_address[1]}/",
               "ANTHROPIC_AUTH_TOKEN": "tok-123"}
        assert discover_proxy_models(env, timeout=0.05) == []
    finally:
        slow_srv.shutdown()
        slow_srv.server_close()

    assert discover_proxy_models({
        "ANTHROPIC_BASE_URL": "https://evil.example.com/anthropic/",
        "ANTHROPIC_AUTH_TOKEN": "tok-123",
    }) == []


def test_model_syntax_refusal_allowed_and_wire_models():
    assert strip_context_suffix("claude-sonnet-latest[1m]") == "claude-sonnet-latest"
    assert strip_context_suffix("claude-opus-5-5") == "claude-opus-5-5"
    assert is_claude_full_model("claude-sonnet-latest[1m]")
    assert is_claude_full_model("claude-fable-5-2")
    assert not is_claude_full_model("sonnet")
    assert is_proxy_model("Fable")
    assert not is_proxy_model("sonnet")
    assert not is_proxy_model("codex:gpt-6.3-astra")

    assert model_refusal("claude-sonnet-latest[1m]") is None
    assert model_refusal("codex:gpt-6.3-astra") is None
    assert model_refusal("sonnet") is None
    assert model_refusal("opus") is None
    assert model_refusal("haiku") is None
    assert model_refusal("sonnet", resolved="claude-sonnet-latest[1m]") is None
    assert model_refusal("Fable", has_proxy=False) is not None
    assert model_refusal("Fable", has_proxy=True) is None
    assert model_refusal("codex") is not None
    assert model_refusal("codex", resolved="codex:gpt-6.3-astra") is None
    assert model_refusal("copilot") is not None
    assert model_refusal("copilot:auto") is not None

    # model_allowed family rules and proxy gating
    assert model_allowed("claude-sonnet-latest[1m]", ("sonnet",))
    assert not model_allowed("claude-opus-latest[1m]", ("sonnet",))
    assert model_allowed("claude-fable-5-2", ("sonnet",))
    assert not model_allowed("Fable", ("sonnet",), allow_claude_proxy=False)
    assert model_allowed("Fable", ("sonnet",), allow_claude_proxy=True)
    assert not model_allowed("gpt-5", ("opus", "codex"))
    assert not model_allowed("codex:gpt-6.3-astra", ("sonnet",), allow_claude_proxy=True)

    # wire allowlist
    assert wire_models_for("claude", "claude-sonnet-latest[1m]") == (
        "claude-sonnet-latest", "claude-sonnet-latest[1m]")
    assert wire_models_for("claude", "sonnet") == ("claude-sonnet-*",)
    assert wire_models_for("claude", "claude-fable-5-2") == ("claude-fable-5-2",)
    assert wire_models_for("codex", "codex:gpt-6.3-astra") == ("gpt-6.3-astra",)
