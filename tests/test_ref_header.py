"""Ref summaries agree on disk and in the board, without mutating document bodies."""
import pytest

from blast.agents.ref_index import ref_rows, task_files
from blast.core.forms import file_value
from blast.core.items import Item
from test_cli import _items_task, _last_report, run  # noqa: F401 - CLI fixture


def test_report_index_and_reads_share_header(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    doc = "---\ntitle: 缓存\ndescription: |\n  Cache hit.\n  Read for timing.\n---\n" + "detail " * 60
    code, _, err = run("bb", "report", "--summary", "Done", "--field", f"findings={doc}", item="a")
    assert code == 0, err
    saved = _last_report(engine)["form"]["findings"]
    assert saved["preview"] == "缓存 — Cache hit. Read for timing."
    assert engine.resolve_ref_path(saved["value"]).read_text() == doc
    root = engine.refs_dir("t1")
    rows = ref_rows("t1", root, task_files(root))
    assert next(row for row in rows if row["path"] == saved["value"])["summary"] == saved["preview"]


def test_invalid_report_header_leaves_no_file(run, engine):
    _items_task(engine, Item("a", "Measure the cache", "explorer"))
    doc = "---\ntitle: Missing description\n---\n" + "x" * 301
    code, _, err = run("bb", "report", "--summary", "Done", "--field", f"findings={doc}", item="a")
    assert code and "description" in err
    assert not task_files(engine.refs_dir("t1"))


@pytest.mark.parametrize("fields", ["description: []", "description: ", "description: [", "description: " + "x" * 200])
def test_bad_header_rejected_on_write_but_legacy_files_still_indexed(tmp_path, fields):
    doc = f"---\ntitle: Hello\n{fields}\n---\nbody"
    with pytest.raises(ValueError):
        file_value("a.md", doc)
    (tmp_path / "a.md").write_text(doc)
    assert ref_rows("t1", tmp_path, ["a.md"])[0]["summary"].startswith("--- title: Hello")


def test_git_diff_summary_counts_only_hunks(tmp_path):
    diff = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\ndiff --git a/b b/b\n"
    (tmp_path / "work.diff").write_text(diff)
    assert ref_rows("t1", tmp_path, ["work.diff"])[0]["summary"] == "2 files, +1/-1: a, b"
