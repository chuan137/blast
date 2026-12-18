"""A Claude run without a shell reaches the board through the scoped tools: the policy names them, and a
fake ``claude`` that starts the server from ``--mcp-config`` files its REPORT or reads in a comment turn."""
import json
import sys
from dataclasses import replace

import pytest

from blast.agents.runner import RunContext
from blast.core.fleet import builtin_coding_fleet
from blast.core.items import HUMAN_ROLE, Item
from blast.core.projects import add_root
from blast.core.sandbox import effective, scoped_grant
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

ROLES = builtin_coding_fleet().roles
REVIEWER, PLANNER, EXPLORER = ROLES["reviewer"], ROLES["planner"], ROLES["explorer"]

# An explicit Blast rule grants beyond the default reviewer's narrow surface, up to the preset's verbs.
BASE_OPS = {"report", "ask", "yield", "show", "context", "ref", "refs", "diff", "ls"}


def mcp_names(policy):
    return {r.removeprefix("mcp__blast__") for r in policy.claude_allowed if r.startswith("mcp__blast__")}


@pytest.mark.parametrize("allowed, names, ops", [
    (("Read",), {"read", "search", "glob"}, ()),
    (("Bash(blast bb show:*)", "Bash(blast bb report:*)"), {"read", "search", "glob", "board"}, ("report", "show")),
    (("Bash(blast bb:*)", "Bash(blast code:*)", "Bash(blast mem query:*)"),
     {"read", "search", "glob", "board", "mem", "git"}, None),
    (("Bash(blast bb report --form:*)",), {"read", "search", "glob"}, ()),  # narrower than the tool: nothing
])
def test_the_tool_names_and_verbs_follow_the_roles_blast_rules(allowed, names, ops):
    policy = effective(replace(REVIEWER, allowed=allowed))
    assert mcp_names(policy) == names and "Bash" not in policy.claude_tools
    assert not any(r.startswith("Bash") for r in policy.claude_allowed)
    assert set(policy.board_ops) == set(BASE_OPS if ops is None else ops)


def test_another_bash_rule_keeps_the_shell_and_its_rules():
    policy = effective(replace(REVIEWER, allowed=("Bash(blast bb show:*)", "Bash(git log *)")))
    assert policy.general_shell and not mcp_names(policy)
    assert "Bash" in policy.claude_tools and "Bash(blast bb show:*)" in policy.claude_allowed


def test_the_default_tool_set_is_named_without_bash():
    policy = effective(replace(REVIEWER, tools=("default",), allowed=("Read",)))
    assert policy.claude_tools == () and mcp_names(policy) == {"read", "search", "glob"}


@pytest.mark.parametrize("own, scoped", [("Read", "read"), ("Grep", "search"), ("Glob", "glob")])
def test_each_read_tool_of_a_role_grants_only_its_scoped_counterpart(own, scoped):
    policy = effective(replace(REVIEWER, tools=(own,), allowed=(own,)))
    assert mcp_names(policy) == {scoped} and policy.claude_tools == ()


def test_a_list_only_grant_cannot_read_through_the_server(tmp_path):
    from blast.agents import tools_mcp
    (tmp_path / "code.py").write_text("secret\n")
    grant = scoped_grant(effective(replace(REVIEWER, tools=("Glob",), allowed=())))
    for name, arguments in (("read", {"path": "code.py"}), ("search", {"pattern": "secret"})):
        out = tools_mcp.dispatch(tmp_path, grant, "tools/call", {"name": name, "arguments": arguments})
        assert out["isError"] and "secret" not in out["content"][0]["text"], out


def test_a_read_grant_without_glob_lists_no_directory(tmp_path):
    from blast.agents import tools_mcp
    grant = scoped_grant(effective(replace(REVIEWER, tools=("Read",), allowed=())))
    out = tools_mcp.dispatch(tmp_path, grant, "tools/call", {"name": "read", "arguments": {"path": "."}})
    assert out["isError"] and "needs glob" in out["content"][0]["text"], out


@pytest.mark.parametrize("rule", ["Bash(blast bb report)", "Bash(blast bb report --form -)"])
def test_an_exact_blast_rule_grants_no_board_verb(rule):
    policy = effective(replace(REVIEWER, allowed=(rule,)))
    assert policy.board_ops == () and "board" not in mcp_names(policy)


@pytest.mark.parametrize("tools, allowed", [
    (("Read", "Edit"), ("Edit",)),
    (("Read", "Write"), ()),            # offered without a rule: a project setting could allow it
    (("default",), ("Edit",)),
    (("Read", "LSP"), ()),
])
def test_a_file_tool_the_scoped_tools_lack_refuses_a_run_without_a_shell(tools, allowed):
    with pytest.raises(ValueError, match="without a shell cannot have"):
        effective(replace(REVIEWER, tools=tools, allowed=allowed))


@pytest.mark.parametrize("tools, allowed", [
    (("Read",), ("Read(./docs/**)",)),
    (("Grep",), ("Read(./docs/**)",)),  # Claude applies a Read path rule to its searches too
    (("Read(./docs/**)",), ()),
])
def test_a_read_limited_to_paths_refuses_a_run_without_a_shell(tools, allowed):
    with pytest.raises(ValueError, match="cannot limit reads to paths"):
        effective(replace(REVIEWER, tools=tools, allowed=allowed))
    with_shell = replace(REVIEWER, tools=("Bash", *tools), allowed=("Bash", *allowed))
    assert effective(with_shell).general_shell


