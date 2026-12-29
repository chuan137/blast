"""PreToolUse hook that restricts Read and Grep tool usage.

Deny large-file reads and unscoped content searches to force agents to use
offset/limit ranges and search scope. Fail-open on parse errors or missing fields.
Run by file path; imports only the standard library.

Exit codes: 0 = allow, 2 = deny.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

LIMIT = 64 * 1024  # 64 KB, aligned with blast.agents.tools_mcp.LIMIT


def decide(tool_name: str, tool_input: Any, cwd: str) -> bool:
    """Return True to allow the tool call, False to deny it.

    Non-dict ``tool_input`` is treated as fail-open (True).
    """
    if not isinstance(tool_input, dict):
        return True  # fail-open: unexpected shape

    if tool_name == "Read":
        # allow_large: True → always deny
        if tool_input.get("allow_large") is True:
            return False
        # Explicit limit → allow regardless of file size
        if tool_input.get("limit") is not None:
            return True
        # Check file size; skip if path is unavailable or file missing
        file_path = tool_input.get("file_path")
        if not isinstance(file_path, str):
            return True  # fail-open
        p = Path(file_path)
        if not p.is_absolute():
            p = Path(cwd) / p
        try:
            if p.stat().st_size > LIMIT:
                return False
        except OSError:
            pass  # file not found or unreadable: allow
        return True

    if tool_name == "Grep":
        output_mode = tool_input.get("output_mode")
        # Non-content output modes are bounded by design; allow
        if output_mode not in (None, "content"):
            return True
        # Content mode (default or explicit) without any scope → deny
        has_scope = (
            tool_input.get("path") is not None
            or tool_input.get("glob") is not None
            or tool_input.get("head_limit") is not None
        )
        return has_scope

    return True  # all other tools: allow


def main() -> int:
    """Exit 0 (allow) or 2 (deny). Fail-open on any parse error."""
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return 0
        tool_name = data.get("tool_name")
        if not isinstance(tool_name, str):
            return 0
        tool_input = data.get("tool_input")
        cwd = os.getcwd()
        if decide(tool_name, tool_input, cwd):
            return 0
        if tool_name == "Read":
            sys.stderr.write(
                "read_guard: large Read denied. Provide a limit= parameter to read in sections "
                "(e.g. limit=100, offset=0); or use allow_large=false.\n"
            )
        elif tool_name == "Grep":
            sys.stderr.write(
                "read_guard: unscoped Grep denied. Add path= (directory to search), "
                "glob= (file filter, e.g. '**/*.py'), or head_limit= to bound the results; "
                "or use output_mode=files_with_matches.\n"
            )
    except BaseException:  # noqa: B036 - fail-open
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
