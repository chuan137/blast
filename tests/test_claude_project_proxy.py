"""t196: an SRT-isolated Claude run against a project's own loopback proxy.

A project whose env gives a loopback ``ANTHROPIC_BASE_URL`` + an ``ANTHROPIC_AUTH_TOKEN`` runs the
isolated read-only explorer against that proxy (credential from the project bearer, gateway upstream
pointed at the project host), instead of failing with "host Claude login is missing". With neither,
or a non-loopback base_url, the first-party subscription path (OAuth token/file + api.anthropic.com)
is preserved exactly.
"""
from pathlib import Path

import pytest

from blast.agents.auth_gateway import AuthGateway
from blast.agents.runtimes import ClaudeRuntime
from blast.agents.wire import ANTHROPIC_WIRE, Credential, CredentialError
from blast.setup.fleet import builtin_coding_fleet
from blast.setup.projects import add_root, update_project_settings
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

PROXY_BASE = "http://localhost:6655/anthropic/"
PROXY_TOKEN = "proxy-bearer-xyz"
OAUTH = "host-oauth-token"


def _project(tmp_path, env=None):
    """A registered project whose env carries ``env`` (ANTHROPIC_* and the like)."""
    bound_engine(str(tmp_path), embedder=FakeEmbedder())  # registers TEST_PROJECT
    repo = tmp_path / "repo"
    repo.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(repo))
    if env:
        update_project_settings(tmp_path, TEST_PROJECT, env=env)
    return repo


def _ctx(tmp_path, repo):
    from blast.agents.runner import RunContext

    return RunContext(home=tmp_path, project=TEST_PROJECT, task="t1", role="explorer",
                      author="claude-explorer", cwd=str(repo), work={"kind": "item"},
                      session_id="sid", resume=False, model="claude-opus-5-5", item="step",
                      skill_dirs=builtin_coding_fleet().roles["explorer"].skill_dirs)


# -- (a) the project loopback proxy path ---------------------------------------------------------

def test_project_proxy_credential_is_the_project_bearer(tmp_path):
    """BOTH loopback ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN, no OAuth file: the credential is the
    project bearer, not a "host Claude login is missing" failure."""
    repo = _project(tmp_path, {"ANTHROPIC_BASE_URL": PROXY_BASE, "ANTHROPIC_AUTH_TOKEN": PROXY_TOKEN})
    ctx = _ctx(tmp_path, repo)
    assert not (tmp_path / ClaudeRuntime.TOKEN_FILE).exists()  # no OAuth file at all
    credential = ClaudeRuntime.credential_loader(ctx)()
    assert isinstance(credential, Credential) and credential.access_token == PROXY_TOKEN


def test_project_proxy_upstream_points_at_the_project_host(tmp_path):
    """The resolved gateway upstream is the project host (joined to the Claude wire path), not
    api.anthropic.com."""
    repo = _project(tmp_path, {"ANTHROPIC_BASE_URL": PROXY_BASE, "ANTHROPIC_AUTH_TOKEN": PROXY_TOKEN})
    ctx = _ctx(tmp_path, repo)
    upstream = ClaudeRuntime.upstream(ctx)
    assert upstream == "http://localhost:6655/anthropic/v1/messages"
    gateway = AuthGateway("run-1", lambda: Credential(PROXY_TOKEN), [ctx.model],
                          wire=ANTHROPIC_WIRE, upstream=upstream)
    try:
        assert gateway.upstream.hostname == "localhost"
        assert gateway.upstream.hostname != "api.anthropic.com"
        assert gateway.upstream.path == "/anthropic/v1/messages"
    finally:
        gateway.server_close()


# -- (b) regression: no project endpoint -> first-party subscription path -------------------------

