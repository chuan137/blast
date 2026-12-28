"""Audit decision checks: what a model answer may promote, merge, supersede or drop (unit, table-driven).

Interface (the implementer's; this file is the spec):

    blast.memory.staging_audit.check_batch(raw, candidates, offered, code_root, outcome="RESOLVED")
        raw         the model's answer text: {"decisions": [...]}
        candidates  staged candidates as read back: id, category, summary, ended, excerpt{user, transcript},
                    source{turn_id, task, repo, commit}
        offered     {memory_id: {"ended": float, "summary": str, "category": str}}: the official memories
                    the model was shown for this batch
        code_root   the export copy of the repo (HEAD); code/doc refs are paths relative to it
        outcome     the task's outcome: ABANDONED and BUDGET_LIMITED do not promote a "decision" category
        returns     {"accepted": [decision...], "rejected": [{"ids": [...], "reason": str}...],
                     "pending": [id...], "error": str or None}

    A decision: {"ids": [...], "action": promote|merge|supersede|drop, "category": ..., "summary": ...,
                 "index_line": ..., "supersedes": [...], "reason_code": ..., "reason": free text (optional),
                 "changes": one sentence naming the later tasks that will act differently (promote, merge,
                 supersede only),
                 "evidence": [{"kind": code|doc|turn|memory|search, "ref": ..., "quote": ...}]}
    index_line is measured as index.py renders it: "- " first, " (id)" last, at most index.MAX_LINE
    characters. promote, merge and supersede also carry "scope" (a list of conditions; [] if none), and
    each scope item appears in both summary and index_line.

Judgement made here: a supersede promotes its candidate, so the candidate's status is "promoted".
"""
import importlib
import json
import os
from pathlib import Path

import pytest

from blast.memory import index

pytestmark = pytest.mark.unit

ACTIONS = ("promote", "merge", "supersede", "drop")
REASON_CODES = ("documented", "task_constraint", "snapshot", "stale", "duplicate", "lost_condition", "not_reusable")
USER_1 = "Remember: redis runs on port 6380 in this repo"
USER_2 = "Remember: the cache TTL is 30 seconds"
USER_3 = "Remember: the team decided to keep the queue at four workers"
DOC_LINE = "Redis runs on port 6380 in this repo."
CODE_LINE = "PORT = 6380"


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


def check_batch(raw, candidates, offered, root, outcome="RESOLVED"):
    return need("blast.memory.staging_audit", "check_batch")(raw, candidates, offered, root, outcome=outcome)


@pytest.fixture
def root(tmp_path):
    """The export copy: a small code tree with one code file and one doc."""
    r = tmp_path / "copy"
    (r / "src").mkdir(parents=True)
    (r / "docs").mkdir()
    (r / "src" / "app.py").write_text(f"{CODE_LINE}\nDEBUG = False\n")
    (r / "docs" / "README.md").write_text(DOC_LINE + "\n")
    return r


def candidate(cid, turn_id, user, *, ended=1000.0, category="constraint", task="t9"):
    return {"id": cid, "category": category, "summary": f"summary of {cid}", "ended": ended,
            "excerpt": {"user": user, "transcript": f"USER: {user}\nASSISTANT: Noted."},
            "source": {"turn_id": turn_id, "task": task, "repo": "/w/repo", "commit": "a" * 40}}


@pytest.fixture
def cands():
    return [candidate("e_c1", "x_c1", USER_1, ended=1000.0),
            candidate("e_c2", "x_c2", USER_2, ended=1100.0),
            candidate("e_c3", "x_c3", USER_3, ended=1200.0, category="decision")]


OFFERED = {"e_old": {"ended": 900.0, "summary": "Redis runs on port 6379 in this repo.", "category": "constraint"},
           "e_late": {"ended": 1500.0, "summary": "Redis runs on port 6381.", "category": "constraint"}}


def turn_ev(turn_id, quote):
    return {"kind": "turn", "ref": turn_id, "quote": quote}


def code_ev(ref, quote):
    return {"kind": "code", "ref": ref, "quote": quote}


def doc_ev(ref, quote):
    return {"kind": "doc", "ref": ref, "quote": quote}


def search_ev(pattern):
    return {"kind": "search", "ref": pattern, "quote": ""}


def memory_ev(mid):
    return {"kind": "memory", "ref": mid, "quote": ""}


