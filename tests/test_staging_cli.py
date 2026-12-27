"""`blast mem staging`: list, filter, show, drop, prune and import of staged candidates (feature).

Interface: see the header of tests/test_staging.py. The commands run through blast.cli.main with a
temporary --home. Exit codes: 0 on success; argparse errors (SystemExit) count as their code.

    mem staging [--status S] [--task T] [--json]        list (bare form lists)
    mem staging list ...                                same, explicit
    mem staging show ID [--json]
    mem staging drop ID... --reason R
    mem staging prune [--older-than 30d] [--apply]
    mem staging import FILE.jsonl --turns FILE.jsonl
"""
import importlib
import json
import time
from pathlib import Path

import pytest

from blast.cli import main
from fakes import bound_engine

PROJECT = "test"
DAY = 86400


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


def store(home):
    return need("blast.memory.staging", "StagingStore")(home, PROJECT)


def staging_file(home):
    return Path(home) / "projects" / PROJECT / "staging" / "candidates.jsonl"


def turn(tid, **kw):
    user = f"Remember: fact {tid} is worth keeping."
    return {"turn_id": tid, "session_id": f"s-{tid}", "project": PROJECT, "agent": "claude", "cwd": "/w",
            "extractor": "textstream", "user": user, "transcript": f"USER: {user}\nASSISTANT: Noted.",
            "tools": {}, "tool_errors": 0, "incomplete": False, "ended": 1000.0, **kw}


def seed(home, tid, summary, task="t9", role="explorer"):
    """One candidate through the real sink; returns its id."""
    from blast.pipeline import Memory
    sink = need("blast.pipeline.stages", "StagingSink")(home)
    out = sink.write(turn(tid, task=task, role=role, item="fix"),
                     [Memory(summary, "observation", ["redis"], [])])
    return out[0]["id"]


def cli(home, capsys, *args):
    """Run `blast --home H --project P mem staging ARGS`; returns (exit code, stdout, stderr)."""
    argv = ["--home", str(home), "--project", PROJECT, "mem", "staging", *args]
    try:
        rc = main(argv)
    except SystemExit as e:  # argparse refusals
        rc = e.code if isinstance(e.code, int) else 1
    io = capsys.readouterr()
    return rc, io.out, io.err


@pytest.fixture
def home(tmp_path):
    bound_engine(tmp_path, None)  # registers project "test"
    return tmp_path


# -- list and filter ---------------------------------------------------------------------------

def test_bare_mem_staging_lists_the_candidates(home, capsys):
    a = seed(home, "x_a", "Alpha keeps the cache warm.")
    b = seed(home, "x_b", "Beta keeps the queue short.")

    rc, out, err = cli(home, capsys)

    assert rc == 0, err
    assert a in out and b in out
    assert "Alpha keeps the cache warm." in out and "Beta keeps the queue short." in out


def test_json_output_lists_each_candidate_with_its_status_and_source(home, capsys):
    a = seed(home, "x_a", "Alpha keeps the cache warm.")

    rc, out, err = cli(home, capsys, "--json")

    assert rc == 0, err
    rows = json.loads(out)
    assert isinstance(rows, list) and [r["id"] for r in rows] == [a]
    assert rows[0]["status"] == "pending"
    assert rows[0]["source"]["turn_id"] == "x_a" and rows[0]["source"]["task"] == "t9"


def test_status_filter_shows_only_candidates_in_that_state(home, capsys):
    a = seed(home, "x_a", "Alpha keeps the cache warm.")
    b = seed(home, "x_b", "Beta keeps the queue short.")
    store(home).decide(a, "promoted", reason="checked in code")

    rc, out, _ = cli(home, capsys, "--status", "pending", "--json")
    assert rc == 0 and [r["id"] for r in json.loads(out)] == [b]

    rc, out, _ = cli(home, capsys, "--status", "promoted", "--json")
    assert rc == 0 and [r["id"] for r in json.loads(out)] == [a]


def test_task_filter_shows_only_candidates_from_that_task(home, capsys):
    t8 = seed(home, "x_8", "Task eight prefers small diffs.", task="t8")
    t9 = seed(home, "x_9", "Task nine prefers small diffs.", task="t9")

    rc, out, _ = cli(home, capsys, "--task", "t8", "--json")

    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [t8] and t9 not in out


# -- show --------------------------------------------------------------------------------------

def test_show_prints_the_source_of_a_candidate(home, capsys):
    cid = seed(home, "x_show", "Keep the retry bound at three.")
    rc, out, err = cli(home, capsys, "show", cid)

    assert rc == 0, err
    for token in (cid, "x_show", "s-x_show", "t9", "explorer"):
        assert token in out, token


# -- drop --------------------------------------------------------------------------------------

def test_drop_without_a_reason_is_refused_and_changes_nothing(home, capsys):
    cid = seed(home, "x_d", "Duplicate of an older note.")
    before = staging_file(home).read_bytes()

    rc, _, _ = cli(home, capsys, "drop", cid)

    assert rc != 0
    assert staging_file(home).read_bytes() == before
    assert store(home).get(cid)["status"] == "pending"


