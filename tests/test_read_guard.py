"""PreToolUse hook for restricting Read and Grep tool usage based on file size and search scope.

Tests for blast/agents/read_guard.py:
- Read tool restrictions: large files (>64KB) without limit are denied; allow_large is denied
- Grep tool restrictions: unlimited content searches without scope are denied
- Fail-open: non-Read/Grep tools and malformed input are allowed
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


LIMIT = 64 * 1024  # Must align with blast/agents/tools_mcp.py


def run_hook(event_text, cwd=None):
    """Run the read_guard hook subprocess and return (exit_code, stderr).

    Exit code 0 = allow, 2 = deny. The hook is at blast/agents/read_guard.py::main.
    """
    # Import to find the guard path
    from blast.agents import read_guard

    res = subprocess.run(
        [sys.executable, str(Path(read_guard.__file__))],
        input=event_text,
        capture_output=True,
        text=True,
        cwd=cwd or os.getcwd(),
        timeout=10
    )
    return res.returncode, res.stderr


@pytest.fixture
def large_file(tmp_path):
    """Create a file larger than LIMIT."""
    path = tmp_path / "large.txt"
    path.write_text("x" * (LIMIT + 1024))
    return str(path)


@pytest.fixture
def small_file(tmp_path):
    """Create a file smaller than LIMIT."""
    path = tmp_path / "small.txt"
    path.write_text("content")
    return str(path)


# ================================================================ Read tool tests

class TestReadLargeFileWithoutLimit:
    """Case 1: Read large file (>64KB) without limit → deny."""

    def test_read_large_file_no_limit(self, large_file):
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {"file_path": large_file}
        })
        code, stderr = run_hook(event)
        assert code == 2, f"Should deny large read without limit; stderr: {stderr}"

    def test_read_large_file_allow_large_true(self, large_file):
        """Case 4: Read with allow_large: true → deny."""
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {
                "file_path": large_file,
                "allow_large": True
            }
        })
        code, stderr = run_hook(event)
        assert code == 2, f"Should deny read with allow_large=true; stderr: {stderr}"

    def test_read_large_file_offset_no_limit(self, large_file):
        """Case 1b: Read large file with offset but no limit → deny."""
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {
                "file_path": large_file,
                "offset": 0
            }
        })
        code, stderr = run_hook(event)
        assert code == 2, f"Should deny large read with offset but no limit; stderr: {stderr}"


class TestReadLargeFileWithLimit:
    """Case 2: Read large file with limit → allow."""

    def test_read_large_file_with_limit(self, large_file):
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {
                "file_path": large_file,
                "limit": 100
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow large read with limit; stderr: {stderr}"

    def test_read_large_file_offset_and_limit(self, large_file):
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {
                "file_path": large_file,
                "offset": 1000,
                "limit": 500
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow large read with offset and limit; stderr: {stderr}"


class TestReadSmallFile:
    """Case 3: Read small file (<64KB) without limit → allow."""

    def test_read_small_file_no_limit(self, small_file):
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {"file_path": small_file}
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow small read without limit; stderr: {stderr}"

    def test_read_small_file_with_limit(self, small_file):
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {
                "file_path": small_file,
                "limit": 1
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow small read with limit; stderr: {stderr}"

    def test_read_small_file_with_offset(self, small_file):
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": {
                "file_path": small_file,
                "offset": 0
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow small read with offset; stderr: {stderr}"


# ================================================================ Grep tool tests

class TestGrepUnscoped:
    """Case 5: Grep without search scope (output_mode='content' or missing, no path/glob/head_limit) → deny."""

    def test_grep_no_scope_default_output_mode(self):
        """Default output_mode is 'files_with_matches', but pattern-only search is unscoped."""
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                # no path, no glob, no head_limit
            }
        })
        code, stderr = run_hook(event)
        assert code == 2, f"Should deny unscoped grep; stderr: {stderr}"

    def test_grep_content_mode_no_scope(self):
        """Explicitly output_mode='content' without scope → deny."""
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "output_mode": "content",
                # no path, no glob, no head_limit
            }
        })
        code, stderr = run_hook(event)
        assert code == 2, f"Should deny unscoped grep with content mode; stderr: {stderr}"

    def test_grep_no_glob_no_path_no_head_limit(self):
        """All three scope mechanisms missing → deny."""
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "output_mode": "content"
            }
        })
        code, stderr = run_hook(event)
        assert code == 2, f"Should deny grep with no glob/path/head_limit; stderr: {stderr}"


class TestGrepScoped:
    """Case 6: Grep with glob, path, head_limit, or restricted output_mode → allow."""

    def test_grep_with_glob(self):
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "glob": "**/*.py",
                "output_mode": "content"
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow grep with glob; stderr: {stderr}"

    def test_grep_with_path(self):
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "path": "/some/dir",
                "output_mode": "content"
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow grep with path; stderr: {stderr}"

    def test_grep_with_head_limit(self):
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "head_limit": 50,
                "output_mode": "content"
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow grep with head_limit; stderr: {stderr}"

    def test_grep_output_mode_count(self):
        """output_mode='count' is a restricted mode → allow even without scope."""
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "output_mode": "count"
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow grep with output_mode=count; stderr: {stderr}"

    def test_grep_output_mode_files_with_matches(self):
        """output_mode='files_with_matches' is a restricted mode → allow without scope."""
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "output_mode": "files_with_matches"
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow grep with output_mode=files_with_matches; stderr: {stderr}"

    def test_grep_with_multiple_scopes(self):
        """Multiple scope mechanisms (glob + path + head_limit) → allow."""
        event = json.dumps({
            "tool_name": "Grep",
            "tool_input": {
                "pattern": "foo",
                "glob": "**/*.py",
                "path": "/dir",
                "head_limit": 100,
                "output_mode": "content"
            }
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow grep with multiple scopes; stderr: {stderr}"


# ================================================================ Other tools and robustness

class TestNonReadGrepTools:
    """Case 7: Non-Read/Grep tools → allow (fail-open)."""

    def test_write_tool_allowed(self):
        event = json.dumps({
            "tool_name": "Write",
            "tool_input": {"file_path": "/tmp/x.txt", "content": "x"}
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow Write tool; stderr: {stderr}"

    def test_bash_tool_allowed(self):
        event = json.dumps({
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"}
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow Bash tool; stderr: {stderr}"

    def test_unknown_tool_allowed(self):
        """Unknown tool name → allow (fail-open)."""
        event = json.dumps({
            "tool_name": "UnknownTool",
            "tool_input": {"foo": "bar"}
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow unknown tool; stderr: {stderr}"


class TestMalformedInput:
    """Case 7b: Malformed or invalid input → allow (fail-open)."""

    def test_invalid_json(self):
        code, stderr = run_hook("not json")
        assert code == 0, f"Should allow (fail-open) on invalid JSON; stderr: {stderr}"

    def test_empty_input(self):
        code, stderr = run_hook("")
        assert code == 0, f"Should allow (fail-open) on empty input; stderr: {stderr}"

    def test_null_json(self):
        code, stderr = run_hook("null")
        assert code == 0, f"Should allow (fail-open) on null JSON; stderr: {stderr}"

    def test_missing_tool_name(self):
        event = json.dumps({"tool_input": {}})
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow (fail-open) on missing tool_name; stderr: {stderr}"

    def test_missing_tool_input(self):
        event = json.dumps({"tool_name": "Read"})
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow (fail-open) on missing tool_input; stderr: {stderr}"

    def test_malformed_tool_input(self):
        event = json.dumps({
            "tool_name": "Read",
            "tool_input": None
        })
        code, stderr = run_hook(event)
        assert code == 0, f"Should allow (fail-open) on null tool_input; stderr: {stderr}"

    def test_malformed_array(self):
        code, stderr = run_hook("[]")
        assert code == 0, f"Should allow (fail-open) on array; stderr: {stderr}"

    def test_deep_recursion(self):
        """Very deep nesting to test robustness."""
        code, stderr = run_hook("[" * 100000)
        assert code == 0, f"Should allow (fail-open) on deep recursion; stderr: {stderr}"