CHANGES = "Later tasks that touch the Redis port must read src/app.py before they change it."


def decision(ids, action, *, category="constraint", summary="Redis runs on port 6380 in this repo.",
             index_line="- Redis listens on 6380 in this repo", supersedes=(), reason_code=None, evidence=(),
             changes=CHANGES, scope=("in this repo",)):
    d = {"ids": list(ids), "action": action, "category": category, "summary": summary,
         "index_line": index_line, "supersedes": list(supersedes), "evidence": list(evidence)}
    if scope is not None:
        d["scope"] = list(scope)
    if changes is not None:
        d["changes"] = changes
    if reason_code is not None:
        d["reason_code"] = reason_code
    return d


def run(decisions, cands, root, outcome="RESOLVED", offered=OFFERED):
    raw = json.dumps({"decisions": decisions})
    return check_batch(raw, cands, offered, root, outcome=outcome)


def accepted_ids(res):
    return {i for d in res["accepted"] for i in d["ids"]}


def rejected_ids(res):
    return {i for r in res["rejected"] for i in r["ids"]}


def assert_refused(res, cid):
    """The candidate was not accepted, is named in a rejection, and stays pending."""
    assert res["error"] is None, res["error"]
    assert cid not in accepted_ids(res), res["accepted"]
    assert cid in rejected_ids(res), res["rejected"]
    assert cid in res["pending"], res["pending"]


# -- each action: one legal decision, one with its evidence missing ----------------------------

PROMOTE_OK = decision(["e_c1"], "promote", evidence=[turn_ev("x_c1", "redis runs on port 6380"),
                                                    search_ev("redis 6380")])
MERGE_OK = decision(["e_c1", "e_c2"], "merge", evidence=[turn_ev("x_c1", "redis runs on port 6380"),
                                                         turn_ev("x_c2", "cache TTL is 30 seconds")])
SUPERSEDE_OK = decision(["e_c1"], "supersede", supersedes=["e_old"],
                        evidence=[code_ev("src/app.py:1", CODE_LINE)])

ACTION_CASES = [
    ("promote", PROMOTE_OK, "e_c1",
     decision(["e_c1"], "promote", evidence=[turn_ev("x_c1", "redis runs on port 6380")])),  # no search
    ("merge", MERGE_OK, "e_c2",
     decision(["e_c1", "e_c2"], "merge", evidence=[turn_ev("x_c1", "redis runs on port 6380")])),  # c2 quote missing
    ("supersede", SUPERSEDE_OK, "e_c1",
     decision(["e_c1"], "supersede", supersedes=["e_old"], evidence=[])),  # no reason quote
    ("drop-documented", decision(["e_c1"], "drop", reason_code="documented",
                                 evidence=[doc_ev("docs/README.md:1", DOC_LINE)]), "e_c1",
     decision(["e_c1"], "drop", reason_code="documented", evidence=[])),
]


@pytest.mark.parametrize("name, legal, cid, missing", ACTION_CASES, ids=[c[0] for c in ACTION_CASES])
def test_a_legal_decision_is_accepted_and_one_missing_its_evidence_is_refused(name, legal, cid, missing, root,
                                                                            cands):
    res = run([legal], cands, root)
    assert res["error"] is None, res["error"]
    assert cid in accepted_ids(res), (name, res)
    assert res["accepted"][0]["action"] == legal["action"]

    res = run([missing], cands, root)
    assert_refused(res, cid)


def test_merge_with_a_single_candidate_is_refused_even_with_its_quote(root, cands):
    res = run([decision(["e_c1"], "merge", evidence=[turn_ev("x_c1", "redis runs on port 6380")])], cands, root)
    assert_refused(res, "e_c1")


def test_promote_without_a_turn_quote_is_refused_even_with_a_search(root, cands):
    res = run([decision(["e_c1"], "promote", evidence=[search_ev("redis 6380")])], cands, root)
    assert_refused(res, "e_c1")


# -- each reason code: one legal citation, one with none ---------------------------------------

DROP_OK = {
    "documented": [doc_ev("docs/README.md:1", DOC_LINE)],
    "task_constraint": [turn_ev("x_c1", "redis runs on port 6380")],
    "snapshot": [turn_ev("x_c1", "redis runs on port 6380")],
    "stale": [code_ev("src/app.py:1", CODE_LINE)],
    "duplicate": [memory_ev("e_old")],
    "lost_condition": [turn_ev("x_c1", "redis runs on port 6380")],
    "not_reusable": [turn_ev("x_c1", "redis runs on port 6380")],
}


