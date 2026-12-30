"""Dynamic model discovery and SRT alias / wire-model resolution per project.

Reads project env (``ANTHROPIC_DEFAULT_*_MODEL``, loopback ``ANTHROPIC_BASE_URL`` + ``ANTHROPIC_AUTH_TOKEN``),
optionally queries the loopback proxy's ``/v1/models`` endpoint, and reads the local Codex config/cache
(``config.toml`` and ``models_cache.json`` under ``$CODEX_HOME`` or ``~/.codex``). Every filesystem or
network lookup degrades gracefully on missing, corrupt, or unreachable sources.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

from ..policy.runtime_sandbox import (
    CUSTOM_MODEL_RE,
    is_claude_full_model,
    is_proxy_model,
    strip_context_suffix,
)

CLAUDE_ALIAS_ENV: Dict[str, str] = {
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
}
LOOPBACK_HOSTS: Tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
PROXY_MODELS_TIMEOUT = 0.5


def project_claude_proxy(env: Mapping[str, str]) -> Optional[Tuple[str, str]]:
    """Return ``(base_url, token)`` when ``env`` gives both a loopback ``http``
    ``ANTHROPIC_BASE_URL`` and a non-empty ``ANTHROPIC_AUTH_TOKEN``; otherwise None."""
    base_url = env.get("ANTHROPIC_BASE_URL")
    token = env.get("ANTHROPIC_AUTH_TOKEN")
    if not base_url or not token or not token.strip():
        return None
    target = urlsplit(base_url)
    if target.scheme != "http" or target.hostname not in LOOPBACK_HOSTS:
        return None
    return base_url, token


def codex_home_dir(env: Mapping[str, str]) -> Path:
    """Resolve the Codex home directory from ``env``, host ``$CODEX_HOME``, or ``~/.codex``."""
    raw = env.get("CODEX_HOME") or os.environ.get("CODEX_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def discover_codex_default(env: Mapping[str, str]) -> Optional[str]:
    """Read the top-level ``model`` from ``<CODEX_HOME>/config.toml`` as ``codex:<model>``, or None."""
    cfg_path = codex_home_dir(env) / "config.toml"
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        return None
    model = data.get("model") if isinstance(data, dict) else None
    if isinstance(model, str) and model and CUSTOM_MODEL_RE.fullmatch(model):
        return f"codex:{model}"
    return None


def discover_codex_models(env: Mapping[str, str]) -> List[str]:
    """Discover Codex models from ``<CODEX_HOME>/models_cache.json`` and ``config.toml``."""
    out: List[str] = []
    default = discover_codex_default(env)
    if default:
        out.append(default)
    cache_path = codex_home_dir(env) / "models_cache.json"
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return out
    raw_models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        return out
    entries: List[Tuple[float, str]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        if item.get("visibility", "list") == "hide":
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug or not CUSTOM_MODEL_RE.fullmatch(slug):
            continue
        priority = item.get("priority", 10_000)
        order = float(priority) if isinstance(priority, (int, float)) and not isinstance(priority, bool) else 10_000.0
        entries.append((order, slug))
    entries.sort(key=lambda pair: (pair[0], pair[1]))
    out.extend(f"codex:{slug}" for _, slug in entries)
    return list(dict.fromkeys(out))


def pick_best_claude_model(alias: str, candidates: Sequence[str]) -> Optional[str]:
    """Pick the best matching model id for ``alias`` (``haiku``/``sonnet``/``opus``) from ``candidates``.

    Preference order: ``latest`` over versioned, higher version tuple, ``[1m]`` context suffix, name."""
    prefix = f"claude-{alias}-"
    matches = [m for m in candidates if isinstance(m, str) and m.startswith(prefix) and is_claude_full_model(m)]
    if not matches:
        return None

    def score(model: str) -> Tuple[int, Tuple[int, ...], int, str]:
        base = strip_context_suffix(model)
        rest = base[len(prefix):]
        is_latest = 1 if rest == "latest" else 0
        version = tuple(int(n) for n in re.findall(r"\d+", rest))
        has_1m = 1 if model.endswith("[1m]") else 0
        return (is_latest, version, has_1m, model)

    return max(matches, key=score)


def discover_codex_best(env: Mapping[str, str]) -> Optional[str]:
    """Return the best Codex model: ``config.toml`` default, else highest-priority cached model."""
    default = discover_codex_default(env)
    if default:
        return default
    models = discover_codex_models(env)
    return models[0] if models else None


def discover_claude_aliases(env: Mapping[str, str], *, query_proxy: bool = False) -> Dict[str, str]:
    """Read ``ANTHROPIC_DEFAULT_{HAIKU,SONNET,OPUS}_MODEL`` from ``env`` (project env only).

    When ``query_proxy`` is True and a loopback proxy is configured, any missing alias is filled with
    ``pick_best_claude_model`` from the proxy's ``v1/models`` list."""
    out: Dict[str, str] = {}
    for alias, var in CLAUDE_ALIAS_ENV.items():
        raw = env.get(var)
        if not isinstance(raw, str):
            continue
        val = raw.strip()
        if val and (is_claude_full_model(val) or is_proxy_model(val)):
            out[alias] = val
    if query_proxy and len(out) < len(CLAUDE_ALIAS_ENV) and project_claude_proxy(env) is not None:
        proxy_models = discover_proxy_models(env)
        for alias in ("haiku", "sonnet", "opus"):
            if alias not in out:
                best = pick_best_claude_model(alias, proxy_models)
                if best:
                    out[alias] = best
    return out


