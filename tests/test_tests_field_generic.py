"""P2 (t110): the tests/test_stats backfill, the citation line and the preview are generic, driven by a
field declaration (``fill_from``), not by the field names ``tests`` / ``test_stats``.

Red now: ``fill_from`` does not exist yet and the backfill, the citation regex and the source still
name ``tests`` / ``test_stats``. Public interface only: Field, load_fleet, blast bb CLI, preview_of,
tests_line. Legacy records keep their ``tests: refs/...`` text, so their output stays the same."""
import re
import subprocess
from pathlib import Path

import pytest

from blast.agents import testrun
from blast.agents.prompts import tests_line as _tests_line
from blast.cli import main
from blast.setup.fleet import FleetError, clear_cache, load_fleet
from blast.core.forms import Field, preview_of
from blast.core.items import items_of
from blast.setup.projects import init_project
from fakes import FakeEmbedder, bound_engine

REPO = Path(__file__).resolve().parents[1]


# -- 1. The declaration: an optional ``fill_from`` attribute on a text field ---------------------------

def test_fill_from_is_an_optional_field_attribute_that_round_trips():
    f = Field.from_dict({"name": "checks", "type": "text", "fill_from": "tests.json"})
    assert f.fill_from == "tests.json"
    assert f.to_dict()["fill_from"] == "tests.json"
    assert Field.from_dict(f.to_dict()) == f
    assert Field.from_dict({"name": "notes", "type": "text"}).fill_from is None


@pytest.mark.parametrize("bad", ["", "../x.json", "a/b.json", "tests.json/", 3, ["tests.json"]])
def test_an_illegal_fill_from_is_a_clear_error(bad):
    assert Field.from_dict({"name": "checks", "type": "text", "fill_from": "tests.json"}).fill_from == "tests.json"
    with pytest.raises(ValueError, match="fill_from"):
        Field.from_dict({"name": "checks", "type": "text", "fill_from": bad})


# -- 2. The coding fleet declares it; a custom role.yaml may declare it too ----------------------------

def test_coding_fleet_declares_tests_fill_from_and_keeps_test_stats_summary():
    clear_cache()
    fleet = load_fleet("coding")
    impl_fields = {f.name: f for f in fleet.templates()["implementer"].fields}
    assert impl_fields["tests"].fill_from == "tests.json"
    assert impl_fields["test_stats"].summary_of == "tests"
    rev_fields = {f.name for f in fleet.templates()["reviewer"].fields}
    assert "tests" not in rev_fields and "test_stats" not in rev_fields


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _checks_fleet(home: Path, fill_from: str) -> None:
    fdir = home / "fleets" / "gen"
    _write(fdir / "fleet.yaml", "schema: fleet.blast/v1\nname: gen\ndirector: lead\nroles:\n  include: [lead, checker]\n")
    _write(fdir / "roles" / "lead.yaml", "schema: role.blast/v1\nname: lead\nkind: director\n"
                                         "profile: planner\nprompt:\n  path: prompts/lead.md\n")
    _write(fdir / "roles" / "checker.yaml", "schema: role.blast/v1\nname: checker\nkind: worker\n"
                                            "profile: workspace-write\n"
                                            "models: [sonnet]\ndefault_model: sonnet\n"
                                            "prompt:\n  path: prompts/checker.md\nform:\n  version: 1\n  fields:\n"
                                            "    - name: checks\n      type: text\n"
                                            f"      fill_from: {fill_from}\n"
                                            "    - name: checks_stats\n      type: text\n      summary_of: checks\n")
    _write(fdir / "roles" / "prompts" / "lead.md", "lead")
    _write(fdir / "roles" / "prompts" / "checker.md", "check")


def test_a_custom_role_yaml_declares_fill_from_and_a_bad_value_names_it(tmp_path):
    clear_cache()
    _checks_fleet(tmp_path, "tests.json")
    fields = {f.name: f for f in load_fleet("gen", tmp_path).templates()["checker"].fields}
    assert fields["checks"].fill_from == "tests.json"

    clear_cache()
    _checks_fleet(tmp_path, "../escape.json")
    with pytest.raises(FleetError, match="fill_from"):
        load_fleet("gen", tmp_path)


def test_an_old_role_yaml_without_fill_from_still_loads(tmp_path):
    clear_cache()
    _checks_fleet(tmp_path, "tests.json")
    text = (tmp_path / "fleets" / "gen" / "roles" / "checker.yaml").read_text(encoding="utf-8")
    (tmp_path / "fleets" / "gen" / "roles" / "checker.yaml").write_text(
        text.replace("      fill_from: tests.json\n", ""), encoding="utf-8")
    clear_cache()
    fields = {f.name: f for f in load_fleet("gen", tmp_path).templates()["checker"].fields}
    assert fields["checks"].fill_from is None and fields["checks_stats"].summary_of == "checks"


# -- 3. The backfill follows the declaration, not the name ---------------------------------------------

