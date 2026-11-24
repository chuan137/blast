"""The generation-2 record schemas (projects-plan.md Phase 3, rows 3.9-3.12; work-item-forms.md §4,
projects.md §4.8): tasks and items declare title / goal / constraints / refs, an ITEM has no payload and
carries ``why`` only on a director item, message summaries are {title, points}, refs are typed."""
import io

import pytest

from blast.cli import main
from blast.cli import style
from blast.core.common import (CONSTRAINT_MAX_CHARS, CONSTRAINTS_MAX_CHARS, GOAL_MAX_CHARS,
                               GOAL_PARAGRAPH_MAX_CHARS, MSG, new_record, parse_ref, split_summary,
                               summary_text, validate_constraints, validate_goal, validate_refs,
                               validate_summary)
from blast.core.items import Item
from fakes import FakeEmbedder, bound_engine


# -- typed refs ------------------------------------------------------------------------------

@pytest.mark.parametrize("text, ref", [
    ("t12", {"type": "task", "value": "t12"}),
    ("t12.3", {"type": "record", "value": "t12.3"}),
    ("t12#3", {"type": "record", "value": "t12#3"}),
    ("e_a1b2c3", {"type": "memory", "value": "e_a1b2c3"}),
    ("https://example.com/x", {"type": "url", "value": "https://example.com/x"}),
    ("docs/design/projects.md", {"type": "file", "value": "docs/design/projects.md"}),
    ("refs/t12/t12.3-handoff.md", {"type": "file", "value": "refs/t12/t12.3-handoff.md"}),
    ("MEMORY.md", {"type": "file", "value": "MEMORY.md"}),
    ("#128", {"type": "pr", "value": "#128"}),
    ("pr:128", {"type": "pr", "value": "#128"}),
    ("commit:c053ee5", {"type": "commit", "value": "c053ee5"}),
    ("follow-up:t46", {"type": "task", "value": "t46", "relation": "follow-up"}),
    ("spec:docs/x.md", {"type": "file", "value": "docs/x.md", "relation": "spec"}),
    ("replaces:commit:abc123", {"type": "commit", "value": "abc123", "relation": "replaces"}),
])
def test_parse_ref_types_the_clis_shorthand(text, ref):
    assert parse_ref(text) == ref


def test_parse_ref_takes_a_project_prefix_for_a_project_and_refuses_an_empty_ref():
    assert parse_ref("blast:t12", projects=["blast"]) == {"type": "task", "value": "blast:t12"}
    assert parse_ref("blast:t12.3", projects=["blast"]) == {"type": "record", "value": "blast:t12.3"}
    assert parse_ref("other:refs/t1/x.md", projects=["other"]) == {"type": "file", "value": "other:refs/t1/x.md"}
    with pytest.raises(ValueError, match="empty"):
        parse_ref("  ")


def test_validate_refs_takes_typed_objects_only_and_merges_a_repeat():
    assert validate_refs(None) == []
    got = validate_refs([{"type": "file", "value": " docs/x.md "}, {"type": "file", "value": "docs/x.md", "relation": "spec"},
                         {"type": "task", "value": "t1"}])
    assert got == [{"type": "file", "value": "docs/x.md", "relation": "spec"}, {"type": "task", "value": "t1"}]
    for bad, msg in (([" t1"], "must be an object"), ([{"type": "doc", "value": "x"}], "ref type must be one of"),
                     ([{"type": "file", "value": ""}], "needs a value"),
                     ([{"type": "file", "value": "x", "kind": "y"}], "unknown fields"),
                     ([{"type": "task", "value": "t1", "relation": "Follow Up"}], "relation must be a lowercase word"),
                     ("t1", "must be a list")):
        with pytest.raises(ValueError, match=msg):
            validate_refs(bad)


# -- structured summaries --------------------------------------------------------------------

def test_split_summary_takes_line_one_as_the_title_and_the_rest_as_points():
    assert split_summary("Done.\n\n- first\n* second\n1. third\n", ["fourth"]) == {
        "title": "Done.", "points": ["first", "second", "third", "fourth"]}
    assert split_summary("> [[refs/a.md]] · L3\n> quoted\n\nUse it.") == {
        "title": "> [[refs/a.md]] · L3", "points": ["> quoted", "Use it."]}
    # a quote reads back as written; any other point is a list line
    assert summary_text(split_summary("> [[refs/a.md]] · L3\n> quoted\n\nUse it.")) == "> [[refs/a.md]] · L3\n> quoted\n- Use it."


