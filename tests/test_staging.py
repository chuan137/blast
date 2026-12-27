"""Staging: where a turn's candidate memories wait for the audit (unit). Red until the staging store exists.

Interface for the implementer (the tests import these lazily, so a missing name is an assertion failure):

    blast.memory.staging.StagingStore(home, project)     project: an id, or None for the unscoped store
        .dir                       $BLAST_HOME/projects/<id>/staging/   (unscoped: $BLAST_HOME/staging/_unscoped/)
        .add(candidate) -> "added" | "duplicate"          appends one CANDIDATE line; never rewrites a line
        .get(id) -> dict | None                           folded: the candidate + status, decided, reason
        .records(status=None, task=None) -> [dict]        folded, in first-written order
        .decide(id, status, reason=None, at=None)         appends a DECISION line; the last one wins
                                                          status: pending | promoted | merged | dropped | held
        .prune(now=None, apply=False, older_than_days=30) -> {"expired": [id, ...]}
                                                          expired = decided before now - older_than_days;
                                                          pending records are never expired here

    blast.pipeline.stages.StagingSink(home, embedder=None, author="curator")   name = "staging"
        .write(turn, memories, verdict=None, ref=None) -> [{"id", "created", ...}]   as MemorySink.write
        .refused                   int: memories refused because summary or tags hold a credential

A candidate dict (as read back): id, project, summary, category, tags, proposed_supersedes, ended, created,
gate_reason, status, source {turn_id, bus_ref, session_id, agent, role, task, item, repo, commit},
excerpt {user, transcript}. Excerpts: user <= 2000 chars, transcript <= 4000 chars, credentials removed.
"""
import importlib
import json
import os
import stat
import threading
import time
from pathlib import Path

from blast import BlastEngine
from blast.pipeline import Memory, Verdict
from blast.setup.projects import init_project, set_env

PROJECT = "test"
FAKE_KEY = "sk-TESTFAKEKEY0123456789abcd"  # fake credential, known format (sk-...)
ENV_TOKEN = "Qm4x7Lp2Vz9Rt5Wc8Nb3Hd6Jf1Ks0Gy"  # fake project env value, no known format


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


def sink_for(home):
    return need("blast.pipeline.stages", "StagingSink")(home)


def store_for(home, project=PROJECT):
    return need("blast.memory.staging", "StagingStore")(home, project)


def turn(tid="x_1", project=PROJECT, **kw):
    user = "Remember: redis runs on port 6380 in this repo"
    return {"turn_id": tid, "session_id": "s1", "project": project, "agent": "claude", "cwd": "/w",
            "extractor": "textstream", "user": user, "transcript": f"USER: {user}\nASSISTANT: Noted.",
            "tools": {}, "tool_errors": 0, "incomplete": False, "ended": 1000.0, **kw}


def mem(summary, category="observation", tags=("redis",), supersedes=()):
    return Memory(summary, category, list(tags), list(supersedes))


def staging_dir(home, project=PROJECT):
    return Path(home) / "projects" / project / "staging"


def all_bytes(home):
    return b"".join(p.read_bytes() for p in Path(home).rglob("*") if p.is_file())


# -- idempotency: one candidate per turn and memory --------------------------------------------

def test_the_same_turn_written_twice_leaves_one_candidate(tmp_path):
    sink = sink_for(tmp_path)
    first = sink.write(turn("x_1"), [mem("Redis runs on port 6380 in this repo.")])
    second = sink.write(turn("x_1"), [mem("Redis runs on port 6380 in this repo.")])

    assert [m["created"] for m in first] == [True]
    assert [m["created"] for m in second] == [False]
    assert len(store_for(tmp_path).records()) == 1


def test_the_candidate_id_is_the_learning_id_the_pipeline_derives_from_the_turn(tmp_path):
    out = sink_for(tmp_path).write(turn("x_1"), [mem("First memory."), mem("Second memory.")])

    assert [m["id"] for m in out] == [BlastEngine.deterministic_learning_id("pipeline:x_1", 0),
                                      BlastEngine.deterministic_learning_id("pipeline:x_1", 1)]
    assert sorted(r["id"] for r in store_for(tmp_path).records()) == sorted(m["id"] for m in out)


