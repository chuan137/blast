"""The evidence gate of ``blast bb report``: a structured claim that contradicts the cited result is refused,
everything it cannot decide is written with at most a warning."""
import json

import pytest

from blast.agents.gateway import call_gateway, run_gateway
from blast.cli import main
from blast.core.items import Item, RoleTraits
from blast.policy import PermissionSnapshot
from fakes import FakeEmbedder, bound_engine
from policy_helpers import run_policy

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")

IMPLEMENTER = "implementer"  # its form has ``tests`` and ``test_stats``
REVIEWER = "reviewer"
ROLES = {IMPLEMENTER: RoleTraits(writes=True), REVIEWER: RoleTraits()}
RED = "tests: refs/t1/red.tests.json"
GREEN = "tests: refs/t1/tests/0a1b.json"


@pytest.fixture
def eng(tmp_path, monkeypatch):
    for name in ("BLAST_TASK", "BLAST_ITEM", "BLAST_AUTHOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("blast.cli.views._server_problem", lambda: None)
    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    eng.declare_task("t1", title="Gate", auto=True)
    refs = eng.refs_dir("t1")
    (refs / "tests").mkdir(parents=True, exist_ok=True)
    for name, failed, code in (("red.tests.json", 8, 1), ("tests/0a1b.json", 0, 0)):
        (refs / name).write_text(json.dumps(
            {"cmd": "pytest", "exit_code": code, "passed": 12, "failed": failed, "skipped": 3}))
    return eng


def _report(eng, key, fields, *extra, title="Checked.", role=IMPLEMENTER):
    eng.add_items("t1", [Item(key, key, role)], roles=ROLES)
    base = ["--field", "verdict=pass"] if role == REVIEWER else []
    argv = ["bb", "report", "t1", "--item", key, "--summary", title, *base, *extra]
    for name, value in fields.items():
        argv += ["--field", f"{name}={value}"]
    return main(argv, engine=eng)


def _written(eng, key):
    return any(e.get("action") == "REPORT" and e.get("item") == key
               for e in eng.get_blackboard_state("t1")["entries"])


@pytest.mark.parametrize("stats, tests", [
    ("all passed", RED),
    ("全部通过", RED),
    ("12 passed, 0 failed", RED),
    ("12 通过、8 失败、3 跳过, exit 0", RED),
    ("13 passed", GREEN),
    ("all 13 tests passed", GREEN),
])
def test_a_structured_claim_that_contradicts_the_cited_result_is_refused(eng, capsys, stats, tests):
    eng.add_items("t1", [Item("work", "work", IMPLEMENTER)], roles=ROLES)
    before = eng.board_file("t1").read_text()
    code = main(["bb", "report", "t1", "--item", "work", "--summary", "Done.",
                 "--field", f"tests={tests}", "--field", f"test_stats={stats}"], engine=eng)
    assert code == 3 and "contradicts the cited test result" in capsys.readouterr().err
    assert eng.board_file("t1").read_text() == before


def test_a_ref_given_with_ref_is_checked_too(eng, capsys):
    code = _report(eng, "work", {"tests": "ran pytest", "test_stats": "all passed"}, "--ref", "refs/t1/red.tests.json")
    assert code == 3 and not _written(eng, "work")


@pytest.mark.parametrize("stats, tests, warning", [
    ("12 passed, 8 failed, 3 skipped, exit 1", RED, None),
    ("all passed", GREEN, None),
    ("not run: no code changed", RED, None),
    # free text is never refused
    ("定向 5 passed, 0 failed", RED, None),
    ("全量跑完，全部通过", RED, "a cited test result has failures"),
    # several results: none of them is the one the claim describes
    ("all passed", f"{GREEN} baseline: refs/t1/red.tests.json", "not checked against 2 results"),
    ("all passed", "tests: refs/t1/gone.tests.json", "cannot read the test result"),
    ("12 passed", "ran pytest", "cites no tests ref"),
])
def test_what_cannot_be_decided_is_written_with_at_most_a_warning(eng, capsys, stats, tests, warning):
    assert _report(eng, "work", {"tests": tests, "test_stats": stats}) == 0
    err = capsys.readouterr().err
    assert _written(eng, "work")
    assert (warning in err) if warning else ("warning:" not in err), err


@pytest.mark.parametrize("field", ["passed", "failed", "skipped"])
def test_a_malformed_result_is_warned_and_written(eng, capsys, field):
    result = {"cmd": "pytest", "exit_code": 0, "passed": 12, "failed": 0, "skipped": 3, field: "0"}
    (eng.refs_dir("t1") / "red.tests.json").write_text(json.dumps(result))
    assert _report(eng, "work", {"tests": RED, "test_stats": "all 12 tests passed"}) == 0
    assert "missing or malformed" in capsys.readouterr().err and _written(eng, "work")


def test_a_claim_in_the_summary_without_a_tests_ref_is_warned(eng, capsys):
    assert _report(eng, "work", {}, title="Fixed, 40 tests passed.", role=REVIEWER) == 0
    assert "cites no tests ref" in capsys.readouterr().err and _written(eng, "work")


def test_the_gateway_applies_the_same_gate(eng):
    eng.add_items("t1", [Item("work", "work", IMPLEMENTER)], roles=ROLES)
    policy = run_policy(eng.fleet().roles[IMPLEMENTER]).snapshot()
    sid = eng.start_run("t1", IMPLEMENTER, lambda t, ts: {"pid": 999999, "session_id": "s", "sandbox_policy": policy},
                        timeout=60, item="work", author="a")["id"]
    with run_gateway(eng, "t1", sid) as env:
        request = dict(project=eng.project_id, task="t1", item="work", run=sid, op="report", summary="Done.")
        with pytest.raises(ValueError, match="contradicts the cited test result"):
            call_gateway(env, {**request, "form": {"tests": RED, "test_stats": "all passed"}})
        assert not _written(eng, "work")
        got = call_gateway(env, {**request, "form": {"tests": "ran pytest", "test_stats": "all passed"}})
    assert "cites no tests ref" in got["warnings"][0] and _written(eng, "work")
