"""Buddy's fail-closed document sandbox (docs/design/buddy-pipeline.md §3.2): buddy_guard.py."""
import json
import os
import subprocess
import sys

import pytest

from blast.agents import buddy
from blast.agents.buddy_guard import bash_allowed, doc_path_allowed, tool_allowed


@pytest.fixture
def tree(tmp_path):
    cwd = tmp_path / "wt"
    (cwd / "docs" / "design").mkdir(parents=True)
    (cwd / "CLAUDE.md").write_text("rules\n")
    return cwd


def _allowed(cwd, rel):
    return doc_path_allowed(str(cwd / rel), str(cwd / "docs"), str(cwd))


@pytest.mark.parametrize("rel", ["docs/design/a.md", "docs/INDEX.md", "docs/new/dir/b.md"])
def test_documents_are_allowed(tree, rel):
    assert _allowed(tree, rel)
    assert doc_path_allowed(rel, str(tree / "docs"), str(tree))


@pytest.mark.parametrize("rel", [
    "docs/CLAUDE.md", "docs/sub/claude.md", "docs/AGENTS.md", "docs/SKILL.md", "docs/CLAUDE.local.md",
    "docs/gemini.md", "docs/protocol.md", "docs/Role.md", "docs/.hidden/a.md", "docs/.a.md", "docs/a.txt",
    "docs/a.MD", "docs", "CLAUDE.md", "a.md", "docs/../a.md", "../docs/a.md",
])
def test_other_paths_are_denied(tree, rel):
    assert not _allowed(tree, rel)


def test_symlinks_are_denied(tree, tmp_path):
    docs = tree / "docs"
    (docs / "note.md").symlink_to("../CLAUDE.md")  # a leaf link
    (docs / "dangling.md").symlink_to("../new.md")
    outside = tmp_path / "outside"
    outside.mkdir()
    (docs / "escape").symlink_to(outside)
    (docs / "inner").symlink_to(docs / "design")  # even one that stays inside
    for rel in ("docs/note.md", "docs/dangling.md", "docs/escape/a.md", "docs/inner/a.md"):
        assert not _allowed(tree, rel), rel


def test_a_linked_docs_directory_is_denied(tmp_path):
    cwd, real = tmp_path / "wt", tmp_path / "prompts"
    cwd.mkdir()
    real.mkdir()
    (cwd / "docs").symlink_to(real)
    assert not _allowed(cwd, "docs/a.md")


def test_an_unset_scope_or_another_root_is_denied(tree, tmp_path):
    path = str(tree / "docs" / "a.md")
    assert not doc_path_allowed(path, "", str(tree))
    assert not doc_path_allowed(path, str(tree / "docs"), "")
    assert not doc_path_allowed(path, str(tmp_path), str(tree))


def test_only_the_listed_tools(tree):
    env = {"BLAST_BUDDY_CWD": str(tree), "BLAST_BUDDY_DOC_ROOT": str(tree / "docs")}
    write = {"file_path": str(tree / "docs" / "a.md")}
    for tool in ("Write", "Edit", "MultiEdit"):
        assert tool_allowed(tool, write, env) and not tool_allowed(tool, write, {})
    for tool in ("NotebookEdit", "WebFetch", "Task"):
        assert not tool_allowed(tool, write, env)
    assert tool_allowed("Bash", {"command": "blast bb ls"}, {})
    assert not tool_allowed("Bash", {"command": "rm x"}, env)


def _hook(stdin, **env):
    return subprocess.run([sys.executable, str(buddy.GUARD)], input=stdin, capture_output=True, text=True,
                          env={**os.environ, **env}).returncode


def test_the_hook_process_exits_0_or_2(tree):
    env = {"BLAST_BUDDY_CWD": str(tree), "BLAST_BUDDY_DOC_ROOT": str(tree / "docs")}

    def call(tool, tool_input):
        return _hook(json.dumps({"tool_name": tool, "tool_input": tool_input}), **env)

    assert call("Write", {"file_path": str(tree / "docs" / "a.md")}) == 0
    assert call("Write", {"file_path": str(tree / "CLAUDE.md")}) == 2
    for bad in ("", "nope", "[]", "{}", '{"tool_name": "Write", "tool_input": null}',
                '{"tool_name": "Write", "tool_input": {"file_path": "a\\u0000.md"}}'):
        assert _hook(bad, **env) == 2, bad
    assert _hook("[" * 100000, **env) == 2  # RecursionError


@pytest.mark.parametrize("command,rule", [("blast bb ls", "Bash(blast bb ls:*)"),
                                          ("blast mem stale", "Bash(blast mem stale:*)")])
def test_new_reads_pass_both_layers(command, rule):
    assert bash_allowed(command) and rule in buddy.ALLOWED and rule in buddy.WRITE_ALLOWED