@pytest.mark.parametrize("entry", ["Read --verbose", "Read,--verbose", "Read\nBash", "'Read'"])
@pytest.mark.parametrize("runtime, mode", [("claude", "comment"), ("codex", "comment"), ("copilot", "normal")])
def test_a_malformed_rule_refuses_turns_that_do_not_apply_it(entry, runtime, mode):
    for field in ("tools", "allowed"):
        with pytest.raises(ValueError):
            effective(replace(REVIEWER, **{field: (entry,)}), mode, runtime=runtime)


# What the fake ``claude`` runs: it keeps no tool of its own but the ones its command names.
FAKE = """
import json, subprocess, sys
argv = sys.argv[1:]
rules = argv[argv.index("--allowed-tools") + 1:argv.index("--permission-mode")]
assert not {"Bash", "Read", "Grep", "Glob"} & set(argv[argv.index("--tools") + 1].split(",")) and not any(r.startswith("Bash") for r in rules), argv
assert "--strict-mcp-config" in argv
server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["blast"]
calls = json.loads(open(__file__ + ".calls").read())
requests = [{"id": i, "method": "tools/call", "params": {"name": n, "arguments": a}} for i, (n, a) in enumerate(calls)]
assert all("mcp__blast__" + n in rules for n, _ in calls), rules
done = subprocess.run([server["command"], *server["args"]], input="".join(json.dumps(r) + "\\n" for r in requests),
                      text=True, capture_output=True, timeout=60)
replies = [json.loads(line)["result"] for line in done.stdout.splitlines()]
open(__file__ + ".replies", "w").write(json.dumps(replies))
print(json.dumps({"session_id": "s", "is_error": False, "subtype": "success", "result": "answered"}))
"""


def launch(tmp_path, monkeypatch, engine, role, item, calls, work=None):
    """Run ``role`` on ``item`` through the runner, its command's binary swapped for the fake."""
    from blast.agents import runner as agent_runner
    from blast.agents.roles import spec_from_role

    fake = tmp_path / "fake_claude.py"
    fake.write_text(FAKE)
    (tmp_path / "fake_claude.py.calls").write_text(json.dumps(calls))
    spec = spec_from_role(role)
    command = spec.command
    spec = replace(spec, command=lambda ctx: [sys.executable, str(fake), *command(ctx)[1:]])
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    result = agent_runner.run(tmp_path / "board", TEST_PROJECT, agent_runner.RunAssignment(
        "t1", str(repo), work or {"kind": "item", "item": item}, item=item, model="sonnet"), spec)
    replies = tmp_path / "fake_claude.py.replies"
    assert replies.exists(), result
    return result, json.loads(replies.read_text())


@pytest.fixture
def engine(tmp_path):
    eng = bound_engine(tmp_path / "board", embedder=FakeEmbedder())
    (tmp_path / "repo").mkdir()
    add_root(tmp_path / "board", TEST_PROJECT, str(tmp_path / "repo"))
    eng.declare_task("t1", title="Plan it", auto=True)
    eng.add_items("t1", [Item("planner@1", "Plan", "planner")], roles=eng.fleet().role_traits(), from_handler=True)
    return eng


def entries(engine):
    return engine.get_blackboard_state("t1")["entries"]


def test_a_director_files_its_plan_through_the_board_tool(tmp_path, monkeypatch, engine):
    plan = [{"key": "look", "role": "explorer", "input_prompt": "Look\n\nRead the code."}]
    _, replies = launch(tmp_path, monkeypatch, engine, PLANNER, "planner@1", [
        ("board", {"args": ["report", "--items", "-", "--summary", "Planned one step", "--field", "output_lang=en"], "stdin": json.dumps(plan)})])
    assert not replies[0]["isError"], replies
    state = engine.get_blackboard_state("t1")
    assert any(e["action"] == "REPORT" and e.get("item") == "planner@1" for e in state["entries"])
    assert any(e.get("item") == "look" or "look" in json.dumps(e.get("items") or "") for e in state["entries"])


def test_a_comment_turn_reads_the_board_and_cannot_report(tmp_path, monkeypatch, engine):
    engine.add_items("t1", [Item("ask", "Sqlite?", HUMAN_ROLE)], roles=engine.fleet().role_traits(), author="human")
    work = {"kind": "comment", "item": "ask", "question": "Sqlite?", "by": None,
            "reply": {"reply": "t1.9", "text": "Why?", "author": "human", "fresh": True, "refs": [], "earlier": []}}
    result, replies = launch(tmp_path, monkeypatch, engine, PLANNER, "ask", [
        ("board", {"args": ["show"]}),
        ("board", {"args": ["report", "--summary", "No"]})], work)
    assert result["ok"], result
    assert not replies[0]["isError"] and "item ask" in replies[0]["content"][0]["text"], replies
    assert replies[1]["isError"] and not any(e["action"] == "REPORT" for e in entries(engine))


def test_the_board_tool_takes_the_short_commit_message_flag(monkeypatch):
    from blast.agents import tools_mcp
    monkeypatch.setattr(tools_mcp, "_cli", lambda argv, stdin: " ".join(argv))
    assert tools_mcp.board(effective(PLANNER).board_ops, ["commit", "-m", "msg"]) == "bb commit -m msg"
