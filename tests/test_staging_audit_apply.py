"""Applying an audit: official memory, candidates, old memories and the audit log agree; crash replay; secrets;
held after three failures (feature, through `blast mem audit`).

Interface: see tests/audit_fakes.py. Model: a fake `claude` on PATH that prints the answer the test set.
Choices made here (the implementer builds against them):
  - an official write goes through BlastEngine.push_memory(memory_id=<candidate id>, exist_ok=True); the
    crash test interrupts that call;
  - a supersede promotes its candidate ("promoted"); a drop is "dropped";
  - a manual run ignores the failure backoff: three failed runs hold a candidate at once;
  - a decision may carry an optional free-text "reason", logged with the decision.
"""
import importlib
import json
import time
from types import SimpleNamespace

import pytest

from audit_fakes import (ENV_TOKEN, FAKE_KEY, PROJECT, audit_home, audit_log, fake_claude,  # noqa: F401
                         make_repo, official, official_rows, run_cli, seed, staged_status, staging_dir)
from fakes import FakeEmbedder, bound_engine
from blast.setup.projects import set_env

pytestmark = pytest.mark.feature

DOC = "Redis runs on port 6380 in this repo."


class Crash(BaseException):
    """The process dies here. BaseException, so nothing in the audit catches it."""


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


@pytest.fixture
def world(audit_home, fake_claude, tmp_path):
    repo, head = make_repo(tmp_path / "repo")
    eng = bound_engine(audit_home, FakeEmbedder())
    return SimpleNamespace(home=audit_home, repo=repo, head=head, fake=fake_claude, engine=eng)


def later():
    return time.time() + 60  # a candidate said after the official memories made in the test


def promote(cid, summary="Redis runs on port 6380 in this repo.", user_quote="redis runs on port 6380"):
    return {"ids": [cid], "action": "promote", "category": "constraint", "summary": summary,
            "index_line": "- Redis listens on 6380 in this repo", "scope": ["in this repo"],
            "supersedes": [], "reason_code": None,
            "changes": "Later tasks that touch the Redis port must read src/app.py before they change it.", 
           
            "evidence": [{"kind": "turn", "ref": f"x_{cid}", "quote": user_quote},
                         {"kind": "search", "ref": "redis 6380", "quote": ""}]}


def drop_documented(cid):
    return {"ids": [cid], "action": "drop", "category": "observation", "summary": "", "index_line": "",
            "supersedes": [], "reason_code": "documented",
            "evidence": [{"kind": "doc", "ref": "docs/README.md:1", "quote": DOC}]}


def answer(fake, *decisions):
    fake.answer(json.dumps({"decisions": list(decisions)}))


def stage(world, tid, summary, **kw):
    kw.setdefault("task", None)  # lead candidates: the run is `--lead`
    kw.setdefault("role", None)
    kw.setdefault("ended", later())
    kw.setdefault("user", "Remember: redis runs on port 6380 in this repo")
    return seed(world.home, tid, summary, cwd=world.repo, **kw)


# -- applied state: official memory, supersede, candidates and the log agree ----------------------

def test_formal_memory_candidates_superseded_memories_and_the_audit_log_agree(world, capsys):
    old = world.engine.push_memory("Redis runs on port 6379 in this repo.", category="constraint")
    c1 = stage(world, "x_c1", "Redis runs on port 6380 in this repo.")
    c2 = stage(world, "x_c2", "Redis port is 6380.", user="Remember: the port changed to 6380")
    c3 = stage(world, "x_c3", "The README repeats the port.", category="observation", user="Remember: docs")
    c2_supersede = {"ids": [c2], "action": "supersede", "category": "constraint", "summary": "Redis port is 6380.",
                    "index_line": "- Redis port is 6380", "scope": [], "supersedes": [old], "reason_code": None,
                    "changes": "Later tasks that touch the Redis port must read src/app.py before they change it.",
                    "evidence": [{"kind": "code", "ref": "src/app.py:1", "quote": "PORT = 6380"}]}
    answer(world.fake, promote(c1), c2_supersede, drop_documented(c3))

    rc, _, _ = run_cli(world.home, capsys, "--lead")

    assert rc == 0
    assert staged_status(world.home, c1) == "promoted"
    assert staged_status(world.home, c2) == "promoted"
    assert staged_status(world.home, c3) == "dropped"

    status = official(world.home)
    assert status.get(c1) == "ACTIVE", status
    assert status.get(old) == "SUPERSEDED", status

    recs = audit_log(world.home)
    assert recs, "the audit leaves a log"
    assert any(r.get("run_id") for r in recs)
    assert any("task" in r for r in recs)
    assert any(r.get("repo_commit") == world.head for r in recs)
    assert any(abs(float(r.get("cost_usd", -1)) - 0.03) < 1e-9 for r in recs)
    decisions = [d for r in recs for d in (r.get("decisions") or [])]
    assert any(d.get("action") == "promote" and d.get("evidence") for d in decisions), decisions
    assert any(d.get("action") == "drop" and d.get("reason_code") == "documented" and d.get("evidence")
               for d in decisions), decisions
    applied = [i for r in recs for i in (r.get("applied_ids") or [])]
    assert {c1, c2} <= set(applied), applied


