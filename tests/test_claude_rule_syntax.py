"""t180.52: after Claude's rule lists are split, every rule must match the strict grammar (a tool name,
``Tool(arg)``, or ``mcp__server__tool``). A rule outside it refuses the start in ``effective``. Codex
reads no such list, so it is unaffected. Legal qualified rules keep their result."""
from dataclasses import replace

import pytest

from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

from blast.agents import runner as agent_runner
from blast.agents.runner import RoleSpec, RunAssignment
from blast.core.fleet import builtin_coding_fleet
from blast.core.items import Item
from blast.core.sandbox import effective
from blast.policy import resolve

REVIEWER = builtin_coding_fleet().roles["reviewer"]


@pytest.mark.parametrize("entry", [
    "Read --dangerously-skip",          # a space, then a long option (t180.52 counterexample)
    "Read,--output=x",                  # a comma, then a long option (t180.52 counterexample)
    "Grep  --flag",                     # two spaces, then a long option
    "Read\t--flag",                      # a tab is a separator too
    "-Read",                            # a rule that starts with a dash
    "Read\nBash",                       # a newline inside an entry
    "Read\x07",                         # a control character
    'Bash(python -c "print(1)")',       # a quote in the argument
    "Read'",                            # a quote outside parentheses
    "Bash(echo a)--x",                  # text after the closing parenthesis
])
@pytest.mark.parametrize("field", ["allowed", "tools"])
def test_a_rule_outside_the_grammar_is_refused_by_effective(entry, field):
    with pytest.raises(ValueError):
        effective(replace(REVIEWER, **{field: (entry,)}))


@pytest.mark.parametrize("entry, kept", [
    ("mcp__blast__read", ["mcp__blast__read"]),
    ("Bash(blast bb show:*)", []),
    ("Bash(git log *)", ["Bash(git log *)"]),
    ("Skill(note)", ["Skill(note)"]),
    ("Read, Grep", ["Read", "Grep"]),
    ("Edit", ["Edit"]),
])
def test_legal_rules_keep_their_result(entry, kept):
    allowed = effective(replace(REVIEWER, allowed=(entry,))).claude_allowed
    assert [rule for rule in allowed if rule == entry or not rule.startswith("mcp__blast__")] == kept


def test_a_role_list_is_a_profile_field_for_codex_too():
    with pytest.raises(ValueError):  # checked like on any runtime
        effective(replace(REVIEWER, allowed=("Read --dangerously-skip",)), runtime="codex")
    legal = replace(REVIEWER, allowed=("Bash(git log *)",))  # P2c: the lists are resolved into fields, not a Claude detail
    assert effective(legal, runtime="codex").general_shell
    assert not effective(REVIEWER, runtime="codex").general_shell


def test_a_rule_outside_the_grammar_fails_the_start(tmp_path, monkeypatch):
    engine = bound_engine(tmp_path, embedder=FakeEmbedder())
    engine.declare_task("t1", title="Read", auto=True)
    engine.add_items("t1", [Item("a", "Read", "explorer")], roles=engine.fleet().role_traits(), author="human")
    monkeypatch.setattr(agent_runner, "resolve",
                        lambda role, *a, **kw: resolve(replace(role, allowed=("Read --dangerously-skip",)), *a, **kw))
    spec = RoleSpec("explorer", "agent", lambda ctx: pytest.fail("unexpected launch"),
                    model="sonnet", timeout=30)
    out = agent_runner.run(tmp_path, TEST_PROJECT, RunAssignment(
        "t1", str(tmp_path), {"kind": "item"}, item="a"), spec)
    assert out["subtype"] == "spawn_failed", out
