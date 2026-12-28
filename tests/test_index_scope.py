"""Index-line scope checks for audit decisions (unit): what check_batch refuses, and what the prompt asks.

Interface (the implementer's; this file is the spec):

    blast.memory.staging_audit.check_batch(raw, candidates, offered, code_root, outcome="RESOLVED")
    blast.memory.audit_engine.build_prompt(candidates, offered, outcome, commit, diff) -> str
    blast.memory.index.select(records) -> [rendered line]; blast.memory.index.MAX_LINE

Rules under test:
  1. promote, merge and supersede carry "scope": a list of non-empty strings; [] when nothing narrows it.
     drop and hold need no scope.
  2. Every scope item appears in both summary and index_line (case and runs of spaces ignored).
  3. A hyphenated identifier that mixes letters and digits in summary (st1-eu-de-3) must appear in
     index_line, even when scope is []. Memory ids (e_...) and plain hyphen words or dates do not count.
  4. The length that counts is the line index.py renders: "- " first, " (id)" last. At most index.MAX_LINE.
  5. A refused decision stays pending; the other decisions of the batch stand.
  6. The prompt tells the model the scope field and that index_line keeps the scope.
"""
import importlib
import json

import pytest

from blast.memory import index

pytestmark = pytest.mark.unit

CHANGES = "Later tasks that touch the Redis port must read src/app.py before they change it."
SUMMARY = "Redis runs on port 6380 in this repo."
INDEX = "- Redis listens on 6380 in this repo"
USER_1 = "Remember: redis runs on port 6380 in this repo"
USER_2 = "Remember: the cache TTL is 30 seconds"
USER_3 = "Remember: the team decided to keep the queue at four workers"
ABSENT = object()
NARROWING = ("promote", "merge", "supersede")
OFFERED = {"e_old": {"ended": 900.0, "summary": "Redis runs on port 6379 in this repo.", "category": "constraint"}}


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


def check_batch(raw, candidates, offered, root, outcome="RESOLVED"):
    return need("blast.memory.staging_audit", "check_batch")(raw, candidates, offered, root, outcome=outcome)


def build_prompt(candidates, offered, outcome, commit, diff):
    return need("blast.memory.audit_engine", "build_prompt")(candidates, offered, outcome, commit, diff)


@pytest.fixture
def root(tmp_path):
    """The export copy: one code file that the supersede case cites."""
    r = tmp_path / "copy"
    (r / "src").mkdir(parents=True)
    (r / "src" / "app.py").write_text("PORT = 6380\nDEBUG = False\n")
    return r


@pytest.fixture
def cands():
    def make(cid, turn_id, user, ended, category="constraint"):
        return {"id": cid, "category": category, "summary": f"summary of {cid}", "ended": ended,
                "excerpt": {"user": user, "transcript": f"USER: {user}\nASSISTANT: Noted."},
                "source": {"turn_id": turn_id, "task": "t9", "repo": "/w/repo", "commit": "a" * 40}}
    return [make("e_c1", "x_c1", USER_1, 1000.0),
            make("e_c2", "x_c2", USER_2, 1100.0),
            make("e_c3", "x_c3", USER_3, 1200.0, category="observation")]


def turn_ev(turn_id, quote):
    return {"kind": "turn", "ref": turn_id, "quote": quote}


def search_ev(pattern):
    return {"kind": "search", "ref": pattern, "quote": ""}


def legal(action, *, scope=ABSENT, summary=SUMMARY, index_line=INDEX, **extra):
    """A decision that is legal in every respect but the one a test varies."""
    if action == "promote":
        ids, evidence = ["e_c1"], [turn_ev("x_c1", "redis runs on port 6380"), search_ev("redis 6380")]
    elif action == "merge":
        ids = ["e_c1", "e_c2"]
        evidence = [turn_ev("x_c1", "redis runs on port 6380"), turn_ev("x_c2", "the cache TTL is 30 seconds")]
    elif action == "supersede":
        ids = ["e_c1"]
        evidence = [{"kind": "code", "ref": "src/app.py:1", "quote": "PORT = 6380"}]
        extra.setdefault("supersedes", ["e_old"])
    elif action == "drop":
        ids, evidence = ["e_c3"], [turn_ev("x_c3", USER_3)]
        extra.setdefault("reason_code", "not_reusable")
    else:  # hold
        ids, evidence = ["e_c1"], [turn_ev("x_c1", "redis runs on port 6380")]
        extra.setdefault("reason_code", "local_environment")
    d = {"ids": ids, "action": action, "category": "constraint", "summary": summary,
         "index_line": index_line, "supersedes": [], "evidence": evidence, **extra}
    if action in ("drop", "hold"):
        d["category"] = "observation" if action == "drop" else "constraint"
    else:
        d["changes"] = CHANGES
    if scope is not ABSENT:
        d["scope"] = scope
    return d