def test_a_rewritten_turn_keeps_the_text_it_was_first_given(tmp_path):
    sink = sink_for(tmp_path)
    sink.write(turn("x_1"), [mem("Redis runs on port 6380.")])
    sink.write(turn("x_1"), [mem("Redis runs on port 6381 instead.")])

    [rec] = store_for(tmp_path).records()
    assert rec["summary"] == "Redis runs on port 6380."


# -- concurrency: no row is lost ---------------------------------------------------------------

def test_concurrent_writers_lose_no_rows(tmp_path):
    errors = []

    def writer(n):
        try:
            sink = sink_for(tmp_path)  # one sink per thread: the lock is the file's, not the object's
            for i in range(25):
                sink.write(turn(f"x_{n}_{i}"), [mem(f"Memory {n} {i} about the build cache.")])
        except Exception as e:  # noqa: BLE001 - reported below, with the thread that failed
            errors.append((n, repr(e)))

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    lines = (staging_dir(tmp_path) / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]  # every line is whole JSON
    assert len(rows) >= 200
    assert len(store_for(tmp_path).records()) == 200


# -- provenance, time and state ----------------------------------------------------------------

def test_a_candidate_keeps_its_turn_session_task_role_time_and_state(tmp_path):
    sink = sink_for(tmp_path)
    verdict = Verdict(keep=True, reason="user rule", engine="fake")
    t = turn("x_9", session_id="s9", task="t9", item="fix", role="explorer", ended=1234.5)
    sink.write(t, [mem("Keep the retry bound at 3.", category="constraint", tags=("retry",))], verdict, ref=42)

    [rec] = store_for(tmp_path).records()
    assert rec["status"] == "pending"
    assert rec["summary"] == "Keep the retry bound at 3." and rec["category"] == "constraint"
    assert rec["tags"] == ["retry"]
    assert rec["ended"] == 1234.5
    assert abs(rec["created"] - time.time()) < 300, "created is the write time, not the turn's"
    assert rec["gate_reason"] == "user rule"
    src = rec["source"]
    assert src["turn_id"] == "x_9" and src["session_id"] == "s9"
    assert src["task"] == "t9" and src["role"] == "explorer" and src["item"] == "fix"
    assert src["bus_ref"] == 42


def test_a_decision_is_appended_and_the_read_shows_the_last_one(tmp_path):
    store = store_for(tmp_path)
    sink_for(tmp_path).write(turn("x_1"), [mem("Redis runs on port 6380.")])
    [rec] = store.records()
    before = (staging_dir(tmp_path) / "candidates.jsonl").read_bytes()

    store.decide(rec["id"], "promoted", reason="checked in code")
    store.decide(rec["id"], "dropped", reason="duplicate")

    after = (staging_dir(tmp_path) / "candidates.jsonl").read_bytes()
    assert after.startswith(before), "earlier lines are never rewritten"
    assert len(after.splitlines()) == len(before.splitlines()) + 2
    got = store.get(rec["id"])
    assert got["status"] == "dropped" and got["reason"] == "duplicate"
    assert store.records(status="pending") == []


# -- credentials: a candidate with one is never written; an excerpt loses it before it is cut ----

def test_a_credential_in_the_summary_refuses_that_candidate_and_counts_it(tmp_path):
    sink = sink_for(tmp_path)
    out = sink.write(turn("x_1"), [mem(f"Deploy with key {FAKE_KEY} on staging."),
                                   mem("Deploy staging with the make target.")])

    assert sink.refused == 1
    assert [m["id"] for m in out if m["created"]] == [BlastEngine.deterministic_learning_id("pipeline:x_1", 1)]
    assert [r["summary"] for r in store_for(tmp_path).records()] == ["Deploy staging with the make target."]
    assert FAKE_KEY.encode() not in all_bytes(tmp_path)


def test_a_credential_in_the_tags_refuses_that_candidate(tmp_path):
    sink = sink_for(tmp_path)
    sink.write(turn("x_1"), [mem("Retry three times.", tags=(FAKE_KEY,))])

    assert sink.refused == 1
    assert store_for(tmp_path).records() == []
    assert FAKE_KEY.encode() not in all_bytes(tmp_path)


