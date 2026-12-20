"""The runner's tree snapshot, the active-run write lock and ``yields_to``
(docs/design/form-role-fields.md §3.2 locks 2-3, §3.4.3; §6 case 5)."""
import subprocess
import sys

import pytest

from blast.agents import EXPLORER, IMPLEMENTER, TESTER, gitsnap
from blast.agents import runner as agent_runner
from blast.agents.runner import RunAssignment
from blast.cli import main
from blast.core.fleet import (
    builtin_coding_fleet, fleet_from_snapshot, make_fleet_snapshot, make_fleet_snapshot_data_digest,
)
from blast.core.items import Item, ItemRejected, RoleTraits, item_state
from blast.core.projects import add_root
from blast.core.runs import item_base_tree
from blast.harness.scheduler import Scheduler
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine
from test_runs import _spec

pytestmark = pytest.mark.real_run_lock
ROLES = {EXPLORER: RoleTraits(), IMPLEMENTER: RoleTraits(writes=True)}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    e.declare_task(None, title="Lock", auto=True)
    e.add_items("t1", [Item(k, k, EXPLORER) for k in ("a", "b")], roles=ROLES, author="human")
    return e


@pytest.fixture
def project_root(engine, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    return root


def start(e, key):
    return e.start_run("t1", EXPLORER, lambda *_: {"session_id": f"s-{key}"}, timeout=60, item=key)


def cli(engine, monkeypatch, env, *argv):
    for name in ("BLAST_TASK", "BLAST_ITEM", "BLAST_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BLAST_TASK", "t1")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return main(list(argv), engine=engine)


def writes(key):
    return [("bb", "report", "t1", "--item", key, "--summary", "forged", "--field", "findings=x"),
            ("bb", "report", "t1", "--item", key, "--blocked", "forged"),
            ("bb", "yield", "t1", "--item", key, "--items", '[{"key": "k", "title": "k", "role": "explorer"}]'),
            ("bb", "ask", "--item", key, "forged?")]


def test_an_agent_run_writes_only_its_own_item(engine, monkeypatch, capsys):
    run = start(engine, "a")
    start(engine, "b")  # b is running too: its run id is still not a's
    n = len(engine.get_blackboard_state("t1")["entries"])
    envs = [{"BLAST_ITEM": "a", "BLAST_RUN_ID": run["id"]},
            {"BLAST_ITEM": "b", "BLAST_RUN_ID": run["id"]},  # $BLAST_ITEM rewritten
            {"BLAST_ITEM": "a"}, {"BLAST_RUN_ID": "t1#999"}]
    for env in envs:
        for argv in writes("b"):
            assert cli(engine, monkeypatch, env, *argv) == 3, (env, argv)
            assert "active run" in capsys.readouterr().err
    assert len(engine.get_blackboard_state("t1")["entries"]) == n
    assert cli(engine, monkeypatch, envs[0], "bb", "report", "t1", "--item", "a", "--summary", "A done.",
               "--field", "findings=x") == 0, capsys.readouterr().err


def test_a_finished_run_or_an_item_without_a_run_cannot_be_written(engine, monkeypatch, capsys):
    run = start(engine, "a")
    engine.finish_run("t1", run["id"], "ok")
    for env, key in (({"BLAST_ITEM": "a", "BLAST_RUN_ID": run["id"]}, "a"), ({"BLAST_ITEM": "b"}, "b")):
        assert cli(engine, monkeypatch, env, *writes(key)[0]) == 3
        assert "active run" in capsys.readouterr().err


def test_a_person_needs_no_run(engine, monkeypatch, capsys):
    assert cli(engine, monkeypatch, {}, *writes("b")[0]) == 0, capsys.readouterr().err
    assert item_state(engine.get_blackboard_state("t1"), "b") == "done"


AGENT = """
import os, pathlib
pathlib.Path('seen.txt').write_text(os.environ.get('BLAST_RUN_ID', ''))
print('{}')
"""


def test_a_run_records_base_tree_and_tells_the_process_its_id(engine, tmp_path, project_root, monkeypatch):
    monkeypatch.setenv("BLAST_RUN_ID", "inherited")
    for args in (("init", "-q"), ("commit", "-qm", "init", "--allow-empty")):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=project_root, check=True)
    before = gitsnap.tree(str(project_root))
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(
        task="t1", cwd=str(project_root), work={"kind": "x"}, item="a"), _spec(AGENT))
    assert out["outcome"] == "ok"
    entries = engine.get_blackboard_state("t1")["entries"]
    started = next(e for e in entries if e["action"] == "AGENT_STARTED")
    assert started["base_tree"] == before and started["id"] == out["started"]
    assert (project_root / "seen.txt").read_text() == started["id"]
    assert item_base_tree(entries, "a") == before


