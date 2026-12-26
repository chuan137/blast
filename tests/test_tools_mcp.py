"""The scoped stdio tools of a run without a shell (``tool_surface="mcp"``). The server is found the way
a launch finds it: from the ``mcp_servers.blast`` argument of the Codex command, so the file may be
renamed. What the policy names is what the server lists, and every call stays inside the repository
and the verbs the policy grants."""
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from blast.agents import tools_mcp
from blast.agents.runner import RunContext
from blast.agents.runtimes import CodexRuntime
from blast.setup.fleet import builtin_coding_fleet
from policy_helpers import run_policy

ROLES = builtin_coding_fleet().roles
REVIEWER = ROLES["reviewer"]
BASE = run_policy(REVIEWER, runtime="codex")  # board: context refs ref diff report; reads; no mem, no git
RUN_ID = {"BLAST_RUN_ID": "t1#2"}


def server_args(policy, repo):
    """``[-I, -B, <server file>, <repo>, <granted JSON>]``: the arguments of the run's MCP server."""
    ctx = RunContext(repo.parent, "prj", "t1", "reviewer", "agent", str(repo), {}, "s", False, policy=policy)
    cmd = CodexRuntime().build_command(ctx, system="S", prompt="P")
    config = next(arg for arg in cmd if arg.startswith("mcp_servers.blast="))
    return json.loads(config[config.index("args = ") + 7:config.index(", env_vars")])


