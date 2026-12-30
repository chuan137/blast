"""The shared step-output formatter (docs/design/step-outputs-and-diff.md, Agent context): a step reads
like a commit (summary, then its recorded diff, form fields, handoff only when present), the same in
an item's first prompt, a reply's expansions, the director's item list and `blast bb show`."""
import pytest

from blast.agents import EXPLORER, PLANNER
from blast.agents.prompts import (after_lines, diff_line, expanded_lines, item_line, item_work, step_gits,
                                    step_output_lines, task_total, total_line)
from blast.agents.prompts import tests_line as _tests_line
from blast.core.items import Item, RoleTraits, items_of
from fakes import FakeEmbedder, bound_engine

ROLES = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), PLANNER: RoleTraits(directs="planned")}
GIT = {"files": ["blast/a.py", "tests/test_a.py"], "added": 42, "deleted": 7, "diff_ref": "refs/t1/impl.diff"}


def run(n, item, git=None):
    """An AGENT_STARTED / AGENT_FINISHED pair for ``item`` whose finish carries ``git``."""
    started = {"id": f"t1#r{n}", "action": "AGENT_STARTED", "kind": "event", "item": item, "author": "a"}
    finished = {"id": f"t1#f{n}", "action": "AGENT_FINISHED", "kind": "event", "started": started["id"],
                "outcome": "ok", "data": {"git": git} if git is not None else {}}
    return [started, finished]


def test_step_output_with_diff_form_and_handoff_in_commit_order():
    lines = step_output_lines({"summary": {"title": "Swap the cache.", "points": ["LRU fits."]}, "report": "t1.4",
                               "git": GIT, "form": {"findings": "11.8 MB", "n": 3},
                               "refs": [{"type": "record", "value": "t1.4"},
                                        {"type": "file", "value": "refs/t1.4-handoff.md"},
                                        {"type": "record", "value": "t1.2", "relation": "follow-up"}]})
    assert lines == ["    Swap the cache.", "    - LRU fits.",
                     "    diff: refs/t1/impl.diff (2 files, +42/-7)",
                     "    findings: 11.8 MB", "    n: 3",
                     "    handoff: refs/t1.4-handoff.md", "    refs: t1.2 (record, follow-up)"]


def test_step_output_without_diff_or_handoff_is_the_summary_alone():
    assert step_output_lines({"summary": {"title": "Nothing to change.", "points": []}}) == ["    Nothing to change."]
    assert step_output_lines({}) == ["    (no summary)"]
    # a step that changed no file: no diff line, no "+0"
    assert step_output_lines({"summary": {"title": "s", "points": []}, "git": {"files": [], "added": 0, "deleted": 0}}) == ["    s"]
    assert diff_line({"files": [], "diff_ref": "refs/t1/x.diff"}) is None
    assert diff_line({"files": ["a"], "added": 1}) is None   # no diff ref recorded
    assert diff_line({"files": ["a"], "added": 1, "deleted": 0, "diff_ref": "refs/t1/x.diff"}) == \
        "diff: refs/t1/x.diff (1 file, +1/-0)"


def test_step_gits_keeps_each_items_latest_finished_run_and_task_total_sums_them():
    entries = (run(1, "impl", {**GIT, "files": [{"path": "blast/a.py", "status": "modified", "added": 1, "deleted": 0}],
                               "added": 1, "deleted": 0, "base_tree": "x", "tree": "y"})
               + run(2, "impl", {**GIT, "files": [{"path": "blast/a.py"}, {"path": "tests/test_a.py"}], "tree": "z"})
               + run(3, "audit", {"files": [], "added": 0, "deleted": 0})
               + run(4, "fix", {"files": [{"path": "tests/test_a.py"}, {"path": "docs/x.md"}], "added": 3, "deleted": 1,
                                "diff_ref": "refs/t1/fix.diff"})
               + [{"id": "t1#r5", "action": "AGENT_STARTED", "item": "live"}])
    g = step_gits(entries)
    assert g["impl"] == {"files": ["blast/a.py", "tests/test_a.py"], "added": 42, "deleted": 7, "diff_ref": "refs/t1/impl.diff"}
    assert g["audit"] == {"files": [], "added": 0, "deleted": 0} and "live" not in g
    total = task_total(g)
    assert total == {"files": ["blast/a.py", "tests/test_a.py", "docs/x.md"], "added": 45, "deleted": 8, "steps": 2}
    assert total_line(total).startswith("task changes: 3 files, +45/-8 across 2 steps")
    assert task_total({"audit": g["audit"]}) is None and total_line(None) is None


