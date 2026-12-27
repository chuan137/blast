"""The project memory index: which memories it lists, its limits, its order, and when it is empty (unit).

Red until blast/memory/index.py exists. Interface (the implementer's; this file is the spec, names are
imported lazily so a missing name is an assertion failure):

    blast.memory.index.select(records, *, max_lines=40, max_chars=6000) -> [str, ...]
        records  official memory records as active_memory_records() gives them: id, category, author,
                 summary, created, payload {origin, via, index_line}
        returns  the chosen lines in output order; each is one whole line, at most 150 characters.
                 A record's line is its payload "index_line" when it has one, else "- " + its summary.

    blast.memory.index.block(home, project_id) -> str
        the prompt section for a project: "" when the index holds no line. Re-read from events.jsonl on
        every call, so a retired or replaced memory is gone at the next call.

    blast.memory.index.path(home, project_id) -> Path     projects/<id>/MEMORY_INDEX.md (written on rebuild)

Eligible: a memory the audit promoted (payload via == "audit") or a person wrote (author == "human").
Not eligible: an older curator memory (no via), and any learning an agent or a director wrote.
Priority when the limit binds: constraint > postmortem > decision > observation; within a category the
newer memory first. A line is never cut: no output line is a prefix of a record's line.
"""
import importlib

import pytest

from fakes import FakeEmbedder, bound_engine

pytestmark = pytest.mark.unit

PROJECT = "test"
MAX_LINE = 150
DAY = 86400.0


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


def select(records, **kw):
    return need("blast.memory.index", "select")(records, **kw)


def block(home, project=PROJECT):
    return need("blast.memory.index", "block")(home, project)


def rec(rid, category="constraint", *, via="audit", author="curator", created=1000.0, line=None, summary=None,
        origin="curator"):
    """A record shaped like an official memory. Audit-promoted unless ``via`` is None."""
    payload = {"origin": origin}
    if via:
        payload["via"] = via
    if line is not None:
        payload["index_line"] = line
    return {"id": rid, "category": category, "author": author, "created": created, "status": "ACTIVE",
            "summary": summary or f"Summary of {rid}.", "payload": payload, "project_id": PROJECT}


def line_of(rid, n=20, category="constraint"):
    """An index line of exactly ``n`` characters, starting with the memory's id."""
    head = f"- {rid} "
    return (head + "x" * max(0, n - len(head)))[:n]


# -- which memories are listed ----------------------------------------------------------------------

def test_only_audited_and_human_written_memories_are_listed():
    records = [
        rec("e_audited", via="audit", author="curator", line="- Redis listens on 6380"),
        rec("e_human", via=None, author="human", summary="The team keeps the queue at four workers."),
        rec("e_legacy", via=None, author="curator", origin="curator", line="- Old curator line"),
        rec("e_agent", via=None, author="agent", line="- Agent learning"),
        rec("e_director", via=None, author="claude-planner", line="- Director learning"),
    ]
    text = "\n".join(select(records))
    assert "e_audited" in text and "Redis listens on 6380" in text
    assert "e_human" in text and "four workers" in text
    assert "e_legacy" not in text and "Old curator line" not in text
    assert "e_agent" not in text and "Agent learning" not in text
    assert "e_director" not in text and "Director learning" not in text


def test_a_human_memory_with_an_index_line_uses_that_line():
    records = [rec("e_h", via=None, author="human", summary="Long summary.", line="- Short human line")]
    assert any("Short human line" in l for l in select(records))


# -- limits: 40 lines, 6000 characters, a line at most 150 -------------------------------------

def test_at_most_forty_lines_are_listed():
    records = [rec(f"e_{i:03d}", created=1000.0 + i, line=line_of(f"e_{i:03d}", 20)) for i in range(60)]
    lines = select(records)
    assert len(lines) == 40


def test_the_total_stays_within_6000_characters():
    # 40 lines of 150 characters with newlines are 6039 characters: the character limit must bind
    records = [rec(f"e_{i:03d}", created=1000.0 + i, line=line_of(f"e_{i:03d}", MAX_LINE)) for i in range(60)]
    lines = select(records)
    assert len("\n".join(lines)) <= 6000
    assert 0 < len(lines) < 40, "the character limit must bind before the 40-line limit"


def test_no_line_is_longer_than_150_characters():
    records = [rec("e_ok", line=line_of("e_ok", 100))]
    for line in select(records):
        assert len(line) <= MAX_LINE, line


