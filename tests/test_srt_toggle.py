"""The Settings page's SRT column: ``srt_toggle`` edits only the ``isolation`` line of a project role file."""
import json
import urllib.error
import urllib.request

import pytest

from blast.agents.srt_toggle import apply_srt, restore, srt_view
from blast.setup.fleet import load_project_fleet
from blast.core.items import model_allowed
from blast.setup.projects import init_project, load_project, update_project_settings
from blast import embeddings

from fakes import FakeEmbedder


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    home, root = tmp_path / "home", tmp_path / "repo"
    root.mkdir()
    init_project(home, "demo", roots=[str(root)])
    return home, root, load_project(home, "demo")


def _isolation(home, project, role):
    return load_project_fleet(home, project=project).roles[role].isolation


@pytest.mark.feature
def test_enabling_creates_the_role_file_and_disabling_removes_it(setup):
    home, root, project = setup
    path = root / ".blast" / "roles" / "explorer" / "role.yaml"
    apply_srt(home, project, {"explorer": True}, {"explorer": "claude-opus-5-5"})
    assert "isolation: srt" in path.read_text() and _isolation(home, project, "explorer") == "srt"
    apply_srt(home, project, {"explorer": False}, {})
    assert not path.exists() and _isolation(home, project, "explorer") != "srt"


@pytest.mark.feature
def test_only_the_isolation_line_changes_and_restore_undoes_it(setup):
    home, root, project = setup
    path = root / ".blast" / "roles" / "explorer" / "role.yaml"
    path.parent.mkdir(parents=True)
    text = "schema: role.blast/v1\nname: explorer\n# keep me\nmodels: [opus, codex]"
    path.write_text(text)
    undo = apply_srt(home, project, {"explorer": True}, {"explorer": "codex:gpt-6.2-sol"})
    assert path.read_text() == text + "\nisolation: srt\n"
    restore(undo)
    assert path.read_text() == text


@pytest.mark.feature
@pytest.mark.parametrize("role,model", [("implementer", "sonnet"), ("explorer", "codex"), ("explorer", "copilot:auto"),
                                        ("planner", "claude-opus-5-5")])
def test_an_unsupported_combination_is_refused_and_writes_nothing(setup, role, model):
    home, root, project = setup
    with pytest.raises(ValueError):
        apply_srt(home, project, {role: True}, {role: model})
    assert not (root / ".blast").exists()


@pytest.mark.feature
def test_claude_alias_is_allowed_for_srt_explorer_without_env_override(setup):
    home, root, project = setup
    apply_srt(home, project, {"explorer": True}, {"explorer": "opus"})
    assert _isolation(home, project, "explorer") == "srt"


@pytest.mark.feature
def test_view_and_full_claude_ids(setup):
    home, _, project = setup
    roles = srt_view(home, project)["roles"]
    assert roles["explorer"]["runtimes"]["claude"] is None and roles["implementer"]["runtimes"]["claude"]
    assert roles["implementer"]["reason"] is not None
    assert roles["implementer"]["srt_runtimes"] == []
    assert roles["explorer"]["srt_runtimes"] == ["claude", "codex"]
    assert roles["reviewer"]["srt_runtimes"] == ["codex"]
    assert model_allowed("claude-opus-5-5", ("opus",)) and not model_allowed("claude-opus-5-5", ("sonnet",))


@pytest.mark.feature
def test_view_works_when_the_project_fleet_is_renamed_and_extends_a_base(setup):
    """A project fleet named after the project (``extends`` a base fleet) isn't globally registered, so
    the declarable set must come from ``extends``, not ``fleet.name``. Otherwise srt_view raises
    ``unknown fleet`` and the Settings page's SRT column goes blank (the endpoint 500s)."""
    home, root, project = setup
    manifest = root / ".blast" / "fleet.yaml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("schema: fleet.blast/v1\nname: demo\nextends: coding\n")
    project = load_project(home, "demo")
    assert load_project_fleet(home, project=project).name == "demo"  # renamed, not 'coding'
    roles = srt_view(home, project)["roles"]  # must not raise unknown fleet 'demo'
    assert roles["explorer"]["reason"] is None  # an override of a base-fleet role stays declarable


@pytest.mark.feature
def test_config_post_writes_srt_and_rolls_it_back_when_the_save_is_refused(tmp_path, start_server):
    server = start_server(FakeEmbedder("served-model"))
    root = tmp_path / "repo"
    root.mkdir()
    init_project(tmp_path, "demo", roots=[str(root)])
    path = root / ".blast" / "roles" / "reviewer" / "role.yaml"

    def post(body):
        req = urllib.request.Request(server.url + "/api/projects/config?project=demo", data=json.dumps(body).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        try:
            with embeddings._DIRECT.open(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    good = {"srt": {"reviewer": True}, "models": {"reviewer": "codex:gpt-6.2-sol"}}
    assert post({**good, "efforts": {"reviewer": "nonsense"}}) == 400 and not path.exists()
    assert post(good) == 200 and "isolation: srt" in path.read_text()
    assert post({"models": {"reviewer": "opus"}}) == 400  # an isolated role keeps a model that can run it


@pytest.mark.feature
def test_srt_view_includes_catalog_and_apply_srt_resolves_aliases_and_proxy_models(setup, tmp_path):
    home, root, _ = setup
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(exist_ok=True)
    (codex_home / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
    (codex_home / "models_cache.json").write_text(json.dumps({
        "models": [{"slug": "gpt-6.3-astra", "visibility": "list", "priority": 1}]
    }), encoding="utf-8")
    update_project_settings(home, "demo", env={
        "ANTHROPIC_BASE_URL": "http://localhost:6655/anthropic/",
        "ANTHROPIC_AUTH_TOKEN": "tok-test",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-latest[1m]",
    })
    project = load_project(home, "demo")
    view = srt_view(home, project)
    assert view["catalog"]["has_claude_proxy"] is True
    assert view["catalog"]["aliases"]["sonnet"] == "claude-sonnet-latest[1m]"
    assert view["catalog"]["aliases"]["codex"] == "codex:gpt-6.3-astra"
    assert "codex:gpt-6.3-astra" in view["catalog"]["codex"]

    apply_srt(home, project, {"explorer": True}, {"explorer": "sonnet"})
    assert _isolation(home, project, "explorer") == "srt"
    apply_srt(home, project, {"explorer": False}, {})
    apply_srt(home, project, {"explorer": True}, {"explorer": "codex"})
    assert _isolation(home, project, "explorer") == "srt"
    apply_srt(home, project, {"explorer": False}, {})
    apply_srt(home, project, {"explorer": True}, {"explorer": "claude-sonnet-latest[1m]"})
    assert _isolation(home, project, "explorer") == "srt"
    apply_srt(home, project, {"explorer": False}, {})
    apply_srt(home, project, {"explorer": True}, {"explorer": "Fable"})
    assert _isolation(home, project, "explorer") == "srt"


@pytest.mark.feature
def test_proxy_custom_model_refused_without_loopback_proxy(setup):
    home, root, project = setup
    with pytest.raises(ValueError):
        apply_srt(home, project, {"explorer": True}, {"explorer": "Fable"})
    assert not (root / ".blast").exists()
