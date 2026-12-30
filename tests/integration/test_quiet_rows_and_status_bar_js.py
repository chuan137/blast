"""红灯测试：隐藏瞬态规划轮次 (quietRows) + 底部状态条 (#live-activity-strip)."""
import json
import os
import sys
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"
sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture
def node():
    exe = shutil.which("node")
    if not exe:
        pytest.skip("node is not installed")
    if not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("needs `npm install` in tests/integration/js")
    return exe


def test_quiet_rows_and_status_bar(node):
    """Test quietRows() and renderStickyStatusBar() behavior."""
    env = {
        "PATH": os.environ["PATH"],
        "STATIC": str(resources.files("blast_data.static")),
        "TZ": "UTC",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8"
    }
    res = subprocess.run(
        [node, "--import", "./register.mjs", "quiet_rows_and_status_bar.mjs"],
        cwd=JS,
        env=env,
        capture_output=True,
        text=True,
        timeout=120
    )
    # Collect all check failures but report the full output
    output = res.stdout + res.stderr

    # At least checks 2 and 9 must fail (they test currently missing behavior)
    # Check for the red indicators
    assert "QUIET ROWS RED" in output or "STATUS BAR RED" in output, f"Expected red tests, got:\n{output}"
    assert res.returncode != 0, f"Test should fail (missing behavior), but succeeded:\n{output}"