def test_a_line_over_150_characters_is_left_out_and_never_cut():
    long_line = line_of("e_long", 170)
    lines = select([rec("e_long", line=long_line), rec("e_ok", line=line_of("e_ok", 100))])
    assert all(len(l) <= MAX_LINE for l in lines)
    assert not any(l and long_line.startswith(l) for l in lines), "a cut prefix of a line was listed"
    assert any("e_ok" in l for l in lines), "a short line still makes the index"


# -- which lines are kept when the limit binds ------------------------------------------------------

def test_over_the_limit_constraints_come_before_postmortems_decisions_and_observations():
    records = []
    for i in range(30):  # oldest
        records.append(rec(f"e_c{i:02d}", "constraint", created=1000.0 + i, line=line_of(f"e_c{i:02d}", 30)))
    for i in range(30):
        records.append(rec(f"e_d{i:02d}", "decision", created=2000.0 + i, line=line_of(f"e_d{i:02d}", 30)))
    for i in range(30):  # newest
        records.append(rec(f"e_o{i:02d}", "observation", created=3000.0 + i, line=line_of(f"e_o{i:02d}", 30)))
    text = "\n".join(select(records))
    kept_constraints = sum(f"e_c{i:02d}" in text for i in range(30))
    assert kept_constraints == 30, "every constraint is kept before any decision or observation"
    assert "e_o" not in text, "observations come last and are dropped first"
    assert sum(f"e_d{i:02d}" in text for i in range(30)) == 10


def test_postmortem_ranks_between_constraint_and_decision():
    records = [rec("e_pm", "postmortem", created=1000.0, line=line_of("e_pm", 30)),
               rec("e_dec", "decision", created=9000.0, line=line_of("e_dec", 30))]
    lines = select(records, max_lines=1)
    assert len(lines) == 1 and "e_pm" in lines[0]


def test_within_a_category_the_newer_memory_wins():
    records = [rec(f"e_{i:02d}", "decision", created=1000.0 + i * DAY, line=line_of(f"e_{i:02d}", 30))
               for i in range(10)]
    lines = select(records, max_lines=3)
    assert [l.split()[1] for l in lines] == ["e_09", "e_08", "e_07"]


# -- project isolation, retirement, empty index (through the store) ---------------------------------

@pytest.fixture
def two_projects(tmp_path, monkeypatch):
    import blast.core as core_mod
    monkeypatch.setattr(core_mod, "default_embedder", lambda: FakeEmbedder(), raising=False)
    eng = bound_engine(tmp_path, FakeEmbedder())  # project "test"
    return tmp_path, eng


def audited(eng, mid, summary, line, project=PROJECT, category="constraint"):
    return eng.push_memory(summary, category, author="curator", project_id=project, memory_id=mid,
                           payload={"origin": "curator", "via": "audit", "index_line": line})


def test_a_memory_of_another_project_is_not_listed(two_projects):
    home, eng = two_projects
    audited(eng, "e_mine", "Redis runs on port 6380 in this repo.", "- Redis on 6380", project=PROJECT)
    audited(eng, "e_theirs", "The other repo uses port 9000.", "- Other repo on 9000", project="other")
    text = block(home, PROJECT)
    assert "e_mine" in text and "e_theirs" not in text
    other = block(home, "other")
    assert "e_theirs" in other and "e_mine" not in other


def test_a_retired_memory_is_gone_at_the_next_read(two_projects):
    home, eng = two_projects
    audited(eng, "e_old", "The cache TTL is 30 seconds.", "- Cache TTL 30 seconds")
    assert "e_old" in block(home, PROJECT)
    eng.supersede_memory("e_old", reason="no longer true")
    assert "e_old" not in block(home, PROJECT)


def test_a_replaced_memory_is_gone_and_its_replacement_is_listed(two_projects):
    home, eng = two_projects
    audited(eng, "e_v1", "The cache TTL is 30 seconds.", "- Cache TTL 30 seconds")
    eng.replace_memory("e_v1", "The cache TTL is 60 seconds.")
    text = block(home, PROJECT)
    assert "e_v1" not in text and "60 seconds" in text


def test_an_empty_index_adds_nothing_to_a_prompt(tmp_path, monkeypatch):
    import blast.core as core_mod
    monkeypatch.setattr(core_mod, "default_embedder", lambda: FakeEmbedder(), raising=False)
    bound_engine(tmp_path, FakeEmbedder())
    assert block(tmp_path, PROJECT) == ""


def test_an_index_with_only_ineligible_memories_adds_nothing_to_a_prompt(two_projects):
    home, eng = two_projects
    eng.push_memory("A director's learning.", "decision", author="claude-planner", project_id=PROJECT,
                    memory_id="e_dir")
    assert block(home, PROJECT) == ""