@pytest.fixture
def e(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def _task_with_runs(e):
    e.declare_task(None, title="Pick a cache", auto=True)
    e.add_items("t1", [Item("impl", "Swap the cache", "implementer"), Item("audit", "Audit it", EXPLORER),
                       Item("check", "Check it", EXPLORER, after=("impl", "audit"))], roles=ROLES)
    rep = e.report_item("t1", "impl", "Swap to LRU: it fits the 16 MB cap.", roles=ROLES,
                        form={"tests": "pytest: 1 passed"})
    e.report_item("t1", "audit", "No change needed in the config.", refs=[{"type": "file", "value": "refs/audit.md"}], roles=ROLES,
                  form={"findings": "config is fine"})
    t = dict(e.get_blackboard_state()["tasks"]["t1"])
    t["entries"] = list(t["entries"]) + run(1, "impl", GIT) + run(2, "audit", {"files": [], "added": 0, "deleted": 0})
    return t, rep


def test_item_work_attaches_each_upstream_items_git_summary(e):
    t, rep = _task_with_runs(e)
    work = item_work(items_of(t["entries"])["check"], t)
    impl, audit = work["after"]
    assert impl["git"] == GIT and "git" in audit and not audit["git"]["files"]
    assert work["total"] == {"files": GIT["files"], "added": 42, "deleted": 7, "steps": 1}
    lines = after_lines(work["after"])
    text = "\n".join(lines)
    assert f"- `impl` (REPORT {rep}):\n    Swap to LRU: it fits the 16 MB cap.\n    diff: refs/t1/impl.diff (2 files, +42/-7)" in text
    assert "    findings: config is fine\n    output_lang: en\n    handoff: refs/audit.md" in text
    assert text.count("diff:") == 1   # the audit changed nothing: no diff line
    # the director's item list routes on summaries and stats
    impl_row = next(it for it in work["items"] if it["key"] == "impl")
    assert item_line(impl_row).endswith("\n    report: Swap to LRU: it fits the 16 MB cap.\n    diff: refs/t1/impl.diff (2 files, +42/-7)")
    assert "diff:" not in item_line(next(it for it in work["items"] if it["key"] == "audit"))


def test_reply_expansions_use_the_same_formatter(e):
    t, rep = _task_with_runs(e)
    e.reply_task("t1", "Compare with @impl.", item="check")
    t2 = dict(e.get_blackboard_state()["tasks"]["t1"])
    t2["entries"] = list(t2["entries"]) + run(1, "impl", GIT)
    work = item_work(items_of(t2["entries"])["check"], t2)
    exp = work["reply"]["expanded"]
    assert exp[0]["git"] == GIT
    assert expanded_lines(exp) == ["What the reply points at:", f"- `@impl`: the latest REPORT of `impl` ({rep}):",
                                   "    Swap to LRU: it fits the 16 MB cap.", "    diff: refs/t1/impl.diff (2 files, +42/-7)"]


def test_form_output_lines_render_fields_and_prefilled_next_without_report_skeleton():
    from blast.agents.prompts import form_output_lines
    form = [{"name": "verdict", "type": "choice", "required": True, "options": ["pass", "fail"], "label": "Does it pass?"},
            {"name": "findings", "type": "text", "label": "What you found."}]
    text = "\n".join(form_output_lines(form, "done"))
    assert "Form outputs" in text and "prefilled next =" in text
    assert "`verdict` (choice, required, one of pass/fail)" in text and "`findings` (text, optional)" in text
    assert "blast bb report" not in text and "<summary>" not in text
    assert "```bash" not in text and "Write one" not in text
    assert "Report skeleton" not in text and "leave them out of the summary" not in text


def test_a_zero_field_form_with_no_next_renders_no_form_lines():
    from blast.agents.prompts import form_output_lines
    assert form_output_lines([], None) == []


def test_upstream_results_and_yield_returns_share_one_shape():
    from blast.agents.prompts import yield_lines
    from blast.core.items import branch_returns, item_result
    from fakes import patches_for
    entries = [
        {"id": "t1.1", "action": "ITEM", "key": "c", "title": "c", "role": None},
        {"id": "t1.2", "action": "ITEM", "key": "a", "title": "a", "role": "explorer", "parent": "c"},
        {"id": "t1.3", "action": "REPORT", "item": "a", "summary": {"title": "Found.", "points": []},
         "refs": [{"type": "record", "value": "t1.1"}],
         "form": {"findings": "f"}, "next": ["done"]}]
    t = {"entries": entries, "patches": patches_for(entries)}
    shape = {"summary": {"title": "Found.", "points": []}, "refs": [{"type": "record", "value": "t1.1"}],
             "form": {"findings": "f"}}
    assert item_result(t, "a") == shape and branch_returns(t, "c") == {"a": shape}
    assert "Yield done:" in "\n".join(yield_lines(branch_returns(t, "c"), True))


# -- planner reply turns (docs/design/interactive-planner.md §4) -------------------------------------

def _planner_ctx(e, resume, text, side=None):
    """A planner whose first turn ran, then ``impl`` reported, then a person messaged it."""
    from pathlib import Path

    from blast.agents.runner import RunAssignment
    from blast.agents.runner import RunContext
    e.declare_task(None, title="Pick a cache")
    e.add_items("t1", [Item("impl", "Swap the cache", "implementer"), Item("audit", "Audit it", EXPLORER)], roles=ROLES)
    e.message_planner("t1", "Start with the audit.")
    run = e.start_run("t1", "planner", lambda t, ts: {"pid": 999999, "session_id": "s"}, timeout=60, item="planner@1")
    e.report_item("t1", "planner@1", "Filed the audit.", roles=ROLES)
    e.finish_run("t1", run["id"], "ok")
    e.report_item("t1", "impl", "Swapped to LRU.", roles=ROLES, form={"tests": "pytest: 1 passed"})
    e.message_planner("t1", text, side=side)
    t = e.get_blackboard_state()["tasks"]["t1"]
    work = RunAssignment(task="t1", cwd="/c", work=item_work(items_of(t["entries"])["planner@2"], t), item="planner@2").work
    return RunContext(home=Path("/h"), project="p", task="t1", role="planner", author="a", cwd="/c", work=work,
                      session_id="sid", resume=resume, item="planner@2")


def test_resumed_planner_reply_turn_sends_the_message_and_what_changed_since(e):
    from blast.agents.prompts import director_prompt
    ctx = _planner_ctx(e, True, "Is the cache change ready? See @impl.")
    out = director_prompt(ctx)
    assert "Is the cache change ready? See @impl." in out
    assert "`@impl`" in out and "Swapped to LRU." in out        # the @item expansion
    assert "changed since your last turn" in out and "`impl`" in out
    assert "`audit`" not in out                                  # unchanged items are not repeated
    assert "Pick a cache" not in out                             # the session knows the task
    # the resumed turn does not repeat the answer rule: the system prompt carries it
    assert "<turn_requirement>" not in out and "discussion-only" not in out


def test_fresh_planner_reply_turn_sends_the_whole_task_and_allows_a_discussion_only_report(e):
    from blast.agents.prompts import director_prompt
    ctx = _planner_ctx(e, False, "Is the cache change ready?")
    out = director_prompt(ctx)
    assert "Pick a cache" in out and "`impl`" in out and "`audit`" in out
    assert "Is the cache change ready?" in out
    assert "discussion-only REPORT is valid" in out


@pytest.mark.parametrize("resume", [False, True])
def test_message_turn_owns_its_prompt_references_and_close_request(e, resume):
    from blast.agents.prompts import director_prompt
    text = "Wrap up @impl."
    out = director_prompt(_planner_ctx(e, resume, text, side="close"))
    assert 'item="planner@2"' in out and 'kind="message"' in out
    assert out.count(text) == 1 and "`@impl`" in out and "Swapped to LRU." in out
    assert "requested that you close this task" in out


def test_worker_system_prompt_says_a_new_report_supersedes_the_earlier_one():
    import re

    from blast.agents.prompts import read_prompt
    text = read_prompt("WORKER.md")
    assert re.search(r"(?i)new REPORT[^.\n]*supersede", text), "WORKER.md must state that a new REPORT supersedes"


def test_planner_system_prompt_states_discussion_only_report_and_no_close_unless_asked():
    import re

    from blast.agents.prompts import read_prompt
    text = read_prompt("planner", "ROLE.md")
    assert re.search(r"(?i)discussion-only REPORT[^.\n]*valid", text), "planner prompt must say a discussion-only REPORT is valid"
    assert re.search(r"(?i)(not|never)[^\n]{0,12}`--close`[^\n]*(unless|until)|unless[^\n]{0,80}asked[^\n]{0,80}--close",
                     text), "planner prompt must say not to --close unless asked (or the item is final)"


def test_planner_step_prompt_teaches_incremental_planning_and_human_confirmed_closing():
    from blast.agents.prompts import read_prompt
    text = read_prompt("planner", "ROLE.md")
    assert "Multi-step planning" in text and "One phase at a time" not in text
    assert "NEVER** pre-file" not in text
    assert "Linear pipeline with auto-close" not in text
    assert "blast bb ask" in text and "**MUST NOT** `--close RESOLVED`" in text


def test_item_gits_latest_cumulative_run_wins_and_a_legacy_empty_turn_keeps_the_earlier_diff():
    from blast.core.runs import item_gits
    a = {"files": [{"path": "a.py"}], "added": 1, "deleted": 0, "diff_ref": "refs/t/x.diff"}
    legacy_empty = {"files": [], "added": 0, "deleted": 0}
    reverted = {"files": [], "added": 0, "deleted": 0, "turn_files": 1}
    assert item_gits(run(1, "x", a) + run(2, "x", legacy_empty))["x"] == a
    assert item_gits(run(1, "x", a) + run(2, "x", reverted))["x"] == reverted


def test_stored_file_form_values_show_path_preview_and_keep_tests_line():
    plain = "\n".join(after_lines([{"key": "map", "summary": {"title": "done"}, "refs": [],
                                    "form": {"findings": {"type": "file", "value": "refs/t1/map-1-findings.md"}, "scope": "x"}}]))
    assert "findings: refs/t1/map-1-findings.md" in plain and '"type"' not in plain

    value = {"type": "file", "value": "refs/t1/a-1-findings.md", "preview": "First paragraph.", "chars": 900}
    lines = step_output_lines({"summary": {"title": "s", "points": []}, "form": {"findings": value}})
    assert "\n".join(lines) == "    s\n    findings: refs/t1/a-1-findings.md (900 chars)\n      First paragraph."

    form = {"tests": {"type": "file", "value": "refs/t1/a-1-tests.md", "chars": 400,
                      "preview": "ran it\ntests: refs/t1/impl.tests.json"},
            "test_stats": "3 passed"}
    assert _tests_line(form) == "tests: refs/t1/impl.tests.json (3 passed)"
    out = "\n".join(step_output_lines({"summary": {"title": "s", "points": []}, "form": form}))
    assert "tests: refs/t1/a-1-tests.md (400 chars)" in out and "      ran it" in out


def test_tests_line_sits_beside_diff_and_needs_a_tests_ref():
    form = {"tests": "pytest -q: 3 passed\ntests: refs/t1/impl.tests.json", "test_stats": "3 passed, 0 failed"}
    assert _tests_line(form) == "tests: refs/t1/impl.tests.json (3 passed, 0 failed)"
    assert _tests_line({"tests": "tests: refs/t1/impl.tests.json"}) == "tests: refs/t1/impl.tests.json"
    assert _tests_line({"tests": "8 passed by hand", "test_stats": "8 passed"}) is None
    assert _tests_line(None) is None
    out = {"summary": {"title": "s", "points": []}, "form": form,
           "git": {"files": ["a"], "added": 1, "deleted": 0, "diff_ref": "refs/t1/impl.diff"}}
    lines = step_output_lines(out)
    assert lines[1].startswith("    diff: ") and lines[2] == "    tests: refs/t1/impl.tests.json (3 passed, 0 failed)"


# -- resumed and fresh continuation turns ----------------------------------------------------

def _continuing(e, resume, reported, handoff):
    """The prompt of an implementer item that yielded ``impl/try`` and was replied to; ``handoff``:
    it is also handed a delegate's verdict."""
    from pathlib import Path

    from blast.agents.prompts import worker_prompt
    from blast.agents.runner import RunContext
    e.declare_task(None, title="Pick a cache")
    e.add_items("t1", [Item("impl", "Swap the cache", "implementer")], roles=ROLES)
    work = item_work(items_of(e.get_blackboard_state()["tasks"]["t1"]["entries"])["impl"],
                     e.get_blackboard_state()["tasks"]["t1"])
    work.update(
        reported=reported,
        yielded={"impl/try": {"summary": {"title": "Tried.", "points": []}, "refs": [], "form": {}}},
        yield_info={"id": "t1.9", "omitted": False, "children": {
            "impl/try": {"title": "Try LRU", "input_prompt": "Try LRU\n\nMeasure it.", "choices": {"verdict": ["pass", "fail"]}}}},
        reply={"text": "Keep going.", "pending": True, "ran": True},
        handoff={"impl/review": {"form": {"findings": "bug"}}} if handoff else None)
    return worker_prompt(RunContext(home=Path("/h"), project="p", task="t1", role="implementer", author="a",
                                    cwd="/c", work=work, session_id="sid", resume=resume, item="impl"))


@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("reported", [True, False])
@pytest.mark.parametrize("handoff", [True, False])
def test_continuation_prompts(e, resume, reported, handoff):
    out = _continuing(e, resume, reported, handoff)
    assert "<turn_action>" not in out and "Try LRU" in out and "Keep going." in out
    assert ("<handoff_return>" in out) == handoff
    assert ("Measure it." in out) == (not resume) and ("choices: verdict=[pass/fail]" in out) == (not resume)
    assert ("Yield (t1.9) done:" in out) == resume
    assert ("Pick a cache" not in out)
    assert ("<input_prompt>" in out) == (not resume)
    if resume:
        assert "Finish with" not in out and "supersedes" not in out
        assert out.endswith("</person_reply>")


def test_a_resumed_handoff_alone_has_no_closing_tail():
    from pathlib import Path

    from blast.agents.prompts import worker_prompt
    from blast.agents.runner import RunContext
    for reported in (True, False):
        work = {"task": {}, "reported": reported, "handoff": {"impl/review": {"form": {"findings": "bug"}}}}
        ctx = RunContext(home=Path("/h"), project="p", task="t1", role="implementer", author="a", cwd="/c",
                         work=work, session_id="sid", resume=True, item="impl")
        out = worker_prompt(ctx)
        assert out.startswith("<handoff_return") and out.endswith("</handoff_return>")
        assert "Finish with" not in out and "supersedes" not in out


def test_yield_lines_keeps_the_declined_blocked_and_dropped_paragraphs():
    from blast.agents.prompts import yield_lines
    text = "\n".join(yield_lines({"a": {"declined": True}, "b": {"blocked": True}, "c": {"dropped": True}}, True,
                                 {"omitted": True}))
    assert all(s in text for s in ("marked declined", "marked blocked", "marked dropped", "Not listed:"))


def test_yield_info_names_the_returned_children_and_does_not_count_a_delegate_as_omitted():
    from blast.agents.prompts import _yield_info
    from fakes import patches_for
    entries = [{"id": "t1.1", "action": "ITEM", "key": "c", "title": "c", "role": None},
               {"id": "t1.2", "action": "ITEM", "key": "a", "title": "Try it", "role": "explorer", "parent": "c",
                "goal": "Measure."}]
    t = {"entries": entries, "patches": patches_for(entries)}
    info = _yield_info(t, "c", {"a": {}})
    assert info["children"]["a"]["title"] == "Try it" and info["children"]["a"]["input_prompt"] == "Try it\n\nMeasure."
    assert info["omitted"] is False and _yield_info(t, "c", {})["omitted"] is True


def test_a_merged_wake_tells_the_planner_to_answer_with_answer_not_item_or_drop():
    from blast.agents.runner import RunContext
    from pathlib import Path
    from blast.agents.prompts import director_prompt
    why = {"kind": "route_stop", "stops": [{"key": "ex", "kind": "dead_end"}],
           "guides": [{"key": "impl/design", "parent": "impl", "title": "how?"}]}
    ctx = RunContext(home=Path("/h"), project="p", task="t1", role="planner", author="a", cwd="/c",
                     work={"why": why, "task": {}, "items": []}, session_id="sid", resume=False, item="planner@2")
    out = director_prompt(ctx)
    assert "--answer <REQUEST_KEY>" in out
    assert "--item <REQUEST_KEY>" not in out and "--drop <WORKER_KEY>" not in out


def test_report_refs_keep_deliveries_without_repeating_git_or_stored_fields():
    diff, notes = "refs/t1/impl.diff", "refs/t1/notes.md"
    out = {"git": {"diff_ref": diff, "files": ["a"]}, "form": {"notes": {"type": "file", "value": notes}},
           "refs": [{"type": "file", "value": diff}, {"type": "file", "value": notes},
                    {"type": "pr", "value": "#128"}, {"type": "commit", "value": "abc1234"}]}
    text = "\n".join(step_output_lines(out))
    assert text.count(diff) == text.count(notes) == 1
    assert "#128 (pr), abc1234 (commit)" in text


@pytest.mark.parametrize("resume", [True, False])
def test_only_a_fresh_run_is_told_what_the_item_reported_before(resume):
    from pathlib import Path

    from blast.agents.prompts import worker_prompt
    from blast.agents.runner import RunContext
    work = {"task": {}, "item": "impl", "handoff": {"impl/review": {"form": {"findings": "bug"}}},
            "previous": {"item": "impl", "report": "t1.4", "summary": {"title": "Swapped the cache.", "points": []}}}
    out = worker_prompt(RunContext(home=Path("/h"), project="p", task="t1", role="implementer", author="a",
                                   cwd="/c", work=work, session_id="sid", resume=resume, item="impl"))
    assert ("your own REPORT t1.4 | your previous turn | Swapped the cache." in out) == (not resume)


@pytest.mark.parametrize("kind", ["drained", "route_stop", "stuck"])
def test_resumed_director_wake_uses_delta_and_omits_repeated_context(e, kind):
    from pathlib import Path

    from blast.agents.prompts import director_prompt
    from blast.agents.runner import RunContext
    e.declare_task(None, title="Pick a cache", goal="land one", auto=True, max_cost_usd=5.0)
    e.add_items("t1", [Item("a", "Measure A", EXPLORER), Item("b", "Measure B", EXPLORER)], roles=ROLES)
    e.report_item("t1", "a", "A done.", roles=ROLES, form={"findings": "12 MB"})
    t = e.get_blackboard_state()["tasks"]["t1"]
    work = {
        "kind": "item", "item": "planner@2", "task": {"title": "Pick a cache", "goal": "land one"},
        "why": {"kind": kind, "blocked": [], "dead_ends": []},
        "items": [{"key": "a", "role": EXPLORER, "state": "done", "title": "Measure A", "result": "A done."},
                  {"key": "b", "role": EXPLORER, "state": "ready", "title": "Measure B"}],
        "changed": ["a"],
        "spend": {"cost_usd": 0.42, "max_cost_usd": 5.0},
    }
    resumed = director_prompt(RunContext(home=Path("/h"), project="p", task="t1", role=PLANNER, author="a",
                                         cwd="/c", work=work, session_id="sid", resume=True, item="planner@2"))
    assert "<assignment " in resumed and f'kind="{kind}"' in resumed
    assert "<wake_reason" in resumed and "Spend: $0.42 of $5.00" in resumed
    assert "<changed_items>" in resumed and "`a`" in resumed and "`b`" not in resumed
    assert "<task_context" not in resumed and "<task_items" not in resumed
    assert "<output_form" not in resumed and "<turn_requirement>" not in resumed

    fresh = director_prompt(RunContext(home=Path("/h"), project="p", task="t1", role=PLANNER, author="a",
                                       cwd="/c", work=work, session_id="sid", resume=False, item="planner@2"))
    assert "<task_context" in fresh and "<task_items" in fresh and "<turn_requirement>" in fresh
    assert "Pick a cache" in fresh and "`b`" in fresh


@pytest.mark.parametrize(("kind", "final", "guides", "expected"), [
    ("guidance", False, [{"key": "impl/guide", "parent": "impl", "title": "How?"}], "--answer <REQUEST_KEY>"),
    ("route_stop", False, [{"key": "impl/guide", "parent": "impl", "title": "How?"}], "--answer <REQUEST_KEY>"),
    ("over_budget", True, [], "your REPORT must close the task"),
])
def test_resumed_director_wake_keeps_mandatory_requirements_for_final_and_guides(kind, final, guides, expected):
    from pathlib import Path

    from blast.agents.prompts import director_prompt
    from blast.agents.runner import RunContext
    work = {
        "kind": "item", "item": "planner@3", "task": {"title": "T"}, "final": final,
        "why": {"kind": kind, "guides": guides},
        "items": [], "changed": [],
        "spend": {"cost_usd": 5.0, "max_cost_usd": 5.0},
    }
    out = director_prompt(RunContext(home=Path("/h"), project="p", task="t1", role=PLANNER, author="a",
                                     cwd="/c", work=work, session_id="sid", resume=True, item="planner@3"))
    assert "<task_context" not in out and "<task_items" not in out
    assert "<turn_requirement>" in out and expected in out
    assert "Spend: $5.00 of $5.00" in out


def test_role_prompts_drop_report_code_blocks_while_worker_md_and_stop_hook_keep_doc_example(e):
    from blast.agents.prompts import read_prompt
    from blast.setup.fleet import builtin_coding_fleet
    from blast.harness.hooks import item_owed
    for role in ("implementer", "reviewer", "explorer", "tester", "planner"):
        text = read_prompt(role, "ROLE.md")
        assert "blast bb report --form -" not in text
        assert "blast bb report --close" not in text
        assert "blast bb report --summary" not in text
    assert "blast bb report --form -" in read_prompt("WORKER.md")
    assert "blast bb show" in read_prompt("WORKER.md")
    e.declare_task(None, title="T", auto=True)
    e.add_items("t1", [Item("ex", "Inspect", EXPLORER)], roles=ROLES)
    t = e.get_blackboard_state()["tasks"]["t1"]
    owed = item_owed(t, "t1", "ex", roles=ROLES, templates=builtin_coding_fleet().templates())
    assert owed is not None and "blast bb report --form - <<'EOF'" in owed and "<findings>" in owed


# -- the memory index in the system prompts (feature): off is byte-identical, on adds the index -----

from dataclasses import replace as _replace  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

from index_fakes import INDEX_LINE, add_index_memory, set_index_inject  # noqa: E402
from blast.agents.prompts import comment_system, worker_system  # noqa: E402
from blast.agents.roles import director_system  # noqa: E402
from blast.setup import config  # noqa: E402
from blast.setup.fleet import builtin_coding_fleet  # noqa: E402
from fakes import TEST_PROJECT  # noqa: E402


def _ctx(home, *, comment=False):
    from blast.agents.runner import RunContext
    work = ({"kind": "comment", "item": "ask1", "question": "Q?", "by": "planner@t1.1",
             "reply": {"reply": "t1.9", "text": "A?", "author": "human", "fresh": True, "refs": [], "earlier": []}}
            if comment else {"kind": "item", "item": "x", "title": "X"})
    return RunContext(home=_Path(home), project=TEST_PROJECT, task="t1", role="explorer", author="claude-explorer",
                      cwd="/c", work=work, session_id="s", resume=False, item="ask1" if comment else "x")


def _system_of(builder, home, *, comment=False):
    if builder == "worker":
        return worker_system(_ctx(home), "explorer")
    if builder == "comment":
        return comment_system(_ctx(home, comment=True))
    fleet = builtin_coding_fleet()
    roles = {"explorer": RoleTraits(), "planner": RoleTraits(directs="planned")}
    return director_system(_replace(_ctx(home), role="planner"), fleet.roles["planner"], roles, fleet=fleet)


def _indexed_home(tmp_path, *, memory=True, switch=None):
    from fakes import FakeEmbedder, bound_engine
    eng = bound_engine(str(tmp_path), FakeEmbedder())  # registers project "test"
    if memory:
        add_index_memory(eng, TEST_PROJECT)
    if switch is not None:
        set_index_inject(tmp_path, switch)
    return tmp_path


@pytest.mark.feature
def test_the_index_switch_defaults_to_off(tmp_path):
    resolved = config.resolve(config.read_config(tmp_path))
    assert "ltm.index_inject" in resolved, "the setting ltm.index_inject does not exist yet"
    assert resolved["ltm.index_inject"] == (False, "default")


@pytest.mark.feature
@pytest.mark.parametrize("builder", ["worker", "director", "comment"])
def test_with_the_switch_off_a_system_prompt_is_the_same_bytes_as_without_any_memory(tmp_path, builder):
    with_memory = tmp_path / "with-memory"
    without = tmp_path / "without-memory"
    with_memory.mkdir()
    without.mkdir()
    _indexed_home(with_memory, memory=True, switch=False)
    _indexed_home(without, memory=False, switch=None)
    off = _system_of(builder, with_memory)
    assert off == _system_of(builder, without)
    assert INDEX_LINE not in off


@pytest.mark.feature
@pytest.mark.parametrize("builder", ["worker", "director", "comment"])
def test_with_the_switch_on_each_system_prompt_carries_the_index(tmp_path, builder):
    _indexed_home(tmp_path, memory=True, switch=True)
    assert INDEX_LINE in _system_of(builder, tmp_path)


@pytest.mark.feature
@pytest.mark.parametrize("builder", ["worker", "director", "comment"])
def test_an_empty_index_adds_no_prompt_content_even_when_switched_on(tmp_path, builder):
    on_empty = tmp_path / "on-empty"
    off_empty = tmp_path / "off-empty"
    on_empty.mkdir()
    off_empty.mkdir()
    _indexed_home(on_empty, memory=False, switch=True)
    _indexed_home(off_empty, memory=False, switch=False)
    assert _system_of(builder, on_empty) == _system_of(builder, off_empty)
    assert "e_index_redis" not in _system_of(builder, on_empty)


def test_t229_seat5_resumed_implementer_focus_first_no_duplicates(tmp_path):
    """Regression (t229 seat-5): ruling + handoff_return precede materials, no raw JSON, no 3x finding
    duplication, no self-report / wake-shell / unchanged upstream / branch history / double omitted."""
    from pathlib import Path
    from blast.agents.prompts import worker_prompt
    from blast.agents.runner import RunAssignment, RunContext
    from blast.core.ref_header import document
    from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    roles = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), "reviewer": RoleTraits(),
             "planner": RoleTraits(directs="planned")}
    eng.declare_task("t229", title="Lead seat", auto=True)
    eng.add_items("t229", [
        Item("seat-red", "Red tests", EXPLORER),
        Item("seat", "Implement seat", "implementer", after=("seat-red",)),
        Item("mutex", "Implement mutex", "implementer"),
        Item("lead-backbone/review", "Review", "reviewer"),
    ], roles=roles)
    refs = eng.refs_dir("t229")
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "planner@6-1-notes.md").write_text(
        document("seat 最后一次返工的范围与验收", "成员表保存失败时恢复任务设置", "BODY-NOTES"))
    (refs / "lead-backbone_review-2-findings.md").write_text(
        document("接管仍可能只完成一半", "本轮阻塞点是成员保存失败后的任务状态", "BODY-FINDINGS"))
    (refs / "mutex.diff").write_text("diff --git a/a.py b/a.py\n+x\n")
    (refs / "seat-red.diff").write_text("diff --git a/t.py b/t.py\n+y\n")

    eng.report_item("t229", "seat-red", "5 red tests.", roles=roles, form={"findings": "red"})
    eng.report_item("t229", "seat", "加入失败不再占席，可安全重试", roles=roles, form={"notes": "ok", "tests": "ok"})
    eng.report_item("t229", "mutex", "席位消息现在校验关联工单", roles=roles, form={"notes": "ok", "tests": "ok"})
    rev_id = eng.report_item("t229", "lead-backbone/review",
                             "Fail: 成员文件写入失败时，加入命令报错，任务却已关闭内置 planner",
                             roles=roles, form={"verdict": "fail", "findings": "refs/t229/lead-backbone_review-2-findings.md"})
    state = eng.get_blackboard_state("t229")
    ruling_rec = {"id": "t229.57", "item": "planner@6", "author": "claude-planner",
                  "summary": {"title": "重试 seat 一次：恢复原 director 与席位状态", "points": ["只修这条失败路径"]},
                  "form": {"notes": {"type": "file", "value": "refs/t229/planner@6-1-notes.md"}}}
    open_rec = {"id": rev_id, "item": "lead-backbone/review",
                "summary": {"title": "Fail: 成员文件写入失败时，加入命令报错，任务却已关闭内置 planner", "points": []},
                "form": {"findings": {"type": "file", "value": "refs/t229/lead-backbone_review-2-findings.md"}}}
    changes = {"from": "t229.1", "to": "t229.59", "scope": "lead-backbone", "messages": [
        {"id": "t229.49", "item": "seat", "action": "REPORT", "summary": "加入失败不再占席，可安全重试", "refs": []},
        {"id": "t229.52", "item": "mutex", "action": "REPORT", "summary": "席位消息现在校验关联工单",
         "refs": [{"path": "refs/t229/mutex.diff", "summary": "6 files, +50/-9"}]},
        {"id": rev_id, "item": "lead-backbone/review", "action": "REPORT",
         "summary": "Fail: 成员文件写入失败时，加入命令报错，任务却已关闭内置 planner",
         "refs": [{"path": "refs/t229/lead-backbone_review-2-findings.md", "summary": "接管仍可能只完成一半"}]},
        {"id": "t229.56", "item": "planner@6", "action": "ITEM", "summary": "Unblock the task: lead-backbone", "refs": []},
    ]}
    shelf = [{"item": "old", "report": f"t229.{100 + i}", "summary": {"title": f"Old {i}"}} for i in range(20)]
    base = item_work(items_of(state["entries"])["seat"], state)
    work = RunAssignment(task="t229", cwd="/c", item="seat", work={
        **base,
        "ran_before": True,
        "changed": ["mutex"],
        "handoff": {"lead-backbone/review": {
            "summary": {"title": "Fail: 成员文件写入失败时，加入命令报错，任务却已关闭内置 planner", "points": []},
            "refs": [],
            "form": {
                "lang": "zh", "output_lang": "zh", "verdict": "fail", "fix_targets": ["seat"],
                "findings": {"type": "file", "value": "refs/t229/lead-backbone_review-2-findings.md",
                             "preview": "接管仍可能只完成一半 — 本轮阻塞点是成员保存失败后的任务状态", "chars": 458},
            },
        }},
        "transfer": {"scope": "lead-backbone", "owner": "implementer", "ruling": ruling_rec, "ruling_id": "t229.57",
                     "open": [open_rec], "dispositions": {rev_id: "still_open"}, "changes": changes, "shelf": shelf},
    }).work
    ctx = RunContext(home=Path(eng.root), project=TEST_PROJECT, task="t229", role="implementer", author="a", cwd="/c",
                     work=work, session_id="s", resume=True, item="seat", board_state=state, seen=set())
    out = worker_prompt(ctx)
    assert out.index("<ruling") < out.index("<handoff_return>") < out.index("<materials")
    assert out.count("Fail: 成员文件写入失败时，加入命令报错，任务却已关闭内置 planner") == 1, out
    assert '"verdict"' not in out and "output_lang" not in out and "lang:" not in out
    assert "加入失败不再占席，可安全重试" not in out
    assert "Unblock the task: lead-backbone" not in out
    assert "seat-red" not in out
    assert "Branch history" not in out and "Old 0" not in out
    assert out.count("席位消息现在校验关联工单") == 1
    assert out.count("more not listed") <= 1