def test_validate_summary_bounds_the_title_and_points():
    assert validate_summary({"title": " Pass ", "points": [" a ", ""]}) == {"title": "Pass", "points": ["a"]}
    assert validate_summary({"title": "Pass"}) == {"title": "Pass", "points": []}
    for bad, msg in (("Pass", "must be an object"), ({"title": ""}, "needs a title"),
                     ({"title": "a\nb"}, "one line"), ({"title": "x" * 161}, "max 160"),
                     ({"title": "t", "points": "p"}, "list of strings"), ({"title": "t", "points": ["p" * 301]}, "over 300"),
                     ({"title": "t", "points": ["p" * 300] * 5}, "max 1500"), ({"title": "t", "text": "x"}, "unknown fields")):
        with pytest.raises(ValueError, match=msg):
            validate_summary(bad)


def test_new_record_needs_a_structured_summary_on_messages_that_say_something():
    for action in ("REPORT", "RESOLVE_TASK", "BLOCKED", "HUMAN_REPLY", "DROP", "CHECKPOINT", "YIELD"):
        with pytest.raises(ValueError, match="needs a summary"):
            new_record(MSG, action, "t1.2", "t1", author="a")
        with pytest.raises(ValueError, match="must be an object"):
            new_record(MSG, action, "t1.2", "t1", author="a", summary="plain text")
    rec = new_record(MSG, "REPORT", "t1.2", "t1", author="a", summary={"title": "Done"},
                     refs=[{"type": "record", "value": "t1.1"}])
    assert rec["summary"] == {"title": "Done", "points": []} and rec["refs"] == [{"type": "record", "value": "t1.1"}]


# -- the declaration a task and an item share ------------------------------------------------

def test_an_item_declares_like_a_task_and_has_no_payload_target_or_summary():
    rec = new_record(MSG, "ITEM", "t1.1", "t1", author="a", key="k", title=" Do it ", goal="", constraints=[], refs=[])
    assert rec["title"] == "Do it" and "goal" not in rec and "constraints" not in rec and "refs" not in rec
    for gone in ("payload", "target", "summary"):
        with pytest.raises(ValueError, match=f"ITEM has no {gone}"):
            new_record(MSG, "ITEM", "t1.1", "t1", author="a", key="k", title="Do it",
                       **{gone: {"title": "x"} if gone == "summary" else "x"})
    for title, msg in (("", "title is required"), ("a\nb", "one line"), ("x" * 121, "max 120")):
        with pytest.raises(ValueError, match=msg):
            new_record(MSG, "ITEM", "t1.1", "t1", author="a", key="k", title=title)


def test_item_fields_carry_why_only_on_a_director_item_and_refs_only_when_set():
    plain = Item("a", "Measure", "explorer", goal="the RSS", constraints=("a number",)).to_fields()
    assert (plain["title"], plain["goal"], plain["constraints"]) == ("Measure", "the RSS", ["a number"])
    assert "why" not in plain and "refs" not in plain and "payload" not in plain
    why = {"kind": "start", "blocked": [], "basis_id": "t1#1"}
    director = Item("planner@init", "Plan the task", "planner", why=why,
                    refs=({"type": "file", "value": "docs/x.md", "relation": "spec"},)).to_fields()
    assert director["why"] == why and director["refs"] == [{"type": "file", "value": "docs/x.md", "relation": "spec"}]
    assert Item.from_record(director).why == why


# -- the CLI's write boundary ----------------------------------------------------------------

@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.setattr("blast.cli._server_problem", lambda: None)
    for name in ("BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM", "BLAST_PLAN_ROLES", "BLAST_STEP", "CLAUDECODE", "BLAST_TURN"):
        monkeypatch.delenv(name, raising=False)

    def _run(*argv, item=None, stdin=None):
        if item is not None:
            monkeypatch.setenv("BLAST_ITEM", item)
        else:
            monkeypatch.delenv("BLAST_ITEM", raising=False)
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err
    return _run


def _last(engine, action, task="t1"):
    return [e for e in engine.get_blackboard_state(task)["entries"] if e.get("action") == action][-1]


