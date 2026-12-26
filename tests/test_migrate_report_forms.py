"""scripts/migrate_report_forms.py: the fleet snapshots of open tasks move to the one-document form."""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from blast.setup.fleet import fleet_from_snapshot, load_fleet, make_fleet_snapshot, make_fleet_snapshot_data_digest
from fakes import FakeEmbedder, TEST_PROJECT, bound_engine

_spec = importlib.util.spec_from_file_location(
    "migrate_report_forms", Path(__file__).resolve().parent.parent / "scripts" / "migrate_report_forms.py")
migrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrate)

UNION = [{"text": {"len_lt": 200}}, {"file": {"exists_in": "refs"}}]
SAME = "an explorer prompt of the same generation"
OLD = "an older implementer prompt"
CUSTOM = "my own reviewer prompt"


@pytest.fixture(autouse=True)
def known_prompts(monkeypatch):
    sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
    monkeypatch.setitem(migrate.SAME_GENERATION, "explorer", sha(SAME))
    monkeypatch.setitem(migrate.OLDER, "implementer", {sha(OLD)})
    monkeypatch.setitem(migrate.OLDER, "planner", {sha(OLD)})


def _old_snapshot():
    """A snapshot as before the change: union findings, no notes, one prompt of each kind."""
    snap = make_fleet_snapshot(load_fleet("coding"))
    roles = snap["fleet"]["roles"]
    for role in migrate.ROLES:
        roles[role]["form_fields"] = [f for f in roles[role]["form_fields"] if f["name"] != "notes"]
    # Older implementers grouped both delegated fields after the worker outputs.
    fields = roles["implementer"]["form_fields"]
    fields.append({"name": "tdd", "fill": "input", "type": "role", "phase": "before", "options": ["tester"]})
    fields.append({"name": "review", "type": "role", "options": ["reviewer"], "default": "reviewer",
                   "value": "reviewer", "when": "has_diff", "max_rounds": 2})
    fields.sort(key=lambda field: field["type"] == "role")
    for role in ("explorer", "reviewer"):
        next(f for f in roles[role]["form_fields"] if f["name"] == "findings")["type"] = UNION
    for role, prompt in (("explorer", SAME), ("implementer", OLD), ("reviewer", CUSTOM), ("planner", OLD)):
        roles[role]["prompt"] = prompt
        roles[role]["prompt_hash"] = hashlib.sha256(prompt.encode()).hexdigest()
    snap["digest"] = make_fleet_snapshot_data_digest(snap["fleet"])
    return snap


@pytest.fixture
def home(tmp_path):
    """A temporary home with an open task t1 and a closed task t2, both pinned to an old snapshot."""
    e = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    for title in ("open", "closed"):
        e.declare_task(None, title=title)
    e.resolve_task("t2", "RESOLVED", "done", author="human")
    for tid in ("t1", "t2"):
        (e.task_dir(tid) / "fleet.json").write_text(json.dumps(_old_snapshot()), encoding="utf-8")
    return tmp_path, e


def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_the_shipped_hashes_differ_from_the_current_prompts():
    current = load_fleet("coding")
    spec = importlib.util.spec_from_file_location("fresh_migrate", migrate.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    for role in fresh.ROLES:
        digest = current.roles[role].prompt_hash
        assert digest != fresh.SAME_GENERATION[role] and digest not in fresh.OLDER[role]
        assert fresh.OLDER[role] and fresh.SAME_GENERATION[role] not in fresh.OLDER[role]


def test_dry_run_writes_nothing(home, capsys):
    root, _ = home
    before = _tree(root)
    migrate.main(["--home", str(root)])
    out = capsys.readouterr()
    assert f"{TEST_PROJECT}/t1:" in out.out and "1 snapshot(s) to migrate" in out.out
    assert "reviewer: custom prompt" in out.err
    assert _tree(root) == before


def test_apply_migrates_open_tasks_only_and_the_result_loads(home):
    root, e = home
    path, closed = e.task_dir("t1") / "fleet.json", e.task_dir("t2") / "fleet.json"
    old, old_closed = path.read_text(), closed.read_text()
    assert list(migrate.migrate_home(root, True)) == [f"{TEST_PROJECT}/t1"]
    assert closed.read_text() == old_closed and not list(e.task_dir("t2").glob("*.bak-*"))
    assert [p.read_text() for p in e.task_dir("t1").glob("fleet.json.bak-forms-*")] == [old]

    fleet, _ = e.task_fleet_snapshot("t1")
    current = load_fleet("coding")
    assert not any(f.is_union for r in fleet.roles.values() for f in r.form_fields)
    for role in migrate.ROLES:
        assert "notes" in [f.name for f in fleet.roles[role].form_fields]
    assert [f.name for f in fleet.roles["implementer"].form_fields][-3:] == ["notes", "tdd", "review"]
    assert fleet.roles["explorer"].prompt == current.roles["explorer"].prompt
    implementer = fleet.roles["implementer"].prompt
    assert implementer.startswith(OLD) and "blast bb report --form -" in implementer
    planner = fleet.roles["planner"].prompt
    assert planner.startswith(OLD) and "--field notes=" in planner and "--form -" not in planner
    assert fleet.roles["reviewer"].prompt == CUSTOM


def test_apply_twice_changes_nothing_more(home):
    root, _ = home
    migrate.migrate_home(root, True)
    once = _tree(root)
    assert migrate.migrate_home(root, True) == {}
    assert _tree(root) == once


def test_a_tampered_snapshot_is_refused_not_signed_again(home, capsys):
    root, e = home
    path = e.task_dir("t1") / "fleet.json"
    snap = json.loads(path.read_text())
    snap["fleet"]["description"] = "edited by hand"
    path.write_text(json.dumps(snap))
    before = path.read_text()
    assert migrate.migrate_home(root, True) == {}
    assert "t1: skipped:" in capsys.readouterr().err
    assert path.read_text() == before and not list(e.task_dir("t1").glob("*.bak-*"))
    with pytest.raises(ValueError, match="digest"):
        fleet_from_snapshot(json.loads(before))