def test_t228_cleanup_resumed_planner_yield_return_no_bogus_start(tmp_path):
    """Regression (t228 cleanup): resumed flow planner returning from yield gets no bogus kind='start',
    compact yield_return before materials, and no duplicate returned child in changed_items/materials."""
    from pathlib import Path
    from blast.agents.prompts import director_prompt
    from blast.agents.runner import RunAssignment, RunContext
    from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    roles = {"planner": RoleTraits(directs="planned"), "human": RoleTraits()}
    eng.declare_task("t228", title="Cleanup", auto=True)
    eng.add_items("t228", [Item("cleanup", "Cleanup", "planner", flow_id="f1")], roles=roles, from_handler=True)
    eng.yield_items("t228", "cleanup", [Item("cleanup-ask", "是否保留上次对话？", "human")], roles=roles)
    eng.report_item("t228", "cleanup-ask", "reopen: restore", roles=roles)
    state = eng.get_blackboard_state("t228")
    base = item_work(items_of(state["entries"])["cleanup"], state)
    work = RunAssignment(task="t228", cwd="/c", item="cleanup", work={
        **base,
        "changed": ["cleanup-ask"],
        "spend": {"cost_usd": 17.26, "max_cost_usd": 25.0},
        "yielded": {
            "cleanup-ask": {
                "summary": {"title": "reopen: restore", "points": []}, "refs": [],
                "form": {"reopen": "restore", "finish": "check-then-merge", "lang": "zh", "output_lang": "zh"},
            }
        },
        "yield_info": {"id": "t228.52", "omitted": False, "children": {"cleanup-ask": {"title": "是否保留上次对话？"}}},
    }).work
    ctx = RunContext(home=Path(eng.root), project=TEST_PROJECT, task="t228", role="planner", author="a", cwd="/c",
                     work=work, session_id="s", resume=True, item="cleanup", board_state=state, seen=set())
    out = director_prompt(ctx)
    assert "The task has no items yet." not in out
    assert 'kind="start"' not in out and 'kind="yield_return"' in out
    assert "<yield_return>" in out
    assert '"reopen"' not in out and "output_lang" not in out
    assert "reopen: restore" in out and "finish: check-then-merge" in out
    assert "<changed_items>" not in out
    if "<materials" in out:
        assert out.index("<yield_return>") < out.index("<materials")