def run(decisions, cands, root, offered=OFFERED):
    return check_batch(json.dumps({"decisions": decisions}), cands, offered, root, outcome="RESOLVED")


def accepted_ids(res):
    return {i for d in res["accepted"] for i in d["ids"]}


def rejected(res, cid):
    """The rejection reasons that name this candidate."""
    return [r["reason"] for r in res["rejected"] if cid in r["ids"]]


def assert_refused(res, cid):
    """The candidate was not accepted, is named in a rejection, and stays pending."""
    assert res["error"] is None, res["error"]
    assert cid not in accepted_ids(res), res["accepted"]
    assert rejected(res, cid), res["rejected"]
    assert cid in res["pending"], res["pending"]


def rendered(line, cid="e_c1"):
    """The line as index.py shows it: "- " first, the memory id last, nothing cut."""
    text = " ".join(line.split())
    if not text.startswith("- "):
        text = "- " + text
    return text if cid in text else f"{text} ({cid})"


def line_rendering_to(length, cid="e_c1", prefix="- "):
    """An index_line whose rendered form is exactly ``length`` characters."""
    head = prefix + "Redis listens on 6380 in this repo "
    tail = f" ({cid})"
    dash = 0 if prefix else len("- ")  # index.py adds the "- " that a bare line lacks
    pad = length - dash - len(head) - len(tail)
    line = head + "x" * pad
    assert len(rendered(line, cid)) == length
    return line


# -- 1. scope is required for promote, merge and supersede --------------------------------------

@pytest.mark.parametrize("action", NARROWING)
def test_a_legal_decision_with_its_scope_is_accepted(action, root, cands):
    res = run([legal(action, scope=["in this repo"])], cands, root)
    assert res["error"] is None, res["error"]
    assert {"e_c1"} <= accepted_ids(res), res["rejected"]


@pytest.mark.parametrize("action", NARROWING)
def test_a_decision_without_scope_is_refused(action, root, cands):
    res = run([legal(action, scope=ABSENT)], cands, root)
    assert_refused(res, "e_c1")


@pytest.mark.parametrize("bad", ["in this repo", None, 3, {"items": ["in this repo"]}, ["in this repo", 7]],
                         ids=["string", "null", "number", "object", "list-with-number"])
@pytest.mark.parametrize("action", NARROWING)
def test_a_scope_that_is_not_a_list_of_strings_is_refused(action, bad, root, cands):
    res = run([legal(action, scope=bad)], cands, root)
    assert_refused(res, "e_c1")


@pytest.mark.parametrize("bad", [[""], ["   "], ["in this repo", ""]], ids=["empty", "blank", "one-of-two-empty"])
@pytest.mark.parametrize("action", NARROWING)
def test_an_empty_scope_item_is_refused(action, bad, root, cands):
    res = run([legal(action, scope=bad)], cands, root)
    assert_refused(res, "e_c1")


@pytest.mark.parametrize("action", NARROWING)
def test_an_empty_scope_list_is_accepted_when_nothing_narrows_the_memory(action, root, cands):
    res = run([legal(action, scope=[], summary="Redis runs on port 6380.", index_line="- Redis listens on 6380")],
              cands, root)
    assert res["error"] is None, res["error"]
    assert {"e_c1"} <= accepted_ids(res), res["rejected"]


