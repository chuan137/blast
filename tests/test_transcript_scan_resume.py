"""A run that resumes a Codex thread while a scan is under way: its turn is in the rollout the scan reads,
and the run is not in the board snapshot the scan already took."""
from __future__ import annotations

import time

import pytest

from blast.extract import scan
from test_transcript_scan import home, published, skips, transcripts  # noqa: F401  (fixtures and helper)
from test_transcript_scan_codex import (Rollout, codex_home, codex_run, rollout_path, scan_codex,
                                        write_rollout)


@pytest.mark.parametrize("grace", [0, 60])  # the earlier run is long over / only just ended
def test_a_turn_of_a_run_started_during_the_scan_waits_for_the_next_one(home, transcripts, monkeypatch, grace):
    monkeypatch.setattr(scan, "RUN_GRACE", grace)
    cwd = str(home.parent / "w1")
    _, _, first = codex_run(home, "p1", "t1", "explorer", "board-a", item="a")
    # begun while run a ran, so that it is a's whatever the grace; the margin covers the record's rounded time
    began = first["timestamp"] + 0.0001
    rollout = Rollout("th-r", cwd, began).turn("tu-a", "first ask", "First reply.", start=began, length=0.001)
    time.sleep(0.02)
    path = rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-r")
    write_rollout(path, rollout.lines(), mtime=time.time() - 3600)
    board_runs = scan._Scan._board_runs

    def then_resume(self):
        runs = board_runs(self)
        monkeypatch.setattr(scan._Scan, "_board_runs", board_runs)
        codex_run(home, "p1", "t1", "explorer", "board-b", item="b", declare=False, finish=False)
        # two turns, so that the first is already closed by the second when the scan reads them
        rollout.turn("tu-1", "resumed ask", "Resumed reply.", start=time.time(), length=0.001)
        rollout.turn("tu-2", "next ask", "Next reply.", start=time.time() + 0.01, length=0.001)
        write_rollout(path, rollout.lines())
        return runs

    monkeypatch.setattr(scan._Scan, "_board_runs", then_resume)
    scan_codex(home, transcripts, now=time.time())
    assert published(home) == [], "decided from a board snapshot older than the file"

    counts = scan_codex(home, transcripts, now=time.time() + 3 * 60 * 60)

    assert [(t["item"], t["user"]) for t in published(home)] == [("a", "first ask"), ("b", "resumed ask"),
                                                                ("b", "next ask")]
    assert not skips(counts, "p1"), dict(skips(counts, "p1"))