def test_worker_prompt_omits_task_and_constraints_and_adds_input_ref_headers(tmp_path):
    """Regression: workers do not receive task-level <task>/<constraints> (prevents scope snowball),
    and refs/<task>/... entries in <input_refs> show their ref_header summary while repo paths stay as-is."""
    from pathlib import Path
    from blast.agents.prompts import worker_prompt
    from blast.agents.runner import RunAssignment, RunContext
    from blast.core.ref_header import document
    from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    roles = {EXPLORER: RoleTraits()}
    eng.declare_task("t229", title="Whole Task Title", goal="Whole task goal",
                     constraints=["Build CLI join/attend/leave", "Keep all existing tests green"], auto=True)
    eng.add_items("t229", [Item(
        "presence-red", "Write failing DOM tests for online/offline badge", EXPLORER,
        refs=(
            {"type": "file", "value": "tests/README.md", "relation": "spec"},
            {"type": "file", "value": "tests/integration/js/center_tabs.mjs"},
            {"type": "file", "value": "refs/t229/mutex-1-notes.md"},
        ),
    )], roles=roles)
    refs = eng.refs_dir("t229")
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "mutex-1-notes.md").write_text(
        document("Mutex notes", "Scheduler skips built-in planner when external Lead joins", "PRIVATE BODY"))
    state = eng.get_blackboard_state("t229")
    work = RunAssignment(task="t229", cwd="/c", item="presence-red",
                         work=item_work(items_of(state["entries"])["presence-red"], state)).work
    ctx = RunContext(home=Path(eng.root), project=TEST_PROJECT, task="t229", role=EXPLORER, author="a", cwd="/c",
                     work=work, session_id="s", resume=False, item="presence-red", board_state=state)
    out = worker_prompt(ctx)
    assert "<task>" not in out and "<constraints>" not in out
    assert "Whole Task Title" not in out and "Keep all existing tests green" not in out
    assert "- tests/README.md (spec)\n" in out
    assert "- tests/integration/js/center_tabs.mjs\n" in out
    assert "- refs/t229/mutex-1-notes.md — Mutex notes — Scheduler skips built-in planner when external Lead joins" in out
    assert "PRIVATE BODY" not in out