@pytest.mark.parametrize("code", REASON_CODES)
def test_drop_with_a_legal_citation_is_accepted_for_every_reason_code(code, root, cands):
    res = run([decision(["e_c1"], "drop", reason_code=code, evidence=DROP_OK[code])], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res), (code, res)


@pytest.mark.parametrize("code", REASON_CODES)
def test_drop_without_any_citation_is_refused_for_every_reason_code(code, root, cands):
    res = run([decision(["e_c1"], "drop", reason_code=code, evidence=[])], cands, root)
    assert_refused(res, "e_c1")


@pytest.mark.parametrize("code, wrong_kind", [
    ("documented", turn_ev("x_c1", "redis runs on port 6380")),   # documented needs code or doc
    ("task_constraint", code_ev("src/app.py:1", CODE_LINE)),       # a task constraint needs the turn
    ("duplicate", turn_ev("x_c1", "redis runs on port 6380")),    # duplicate needs a memory or candidate id
])
def test_drop_citation_of_the_wrong_kind_is_refused(code, wrong_kind, root, cands):
    res = run([decision(["e_c1"], "drop", reason_code=code, evidence=[wrong_kind])], cands, root)
    assert_refused(res, "e_c1")


# -- rejections: each keeps the candidate pending ------------------------------------------------

def test_a_code_quote_missing_from_its_file_is_refused(root, cands):
    res = run([decision(["e_c1"], "drop", reason_code="stale", evidence=[code_ev("src/app.py:1", "PORT = 7000")])],
              cands, root)
    assert_refused(res, "e_c1")


def test_a_doc_quote_missing_from_its_file_is_refused(root, cands):
    res = run([decision(["e_c1"], "drop", reason_code="documented",
                        evidence=[doc_ev("docs/README.md:1", "Redis runs on port 7000.")])], cands, root)
    assert_refused(res, "e_c1")


