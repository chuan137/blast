"""`blast mem staging prune`: a candidate pending over 90 days is recorded as dropped, expired (feature)."""
import time

from blast.cli import main
from blast.memory.staging import StagingStore
from fakes import bound_engine

PROJECT = "test"
DAY = 86400


def test_prune_expires_a_candidate_pending_over_90_days_only_with_apply(tmp_path, capsys):
    bound_engine(tmp_path, None)  # registers project "test"
    store = StagingStore(tmp_path, PROJECT)
    now = time.time()
    for cid, age in (("e_old", 91), ("e_young", 89)):
        store.add({"id": cid, "project": PROJECT, "summary": f"Waiting {age} days.", "created": now - age * DAY})
    before = store.path.read_bytes()

    def prune(*args):
        assert main(["--home", str(tmp_path), "--project", PROJECT, "mem", "staging", "prune", *args]) == 0
        return capsys.readouterr().out

    out = prune()
    assert "e_old" in out and "e_young" not in out
    assert store.path.read_bytes() == before

    prune("--apply")
    old = store.get("e_old")
    assert (old["status"], old["reason"]) == ("dropped", "expired")
    assert store.get("e_young")["status"] == "pending"