def test_resumed_same_item_omits_assignment_and_frozen_and_handles_retry_delta(tmp_path):
    """Resumed same-item turns (continuation or retry) send only delta blocks, no <assignment> or <frozen_files>."""
    from pathlib import Path
    from blast.agents.prompts import worker_prompt
    from blast.agents.runner import RunAssignment, RunContext
    from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

    eng = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    roles = {EXPLORER: RoleTraits(), "implementer": RoleTraits(), "reviewer": RoleTraits()}
    eng.declare_task("t230", title="Delta only", auto=True)
    eng.add_items("t230", [Item("red", "Red", EXPLORER), Item("impl", "Impl", "implementer", after=("red",))],
                  roles=roles)
    eng.report_item("t230", "red", "Red ready.", roles=roles, form={"findings": "ok"})
    state = eng.get_blackboard_state("t230")
    base = item_work(items_of(state["entries"])["impl"], state)

    # 1) Continuation with handoff + frozen file
    cont_work = RunAssignment(task="t230", cwd="/c", item="impl", work={
        **base,
        "ran_before": True,
        "before": [{"item": "red", "files": ["tests/test_cap.py"]}],
        "handoff": {"impl/review": {"summary": {"title": "Fix bug.", "points": []}, "refs": [],
                                    "form": {"verdict": "fail", "findings": "off by one"}}},
        "transfer": {"owner": "implementer"},
    }).work
    cont_out = worker_prompt(RunContext(home=Path(eng.root), project=TEST_PROJECT, task="t230",
                                        role="implementer", author="a", cwd="/c", work=cont_work,
                                        session_id="s", resume=True, item="impl", board_state=state, seen=set()))
    assert "<assignment" not in cont_out and "<frozen_files>" not in cont_out
    assert "<handoff_return>" in cont_out and "Fix bug." in cont_out and "off by one" in cont_out

    # 2) Same-item retry with note only (no handoff/yield/reply)
    retry_work = RunAssignment(task="t230", cwd="/c", item="impl", work={
        **base,
        "ran_before": True,
        "before": [{"item": "red", "files": ["tests/test_cap.py"]}],
        "retry_note": {"retry": "t230.9", "author": "human", "prompt": "Focus on edge case."},
    }).work
    retry_out = worker_prompt(RunContext(home=Path(eng.root), project=TEST_PROJECT, task="t230",
                                         role="implementer", author="a", cwd="/c", work=retry_work,
                                         session_id="s", resume=True, item="impl", board_state=state, seen=set()))
    assert "<ruling" in retry_out and "Focus on edge case." in retry_out
    for tag in ("<assignment", "<input_prompt>", "<output_form>", "<frozen_files>"):
        assert tag not in retry_out, tag

    # 3) Plain retry with no delta at all
    plain_work = RunAssignment(task="t230", cwd="/c", item="impl", work={
        **base, "ran_before": True, "changed": [], "before": [{"item": "red", "files": ["tests/test_cap.py"]}],
    }).work
    plain_out = worker_prompt(RunContext(home=Path(eng.root), project=TEST_PROJECT, task="t230",
                                         role="implementer", author="a", cwd="/c", work=plain_work,
                                         session_id="s", resume=True, item="impl", board_state=state, seen=set()))
    assert plain_out == "Continue item `impl`."