@pytest.mark.parametrize("bad_ref", ["../outside.txt:1", "/etc/hosts:1", "link/secret.txt:1"])
def test_a_path_that_leaves_the_code_copy_is_refused(bad_ref, root, cands, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("PORT = 6380\n")
    (outside / "outside.txt").write_text("PORT = 6380\n")
    os.symlink(outside, root / "link")  # a link inside the copy that points out of it
    res = run([decision(["e_c1"], "drop", reason_code="stale", evidence=[code_ev(bad_ref, CODE_LINE)])],
              cands, root)
    assert_refused(res, "e_c1")


def test_a_turn_quote_not_in_the_excerpt_is_refused(root, cands):
    res = run([decision(["e_c1"], "drop", reason_code="task_constraint",
                        evidence=[turn_ev("x_c1", "redis runs on port 7000")])], cands, root)
    assert_refused(res, "e_c1")


def test_an_unknown_candidate_id_is_refused(root, cands):
    res = run([decision(["e_nope"], "drop", reason_code="not_reusable",
                        evidence=[turn_ev("x_c1", "redis runs on port 6380")])], cands, root)
    assert res["error"] is None
    assert "e_nope" not in accepted_ids(res)
    assert "e_nope" in rejected_ids(res)
    assert {"e_c1", "e_c2", "e_c3"} <= set(res["pending"])


def test_an_id_repeated_across_two_decisions_is_refused_for_both(root, cands):
    cite = [turn_ev("x_c1", "redis runs on port 6380")]
    res = run([decision(["e_c1"], "drop", reason_code="not_reusable", evidence=cite),
               decision(["e_c1"], "drop", reason_code="not_reusable", evidence=cite)], cands, root)
    assert_refused(res, "e_c1")


def test_an_id_repeated_inside_one_decision_is_refused(root, cands):
    res = run([decision(["e_c1", "e_c1"], "merge", evidence=[turn_ev("x_c1", "redis runs on port 6380")])],
              cands, root)
    assert_refused(res, "e_c1")


def line_rendering_to(length, cid="e_c1"):
    """An index_line that index.py renders as exactly ``length`` characters ("- " and " (id)" included)."""
    head = "Redis listens on 6380 in this repo "
    return head + "x" * (length - len("- ") - len(head) - len(f" ({cid})"))


def test_an_index_line_rendering_one_over_the_limit_is_refused(root, cands):
    res = run([decision(["e_c1"], "promote", index_line=line_rendering_to(index.MAX_LINE + 1),
                        evidence=[turn_ev("x_c1", "redis runs on port 6380"), search_ev("redis 6380")])],
              cands, root)
    assert_refused(res, "e_c1")


def test_an_index_line_rendering_exactly_the_limit_is_accepted(root, cands):
    res = run([decision(["e_c1"], "promote", index_line=line_rendering_to(index.MAX_LINE),
                        evidence=[turn_ev("x_c1", "redis runs on port 6380"), search_ev("redis 6380")])],
              cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res)


# -- batch rules ----------------------------------------------------------------------------------

def test_an_id_the_model_leaves_out_stays_pending(root, cands):
    res = run([decision(["e_c1"], "drop", reason_code="not_reusable",
                        evidence=[turn_ev("x_c1", "redis runs on port 6380")])], cands, root)
    assert res["error"] is None
    assert "e_c1" in accepted_ids(res)
    assert {"e_c2", "e_c3"} <= set(res["pending"])
    assert not ({"e_c2", "e_c3"} & accepted_ids(res))


def test_one_bad_decision_does_not_stop_the_others_in_the_batch(root, cands):
    good = decision(["e_c1"], "drop", reason_code="not_reusable", evidence=[turn_ev("x_c1", "redis runs on port 6380")])
    bad = decision(["e_c2"], "drop", reason_code="documented", evidence=[doc_ev("docs/README.md:1", "not in the file")])
    res = run([good, bad], cands, root)
    assert accepted_ids(res) == {"e_c1"}
    assert "e_c2" in rejected_ids(res) and "e_c2" in res["pending"]


@pytest.mark.parametrize("raw", ["Sure! Here are my decisions: promote e_c1", "{\"decisions\": [", ""])
def test_an_answer_that_is_not_json_keeps_the_whole_batch_pending_and_reports_an_error(raw, root, cands):
    res = check_batch(raw, cands, OFFERED, root)
    assert res["error"], "a failed batch must say why"
    assert res["accepted"] == []
    assert set(res["pending"]) == {"e_c1", "e_c2", "e_c3"}


def test_a_supersede_of_an_older_offered_memory_is_accepted(root, cands):
    res = run([SUPERSEDE_OK], cands, root)  # e_old: ended 900, before e_c1 at 1000
    assert res["error"] is None and "e_c1" in accepted_ids(res)


@pytest.mark.parametrize("old, why", [
    ("e_late", "its source is later than the candidate's"),
    ("e_unknown", "it was never offered to this batch"),
])
def test_a_supersede_target_must_be_offered_and_older(old, why, root, cands):
    d = decision(["e_c1"], "supersede", supersedes=[old], evidence=[code_ev("src/app.py:1", CODE_LINE)])
    res = run([d], cands, root)
    assert_refused(res, "e_c1")


# -- outcomes: no decision-category promotion after ABANDONED or BUDGET_LIMITED -------------------

DECISION_PROMOTE = decision(["e_c3"], "promote", category="decision",
                            evidence=[turn_ev("x_c3", "the team decided to keep the queue at four workers"),
                                      search_ev("queue workers")])


@pytest.mark.parametrize("outcome", ["ABANDONED", "BUDGET_LIMITED"])
def test_a_decision_is_not_promoted_when_the_task_was_abandoned_or_out_of_budget(outcome, root, cands):
    res = run([DECISION_PROMOTE], cands, root, outcome=outcome)
    assert "e_c3" not in accepted_ids(res), res
    assert "e_c3" in res["pending"]


def test_a_decision_is_promoted_when_the_task_resolved(root, cands):
    res = run([DECISION_PROMOTE], cands, root, outcome="RESOLVED")
    assert res["error"] is None and "e_c3" in accepted_ids(res)


@pytest.mark.parametrize("outcome", ["ABANDONED", "BUDGET_LIMITED"])
def test_other_categories_still_promote_after_an_abandoned_or_out_of_budget_task(outcome, root, cands):
    res = run([PROMOTE_OK], cands, root, outcome=outcome)
    assert res["error"] is None and "e_c1" in accepted_ids(res)
