"""The read-only role x model sandbox matrix (t204 matrix-red): its data, ``blast set --show-sandbox`` and
``GET /api/projects/sandbox``.

Red now, on purpose: ``blast.agents.sandbox_matrix``, the ``--show-sandbox`` flag and the route do not exist
yet. The new module is imported inside each test body so this file still collects. The DOM tests belong to
the UI step.

Expectations are read from the code, not measured: ``runner._spawn`` and ``collect.py`` decide learning
(an isolated run never learns; a non-isolated claude run learns through the proxy by default and natively
under ``native``; codex learns only natively; copilot streams nothing). ``srt_refusal`` decides ``unsupported``.
"""
from __future__ import annotations

import json
import re
import shutil
import urllib.error
import urllib.request

import pytest
import yaml

from blast import embeddings
from blast.pipeline.skill import BUILTIN_DIR
from blast.setup.fleet import builtin_coding_fleet, clear_cache, load_project_fleet
from blast.core.items import model_allowed
from blast.setup.projects import PROJECT_FILE, init_project, load_project
from blast.policy.runtime_sandbox import runtime_name_for, srt_refusal
from fakes import FakeEmbedder

CELL_KEYS = {"model", "runtime", "allowed", "sandbox", "learning", "reason"}
CAPTURE_ENV = ("BLAST_CAPTURE", "BLAST_NO_CAPTURE", "BLAST_ITEM")


def _matrix(fleet, env):
    from blast.agents.sandbox_matrix import sandbox_matrix
    return sandbox_matrix(fleet, env)


def _project_matrix(home, project="demo"):
    """The matrix of a registered project, as ``blast set --show-sandbox`` and the route read it."""
    from blast.agents.sandbox_matrix import project_sandbox_matrix
    return project_sandbox_matrix(home, load_project(home, project))


