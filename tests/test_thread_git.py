from blast.dashboard import _roll_up_threads


def test_a_thread_root_sums_diffs_whose_files_are_records():
    git = {"files": [{"path": "a.py", "status": "modified"}], "added": 2, "deleted": 1, "diff_ref": "refs/x.diff"}
    items = [{"key": "root", "role": None}, {"key": "step", "role": "implementer", "parent": "root", "git": git}]

    _roll_up_threads(items, [], {})

    assert items[0]["thread_git"] == {"files": ["a.py"], "added": 2, "deleted": 1, "steps": 1}