def test_item_base_tree_is_the_first_turns_over_later_ones():
    def run(i, tree, git=None):
        recs = [{"action": "AGENT_STARTED", "id": f"r{i}", "item": "a", "base_tree": tree}]
        if git:
            recs.append({"action": "AGENT_FINISHED", "started": f"r{i}", "data": {"git": git}})
        return recs
    first = run(1, "T0", {"base_tree": "T0", "tree": "T1", "turn_files": 1})
    assert item_base_tree(first + run(2, "T5"), "a") == "T0"
    assert item_base_tree(run(1, "T3"), "a") == "T3"
    assert item_base_tree(run(1, None), "a") is None


# -- yields_to ----------------------------------------------------------------------------


def test_no_writer_role_yields_to_another_writer(engine):
    """Narrowed rule: a role with writes=True may not name another writes=True role in its
    yields_to.  Writers share a git worktree; yielding to another writer leaves a dirty tree.
    Non-writers (explorer, reviewer, chair, discussant) may yield each other freely.

    Part 1 — config invariant: load the actual coding fleet and assert no writer's yields_to
    lists another writer.  This passes on the reverted (original) config and fails if someone
    re-adds a writer-to-writer yield in a role.yaml.

    Part 2 — mechanism proof: show that the yields_to guard actually rejects an
    implementer→tester yield at runtime (implementer.yields_to does not contain tester), so
    the invariant is enforced by the board, not just by convention."""
    fleet = builtin_coding_fleet()
    traits = fleet.role_traits()
    # Part 1: config check
    writers = {name for name, t in traits.items() if t.writes}
    violations = {}
    for name, t in traits.items():
        if not t.writes or t.yields_to is None:
            continue
        bad = [y for y in t.yields_to if y in writers]
        if bad:
            violations[name] = bad
    assert violations == {}, (
        f"Writer role(s) have another writer in yields_to (violates writer→writer rule): {violations}"
    )
    # Part 2: mechanism proof — add an implementer item and show that yielding a tester
    # child (tester is a writer not in implementer's yields_to) raises ItemRejected.
    # This proves the guard fires at runtime, not just statically.
    roles_with_tester = dict(traits)
    roles_with_tester[TESTER] = RoleTraits(writes=True)
    engine.add_items("t1", [Item("impl", "Implement X", IMPLEMENTER)],
                     roles=roles_with_tester, author="human")
    with pytest.raises(ItemRejected, match="yields_to"):
        engine.yield_items("t1", "impl",
                           [{"key": "impl/t", "title": "run tests", "role": TESTER}],
                           roles=roles_with_tester)


def test_fleet_yields_to_defaults_and_overrides(tmp_path):
    fleet = builtin_coding_fleet()
    traits = fleet.role_traits()
    assert traits["chair"].yields_to == ("discussant", "human")
    assert traits["implementer"].yields_to == ("explorer", "planner", "human")
    assert traits["explorer"].yields_to == ("explorer", "human")
    assert traits["planner"].yields_to == ("planner", "human")
    bound = bound_engine(str(tmp_path))
    assert Scheduler(tmp_path).roles(TEST_PROJECT)["chair"].yields_to == ("discussant", "human")
    assert bound.fleet().role_traits()["chair"].yields_to == ("discussant", "human")


def test_yield_is_limited_to_yields_to(engine):
    roles = builtin_coding_fleet().role_traits()

    def kid(role):
        return [{"key": f"k-{role}", "title": "k", "role": role}]
    with pytest.raises(ItemRejected, match="yields_to"):
        engine.yield_items("t1", "a", kid("implementer"), roles=roles)
    assert engine.yield_items("t1", "a", kid("explorer"), roles=roles) == ["k-explorer"]
    assert engine.yield_items("t1", "b", kid("human"), roles=roles) == ["k-human"]


def test_a_snapshot_without_yields_to_still_loads_and_limits_nothing():
    fleet = builtin_coding_fleet()
    snapshot = make_fleet_snapshot(fleet)
    restored, _ = fleet_from_snapshot(snapshot)
    assert restored.roles["chair"].yields_to == ("discussant", "human")
    for role in snapshot["fleet"]["roles"].values():
        del role["yields_to"]
    snapshot["digest"] = make_fleet_snapshot_data_digest(snapshot["fleet"])
    old, digest = fleet_from_snapshot(snapshot)
    assert digest == snapshot["digest"]
    assert all(t.yields_to is None for t in old.role_traits().values())
    assert make_fleet_snapshot(old)["digest"] == digest