def _ltm_inputs(home, *, lead=(), explorer=()):
    """Switch the ltm skill's inputs on for the given project ids (an empty list is off), in the copy of the
    skill under ``home``. Everything else of the skill is the built-in one."""
    d = home / "pipelines" / "ltm"
    if not d.exists():
        shutil.copytree(BUILTIN_DIR / "ltm", d)
    cfg = yaml.safe_load((d / "pipeline.yaml").read_text(encoding="utf-8"))
    cfg["inputs"] = {name: {"enabled": bool(projects), "projects": list(projects)}
                     for name, projects in (("lead", lead), ("explorer", explorer))}
    (d / "pipeline.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _explorer_home(tmp_path, *, isolated):
    """A home with the project ``demo`` (and ``other``); ``demo`` runs its explorer isolated when asked."""
    if isolated:
        repo = tmp_path / "repo"
        (repo / ".blast" / "roles" / "explorer").mkdir(parents=True)
        (repo / ".blast" / "roles" / "explorer" / "role.yaml").write_text(
            "schema: role.blast/v1\nname: explorer\nisolation: srt\n")
        init_project(tmp_path, "demo", roots=[str(repo)])
        clear_cache()
    else:
        init_project(tmp_path, "demo", roots=[])
    init_project(tmp_path, "other", roots=[])
    return tmp_path


def _cells(view):
    return {(row["role"], cell["model"]): cell for row in view["roles"] for cell in row["cells"]}


@pytest.fixture
def clean_capture(monkeypatch):
    """The CLI and the route read the host environment; the tests state the capture they expect."""
    for name in CAPTURE_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def project_home(tmp_path, clean_capture):
    """A home with one project, ``demo``, bound to the built-in coding fleet."""
    init_project(tmp_path, "demo", roots=[])
    return tmp_path


@pytest.fixture
def srt_explorer(tmp_path):
    """Project ``demo`` whose own overlay declares ``isolation: srt`` for the explorer role."""
    repo = tmp_path / "repo"
    (repo / ".blast" / "roles" / "explorer").mkdir(parents=True)
    (repo / ".blast" / "roles" / "explorer" / "role.yaml").write_text(
        "schema: role.blast/v1\nname: explorer\nisolation: srt\n")
    init_project(tmp_path, "demo", roots=[str(repo)])
    clear_cache()
    return tmp_path


# -- 1. the data ---------------------------------------------------------------------------------------

@pytest.mark.unit
def test_matrix_shape_is_json_and_its_columns_are_the_union_in_stable_order():
    fleet = builtin_coding_fleet()
    view = _matrix(fleet, {})
    assert set(view) == {"fleet", "models", "roles"}
    assert json.loads(json.dumps(view)) == view
    assert view["fleet"] == fleet.name
    union = list(dict.fromkeys(model for role in fleet.roles.values() for model in role.models))
    assert view["models"] == union
    assert [row["role"] for row in view["roles"]] == list(fleet.roles)
    assert _matrix(fleet, {}) == view  # the same order on every call
    for row in view["roles"]:
        role = fleet.roles[row["role"]]
        assert [cell["model"] for cell in row["cells"]] == view["models"], row["role"]
        for cell in row["cells"]:
            assert set(cell) == CELL_KEYS, cell
            assert cell["runtime"] == runtime_name_for(cell["model"]), cell
            # a role that lists codex admits codex:<m> too (model_allowed, as settings and the picker do)
            assert cell["allowed"] == model_allowed(cell["model"], role.models), (row["role"], cell["model"])


@pytest.mark.unit
def test_shipped_matrix_has_no_on_and_unsupported_is_exactly_the_srt_refusal():
    fleet = builtin_coding_fleet()
    assert all(role.isolation is None for role in fleet.roles.values())  # nothing declares isolation
    view = _matrix(fleet, {})
    cells = _cells(view)
    assert len(cells) == len(fleet.roles) * len(view["models"])
    for (role_name, model), cell in cells.items():
        refusal = srt_refusal(fleet.roles[role_name], runtime_name_for(model))
        assert cell["sandbox"] in ("off", "unsupported"), (role_name, model)
        assert (cell["sandbox"] == "unsupported") == (refusal is not None), (role_name, model)
        assert cell["reason"] == refusal, (role_name, model)
    # Pinned verdicts, so the matrix cannot agree with srt_refusal while both are wrong.
    assert cells[("explorer", "haiku")]["sandbox"] == "off"
    assert cells[("explorer", "codex")]["sandbox"] == "off"
    assert cells[("implementer", "sonnet")]["sandbox"] == "unsupported"  # writes, claude is read-only
    assert cells[("planner", "codex")]["sandbox"] == "unsupported"  # commit/merge: code_tool
    assert cells[("explorer", "codex")]["allowed"] is True
    assert cells[("planner", "codex:gpt-6.2-astra")]["allowed"] is True
    assert all(cell["sandbox"] == "unsupported" for (_, model), cell in cells.items()
               if runtime_name_for(model) == "copilot")


@pytest.mark.unit
def test_explorer_admits_codex_models_through_codex_on_the_shipped_fleet():
    cells = _cells(_matrix(builtin_coding_fleet(), {}))
    assert cells[("explorer", "codex:gpt-6.2-sol")]["allowed"] is True  # literal: explorer lists only codex


@pytest.mark.unit
def test_implementer_does_not_admit_codex_models_on_the_shipped_fleet():
    cells = _cells(_matrix(builtin_coding_fleet(), {}))
    assert cells[("implementer", "codex:gpt-6.2-sol")]["allowed"] is False  # literal: implementer lists no codex


LEARNING_ROWS = [
    pytest.param({}, "claude", True, id="claude-default-proxy"),
    pytest.param({"BLAST_CAPTURE": "proxy"}, "claude", True, id="claude-proxy"),
    pytest.param({"BLAST_CAPTURE": "native"}, "claude", True, id="claude-native"),
    pytest.param({"BLAST_CAPTURE": "off"}, "claude", False, id="claude-off"),
    pytest.param({"BLAST_NO_CAPTURE": "1"}, "claude", False, id="claude-no-capture"),
    pytest.param({}, "codex", False, id="codex-default-proxy"),
    pytest.param({"BLAST_CAPTURE": "proxy"}, "codex", False, id="codex-proxy"),
    pytest.param({"BLAST_CAPTURE": "native"}, "codex", True, id="codex-native"),
    pytest.param({"BLAST_CAPTURE": "off"}, "codex", False, id="codex-off"),
    pytest.param({"BLAST_CAPTURE": "native"}, "copilot", False, id="copilot-native-streams-nothing"),
]


@pytest.mark.unit
@pytest.mark.parametrize("env, runtime, learns", LEARNING_ROWS)
def test_a_non_isolated_cell_learns_as_its_capture_mode_and_runtime_say(env, runtime, learns):
    cells = [cell for cell in _cells(_matrix(builtin_coding_fleet(), env)).values() if cell["runtime"] == runtime]
    assert cells, runtime
    for cell in cells:  # every shipped role runs non-isolated
        assert cell["learning"] is learns, (env, runtime, cell["model"])


@pytest.mark.unit
def test_a_project_srt_override_turns_explorer_on_for_claude_and_codex(srt_explorer):
    fleet = load_project_fleet(srt_explorer, "demo")
    assert fleet.roles["explorer"].isolation == "srt"
    cells = _cells(_matrix(fleet, {}))
    explorer = {model: cell for (role, model), cell in cells.items() if role == "explorer"}
    for model, cell in explorer.items():
        if cell["runtime"] in ("claude", "codex"):
            assert cell["sandbox"] == "on", model
            assert cell["reason"] is None, model
            assert cell["learning"] is False, model  # isolated: never learns
        else:
            assert cell["runtime"] == "copilot", model
            assert cell["sandbox"] == "unsupported", model
            assert cell["reason"] == srt_refusal(fleet.roles["explorer"], "copilot"), model
            assert cell["allowed"] is False, model
    assert explorer["haiku"]["allowed"] is True and explorer["codex"]["allowed"] is True
    for (role, model), cell in cells.items():
        if role != "explorer":
            assert cell["sandbox"] != "on", (role, model)  # the override reaches the explorer only


@pytest.mark.feature
@pytest.mark.parametrize("env", [pytest.param({}, id="default"),
                                 pytest.param({"BLAST_CAPTURE": "native"}, id="native"),
                                 pytest.param({"BLAST_CAPTURE": "off"}, id="off")])
def test_an_isolated_cell_never_learns_while_every_ltm_input_is_off_whatever_the_capture(
        srt_explorer, clean_capture, monkeypatch, env):
    """With every LTM input off (the shipped state, no skill copy under the home), an isolated run's cells
    never learn, whatever the capture. An open input changes this (see the input tests below)."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    isolated = [cell for (role, _), cell in _cells(_project_matrix(srt_explorer)).items() if cell["sandbox"] == "on"]
    assert {cell["runtime"] for cell in isolated} == {"claude", "codex"}
    assert all(cell["learning"] is False for cell in isolated)


# -- 1b. the LTM inputs: a project's explorer input makes its explorer cells produce ----------------------

INPUT_ENV = [pytest.param({}, id="default"), pytest.param({"BLAST_CAPTURE": "proxy"}, id="proxy"),
             pytest.param({"BLAST_CAPTURE": "native"}, id="native")]
OFF_ENV = [pytest.param({"BLAST_CAPTURE": "off"}, id="capture-off"),
           pytest.param({"BLAST_NO_CAPTURE": "1"}, id="no-capture")]


def _set_env(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)


def _cells_of(view, role, runtimes):
    return [cell for (r, _), cell in _cells(view).items() if r == role and cell["runtime"] in runtimes]


@pytest.mark.feature
@pytest.mark.parametrize("isolated", [False, True], ids=["plain", "srt"])
@pytest.mark.parametrize("env", INPUT_ENV)
def test_an_open_explorer_input_makes_its_claude_and_codex_cells_produce_isolated_or_not(
        tmp_path, clean_capture, monkeypatch, isolated, env):
    home = _explorer_home(tmp_path, isolated=isolated)
    _ltm_inputs(home, explorer=["demo"])
    _set_env(monkeypatch, env)

    cells = _cells_of(_project_matrix(home), "explorer", ("claude", "codex"))
    assert {cell["runtime"] for cell in cells} == {"claude", "codex"}
    assert all(cell["learning"] is True for cell in cells), [cell["model"] for cell in cells]
    assert all(cell["sandbox"] == ("on" if isolated else "off") for cell in cells)


@pytest.mark.feature
@pytest.mark.parametrize("isolated", [False, True], ids=["plain", "srt"])
@pytest.mark.parametrize("env", OFF_ENV)
def test_an_open_explorer_input_produces_nothing_when_the_capture_is_off(tmp_path, clean_capture, monkeypatch,
                                                                         isolated, env):
    home = _explorer_home(tmp_path, isolated=isolated)
    _ltm_inputs(home, explorer=["demo"])
    _set_env(monkeypatch, env)

    cells = _cells_of(_project_matrix(home), "explorer", ("claude", "codex"))
    assert cells and all(cell["learning"] is False for cell in cells)


@pytest.mark.feature
@pytest.mark.parametrize("env", INPUT_ENV + OFF_ENV[:1])
def test_an_open_explorer_input_never_makes_a_copilot_cell_produce(tmp_path, clean_capture, monkeypatch, env):
    home = _explorer_home(tmp_path, isolated=False)
    _ltm_inputs(home, explorer=["demo"])
    _set_env(monkeypatch, env)

    cells = _cells_of(_project_matrix(home), "explorer", ("copilot",))
    assert cells, "the explorer row has copilot cells"
    assert all(cell["learning"] is False for cell in cells)


@pytest.mark.feature
@pytest.mark.parametrize("env", [pytest.param({}, id="default"), pytest.param({"BLAST_CAPTURE": "native"}, id="native")])
def test_a_role_whose_input_is_off_produces_nothing_while_the_explorer_input_is_on(tmp_path, clean_capture,
                                                                                  monkeypatch, env):
    home = _explorer_home(tmp_path, isolated=False)
    _ltm_inputs(home, explorer=["demo"])
    _set_env(monkeypatch, env)

    impl = [cell for (role, _), cell in _cells(_project_matrix(home)).items() if role == "implementer"]
    assert impl and all(cell["learning"] is False for cell in impl)


@pytest.mark.feature
def test_an_explorer_input_open_only_for_another_project_gives_this_project_no_explorer_output(
        tmp_path, clean_capture, monkeypatch):
    home = _explorer_home(tmp_path, isolated=False)
    _ltm_inputs(home, explorer=["other"])

    cells = _cells_of(_project_matrix(home, "demo"), "explorer", ("claude", "codex"))
    assert cells and all(cell["learning"] is False for cell in cells)


@pytest.mark.feature
@pytest.mark.parametrize("lead_on, explorer_on", [(False, False), (True, False), (False, True), (True, True)],
                         ids=["both-off", "lead-on", "explorer-on", "both-on"])
def test_show_sandbox_says_whether_the_lead_and_explorer_inputs_are_on(project_home, capsys, lead_on, explorer_on):
    _ltm_inputs(project_home, lead=["demo"] if lead_on else [], explorer=["demo"] if explorer_on else [])

    code, out, err = _cli(capsys, project_home, "--show-sandbox")

    assert code == 0 and not err, err
    assert re.search(rf"\blead\b[^\n]*{'开' if lead_on else '关'}", out), out
    assert re.search(rf"\bexplorer\b[^\n]*{'开' if explorer_on else '关'}", out), out


@pytest.mark.feature
def test_a_broken_ltm_skill_still_gives_the_matrix_on_the_cli_and_the_route(project_home, capsys, monkeypatch):
    d = project_home / "pipelines" / "ltm"
    d.mkdir(parents=True)
    (d / "pipeline.yaml").write_text("inputs: [unclosed\n", encoding="utf-8")

    view = _project_matrix(project_home)
    assert set(view) == {"fleet", "models", "roles"}
    assert len(_cells(view)) == len(builtin_coding_fleet().roles) * len(view["models"])

    code, out, err = _cli(capsys, project_home, "--show-sandbox")
    assert code == 0 and not err, err
    assert "sandbox matrix of fleet" in out

    code, out, err = _cli(capsys, project_home, "--show-sandbox", "--json")
    assert code == 0 and not err, err
    assert set(json.loads(out)) >= {"fleet", "models", "roles"}


# -- 2. blast set --show-sandbox -----------------------------------------------------------------------

def _cli(capsys, home, *args):
    from blast.cli import main
    capsys.readouterr()
    try:
        code = main(["--home", str(home), "--project", "demo", "set", *args])
    except SystemExit as exc:  # argparse refuses an unknown flag: a failing code, not a crash of the test
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.feature
def test_show_sandbox_prints_each_role_model_verdict_and_exits_zero(project_home, capsys):
    code, out, err = _cli(capsys, project_home, "--show-sandbox")
    assert code == 0 and not err, err
    fleet = builtin_coding_fleet()
    for role in fleet.roles:
        assert role in out, role
    for model in _matrix(fleet, {})["models"]:
        assert model in out, model
    assert "不支持" in out  # copilot, and the refused writers
    assert re.search(r"^ +\S+ +关 ", out, re.M), out  # a cell line says 关, not a word inside a footer
    assert not re.search(r"^ +\S+ +(未)?隔离 ", out, re.M), out  # cells never say 隔离 / 未隔离
    assert "不产出" in out  # the proxy-less codex and the copilot runs learn nothing


@pytest.mark.feature
def test_show_sandbox_json_carries_the_matrix_and_writes_no_project_file(project_home, capsys):
    project_files = sorted(project_home.rglob(PROJECT_FILE))
    before = {path: path.read_bytes() for path in project_files}
    assert before, "the project file must exist for this check"
    code, out, err = _cli(capsys, project_home, "--show-sandbox", "--json")
    assert code == 0 and not err, err
    payload = json.loads(out)
    expected = _matrix(load_project_fleet(project_home, "demo"), {})
    assert {key: payload[key] for key in ("fleet", "models", "roles")} == expected
    assert {path: path.read_bytes() for path in project_files} == before


@pytest.mark.feature
def test_show_sandbox_reads_in_an_item_run(project_home, monkeypatch, capsys):
    monkeypatch.setenv("BLAST_ITEM", "impl")
    code, out, err = _cli(capsys, project_home, "--show-sandbox", "--json")
    assert code == 0 and not err, err
    assert json.loads(out)["models"]


@pytest.mark.feature
def test_show_sandbox_marks_an_isolated_cell_open(srt_explorer, clean_capture, capsys):
    code, out, err = _cli(capsys, srt_explorer, "--show-sandbox")
    assert code == 0 and not err, err
    assert re.search(r"^ +\S+ +开 ", out, re.M), out  # a cell line says 开
    assert not re.search(r"^ +\S+ +(未)?隔离 ", out, re.M), out  # cells never say 隔离 / 未隔离
    assert "不支持" in out


@pytest.mark.feature
@pytest.mark.parametrize("flag", ["--show-env", "--show-sandbox"])
@pytest.mark.parametrize("task_flag", [["--max-cost", "1"], ["--run", "paused"]], ids=["max-cost", "run"])
def test_show_sandbox_with_a_task_setting_is_refused_as_show_env_is(project_home, capsys, flag, task_flag):
    code, _, err = _cli(capsys, project_home, flag, *task_flag)
    assert code != 0 and "either project or task" in err, err


# -- 3. GET /api/projects/sandbox ----------------------------------------------------------------------

@pytest.fixture
def server(start_server, clean_capture):
    return start_server(FakeEmbedder("served-model"))


def _request(url, method, path):
    data = b"{}" if method == "POST" else None
    req = urllib.request.Request(url + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.mark.feature
def test_sandbox_route_serves_the_matrix_and_does_not_accept_post(server, tmp_path):
    init_project(tmp_path, "demo", roots=[])
    status, body = _request(server.url, "GET", "/api/projects/sandbox?project=demo")
    assert status == 200, body
    assert body == _matrix(load_project_fleet(tmp_path, "demo"), {})
    status, body = _request(server.url, "POST", "/api/projects/sandbox?project=demo")
    assert status in (404, 405), (status, body)
    assert "roles" not in body


@pytest.mark.feature
def test_sandbox_route_shows_an_open_explorer_input_as_producing(server, tmp_path, monkeypatch):
    init_project(tmp_path, "demo", roots=[])
    _ltm_inputs(tmp_path, explorer=["demo"])
    status, body = _request(server.url, "GET", "/api/projects/sandbox?project=demo")
    assert status == 200, body
    cells = [cell for row in body["roles"] if row["role"] == "explorer" for cell in row["cells"]
             if cell["runtime"] in ("claude", "codex")]
    assert cells and all(cell["learning"] is True for cell in cells)


@pytest.mark.feature
def test_sandbox_route_still_answers_with_a_broken_ltm_skill(server, tmp_path):
    init_project(tmp_path, "demo", roots=[])
    d = tmp_path / "pipelines" / "ltm"
    d.mkdir(parents=True)
    (d / "pipeline.yaml").write_text("inputs: [unclosed\n", encoding="utf-8")
    status, body = _request(server.url, "GET", "/api/projects/sandbox?project=demo")
    assert status == 200, body
    assert {"fleet", "models", "roles"} <= set(body)


@pytest.mark.feature
@pytest.mark.parametrize("env", [pytest.param({}, id="default"), pytest.param({"BLAST_CAPTURE": "native"}, id="native"),
                                 pytest.param({"BLAST_CAPTURE": "off"}, id="off")])
def test_with_every_ltm_input_off_the_project_matrix_is_the_same_as_before(tmp_path, clean_capture, monkeypatch, env):
    _explorer_home(tmp_path, isolated=False)
    _ltm_inputs(tmp_path)  # every input listed and off, as shipped
    _set_env(monkeypatch, env)
    assert _project_matrix(tmp_path) == _matrix(load_project_fleet(tmp_path, "demo"), env)