def discover_proxy_models(env: Mapping[str, str], *, timeout: float = PROXY_MODELS_TIMEOUT) -> List[str]:
    """Query a loopback Claude proxy's ``v1/models`` endpoint directly (bypassing system HTTP_PROXY)."""
    proxy = project_claude_proxy(env)
    if proxy is None:
        return []
    base_url, token = proxy
    target = urlsplit(base_url)
    host = target.hostname
    if not host:
        return []
    port = target.port or 80
    base_with_slash = base_url if base_url.endswith("/") else base_url + "/"
    path = urlsplit(urljoin(base_with_slash, "v1/models")).path
    conn: Optional[http.client.HTTPConnection] = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", path, headers={
            "Authorization": f"Bearer {token.strip()}",
            "anthropic-version": "2023-06-01",
        })
        resp = conn.getresponse()
        if resp.status != 200:
            resp.read()
            return []
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, http.client.HTTPException, ValueError, TypeError):
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    found: List[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = item.get("id")
        if isinstance(mid, str):
            val = mid.strip()
            if val and (is_claude_full_model(val) or is_proxy_model(val)):
                found.append(val)
    return list(dict.fromkeys(found))


def discover_claude_models(env: Mapping[str, str], *, query_proxy: bool = True) -> List[str]:
    """Ordered deduplicated Claude model ids from project aliases and (optionally) loopback proxy."""
    aliases = discover_claude_aliases(env)
    found: List[str] = [aliases[a] for a in ("haiku", "sonnet", "opus") if a in aliases]
    if query_proxy:
        found.extend(discover_proxy_models(env))
    return list(dict.fromkeys(found))


def resolve_srt_model(model: Optional[str], env: Mapping[str, str], *, query_proxy: bool = False) -> Optional[str]:
    """Resolve a bare alias (``haiku``/``sonnet``/``opus``/``codex``) to a concrete model id using ``env``.

    Claude aliases fall back to the alias itself when no env/proxy match is configured (the gateway
    enforces ``claude-<alias>-*``). Bare ``codex`` resolves via ``config.toml`` or ``models_cache.json``."""
    if model in CLAUDE_ALIAS_ENV:
        return discover_claude_aliases(env, query_proxy=query_proxy).get(model) or model
    if model == "codex":
        return discover_codex_best(env)
    return model if isinstance(model, str) and model else None


def wire_models_for(runtime_name: str, resolved_model: str) -> Tuple[str, ...]:
    """Return the model id(s) or approved Claude family pattern to allowlist in ``AuthGateway``."""
    if runtime_name == "codex":
        _, _, m = resolved_model.partition(":")
        return (m,) if m else ()
    if runtime_name == "claude":
        if resolved_model in CLAUDE_ALIAS_ENV:
            return (f"claude-{resolved_model}-*",)
        stripped = strip_context_suffix(resolved_model)
        return (stripped, resolved_model) if stripped != resolved_model else (resolved_model,)
    return ()


def project_model_catalog(home: Path, project: Any, *, query_proxy: bool = True) -> Dict[str, Any]:
    """Build the compact discovered model catalog returned by ``GET /api/projects/srt``."""
    del home  # reserved for future home-scoped overrides
    env = project.env if getattr(project, "env", None) else {}
    aliases = dict(discover_claude_aliases(env, query_proxy=query_proxy))
    codex_best = discover_codex_best(env)
    if codex_best:
        aliases["codex"] = codex_best
    return {
        "claude": [aliases[a] for a in ("haiku", "sonnet", "opus") if a in aliases],
        "codex": [codex_best] if codex_best else [],
        "copilot": [],
        "aliases": aliases,
        "has_claude_proxy": project_claude_proxy(env) is not None,
    }