@pytest.fixture
def gen_env(tmp_path, capsys, monkeypatch):
    for n in ("BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setattr("blast.cli.views._server_problem", lambda: None)
    clear_cache()
    _checks_fleet(tmp_path, "tests.json")
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    (root / "a.txt").write_text("1\n")
    init_project(tmp_path, "gp", roots=[str(root)], fleet="gen")
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="gp")

    def cli(*argv, item=None):
        if item:
            monkeypatch.setenv("BLAST_ITEM", item)
        else:
            monkeypatch.delenv("BLAST_ITEM", raising=False)
        code = main(list(argv), engine=eng)
        o = capsys.readouterr()
        return code, o.out, o.err

    code, _, err = cli("bb", "declare", "T", "--goal", "g", "--no-worktree", "--json")
    assert code == 0, err
    code, _, err = cli("bb", "add", "t1", "Check", "--role", "checker")
    assert code == 0, err
    key = next(iter(items_of(eng.get_blackboard_state()["tasks"]["t1"]["entries"])))
    real = testrun.run_tests
    monkeypatch.setattr(testrun, "run_tests",
                        lambda cmd, cwd, **kw: {**real("true", cwd), "passed": 3, "failed": 0, "skipped": 1,
                                                "failures": []})
    return cli, root, eng, key


def _report_form(eng):
    rep = [e for e in eng.get_blackboard_state()["tasks"]["t1"]["entries"] if e["action"] == "REPORT"]
    return rep[-1].get("form") or {}


def test_a_declared_field_is_backfilled_from_the_tests_ref_whatever_its_name(gen_env):
    cli, root, eng, key = gen_env
    assert cli("bb", "test", "run", "--cmd", "pytest -q", item=key)[0] == 0
    code, _, err = cli("bb", "report", "--summary", "Done.", item=key)
    assert code in (0, None), err
    form = _report_form(eng)
    assert form["checks_stats"] == "3 passed, 0 failed, 1 skipped, exit 0"
    assert form["checks"].startswith("pytest -q: 3 passed")
    assert f"refs/t1/{key.replace('/', '_')}.tests.json" in form["checks"]


def test_an_undeclared_field_is_not_backfilled(gen_env, tmp_path):
    cli, root, eng, key = gen_env
    assert cli("bb", "test", "run", "--cmd", "pytest -q", item=key)[0] == 0
    clear_cache()
    _checks_fleet(tmp_path, "tests.json")
    text = (tmp_path / "fleets" / "gen" / "roles" / "checker.yaml").read_text(encoding="utf-8")
    (tmp_path / "fleets" / "gen" / "roles" / "checker.yaml").write_text(
        text.replace("      fill_from: tests.json\n", ""), encoding="utf-8")
    clear_cache()
    code, _, err = cli("bb", "report", "--summary", "Done.", item=key)
    assert code in (0, None), err
    assert "checks" not in _report_form(eng) and "checks_stats" not in _report_form(eng)


def test_a_declared_field_stays_empty_when_the_tree_moved_on(gen_env):
    cli, root, eng, key = gen_env
    assert cli("bb", "test", "run", "--cmd", "pytest -q", item=key)[0] == 0
    (root / "a.txt").write_text("changed\n")
    code, _, err = cli("bb", "report", "--summary", "Done.", item=key)
    assert code in (0, None), err
    assert "checks" not in _report_form(eng)


# -- 4. The citation line and the preview match a tests ref in any field -------------------------------

def test_a_legacy_tests_record_keeps_its_line_and_stats():
    form = {"tests": "pytest -q: 3 passed\ntests: refs/t1/impl.tests.json", "test_stats": "3 passed, 0 failed"}
    assert _tests_line(form) == "tests: refs/t1/impl.tests.json (3 passed, 0 failed)"
    assert _tests_line({"tests": "8 passed by hand", "test_stats": "8 passed"}) is None


def test_a_citation_in_any_field_is_a_tests_line():
    line = _tests_line({"checks": "pytest -q: 3 passed\nchecks: refs/t1/impl.tests.json"})
    assert line is not None and "refs/t1/impl.tests.json" in line


def test_the_preview_keeps_a_cut_citation_from_any_field():
    cite = "refs/t1/impl.tests.json"
    text = "y" * 300 + "\nchecks: " + cite
    preview = preview_of(text)
    assert preview.splitlines()[-1].endswith(cite) and "y" * 150 in preview


# -- 5. One definition, no field-name checks in the three modules --------------------------------------

_LITERAL = re.compile(r"""["'](tests|test_stats)["']""")


@pytest.mark.parametrize("module", [
    "blast/cli/__init__.py",
    "blast/agents/prompts/format.py",
    "blast/agents/prompts/assemble.py",
    "blast/agents/prompts/turns.py",
    "blast/core/forms.py",
])
def test_no_field_name_checks_for_tests_outside_legacy(module):
    offenders = []
    for n, line in enumerate((REPO / module).read_text(encoding="utf-8").splitlines(), 1):
        code = line.strip()
        if code.startswith("#") or "legacy" in line.lower():
            continue
        if _LITERAL.search(code):
            offenders.append(f"{module}:{n}: {code}")
    assert not offenders, "\n".join(offenders)