def test_drop_and_hold_need_no_scope(root, cands):
    res = run([legal("drop"), legal("hold")], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c3" in accepted_ids(res), res["rejected"]
    assert "e_c1" in accepted_ids(res), res["rejected"]


# -- 2. every scope item is in summary and index_line --------------------------------------------

SCOPED_SUMMARY = "Redis runs on port 6380 in this repo on the staging cluster."


@pytest.mark.parametrize("scope, summary, index_line, missing", [
    # index_line dropped one of the conditions
    (["in this repo", "on the staging cluster"], SCOPED_SUMMARY, INDEX, "on the staging cluster"),
    # summary dropped one of the conditions
    (["in this repo"], "Redis runs on port 6380.", "- Redis listens on 6380 in this repo", "in this repo"),
], ids=["missing-from-index-line", "missing-from-summary"])
def test_a_scope_item_missing_from_either_line_is_refused_and_the_reason_names_it(
        scope, summary, index_line, missing, root, cands):
    res = run([legal("promote", scope=scope, summary=summary, index_line=index_line)], cands, root)
    assert_refused(res, "e_c1")
    reasons = " ".join(rejected(res, "e_c1")).lower()
    assert missing in reasons, rejected(res, "e_c1")


def test_scope_matches_ignoring_case_and_runs_of_spaces(root, cands):
    res = run([legal("promote", scope=["In  This   Repo"], summary="Redis runs on port 6380 in this repo.",
                     index_line="- redis listens on 6380   IN this repo")], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res), res["rejected"]


# -- 3. the program's own fallback for hyphenated identifiers -----------------------------------

def test_an_identifier_in_summary_missing_from_index_line_is_refused_even_with_empty_scope(root, cands):
    res = run([legal("promote", scope=[], summary="Redis runs on port 6380 in cluster st1-eu-de-3.",
                     index_line="- Redis listens on 6380")], cands, root)
    assert_refused(res, "e_c1")
    assert "st1-eu-de-3" in " ".join(rejected(res, "e_c1")), rejected(res, "e_c1")


def test_an_identifier_kept_in_index_line_is_accepted(root, cands):
    res = run([legal("promote", scope=[], summary="Redis runs on port 6380 in cluster st1-eu-de-3.",
                     index_line="- Redis listens on 6380 in st1-eu-de-3")], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res), res["rejected"]


@pytest.mark.parametrize("summary", [
    "Redis runs on port 6380 and the replica is read-only.",
    "Redis runs on port 6380; the snapshot is from 2026-12-27.",
    "Redis runs on port 6380; the memory e_3fa9c2d17b84 says so.",
], ids=["hyphen-word", "date", "memory-id"])
def test_hyphen_words_dates_and_memory_ids_do_not_trigger_the_fallback(summary, root, cands):
    res = run([legal("promote", scope=[], summary=summary, index_line="- Redis listens on 6380")], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res), res["rejected"]


# -- 4. the length index.py renders, at most index.MAX_LINE --------------------------------------

@pytest.mark.parametrize("prefix", ["- ", ""], ids=["index-line-starts-with-dash", "index-line-bare"])
def test_a_rendered_line_of_exactly_max_line_is_accepted_and_shown_by_select(prefix, root, cands):
    line = line_rendering_to(index.MAX_LINE, prefix=prefix)
    res = run([legal("promote", scope=["in this repo"], summary=SUMMARY, index_line=line)], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res), res["rejected"]

    record = {"id": "e_c1", "category": "constraint", "created": 1000.0, "summary": SUMMARY,
              "payload": {"via": "audit", "index_line": res["accepted"][0]["index_line"]}}
    shown = index.select([record])
    assert shown == [rendered(line)], shown
    assert len(shown[0]) == index.MAX_LINE


@pytest.mark.parametrize("prefix", ["- ", ""], ids=["index-line-starts-with-dash", "index-line-bare"])
def test_a_rendered_line_one_over_max_line_is_refused(prefix, root, cands):
    line = line_rendering_to(index.MAX_LINE + 1, prefix=prefix)
    res = run([legal("promote", scope=["in this repo"], summary=SUMMARY, index_line=line)], cands, root)
    assert_refused(res, "e_c1")


def test_a_150_character_raw_line_is_refused_when_it_renders_longer(root, cands):
    """The old check measured the raw line (150 accepted); index.py then renders it past the limit."""
    raw = "- Redis listens on 6380 in this repo " + "x" * (150 - len("- Redis listens on 6380 in this repo "))
    assert len(raw) == 150 and len(rendered(raw)) > index.MAX_LINE
    res = run([legal("promote", scope=["in this repo"], summary=SUMMARY, index_line=raw)], cands, root)
    assert_refused(res, "e_c1")


# -- 5. a refused decision leaves the rest of the batch alone ------------------------------------

def test_a_refused_scope_leaves_its_candidate_pending_and_the_others_stand(root, cands):
    res = run([legal("promote", scope=ABSENT), legal("drop")], cands, root)
    assert_refused(res, "e_c1")
    assert "e_c3" in accepted_ids(res), res["rejected"]
    assert "e_c3" not in res["pending"], res["pending"]


# -- 6. the prompt asks for the scope field and keeps it in index_line ---------------------------

def test_the_prompt_gives_the_scope_field_and_asks_index_line_to_keep_the_scope(cands):
    prompt = build_prompt(cands[:1], OFFERED, "RESOLVED", "b" * 40, None)
    assert '"scope"' in prompt
    instructions, _, answer = prompt.partition("## Answer")
    assert answer, "the answer format section is missing"
    assert '"scope"' in answer
    assert any("index_line" in line and "scope" in line for line in instructions.splitlines()), \
        "no instruction ties index_line to the scope"