# -- crash after `planned` is written: replay, no second model call, no duplicate ------------------

@pytest.mark.parametrize("crash_before_write", [True, False], ids=["before-write", "after-write"])
def test_a_crash_after_planned_is_replayed_without_a_model_call_or_a_duplicate(world, capsys, monkeypatch,
                                                                             crash_before_write):
    from blast import BlastEngine
    c1 = stage(world, "x_c1", "Redis runs on port 6380 in this repo.")
    answer(world.fake, promote(c1))
    real = BlastEngine.push_memory
    crashed = []

    def crash_once(self, *a, **kw):
        if crashed:
            return real(self, *a, **kw)
        crashed.append(True)
        if crash_before_write:
            raise Crash()
        real(self, *a, **kw)
        raise Crash()

    monkeypatch.setattr(BlastEngine, "push_memory", crash_once)
    with pytest.raises(Crash):
        run_cli(world.home, capsys, "--lead")

    assert any("planned" in json.dumps(r) for r in audit_log(world.home)), "planned is logged before the write"
    assert world.fake.call_count() == 1

    monkeypatch.setattr(BlastEngine, "push_memory", real)
    rc, _, _ = run_cli(world.home, capsys, "--lead")

    assert rc == 0
    assert world.fake.call_count() == 1, "replaying the planned decisions calls no model"
    assert [r["id"] for r in official_rows(world.home)].count(c1) == 1, "exactly one official memory"
    assert staged_status(world.home, c1) == "promoted"
    assert any(c1 in (r.get("applied_ids") or []) for r in audit_log(world.home))


# -- secrets: never in formal memory, never in the log ---------------------------------------------

def test_a_credential_in_a_summary_or_reason_keeps_it_out_of_memory_and_the_log(world, capsys):
    set_env(world.home, PROJECT, "SERVICE_TOKEN", ENV_TOKEN)
    c1 = stage(world, "x_c1", "Redis runs on port 6380 in this repo.")
    c2 = stage(world, "x_c2", "Redis token note.", user="Remember: the docs mention the port")
    leaky = promote(c1, summary=f"Redis runs on port 6380; key {FAKE_KEY}")
    dropped = drop_documented(c2)
    dropped["reason"] = f"checked with {FAKE_KEY} and {ENV_TOKEN}"
    answer(world.fake, leaky, dropped)

    run_cli(world.home, capsys, "--lead")

    assert staged_status(world.home, c1) not in ("promoted", "merged"), "a credential memory is refused"
    assert staged_status(world.home, c2) == "dropped"
    for path in [world.home / "events.jsonl", staging_dir(world.home) / "audit.jsonl"]:
        text = path.read_text() if path.exists() else ""
        assert FAKE_KEY not in text, path
        assert ENV_TOKEN not in text, path


# -- three failures hold a candidate; --retry-held reviews it again --------------------------------

def test_three_failed_runs_hold_a_candidate_and_retry_held_reviews_it_again(world, capsys):
    c1 = stage(world, "x_c1", "Redis runs on port 6380 in this repo.")
    world.fake.answer("Sorry, I cannot give JSON today.")

    statuses = []
    for _ in range(3):
        rc, _, _ = run_cli(world.home, capsys, "--lead")
        assert rc != 3
        statuses.append(staged_status(world.home, c1))
    assert statuses == ["pending", "pending", "held"], statuses
    assert sum(1 for r in audit_log(world.home) if r.get("error")) >= 3

    before = world.fake.call_count()
    run_cli(world.home, capsys, "--lead")
    assert world.fake.call_count() == before, "a held candidate is not reviewed by a plain run"

    answer(world.fake, promote(c1))
    rc, _, _ = run_cli(world.home, capsys, "--lead", "--retry-held")
    assert rc == 0
    assert world.fake.call_count() == before + 1
    assert staged_status(world.home, c1) == "promoted"
