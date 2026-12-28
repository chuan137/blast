"""Shared setup for the memory-index injection tests (plain module, imported by the test files that check
the index in a prompt: test_prompting.py, test_roles.py, test_comment_turn.py, test_codex_runtime.py,
test_buddy_runtime.py, test_config.py).

One audited memory whose index line is ``INDEX_LINE``. The switch is the setting ``ltm.index_inject``
(settings.json: {"ltm": {"index_inject": true}}), which defaults to off.
"""
from pathlib import Path

from blast.setup import config

INDEX_LINE = "- Redis listens on 6380 in this repo"
MEMORY_ID = "e_index_redis"


def add_index_memory(eng, project_id):
    """One audited official memory of ``project_id``, shown in the index as INDEX_LINE."""
    eng.push_memory("Redis runs on port 6380 in this repo.", "constraint", author="curator", project_id=project_id,
                    memory_id=MEMORY_ID,
                    payload={"origin": "curator", "via": "audit", "index_line": INDEX_LINE})


def set_index_inject(home: Path, on: bool) -> None:
    """Write the switch into the home's settings file (the operator's own file)."""
    cfg = config.read_config(home)
    cfg.setdefault("ltm", {})["index_inject"] = bool(on)
    config.write_config(home, cfg)
