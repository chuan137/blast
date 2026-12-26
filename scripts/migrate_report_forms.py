#!/usr/bin/env python3
"""Move the fleet snapshots of open tasks to the one-document report form.

Usage: python scripts/migrate_report_forms.py [--home ~/.blast] [--apply]

Without --apply it only prints what it would change. It looks at tasks that are not closed and have a
``tasks/<task>/fleet.json``:

- union field types become ``text``;
- explorer, implementer, reviewer and planner get the ``notes`` field when they lack it;
- their role prompt, when it is a shipped version: the one shipped just before this change is replaced
  by the current one, an older one only gets a paragraph at its end on the new way to submit. A custom
  prompt is left as it is, with a warning.

A snapshot that does not load (a wrong digest or prompt hash) is skipped, never signed again. With
--apply each snapshot is rewritten under the task's fleet.lock (digest recomputed), after a copy is
saved next to it as fleet.json.bak-forms-<time>. Running it again changes nothing.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from blast.core import BlastEngine  # noqa: E402
from blast.setup.fleet import fleet_from_snapshot, load_fleet, make_fleet_snapshot_data_digest  # noqa: E402
from blast.setup.settings import RUN_CLOSED  # noqa: E402

ROLES = ("explorer", "implementer", "reviewer", "planner")

# SHA-256 of the role prompts shipped before this change (``git log`` of blast/fleets/coding/roles/).
# SAME_GENERATION: the version at 11659a6, which differs from the current one only in how to submit.
SAME_GENERATION = {
    "explorer": "504a2a8d32849eb403b932e6db82f388b4c12a4f16655a0adeef310a0c631805",
    "implementer": "64389fe41dc3e496a8eaa348bc6e7b07a7cdaddd22fa1441e46a879c2bf2b5aa",
    "reviewer": "c6ecbd7f05a73739217cc18b5f37ba620b988f29a1462ee23681d00e1045074c",
    "planner": "f43dfd222d3f16fd0823931c932e0ee940af227c7103617a8c850fc8a6dc86f3",
}
OLDER = {
    "explorer": {
        "1dbad46cefceb432b6f2b190055d073f7cdfb855ba21cf7309cb2233e7507c75",
        "4c41cfa1e437b4a27892c00952992f01b856682d469d94ef89f2fdeb5b2403af",
    },
    "implementer": {
        "5f9b6124c9fa8ecc6f11c4c31300a9b7aab9a1cbdcf8af1e3a811c28fbdbfcbc",
        "17fcd424b77e6c03ab7892bab07e38bc598313390ad77928580ca1948c1df1d0",
        "f42dd5b0873175ad61192a727089af56718de95486e0e4bd3733aa96a83fb22d",
    },
    "reviewer": {
        "81e4cab5a5dd55758d2ba9aefb9f19c3b99717478be5605b65aedc38150305cd",
        "cf1cbc585d4681b7eca0ad32b5b543169a933f13fce0600d0141469beab367c6",
        "9cc67761fa156d2eebe65bb6f88c3af2060d9f7ad8bd0536a43760c5cfd1f9c1",
    },
    "planner": {
        "15ca4bcf6c7653ac2c2b92c13ff167542f5c2d79d16111fe67d6d812a03052ea",
        "404d25bc32625f2400aeb725ef0d98e774eb89ca83e17770e68a0e89049f15fb",
        "ea643eb2218286b93e0892623c84892560c57cd546ebcf3ec0872122a947bcd3",
    },
}

NOTE_HEADING = "## Submission changed"
WORKER_NOTE = f"""{NOTE_HEADING}

This overrides the older instructions above on how to submit. A report is one document on stdin:

```bash
blast bb report --form - <<'EOF'
<summary>
<TITLE>
- <POINT>
</summary>
<FIELD_NAME>
...
</FIELD_NAME>
EOF
```