def test_focus_first_ordering_and_yield_dedup_in_comment_and_director_turns(e):
    from pathlib import Path

    from blast.agents.prompts import comment_prompt, director_prompt
    from blast.agents.runner import RunContext

    e.declare_task(None, title="Focus ordering", auto=True)
    e.checkpoint_task("t1", {"title": "Prior decision"})
    e.add_items("t1", [Item("kid", "Child step", EXPLORER), Item("other", "Other step", EXPLORER)], roles=ROLES)
    e.report_item("t1", "kid", "Child done.", roles=ROLES, form={"findings": "ok"})
    state = e.get_blackboard_state("t1")

    # 1) comment_prompt places <new_comments> before <materials> (Task index).
    c_ctx = RunContext(
        home=Path("/h"), project="p", task="t1", role=EXPLORER, author="a", cwd="/c",
        work={"item": "q1", "kind": "comment", "reply": {"author": "human", "reply": "t1.9", "text": "Answer this."}},
        session_id="s", resume=True, item="q1", board_state=state,
    )
    c_out = comment_prompt(c_ctx)
    assert c_out.index("<new_comments") < c_out.index("<materials")

    # 2) Resumed _director_reply_prompt excludes yielded children from <changed_items> and puts <ruling> before <materials>.
    r_work = {
        "item": "planner@2",
        "role": "planner",
        "why": {"kind": "message"},
        "input_prompt": "Follow up.",
        "reply": {"author": "human", "text": "Follow up.", "pending": True, "ran": True},
        "yielded": {"kid": {"summary": {"title": "Child done.", "points": []}, "form": {}, "refs": []}},
        "changed": ["kid", "other"],
        "items": [
            {"key": "kid", "role": EXPLORER, "state": "done", "title": "Child step"},
            {"key": "other", "role": EXPLORER, "state": "open", "title": "Other step"},
        ],
        "retry_note": {"retry": "t1.10", "author": "human", "prompt": "Keep it tight."},
        "transfer": {"owner": "planner", "scope": "planner@2"},
    }
    r_out = director_prompt(RunContext(home=Path("/h"), project="p", task="t1", role="planner", author="a", cwd="/c",
                                       work=r_work, session_id="s", resume=True, item="planner@2", board_state=state))
    assert r_out.index("<ruling") < r_out.index("<yield_return") < r_out.index("<changed_items") < r_out.index("<materials")
    changed_seg = r_out.split("<changed_items", 1)[1].split("</changed_items>", 1)[0]
    assert "`kid`" not in changed_seg and "`other`" in changed_seg

    # 3) Resumed director_prompt (non-message wake) puts <ruling> before <yield_return>, <changed_items>, <materials>.
    d_work = {
        **r_work,
        "why": {"kind": "yield_return"},
        "reply": None,
    }
    d_out = director_prompt(RunContext(home=Path("/h"), project="p", task="t1", role="planner", author="a", cwd="/c",
                                       work=d_work, session_id="s", resume=True, item="planner@2", board_state=state))
    assert d_out.index("<ruling") < d_out.index("<yield_return") < d_out.index("<changed_items") < d_out.index("<materials")

    # 4) Fresh _director_blocks puts <guide_requests> and <input_prompt> before <materials>.
    f_work = {
        "item": "planner@1",
        "role": "planner",
        "why": {"kind": "message", "guides": [{"key": "g1", "parent": "kid", "title": "Need guidance"}]},
        "input_prompt": "Fresh planner ask.",
        "reply": {"author": "human", "text": "Fresh planner ask.", "pending": True},
        "items": [],
        "transfer": {"owner": "planner", "scope": "planner@1"},
    }
    f_out = director_prompt(RunContext(home=Path("/h"), project="p", task="t1", role="planner", author="a", cwd="/c",
                                       work=f_work, session_id="s", resume=False, item="planner@1", board_state=state))
    assert f_out.index("<guide_requests>") < f_out.index("<materials")
    assert f_out.index("<input_prompt>") < f_out.index("<materials")
