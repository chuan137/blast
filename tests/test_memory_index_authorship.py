"""What the memory index leaves out because a person cannot be told from an agent, and its failure mode."""
import pytest

from blast.cli import main
from blast.memory import index
from fakes import FakeEmbedder, bound_engine

pytestmark = pytest.mark.feature


@pytest.fixture
def eng(tmp_path, monkeypatch):
    import blast.core as core_mod
    monkeypatch.setattr(core_mod, "default_embedder", lambda: FakeEmbedder(), raising=False)
    for name in ("BLAST_AUTHOR", "BLAST_TASK", "BLAST_ITEM", "BLAST_RUN_ID", "CLAUDECODE", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    return bound_engine(tmp_path, FakeEmbedder())


def test_a_human_record_that_does_not_say_how_it_was_written_is_not_listed(eng):
    eng.push_memory("A learning from bb resolve.", "decision", author="human", project_id="test")
    assert index.block(eng.root, "test") == ""


@pytest.mark.parametrize("env, extra, terminal, listed", [
    ({}, [], True, True),                                            # a person in their shell
    ({}, [], False, False),                                          # no terminal: maybe an unknown agent
    ({"CLAUDECODE": "1"}, [], True, False),
    ({"CODEX_THREAD_ID": "th"}, [], True, False),
    ({"BLAST_AUTHOR": "claude-explorer"}, ["--author", "human"], True, False),
    ({"BLAST_TASK": "t1"}, [], True, False),
    ({}, ["--author", "claude-lead"], True, False),
])
def test_a_replacement_is_listed_only_when_a_person_typed_it(eng, monkeypatch, env, extra, terminal, listed):
    old = eng.push_memory("The TTL is 30 seconds.", "constraint", project_id="test")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("sys.stdin.isatty", lambda: terminal, raising=False)
    main(["--home", str(eng.root), "--project", "test", "mem", "replace", old, "The TTL is 60 seconds.", *extra])
    assert [r["summary"] for r in eng.active_memory_records()] == ["The TTL is 60 seconds."]
    assert ("60 seconds" in index.block(eng.root, "test")) is listed


def test_an_index_that_cannot_be_read_adds_nothing(eng, monkeypatch, caplog):
    def broken(*a, **kw):
        raise OSError("disk")

    monkeypatch.setattr(index, "_current", broken)
    assert index.block(eng.root, "test") == ""
    assert "cannot read the memory index" in caplog.text