Write one section per form field, each tag alone on its line. `--attach`, `--field NAME=-` and
`--field NAME=@FILE` are gone: put long content in its field's section, or in `notes`."""
PLANNER_NOTE = f"""{NOTE_HEADING}

This overrides the older instructions above on how to submit. `blast bb report` keeps `--summary` and
`--point`; `--attach`, `--field NAME=-` and `--field NAME=@FILE` are gone: put long content in
`--field notes="<MARKDOWN>"`."""


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def migrate_snapshot(snapshot):
    """``(new snapshot, changes, warnings)``; ``changes`` is empty when there is nothing to do."""
    fleet_from_snapshot(snapshot)  # refuse a broken or tampered one instead of signing it again
    data = json.loads(json.dumps(snapshot["fleet"]))
    current = load_fleet("coding")
    changes, warnings = [], []
    for role, spec in data["roles"].items():
        for f in spec["form_fields"]:
            if isinstance(f.get("type"), list):
                f["type"] = "text"
                changes.append(f"{role}.{f['name']}: text")
        if role not in ROLES:
            continue
        fields = spec["form_fields"]
        if not any(f.get("name") == "notes" for f in fields):
            notes = next(f for f in current.roles[role].form_fields if f.name == "notes").to_dict()
            at = next((i for i, f in enumerate(fields) if f.get("type") == "role"), len(fields))
            fields.insert(at, notes)
            changes.append(f"{role}.notes: added")
        prompt, new = spec["prompt"], current.roles[role].prompt
        digest = _hash(prompt)
        if prompt == new or NOTE_HEADING in prompt:
            continue
        if digest == SAME_GENERATION[role]:
            spec["prompt"] = new
            changes.append(f"{role}: prompt replaced")
        elif digest in OLDER[role]:
            spec["prompt"] = f"{prompt}\n\n{PLANNER_NOTE if role == 'planner' else WORKER_NOTE}"
            changes.append(f"{role}: prompt note appended")
        else:
            warnings.append(f"{role}: custom prompt left as it is; check how it says to submit")
            continue
        spec["prompt_hash"] = _hash(spec["prompt"])
    if not changes:
        return snapshot, changes, warnings
    new_snapshot = {**snapshot, "digest": make_fleet_snapshot_data_digest(data), "fleet": data}
    fleet_from_snapshot(new_snapshot)
    return new_snapshot, changes, warnings


@contextlib.contextmanager
def _fleet_lock(task_dir):
    with open(task_dir / "fleet.lock", "a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def migrate_task(task_dir, apply):
    """``(changes, warnings)`` for the task's snapshot, written only with ``apply``."""
    path = task_dir / "fleet.json"
    with _fleet_lock(task_dir) if apply else contextlib.nullcontext():
        new, changes, warnings = migrate_snapshot(json.loads(path.read_text(encoding="utf-8")))
        if changes and apply:
            shutil.copy2(path, task_dir / f"fleet.json.bak-forms-{time.strftime('%Y%m%d-%H%M%S')}")
            tmp = task_dir / "fleet.json.tmp"
            tmp.write_text(json.dumps(new, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
    return changes, warnings


def migrate_home(home, apply):
    """``{"<project>/<task>": changes}`` over the open tasks of every project under ``home``; warnings
    and skipped snapshots go to stderr."""
    out = {}
    for project in sorted((home / "projects").glob("*")):
        if not any(project.glob("tasks/*/fleet.json")):
            continue
        try:
            engine = BlastEngine(str(home), project=project.name)
            tasks = engine.get_blackboard_state()["tasks"]
        except (OSError, ValueError) as e:
            print(f"{project.name}: skipped: {e}", file=sys.stderr)
            continue
        for tid, task in tasks.items():
            task_dir = engine.task_dir(tid)
            if task["run"] == RUN_CLOSED or not (task_dir / "fleet.json").exists():
                continue
            name = f"{project.name}/{tid}"
            try:
                changes, warnings = migrate_task(task_dir, apply)
            except (OSError, ValueError, KeyError, TypeError) as e:
                print(f"{name}: skipped: {e}", file=sys.stderr)
                continue
            for w in warnings:
                print(f"{name}: warning: {w}", file=sys.stderr)
            if changes:
                out[name] = changes
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--home", default=os.environ.get("BLAST_HOME") or "~/.blast")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = ap.parse_args(argv)
    home = Path(args.home).expanduser().resolve()
    if not (home / "projects").is_dir():
        ap.error(f"no projects under {home}")
    done = migrate_home(home, args.apply)
    for task, changes in done.items():
        print(f"{task}: {', '.join(changes)}")
    print(f"{len(done)} snapshot(s) {'migrated' if args.apply else 'to migrate (dry run; --apply writes)'}")


if __name__ == "__main__":
    main()
