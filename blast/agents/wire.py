"""Model wire protocols the auth gateway can speak: one upstream, one path, the headers it adds or
forwards, how a failure looks to the client, and how the host login is read.

``auth_gateway`` and ``isolation`` know only ``Wire``; each runtime names the one it uses."""
from __future__ import annotations

import json
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Mapping, Optional, Tuple

_HEADER_VALUE = re.compile(r"[\x21-\x7e]+")
# Error codes a client acts on. Fixed words, so they carry nothing from the host.
_SAFE_CODES = ("context_length_exceeded", "insufficient_quota", "rate_limit_exceeded",
               "server_is_overloaded")
_SAFE_TYPES = ("invalid_request_error", "rate_limit_error", "overloaded_error", "api_error")
_MESSAGE = "blast auth gateway: upstream reported an error"


class CredentialError(ValueError):
    """The host login is unusable. Messages never include file contents."""


@dataclass(frozen=True)
class Credential:
    access_token: str = field(repr=False)
    account_id: str = field(repr=False, default="")


@dataclass(frozen=True)
class Wire:
    name: str
    upstream: str                          # the one fixed upstream URL
    path: str                              # the one path a client may POST (query ignored)
    base_url_suffix: str                   # appended to ``http://<virtual host>`` for the client
    forward_headers: Tuple[str, ...]       # client headers passed on (lower case)
    upstream_headers: Callable[[Credential], Dict[str, str]]
    failure: Callable[[Optional[str]], bytes]   # SSE bytes the client gets for an upstream error
    error_events: Tuple[str, ...]          # event names or types that mark an in-stream error
    probe_path: str = ""                   # a path the gateway answers 405 to GET, for the probe
    ignore_query: bool = False             # ``?beta=true`` and the like do not change the path
    http_errors_as_events: bool = False    # an upstream HTTP error reaches the client as ``failure``


def _codex_failure(code: Optional[str] = None) -> bytes:
    error = {"code": code if code in _SAFE_CODES else "upstream_error", "message": _MESSAGE}
    data = {"type": "response.failed", "response": {"status": "failed", "error": error}}
    return b"event: response.failed\ndata: %s\n\n" % json.dumps(data).encode()


def _claude_failure(code: Optional[str] = None) -> bytes:
    kind = code if code in _SAFE_TYPES else "api_error"
    data = {"type": "error", "error": {"type": kind, "message": _MESSAGE}}
    return b"event: error\ndata: %s\n\n" % json.dumps(data).encode()


def codex_credentials(path) -> Callable[[], Credential]:
    """A read-only loader of a Codex ``auth.json`` ChatGPT login. An API key in the file
    is ignored: there is no paid API fallback."""
    path = Path(path)

    def load() -> Credential:
        try:
            tokens = json.loads(path.read_bytes())["tokens"]
            values = tokens["access_token"], tokens["account_id"]
        except (OSError, ValueError, KeyError, TypeError):
            raise CredentialError("host Codex login is missing or unreadable") from None
        if not all(isinstance(v, str) and _HEADER_VALUE.fullmatch(v) for v in values):
            raise CredentialError("host Codex login is malformed")
        return Credential(*values)

    return load


def claude_credentials(path=None, *, env: Optional[Mapping[str, str]] = None) -> Callable[[], Credential]:
    """A read-only loader of a Claude bearer token. In order: ``CLAUDE_CODE_OAUTH_TOKEN`` in ``env``
    (a ``claude setup-token`` subscription token), then ``ANTHROPIC_AUTH_TOKEN`` in ``env`` (a
    project's own bearer for a loopback proxy — the caller gates that it is loopback), else the
    OAuth file at ``path`` (mode 0600, no wider). The same validation covers every source."""
    path = Path(path) if path is not None else None

    def load() -> Credential:
        if env is not None and "CLAUDE_CODE_OAUTH_TOKEN" in env:
            token = env["CLAUDE_CODE_OAUTH_TOKEN"]
        elif env is not None and "ANTHROPIC_AUTH_TOKEN" in env:
            token = env["ANTHROPIC_AUTH_TOKEN"]
        elif path is None:
            raise CredentialError("host Claude login is missing")
        else:
            try:
                if stat.S_IMODE(path.stat().st_mode) & 0o077:
                    raise CredentialError("host Claude login must be readable by its owner only (0600)")
                token = path.read_text().strip()
            except OSError:
                raise CredentialError("host Claude login is missing or unreadable") from None
        if not isinstance(token, str) or not token.strip():
            raise CredentialError("host Claude login is empty")
        token = token.strip()
        if not _HEADER_VALUE.fullmatch(token):
            raise CredentialError("host Claude login is malformed")
        return Credential(token)

    return load


CODEX_WIRE = Wire(
    name="codex", upstream="https://chatgpt.com/backend-api/codex/responses", path="/v1/responses",
    base_url_suffix="/v1", forward_headers=(),
    upstream_headers=lambda c: {"Authorization": f"Bearer {c.access_token}",
                                "chatgpt-account-id": c.account_id},
    failure=_codex_failure, error_events=("error", "response.failed"), probe_path="/v1/responses")

ANTHROPIC_WIRE = Wire(
    name="claude", upstream="https://api.anthropic.com/v1/messages", path="/v1/messages",
    base_url_suffix="", forward_headers=("anthropic-version", "anthropic-beta"),
    upstream_headers=lambda c: {"Authorization": f"Bearer {c.access_token}"},
    failure=_claude_failure, error_events=("error",), probe_path="/v1/messages",
    ignore_query=True, http_errors_as_events=True)

DEFAULT_WIRE = CODEX_WIRE
