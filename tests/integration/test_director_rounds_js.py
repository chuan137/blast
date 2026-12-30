"""Which rows count as planning rounds in the main stream and the status bar, run with Node.js."""
import os
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"


def test_director_rounds_are_top_level_director_items():
    node = shutil.which("node")
    if not node or not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("needs node and `npm install` in tests/integration/js")
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast_data.static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "director_rounds.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0 and "DIRECTOR ROUNDS OK" in res.stdout, res.stdout + res.stderr