def test_declare_and_report_write_the_declaration_points_and_typed_refs(run, engine, tmp_path):
    code, _, err = run("bb", "declare", "Swap the cache", "--goal", "Fit the 16 MB cap.", "--constraint", "RSS < 16 MB",
                       "--constraint", "tests pass", "--ref", "spec:docs/cache.md", "--ref", "t9")
    assert code == 0, err
    task = engine.get_blackboard_state("t1")
    assert (task["title"], task["goal"], task["constraints"], task["refs"]) == (
        "Swap the cache", "Fit the 16 MB cap.", ["RSS < 16 MB", "tests pass"],
        [{"type": "file", "value": "docs/cache.md", "relation": "spec"}, {"type": "task", "value": "t9"}])
    assert "target" not in _last(engine, "TASK_CREATED")
    assert run("bb", "add", "t1", "Measure the RSS", "--role", "explorer", "--key", "rss")[0] == 0
    note = tmp_path / "bench.txt"
    note.write_text("11.8 MB\n")
    code, _, err = run("bb", "report", "t1", "--summary", "LRU fits: 11.8 MB RSS", "--point", "measured on the trace",
                       "--point", "ARC is 2 MB more", "--ref", "commit:c053ee5", "--ref", "follow-up:t46",
                       "--attach", f"@{note}", "--field", "findings=11.8 MB", "--item", "rss")
    assert code == 0, err
    rep = _last(engine, "REPORT")
    assert rep["summary"] == {"title": "LRU fits: 11.8 MB RSS", "points": ["measured on the trace", "ARC is 2 MB more"]}
    assert rep["refs"][:2] == [{"type": "commit", "value": "c053ee5"}, {"type": "task", "value": "t46", "relation": "follow-up"}]
    assert rep["refs"][2]["type"] == "file" and rep["refs"][2]["value"].startswith("refs/t1/")
    assert (engine.refs_dir("t1") / rep["refs"][2]["value"].split("/", 2)[2]).read_text() == "11.8 MB\n"


def test_a_multi_line_summary_splits_and_a_long_title_is_refused(run, engine):
    assert run("bb", "declare", "T")[0] == 0
    assert run("bb", "add", "t1", "A", "--role", "explorer", "--key", "a")[0] == 0
    code, _, err = run("bb", "report", "t1", "--item", "a", "--summary", "-", "--field", "findings=f",
                       stdin="Done.\n\n- one\n- two\n")
    assert code == 0, err
    assert _last(engine, "REPORT")["summary"] == {"title": "Done.", "points": ["one", "two"]}
    assert run("bb", "add", "t1", "B", "--role", "explorer", "--key", "b")[0] == 0
    code, _, err = run("bb", "report", "t1", "--item", "b", "--summary", "x" * 161, "--field", "findings=f")
    assert code == 2 and "max 160" in err
    code, _, err = run("bb", "report", "t1", "--item", "b", "--point", "a detail", "--field", "findings=f")
    assert code == 2


def test_drop_and_resolve_take_a_summary_with_points(run, engine):
    assert run("bb", "declare", "T")[0] == 0
    assert run("bb", "add", "t1", "A", "--role", "explorer", "--key", "a")[0] == 0
    code, _, err = run("bb", "drop", "t1/a", "--summary", "Not needed", "--point", "the cache stays")
    assert code == 0, err
    assert _last(engine, "DROP")["summary"] == {"title": "Not needed", "points": ["the cache stays"]}
    code, _, err = run("bb", "resolve", "t1", "--outcome", "ABANDONED", "--summary", "Nothing to do", "--point", "a",
                       "--ref", "t1.1")
    assert code == 0, err
    res = _last(engine, "RESOLVE_TASK")
    assert res["summary"] == {"title": "Nothing to do", "points": ["a"]} and {"type": "record", "value": "t1.1"} in res["refs"]


def test_items_json_refuses_a_payload_and_takes_the_declaration(run, engine):
    assert run("bb", "declare", "T")[0] == 0
    assert run("bb", "add", "t1", "Parent", "--role", "explorer", "--key", "p")[0] == 0
    code, _, err = run("bb", "yield", "t1", "--item", "p", "--items",
                       '[{"key": "p/a", "title": "A", "role": "explorer", "payload": {"target": "x"}}]')
    assert code == 2 and "payload" in err
    code, _, err = run("bb", "yield", "t1", "--item", "p", "--items",
                       '[{"key": "p/a", "title": "A", "role": "explorer", "goal": "g", '
                       '"constraints": ["c"], "refs": [{"type": "task", "value": "t2", "relation": "follow-up"}]}]')
    assert code == 0, err
    rec = _last(engine, "ITEM")
    assert (rec["title"], rec["goal"], rec["constraints"], rec["refs"]) == (
        "A", "g", ["c"], [{"type": "task", "value": "t2", "relation": "follow-up"}])


# -- goal and constraints readability checks -------------------------------------------------

