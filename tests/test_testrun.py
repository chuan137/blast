"""blast bb test run: structured result, cache by git tree, only workspace-write roles may run it."""
import json
import subprocess

import pytest

from blast.agents import testrun
from blast.cli import main
from blast.core.items import items_of
from blast.core.projects import init_project
from fakes import FakeEmbedder, bound_engine

PYTEST_OUT = """\
x.py:3: AssertionError
FAILED tests/test_a.py::test_one - assert 1 == 2
=== 1 failed, 4 passed, 2 skipped in 0.12s ===
"""


def test_parse_pytest_counts_and_failures():
    r = testrun.parse_pytest(PYTEST_OUT)
    assert (r["passed"], r["failed"], r["skipped"]) == (4, 1, 2)
    assert r["failures"] == [{"file": "tests/test_a.py", "line": None, "name": "test_one"}]


def test_unparsed_output_keeps_exit_code_and_tail(tmp_path):
    r = testrun.run_tests("echo hello; exit 3", str(tmp_path))
    assert r["exit_code"] == 3 and r["passed"] is None and "hello" in r["output_tail"]


@pytest.fixture
def env(tmp_path, capsys, monkeypatch):
    for n in ("BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setattr("blast.cli.views._server_problem", lambda: None)
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    (root / "a.txt").write_text("1\n")
    init_project(tmp_path, "tp", roots=[str(root)])
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="tp")

    def cli(*argv, item=None):
        if item:
            monkeypatch.setenv("BLAST_ITEM", item)
        else:
            monkeypatch.delenv("BLAST_ITEM", raising=False)
        code = main(list(argv), engine=eng)
        o = capsys.readouterr()
        return code, o.out, o.err

    code, out, err = cli("bb", "declare", "T", "--goal", "g", "--no-worktree", "--json")
    assert code == 0, err
    code, _, err = cli("bb", "add", "t1", "Impl", "--role", "implementer")
    assert code == 0, err
    key = next(iter(items_of(eng.get_blackboard_state()["tasks"]["t1"]["entries"])))
    return cli, root, eng, key


def _items(cli):
    code, out, _ = cli("bb", "show", "--json")
    return out


def test_second_call_reuses_result_and_new_tree_reruns(env, monkeypatch):
    cli, root, eng, key = env
    calls = []
    real = testrun.run_tests

    def fake(cmd, cwd, **kw):
        calls.append(cmd)
        return {**real("true", cwd), "passed": 2, "failed": 0, "skipped": 0, "failures": []}

    monkeypatch.setattr(testrun, "run_tests", fake)
    code, out, err = cli("bb", "test", "run", "--cmd", "pytest -q", item=key)
    assert code == 0, err
    assert "ran" in out and "2 passed" in out and len(calls) == 1
    ref = json.loads(eng.resolve_ref_path("refs/t1/%s.tests.json" % key.replace("/", "_") + "").read_text())
    assert ref["tree"] and ref["cmd"] == "pytest -q"
    code, out, _ = cli("bb", "test", "run", "--cmd", "pytest -q", item=key)
    assert code == 0 and "cached" in out and len(calls) == 1
    cli("bb", "test", "run", "--cmd", "pytest -q", "--force", item=key)
    assert len(calls) == 2
    (root / "a.txt").write_text("2\n")
    cli("bb", "test", "run", "--cmd", "pytest -q", item=key)
    assert len(calls) == 3


def test_failing_tests_exit_nonzero_and_no_command_errors(env):
    cli, root, eng, key = env
    code, _, err = cli("bb", "test", "run", item=key)
    assert code != 0 and "no test command" in err
    code, _, _ = cli("bb", "test", "run", "--cmd", "exit 1", item=key)
    assert code == 1


def test_project_test_cmd_is_used(env):
    cli, root, eng, key = env
    code, _, err = cli("set", "--test-cmd", "echo ok")
    assert code == 0, err
    code, out, err = cli("bb", "test", "run", item=key)
    assert code == 0, err


@pytest.mark.parametrize("role", ["reviewer", "explorer"])
def test_read_only_roles_cannot_run_tests(env, monkeypatch, role):
    cli, root, eng, key = env
    ran = []
    monkeypatch.setattr(testrun, "run_tests", lambda *a, **k: ran.append(1) or {"exit_code": 0})
    code, _, err = cli("bb", "add", "t1", "Look", "--role", role)
    assert code == 0, err
    code, _, err = cli("bb", "test", "run", "--cmd", "true", item=next(k for k in items_of(eng.get_blackboard_state()["tasks"]["t1"]["entries"]) if k != key))
    assert code != 0 and "only reads the tests ref" in err
    assert not ran


def _stub(monkeypatch):
    real = testrun.run_tests
    monkeypatch.setattr(testrun, "run_tests",
                        lambda cmd, cwd, **kw: {**real("true", cwd), "passed": 3, "failed": 0, "skipped": 1, "failures": []})


def _report_form(eng, key):
    rep = [e for e in eng.get_blackboard_state()["tasks"]["t1"]["entries"] if e["action"] == "REPORT"]
    return rep[-1].get("form") or {}


def test_report_autofills_tests_from_ref_and_explicit_values_win(env, monkeypatch):
    cli, root, eng, key = env
    _stub(monkeypatch)
    assert cli("bb", "test", "run", "--cmd", "pytest -q", item=key)[0] == 0
    code, _, err = cli("bb", "report", "--summary", "Done.", "--field", "approach=reuse", "--field", "approach_reason=fits", item=key)
    assert code in (0, None), err
    form = _report_form(eng, key)
    assert form["test_stats"] == "3 passed, 0 failed, 1 skipped, exit 0"
    assert form["tests"].startswith("pytest -q: 3 passed") and f"tests: refs/t1/{key.replace('/', '_')}.tests.json" in form["tests"]


def test_report_explicit_tests_win_and_stale_tree_is_not_filled(env, monkeypatch):
    cli, root, eng, key = env
    _stub(monkeypatch)
    cli("bb", "test", "run", "--cmd", "pytest -q", item=key)
    cli("bb", "report", "--summary", "Done.", "--field", "tests=by hand", "--field", "approach=reuse", "--field", "approach_reason=fits", item=key)
    form = _report_form(eng, key)
    assert form["tests"] == "by hand" and form["test_stats"].startswith("3 passed")
    cli("bb", "add", "t1", "Impl2", "--role", "implementer")
    key2 = [k for k in items_of(eng.get_blackboard_state()["tasks"]["t1"]["entries"]) if k != key][0]
    cli("bb", "test", "run", "--cmd", "pytest -q", item=key2)
    (root / "a.txt").write_text("changed\n")  # the tree moved on after the run
    cli("bb", "report", "--summary", "Done 2.", "--field", "tests=hand", "--field", "approach=reuse", "--field", "approach_reason=fits", item=key2)
    assert "test_stats" not in _report_form(eng, key2)