def test_drop_with_a_reason_changes_the_status_and_keeps_the_reason(home, capsys):
    cid = seed(home, "x_d", "Duplicate of an older note.")

    rc, _, err = cli(home, capsys, "drop", cid, "--reason", "duplicate of a promoted memory")

    assert rc == 0, err
    got = store(home).get(cid)
    assert got["status"] == "dropped" and got["reason"] == "duplicate of a promoted memory"


# -- prune -------------------------------------------------------------------------------------

def seed_for_prune(home):
    """Old decided (expired), recent decided (kept), old pending (kept)."""
    now = time.time()
    s = store(home)
    old_done = seed(home, "x_old", "Old and decided, long ago.")
    s.decide(old_done, "dropped", reason="stale", at=now - 100 * DAY)
    recent = seed(home, "x_new", "Decided just now.")
    s.decide(recent, "promoted", reason="ok", at=now)
    old_pending = seed(home, "x_pend", "Old, still waiting.")
    s.add({"id": old_pending, "project": PROJECT, "summary": "Old, still waiting.", "category": "observation",
           "tags": [], "proposed_supersedes": [], "ended": now - 100 * DAY, "created": now - 100 * DAY,
           "gate_reason": None, "source": {"turn_id": "x_pend"}, "excerpt": {"user": "", "transcript": ""}})
    return old_done, recent, old_pending


def test_prune_previews_by_default_and_changes_no_file(home, capsys):
    old_done, _, _ = seed_for_prune(home)
    before = staging_file(home).read_bytes()

    rc, out, err = cli(home, capsys, "prune")

    assert rc == 0, err
    assert old_done in out, "the preview names what --apply would remove"
    assert staging_file(home).read_bytes() == before


def test_prune_apply_removes_only_old_decided_records(home, capsys):
    old_done, recent, old_pending = seed_for_prune(home)

    rc, _, err = cli(home, capsys, "prune", "--apply")

    assert rc == 0, err
    s = store(home)
    assert s.get(old_done) is None, "an old decided record is removed"
    assert s.get(recent) is not None and s.get(recent)["status"] == "promoted", "a recent decision stays"
    assert s.get(old_pending) is not None, "a pending record is never removed by prune"


# -- import ------------------------------------------------------------------------------------

MEM_ROW = {"id": "e_imp_1", "turn_id": "x_imp", "project": PROJECT, "ended": 1000.0, "source": "curator",
           "summary": "Imported memory about ports.", "category": "postmortem", "tags": ["ports"], "supersedes": []}
TURN_ROW = {"turn_id": "x_imp", "session_id": "s-imp", "role": "explorer", "task": "t9", "item": "fix",
            "user": "Remember the ports.", "transcript": "USER: Remember the ports.", "gate_reason": "user rule",
            "memory_ids": ["e_imp_1"]}


def jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_import_fills_the_source_from_the_turns_file(home, capsys, tmp_path):
    mems = jsonl(tmp_path / "memories.jsonl", [MEM_ROW])
    turns = jsonl(tmp_path / "turns.jsonl", [TURN_ROW])

    rc, _, err = cli(home, capsys, "import", str(mems), "--turns", str(turns))

    assert rc == 0, err
    got = store(home).get("e_imp_1")
    assert got["summary"] == "Imported memory about ports." and got["status"] == "pending"
    assert got["source"]["session_id"] == "s-imp"
    assert got["source"]["role"] == "explorer" and got["source"]["task"] == "t9"


def test_importing_the_same_file_twice_adds_nothing(home, capsys, tmp_path):
    mems = jsonl(tmp_path / "memories.jsonl", [MEM_ROW])
    turns = jsonl(tmp_path / "turns.jsonl", [TURN_ROW])
    assert cli(home, capsys, "import", str(mems), "--turns", str(turns))[0] == 0
    before = staging_file(home).read_bytes()

    rc, _, err = cli(home, capsys, "import", str(mems), "--turns", str(turns))

    assert rc == 0, err
    assert staging_file(home).read_bytes() == before
    assert [r["id"] for r in store(home).records()] == ["e_imp_1"]


def test_a_row_whose_turn_is_missing_is_an_error_that_names_it(home, capsys, tmp_path):
    orphan = dict(MEM_ROW, id="e_imp_2", turn_id="x_gone", summary="Orphan memory.")
    mems = jsonl(tmp_path / "memories.jsonl", [MEM_ROW, orphan])
    turns = jsonl(tmp_path / "turns.jsonl", [TURN_ROW])

    rc, out, err = cli(home, capsys, "import", str(mems), "--turns", str(turns))

    assert rc != 0
    assert "x_gone" in out + err, "the error names the turn that is missing"
    assert store(home).records() == [], "a file with a missing turn is refused whole"