def test_a_project_env_value_in_the_summary_refuses_the_candidate(tmp_path):
    init_project(tmp_path, PROJECT)
    set_env(tmp_path, PROJECT, "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    sink = sink_for(tmp_path)
    sink.write(turn("x_1"), [mem(f"The deploy token is {ENV_TOKEN}.")])

    assert sink.refused == 1
    assert store_for(tmp_path).records() == []
    for p in Path(tmp_path).rglob("*"):  # project.json is where the value is configured
        if p.is_file() and p.name != "project.json":
            assert ENV_TOKEN.encode() not in p.read_bytes(), p


def test_a_credential_in_the_user_text_is_removed_from_the_excerpt_before_it_is_cut(tmp_path):
    # The key starts at char 1991: cutting first would keep a fragment that no rule matches any more.
    user = "x" * 1990 + " " + FAKE_KEY + " and then more words after it."
    sink = sink_for(tmp_path)
    sink.write(turn("x_1", user=user), [mem("Use the staging key from the vault.")])

    [rec] = store_for(tmp_path).records()
    assert len(rec["excerpt"]["user"]) <= 2000
    assert "TESTFAKEKEY" not in rec["excerpt"]["user"]
    assert b"TESTFAKEKEY" not in all_bytes(tmp_path), "no fragment of the key reaches the disk"
    assert sink.refused == 0, "a credential in the excerpt is removed, not a reason to refuse"


def test_a_credential_in_the_transcript_is_removed_and_the_candidate_is_still_written(tmp_path):
    transcript = "USER: Set the CI token.\nASSISTANT: Set " + FAKE_KEY + " in CI and move on."
    sink = sink_for(tmp_path)
    sink.write(turn("x_1", transcript=transcript), [mem("Set the CI token in the secret store.")])

    [rec] = store_for(tmp_path).records()
    assert len(rec["excerpt"]["transcript"]) <= 4000 and "[REDACTED]" in rec["excerpt"]["transcript"]
    assert FAKE_KEY.encode() not in all_bytes(tmp_path)


# -- permissions: directory 0700, files 0600, whatever the umask --------------------------------

def test_the_staging_directory_is_0700_and_its_files_0600(tmp_path):
    old = os.umask(0)  # the loosest umask: the code must set the modes itself
    try:
        sink_for(tmp_path).write(turn("x_1"), [mem("Redis runs on port 6380.")])
        store_for(tmp_path).decide(store_for(tmp_path).records()[0]["id"], "promoted", reason="ok")
    finally:
        os.umask(old)

    d = staging_dir(tmp_path)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    files = [p for p in d.iterdir() if p.is_file()]
    assert files, "the store writes files in its directory"
    for p in files:
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, p.name


# -- projects: each store sees only its own; no project means _unscoped ------------------------

def test_two_projects_do_not_see_each_others_candidates(tmp_path):
    sink = sink_for(tmp_path)
    sink.write(turn("x_a", project="alpha"), [mem("Alpha uses port 7001.")])
    sink.write(turn("x_b", project="beta"), [mem("Beta uses port 7002.")])

    alpha = store_for(tmp_path, "alpha").records()
    beta = store_for(tmp_path, "beta").records()
    assert [r["summary"] for r in alpha] == ["Alpha uses port 7001."]
    assert [r["summary"] for r in beta] == ["Beta uses port 7002."]
    assert store_for(tmp_path, "alpha").get(beta[0]["id"]) is None
    assert b"Beta uses port" not in (staging_dir(tmp_path, "alpha") / "candidates.jsonl").read_bytes()


def test_a_candidate_with_no_project_goes_to_unscoped_and_no_project_sees_it(tmp_path):
    sink_for(tmp_path).write(turn("x_u", project=None), [mem("A turn with no project.")])

    unscoped = tmp_path / "staging" / "_unscoped" / "candidates.jsonl"
    assert unscoped.exists()
    assert [r["summary"] for r in store_for(tmp_path, None).records()] == ["A turn with no project."]
    assert store_for(tmp_path, PROJECT).records() == []