def test_validate_goal_bounds_total_length_and_paragraph_walls():
    assert validate_goal(None) == ""
    assert validate_goal("  \n ") == ""
    structured = (
        "Fix blocked item reporting.\n\n"
        "- " + "a" * 300 + "\n"
        "- " + "b" * 300 + "\n"
        "- " + "c" * 300
    )
    assert validate_goal(structured) == structured
    # Fenced code blocks bypass the per-paragraph cap (still subject to GOAL_MAX_CHARS)
    with_code = "Run:\n```sh\n" + "x" * (GOAL_PARAGRAPH_MAX_CHARS + 50) + "\n```"
    assert validate_goal(with_code) == with_code
    # Single prose wall (one line or hard-wrapped without blank lines/bullets) is rejected
    with pytest.raises(ValueError, match=f"max {GOAL_PARAGRAPH_MAX_CHARS}"):
        validate_goal("w " * (GOAL_PARAGRAPH_MAX_CHARS // 2 + 5))
    wrapped_wall = "\n".join(["word " * 16] * 6)  # ~480 chars joined into one paragraph
    with pytest.raises(ValueError, match=f"max {GOAL_PARAGRAPH_MAX_CHARS}"):
        validate_goal(wrapped_wall)
    # Single overlong bullet is also rejected
    with pytest.raises(ValueError, match=f"max {GOAL_PARAGRAPH_MAX_CHARS}"):
        validate_goal("- " + "b" * (GOAL_PARAGRAPH_MAX_CHARS + 1))
    # Total goal length cap
    too_long = "\n\n".join(["p" * 350] * 5)
    assert len(too_long) > GOAL_MAX_CHARS
    with pytest.raises(ValueError, match=f"max {GOAL_MAX_CHARS}"):
        validate_goal(too_long)


def test_validate_constraints_bounds_each_line_and_total():
    assert validate_constraints(None) == []
    assert validate_constraints([" a ", "", " b "]) == ["a", "b"]
    with pytest.raises(ValueError, match="list of strings"):
        validate_constraints("not a list")
    with pytest.raises(ValueError, match="one line"):
        validate_constraints(["line one\nline two"])
    with pytest.raises(ValueError, match=f"max {CONSTRAINT_MAX_CHARS}"):
        validate_constraints(["c" * (CONSTRAINT_MAX_CHARS + 1)])
    many = ["c" * CONSTRAINT_MAX_CHARS] * (CONSTRAINTS_MAX_CHARS // CONSTRAINT_MAX_CHARS + 1)
    with pytest.raises(ValueError, match=f"max {CONSTRAINTS_MAX_CHARS}"):
        validate_constraints(many)


def test_declare_and_add_refuse_unreadable_brief_without_burning_task_ids(run, engine):
    wall = "x" * (GOAL_PARAGRAPH_MAX_CHARS + 20)
    code, _, err = run("bb", "declare", "Wall task", "--goal", wall)
    assert code == 2 and f"max {GOAL_PARAGRAPH_MAX_CHARS}" in err
    assert engine.get_blackboard_state()["tasks"] == {}
    assert list(engine._bound().tasks_dir.iterdir()) == []

    code, _, err = run("bb", "declare", "Long constraint", "--constraint", "c" * (CONSTRAINT_MAX_CHARS + 1))
    assert code == 2 and f"max {CONSTRAINT_MAX_CHARS}" in err
    assert engine.get_blackboard_state()["tasks"] == {}

    # add --new with an invalid item constraint also leaves no orphan task behind
    code, _, err = run("bb", "add", "--new", "Quick fix", "--role", "explorer",
                       "--constraint", "c" * (CONSTRAINT_MAX_CHARS + 1))
    assert code == 2 and f"max {CONSTRAINT_MAX_CHARS}" in err
    assert engine.get_blackboard_state()["tasks"] == {}

    # A valid declare still claims t1 (no burned task id)
    structured_goal = "Lead sentence.\n\n- First point\n- Second point"
    code, _, err = run("bb", "declare", "Clean task", "--goal", structured_goal, "--constraint", "Tests pass")
    assert code == 0, err
    assert "t1" in engine.get_blackboard_state()["tasks"]

    # Adding an item with an overlong goal or multi-line constraint is refused (exit 3)
    code, _, err = run("bb", "add", "t1", "Bad item", "--role", "explorer", "--key", "bad", "--goal", wall)
    assert code == 3 and f"max {GOAL_PARAGRAPH_MAX_CHARS}" in err
    code, _, err = run("bb", "add", "t1", "Bad cons", "--role", "explorer", "--key", "bad2",
                       "--constraint", "one\ntwo")
    assert code == 3 and "one line" in err

    # bb show preserves newlines and indentation on multi-line goals
    code, out, err = run("bb", "show", "t1")
    assert code == 0, err
    assert "goal: Lead sentence.\n\n      - First point\n      - Second point" in out


def test_style_wrap_preserves_explicit_newlines_in_tty(monkeypatch):
    monkeypatch.setattr(style, "width", lambda: 50)
    monkeypatch.setattr(style, "enabled", lambda: False)
    lines = style.wrap("Lead line.\n\n- First bullet with enough words to wrap cleanly here.\n- Second.", "      ", "goal: ")
    assert lines[0] == "goal: Lead line."
    assert lines[1] == ""
    assert lines[2].startswith("      - First bullet")
    assert lines[3].startswith("        ")
    assert lines[-1] == "      - Second."