def session(args, *calls):
    """Start the server as a run does, list its tools, then make ``calls`` (name, arguments).
    Replies are keyed by request id: 0 initialize, 1 tools/list, then one id per call from 2."""
    requests = [{"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"id": 1, "method": "tools/list"}]
    for n, (name, arguments) in enumerate(calls, 2):
        requests.append({"id": n, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    done = subprocess.run([sys.executable, *args], input="".join(json.dumps(r) + "\n" for r in requests),
                          text=True, capture_output=True, timeout=120,
                          env={"PATH": os.environ["PATH"], **RUN_ID})
    assert done.returncode == 0, done.stderr
    return {r["id"]: r.get("result", r.get("error")) for r in map(json.loads, done.stdout.splitlines())}


def names(replies):
    return {tool["name"] for tool in replies[1]["tools"]}


def text(reply):
    return "".join(part["text"] for part in reply["content"])


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("alpha\nbeta\ngamma\n")
    (root / "notes.txt").write_text("hello\n")
    (tmp_path / "secret").write_text("private\n")  # outside the repository
    (root / "link").symlink_to(tmp_path / "secret")  # a link out of the repository
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "add", "src", "notes.txt")
    git(root, "commit", "-qm", "first")
    return root


# -- the tool list follows the policy -------------------------------------------------------------

@pytest.mark.parametrize("change, expected", [
    ({}, {"read", "search", "glob", "board"}),
    ({"code_tool": True}, {"read", "search", "glob", "board", "git"}),
    ({"memory_ops": ("query",)}, {"read", "search", "glob", "board", "mem"}),
    ({"workspace_read": False}, {"board"}),
    ({"board_ops": ()}, {"read", "search", "glob"}),
    ({"workspace_read": False, "board_ops": ()}, set()),
])
def test_the_tool_list_follows_the_policy_fields(repo, change, expected):
    assert names(session(server_args(replace(BASE, **change), repo))) == expected


# -- calls the policy does not grant are errors ---------------------------------------------------

@pytest.mark.parametrize("name, arguments, grant", [
    ("read", {"path": "notes.txt"}, {"workspace_read": True}),
    ("search", {"pattern": "hello"}, {"workspace_read": True}),
    ("glob", {"pattern": "*.txt"}, {"workspace_read": True}),
    ("git", {"args": ["log", "-1", "--format=%s"]}, {"code_tool": True}),
])
def test_a_tool_the_policy_does_not_grant_is_an_error(repo, name, arguments, grant):
    granted = session(server_args(replace(BASE, **grant), repo), (name, arguments))
    assert not granted[2]["isError"], granted[2]  # the same call succeeds once granted
    denied = session(server_args(replace(BASE, workspace_read=False, code_tool=False), repo), (name, arguments))
    assert denied[2]["isError"] and "hello" not in text(denied[2]) and "first" not in text(denied[2])


def test_memory_and_unlisted_board_verbs_are_errors_without_their_grant(repo):
    policy = replace(BASE, board_ops=("refs",), memory_ops=())
    replies = session(server_args(policy, repo),
                      ("mem", {"query": "anything"}),
                      ("board", {"args": ["report", "--form", "-"], "stdin": "<summary>\nx\n</summary>"}),
                      ("board", {"args": ["test", "run"]}))
    assert all(replies[i]["isError"] for i in (2, 3, 4)), replies


# -- paths stay inside the repository --------------------------------------------------------------

@pytest.mark.parametrize("name, arguments", [
    ("read", {"path": "../secret"}),
    ("read", {"path": "link"}),          # a symlink to a file outside
    ("read", {"path": ".."}),            # a directory outside lists its names
    ("search", {"pattern": "private", "glob": "../*"}),
    ("search", {"pattern": "private"}),  # walks the repository; the link must not leak its text
    ("glob", {"pattern": "../*"}),
])
def test_paths_resolve_inside_the_repository_even_through_links(repo, name, arguments):
    replies = session(server_args(replace(BASE, workspace_read=True), repo),
                      ("search", {"pattern": "alpha"}),   # the control: search works in this session
                      ("glob", {"pattern": "notes.txt"}),  # the control: glob works in this session
                      (name, arguments))
    assert not replies[2]["isError"] and not replies[3]["isError"], replies
    reply = replies[4]
    assert "private" not in text(reply) and "secret" not in text(reply), text(reply)
    if name == "read":
        assert reply["isError"]


def test_an_absolute_path_outside_the_repository_is_an_error(repo):
    outside = str(repo.parent / "secret")
    replies = session(server_args(BASE, repo), ("read", {"path": outside}))
    assert replies[2]["isError"] and "private" not in text(replies[2])


# -- reading and searching the repository -----------------------------------------------------------

def test_read_search_glob_and_git_answer_inside_the_repository(repo):
    policy = replace(BASE, workspace_read=True, code_tool=True)
    replies = session(server_args(policy, repo),
                      ("read", {"path": "src"}),
                      ("read", {"path": "src/a.py", "start": 2, "count": 1}),
                      ("search", {"pattern": "^be.a$", "glob": "src/*.py"}),
                      ("glob", {"pattern": "**/*.py"}),
                      ("git", {"args": ["log", "-1", "--format=%s"]}),
                      ("git", {"args": ["show", "--stat", "HEAD"]}),
                      ("git", {"args": ["blame", "-L", "1,1", "notes.txt"]}),
                      ("git", {"args": ["grep", "hello"]}))
    for i in range(2, 10):
        assert not replies[i]["isError"], (i, replies[i])
    assert "a.py" in text(replies[2])
    assert "beta" in text(replies[3])
    assert "beta" in text(replies[4]) and "src/a.py" in text(replies[4])
    assert "src/a.py" in text(replies[5])
    assert "first" in text(replies[6])
    assert "notes.txt" in text(replies[7])
    assert "hello" in text(replies[8]) and "hello" in text(replies[9])


def test_search_is_a_python_regex_and_never_a_shell(repo):
    replies = session(server_args(replace(BASE, workspace_read=True), repo),
                      ("search", {"pattern": "hello; touch pwned"}),
                      ("search", {"pattern": "$(touch pwned)"}),
                      ("search", {"pattern": "("}),
                      ("search", {"pattern": "hello", "glob": "; touch pwned"}))
    assert not (repo / "pwned").exists()
    assert not replies[2]["isError"] and not replies[3]["isError"]
    assert replies[4]["isError"]  # an invalid regular expression is refused, not run


def test_search_output_has_a_size_limit(repo):
    (repo / "big.txt").write_text("hit\n" * 100_000)
    replies = session(server_args(replace(BASE, workspace_read=True), repo),
                      ("search", {"pattern": "hit", "glob": "big.txt"}))
    assert not replies[2]["isError"], replies[2]
    assert len(text(replies[2])) <= 64 * 1024 + 1024


# -- git: query subcommands only, and no option that writes or runs a program --------------------

@pytest.mark.parametrize("args", [
    ["log", "--output=pwned"],
    ["log", "--output", "pwned"],
    ["show", "--ext-diff"],
    ["diff", "--textconv"],
    ["diff", "--output=pwned"],
    ["log", "-c", "core.pager=touch pwned"],
    ["log", "-cdiff.external=touch pwned"],
    ["log", "--exec=touch pwned"],
    ["log", "--upload-pack=touch pwned"],
    ["log", "--git-dir=/tmp"],
    ["log", "--work-tree=/"],
    ["grep", "--open-files-in-pager=touch pwned", "hello"],
    ["blame", "--output=pwned", "notes.txt"],
])
def test_git_refuses_options_that_write_files_or_run_programs(repo, args):
    replies = session(server_args(replace(BASE, code_tool=True), repo),
                      ("git", {"args": ["log", "-1", "--format=%s"]}),  # the control: git works here
                      ("git", {"args": args}))
    assert not replies[2]["isError"], replies[2]
    assert replies[3]["isError"], args
    assert not (repo / "pwned").exists()


# -- board: the policy's verbs and the CLI's argument rules ----------------------------------------

@pytest.mark.parametrize("args", [
    ["report", "--form", "@../secret"],
    ["report", "--form", "-", "--ref", "@../secret"],
    ["report", "--items", "/etc/passwd"],
])
def test_board_refuses_file_arguments_it_must_not_read(repo, args):
    replies = session(server_args(BASE, repo), ("board", {"args": args, "stdin": "<summary>\nx\n</summary>"}))
    assert replies[2]["isError"] and "secret" not in text(replies[2]) and "private" not in text(replies[2])


def test_board_report_form_stdin_reaches_the_gateway(repo, monkeypatch):
    from blast.cli import gateway
    sent = []
    for key, value in {"BLAST_PROJECT": "prj", "BLAST_RUN_ID": "t1#2", "BLAST_ITEM": "review",
                       "BLAST_TASK": "t1", "BLAST_GATEWAY_SOCKET": "socket"}.items():
        monkeypatch.setenv(key, value)

    def send(env, req):
        sent.append(req)
        return {"id": "t1.3"}

    monkeypatch.setattr(gateway, "call_gateway", send)
    spec = importlib.util.spec_from_file_location("tools_mcp_under_test", server_args(BASE, repo)[2])
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    form = "<summary>\n$(echo hello)\n</summary>"
    reply = server.dispatch(repo, json.loads(server_args(BASE, repo)[-1]), "tools/call",
                            {"name": "board", "arguments": {"args": ["report", "--form", "-"], "stdin": form}})
    assert not reply["isError"] and "t1.3" in text(reply)
    assert sent[0]["document"] == form and sent[0]["run"] == "t1#2"


# -- board: an isolated explorer's grant adds ask, and only its question flag ----------------------

ISOLATED_EXPLORER = run_policy(ROLES["explorer"], runtime="codex", isolated=True)


def test_an_isolated_explorer_lists_ask_in_the_board_tool_and_no_yield_show_or_ls():
    ops = ISOLATED_EXPLORER.board_ops
    assert "ask" in ops, ops
    granted = {"board_ops": ops, "workspace_read": True, "memory_ops": (), "code_tool": False}
    board = next(t for t in tools_mcp.tools(granted) if t["name"] == "board")
    assert "ask" in board["description"]
    assert not {"yield", "show", "ls"} & set(ops)


QUESTION = {"id": "port", "text": "Which port?", "background": "config.py:4 hardcodes 8080",
            "options": ["8080", "9090"], "recommended": "8080"}


def _board_server(repo, policy, monkeypatch):
    """The run's MCP server; its board calls go through the real CLI to a fake gateway client.
    Returns (server, granted config, the requests the gateway client was sent)."""
    from blast.cli import gateway
    sent = []
    for key, value in {"BLAST_PROJECT": "prj", "BLAST_RUN_ID": "t1#2", "BLAST_ITEM": "review",
                       "BLAST_TASK": "t1", "BLAST_GATEWAY_SOCKET": "socket"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(gateway, "call_gateway",
                        lambda env, req: sent.append(req) or {"id": "t1.3", "task": "t1"})
    spec = importlib.util.spec_from_file_location("tools_mcp_under_test", server_args(policy, repo)[2])
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server, json.loads(server_args(policy, repo)[-1]), sent


def _board_call(server, repo, granted, args, stdin=""):
    return server.dispatch(repo, granted, "tools/call", {"name": "board", "arguments": {"args": args, "stdin": stdin}})


def test_an_isolated_explorer_asks_through_the_board_tool(repo, monkeypatch):
    assert "ask" in ISOLATED_EXPLORER.board_ops, ISOLATED_EXPLORER.board_ops
    server, granted, sent = _board_server(repo, ISOLATED_EXPLORER, monkeypatch)
    reply = _board_call(server, repo, granted, ["ask", "Which port?", "--questions", "-"], json.dumps([QUESTION]))
    assert not reply["isError"] and "asked a person" in text(reply), reply
    assert len(sent) == 1 and sent[0]["op"] == "ask" and sent[0]["question"] == "Which port?"
    assert sent[0]["questions"] == [QUESTION] and sent[0]["task"] == "t1" and sent[0]["run"] == "t1#2"


def test_an_isolated_explorer_asks_a_plain_question_without_questions(repo, monkeypatch):
    server, granted, sent = _board_server(repo, ISOLATED_EXPLORER, monkeypatch)
    reply = _board_call(server, repo, granted, ["ask", "Which port?"])
    assert not reply["isError"], reply
    assert sent[0]["op"] == "ask" and sent[0]["question"] == "Which port?" and "questions" not in sent[0]


def test_the_board_tool_refuses_a_null_questions_value_before_the_gateway(repo, monkeypatch):
    server, granted, sent = _board_server(repo, ISOLATED_EXPLORER, monkeypatch)
    reply = _board_call(server, repo, granted, ["ask", "Which port?", "--questions", "null"])
    assert reply["isError"] and sent == [], reply


@pytest.mark.parametrize("args", [
    ["ask", "Which port?", "--items", "-"],
    ["ask", "Which port?", "--flow", "-"],
    ["ask", "Which port?", "--close", "t44"],
    ["ask", "Which port?", "--todos", "[]"],
    ["ask", "Which port?", "--output-fields", "[]"],
    ["ask", "Which port?", "--author", "someone"],
    ["ask", "@/etc/passwd"],
    ["ask", "Which port?", "--questions", "@/etc/passwd"],
    ["ask", "Which port?", "--questions", "[]", "--ref", "@/etc/passwd"],
])
def test_an_ask_grant_keeps_every_other_wide_flag_refused(repo, monkeypatch, args):
    server, granted, sent = _board_server(repo, ISOLATED_EXPLORER, monkeypatch)
    assert "ask" in granted["board_ops"], granted["board_ops"]
    reply = _board_call(server, repo, granted, args, "[]")
    assert reply["isError"] and sent == [], (args, reply)


@pytest.mark.parametrize("args", [["yield", "--items", "-"], ["show", "t44"], ["ls"]])
def test_an_isolated_explorer_cannot_reach_yield_show_or_ls(repo, monkeypatch, args):
    server, granted, sent = _board_server(repo, ISOLATED_EXPLORER, monkeypatch)
    reply = _board_call(server, repo, granted, args)
    assert reply["isError"] and "unsupported board operation" in text(reply) and sent == [], reply


# -- the Codex configuration records the policy it was built from -------------------------------

@pytest.mark.parametrize("policy", [
    BASE,
    replace(BASE, code_tool=True),
    replace(BASE, memory_ops=("query",)),
    replace(BASE, workspace_read=False, board_ops=()),
    run_policy(ROLES["planner"], runtime="codex"),
    run_policy(REVIEWER, "comment", runtime="codex"),
])
def test_the_granted_config_is_the_recorded_snapshot(repo, policy):
    args = server_args(policy, repo)
    granted, snap = json.loads(args[-1]), policy.snapshot()
    assert {"board_ops", "workspace_read", "memory_ops", "code_tool"} <= set(granted)
    assert all(granted[key] == snap[key] for key in granted), (granted, snap)
    assert Path(args[2]).is_file() and snap["tool_surface"] == "mcp"
