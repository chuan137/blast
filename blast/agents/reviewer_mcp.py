"""Codex reviewer's stdio MCP. Only repository text and explicit board verbs cross this interface."""
from __future__ import annotations

import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from itertools import islice
from pathlib import Path

LIMIT = 64 * 1024


def tools(policy: dict) -> list:
    """The tools a run's policy (``board_ops``, ``workspace_read``) offers."""
    ops = policy["board_ops"]
    out = []
    if policy["workspace_read"]:
        out.append({"name": "read", "description": "Read numbered repository lines or list a directory. "
                    "start is one-based.",
                    "inputSchema": {"type": "object", "properties": {"path": {"type": "string"},
                                    "start": {"type": "integer", "minimum": 1},
                                    "count": {"type": "integer", "minimum": 1}},
                                    "required": ["path"], "additionalProperties": False}})
    if ops:
        example = (' Example: {"args":["report","--form","-"],"stdin":"..."} with the full report form in stdin.'
                   if "report" in ops else "")
        out.append({"name": "board", "description": f"Run blast bb {', '.join(ops)}.{example}",
                    "inputSchema": {"type": "object", "properties": {
                        "args": {"type": "array", "items": {"type": "string"}}, "stdin": {"type": "string"}},
                        "required": ["args"], "additionalProperties": False}})
    return out


def read(root: Path, path: str, start: int = 1, count: int = 300) -> str:
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ValueError("outside repository")
    if type(start) is not int or type(count) is not int or min(start, count) < 1:
        raise ValueError("start and count must be positive integers")
    end = start - 1 + min(count, 1000)
    if target.is_dir():
        return "\n".join(sorted(p.name for p in target.iterdir())[start - 1:end])
    if not target.is_file():
        raise ValueError("not a regular file")
    with target.open(errors="replace") as stream:
        lines = islice(stream, start - 1, end)
        text = io.StringIO()
        for n, line in enumerate(lines, start):
            text.write(f"{n}: {line}")
            if text.tell() > LIMIT:
                break
        return text.getvalue()


def board(ops: list, args: list[str], stdin: str = "") -> str:
    if (not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args)
            or args[0] not in ops):
        raise ValueError("unsupported board operation")
    if not os.environ.get("BLAST_RUN_ID"):
        raise ValueError("missing run identity")
    # Keep the CLI's normal run authorization. Do not accept file-backed flags or overrides
    # for the run identity. No model input is parsed as shell syntax.
    flags = {"--form", "--summary", "--point", "--field", "--blocked", "--verified",
             "--scope", "--reason", "--cards", "--json"}
    if any(arg.startswith("@") or (arg.startswith("-") and arg != "-" and arg not in flags) for arg in args):
        raise ValueError("unsupported board argument")
    from blast.cli import main
    output = io.StringIO()
    original = sys.stdin
    try:
        sys.stdin = io.StringIO(stdin)
        with redirect_stdout(output), redirect_stderr(output):
            try:
                status = main(["bb", *args])
            except SystemExit as exc:
                status = exc.code
    finally:
        sys.stdin = original
    if status:
        raise ValueError(output.getvalue())
    return output.getvalue()


def dispatch(root: Path, policy: dict, method: str, params: dict) -> dict:
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "blast", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tools(policy)}
    if method != "tools/call":
        raise KeyError(method)
    try:
        name, arguments = params["name"], params["arguments"]
        if name not in {t["name"] for t in tools(policy)}:
            raise ValueError("unknown tool")
        result = read(root, **arguments) if name == "read" else board(policy["board_ops"], **arguments)
        error = False
    except Exception as exc:
        result, error = str(exc), True
    if len(result) > LIMIT:
        result = result[:LIMIT] + "\n[truncated]"
    return {"content": [{"type": "text", "text": result}], "isError": error}


def serve(root: Path, policy: dict) -> None:
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            reply["result"] = dispatch(root, policy, request["method"], request.get("params", {}))
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Unsupported method"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    # -I avoids Python imports from a writable scratch directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    serve(Path(sys.argv[1]).resolve(), json.loads(sys.argv[2]))