def test_no_project_endpoint_uses_the_oauth_host_env(tmp_path, monkeypatch):
    """No project ANTHROPIC_* : CLAUDE_CODE_OAUTH_TOKEN in the host env still wins (today's path)."""
    repo = _project(tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    ctx = _ctx(tmp_path, repo)
    assert ClaudeRuntime.upstream(ctx) is None  # first-party default
    credential = ClaudeRuntime.credential_loader(ctx)()
    assert credential.access_token == OAUTH


def test_no_project_endpoint_reads_the_oauth_file(tmp_path, monkeypatch):
    """No project ANTHROPIC_* and no host OAUTH env: the 0600 file in the blast home is read."""
    repo = _project(tmp_path)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    token_file = tmp_path / ClaudeRuntime.TOKEN_FILE
    token_file.write_text(OAUTH + "\n")
    token_file.chmod(0o600)
    ctx = _ctx(tmp_path, repo)
    assert ClaudeRuntime.upstream(ctx) is None
    assert ClaudeRuntime.credential_loader(ctx)().access_token == OAUTH


def test_no_project_endpoint_and_no_login_still_fails(tmp_path, monkeypatch):
    """The unchanged failure when there is no first-party login at all."""
    repo = _project(tmp_path)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    ctx = _ctx(tmp_path, repo)
    with pytest.raises(CredentialError, match="host Claude login is missing"):
        ClaudeRuntime.credential_loader(ctx)()


# -- (c) a non-loopback project base_url is NOT honoured (safe first-party fallback) --------------

@pytest.mark.parametrize("base_url", [
    "https://evil.example.com/anthropic/",   # https off-host
    "http://evil.example.com/anthropic/",    # http off-host
    "https://localhost:6655/anthropic/",     # loopback but https, not http
    "http://10.0.0.5/anthropic/",            # non-loopback LAN host
])
def test_non_loopback_base_url_falls_back_to_first_party(tmp_path, monkeypatch, base_url):
    """A non-loopback or non-http base_url must NOT route the project bearer off-host: the run falls
    back to the first-party subscription path (OAuth env/file). The project token is never used."""
    repo = _project(tmp_path, {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": PROXY_TOKEN})
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    ctx = _ctx(tmp_path, repo)
    assert ClaudeRuntime.upstream(ctx) is None           # first-party upstream kept
    assert ClaudeRuntime._project_proxy(ctx) is None      # proxy refused
    credential = ClaudeRuntime.credential_loader(ctx)()
    assert credential.access_token == OAUTH               # host OAuth, not the project bearer


def test_non_loopback_base_url_without_login_fails_rather_than_leaking(tmp_path, monkeypatch):
    """With a non-loopback base_url and no first-party login, the run fails (host login missing) —
    it does NOT fall through to using the project bearer against an off-host endpoint."""
    repo = _project(tmp_path, {"ANTHROPIC_BASE_URL": "https://evil.example.com/",
                               "ANTHROPIC_AUTH_TOKEN": PROXY_TOKEN})
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    ctx = _ctx(tmp_path, repo)
    with pytest.raises(CredentialError, match="host Claude login is missing"):
        ClaudeRuntime.credential_loader(ctx)()


def test_base_url_without_token_is_not_a_proxy(tmp_path, monkeypatch):
    """A loopback base_url but no ANTHROPIC_AUTH_TOKEN is not a proxy: first-party path preserved."""
    repo = _project(tmp_path, {"ANTHROPIC_BASE_URL": PROXY_BASE})
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    ctx = _ctx(tmp_path, repo)
    assert ClaudeRuntime.upstream(ctx) is None
    assert ClaudeRuntime.credential_loader(ctx)().access_token == OAUTH


def test_the_gateway_guard_still_refuses_a_non_loopback_upstream():
    """Belt and braces: even if a non-loopback upstream reached the gateway, its fixed-upstream
    guard refuses it. This fix rides that guard; it does not weaken it."""
    with pytest.raises(ValueError, match="upstream is fixed"):
        AuthGateway("run-1", lambda: Credential(PROXY_TOKEN), ["claude-opus-5-5"],
                    wire=ANTHROPIC_WIRE, upstream="https://evil.example.com/v1/messages")
