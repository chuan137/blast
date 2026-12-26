"""The Settings page's SRT column: ``srt_toggle`` edits only the ``isolation`` line of a project role file."""
import json
import urllib.error
import urllib.request

import pytest

from blast.agents.srt_toggle import apply_srt, restore, srt_view
from blast.setup.fleet import load_project_fleet
from blast.core.items import model_allowed
from blast.setup.projects import init_project, load_project
from blast import embeddings

from fakes import FakeEmbedder


@pytest.fixture
def setup(tmp_path):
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
@pytest.mark.parametrize("role,model", [("explorer", "opus"), ("explorer", "codex"), ("explorer", "copilot:auto"),
                                        ("planner", "claude-opus-5-5")])
def test_an_unsupported_combination_is_refused_and_writes_nothing(setup, role, model):
    home, root, project = setup
    with pytest.raises(ValueError):
        apply_srt(home, project, {role: True}, {role: model})
    assert not (root / ".blast").exists()


@pytest.mark.feature
def test_view_and_full_claude_ids(setup):
    home, _, project = setup
    roles = srt_view(home, project)["roles"]
    assert roles["explorer"]["runtimes"]["claude"] is None and roles["implementer"]["runtimes"]["claude"]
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
