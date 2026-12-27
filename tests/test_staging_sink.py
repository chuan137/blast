"""The pipeline's default sink is staging: what a run writes, what it does not, what survives a crash (feature).

Interface: see the header of tests/test_staging.py (StagingStore, StagingSink, sink name "staging").
Runs use build_pipeline with scripted engines (FunctionEngine), so no model is called. A pipeline built
directly with MemorySink still writes the official memory file; that is not tested here.
"""
import importlib
import json
import re
import shutil
import time
from pathlib import Path

import pytest
import yaml

from blast.bus import LocalBus
from blast.pipeline import FunctionEngine, Gate, Pipeline, Writer, build_pipeline
from blast.pipeline.skill import BUILTIN_DIR
from fakes import FakeEmbedder, bound_engine

PROJECT = "test"
FAKE_KEY = "sk-TESTFAKEKEY0123456789abcd"  # fake credential, known format
OLD_TEXT = "Redis runs on port 6379 in this repo, the old default."


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


class Crash(BaseException):
    """The process dies here. BaseException, so nothing in the pipeline catches it."""


class Clock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, secs):
        self.t += secs


def staging_sink_class():
    return need("blast.pipeline.stages", "StagingSink")


def store(home, project=PROJECT):
    return need("blast.memory.staging", "StagingStore")(home, project)


def turn(tid, **kw):
    user = f"Remember: fact {tid} is worth keeping. Redis runs on port 6380 in this repo."
    return {"turn_id": tid, "session_id": "s1", "project": PROJECT, "agent": "claude", "cwd": "/w",
            "extractor": "textstream", "user": user, "transcript": f"USER: {user}\nASSISTANT: Noted.",
            "tools": {}, "tool_errors": 0, "incomplete": False, **kw}


def explorer_turn(tid, **kw):  # a transcript turn of an explorer run: it has a task and the run's role
    return turn(tid, extractor="native", collector="transcript", task="t9", role="explorer", **kw)


def lead_turn(tid, **kw):  # a transcript turn of a lead conversation: no task
    return turn(tid, extractor="native", collector="transcript", **kw)


def tid_of(prompt):
    m = re.search(r"fact (\S+) is worth", prompt or "")
    return m.group(1) if m else None


def gate_fn(system, prompt):
    return '{"keep": true, "reason": "user rule"}' if "Remember" in prompt else '{"keep": false, "reason": "routine"}'


def writer_fn(system, prompt):
    return json.dumps({"memories": [{"summary": f"Fact {tid_of(prompt)} is worth keeping, recorded in full.",
                                     "category": "observation", "tags": ["redis"]}]})


def engines(gate=gate_fn, writer=writer_fn):
    return FunctionEngine(gate, name="gate"), FunctionEngine(writer, name="writer")


def run_default(home, bus, *, gate=gate_fn, writer=writer_fn, consumer="pipeline"):
    g, w = engines(gate, writer)
    pipe = build_pipeline(home, bus=bus, gate=g, writer=w, embedder=FakeEmbedder(), consumer=consumer)
    pipe.run(since=0, timeout=0.3)
    return pipe, g, w


def official_rows(home):
    path = Path(home) / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def official_bytes(home):
    path = Path(home) / "events.jsonl"
    return path.read_bytes() if path.exists() else b""


def seed_official_memory(home):
    eng = bound_engine(home, FakeEmbedder())  # registers project "test"
    return eng.push_event(OLD_TEXT, repo=eng.project.repo, project_id=PROJECT)


@pytest.fixture
def home(tmp_path):
    bound_engine(tmp_path, FakeEmbedder())  # registers project "test"
    return tmp_path


# -- a run stages candidates and leaves the official memory alone -----------------------------

def test_a_default_run_stages_the_candidate_and_the_official_file_does_not_change(home):
    seed_official_memory(home)
    before = official_bytes(home)
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    bus.publish("extract", "turn.extracted", turn("x_2", user="rename the variable", transcript="USER: rename"))

    run_default(home, bus)

    assert official_bytes(home) == before, "the official events.jsonl is not written by the default pipeline"
    [rec] = store(home).records()
    assert rec["source"]["turn_id"] == "x_1" and rec["status"] == "pending"
    assert rec["summary"] == "Fact x_1 is worth keeping, recorded in full."
    written = [e.data for e in bus.read("pipeline")[0] if e.type == "memory.written"]
    assert [w["sink"] for w in written] == ["staging"]


def test_running_again_adds_no_candidate(home):
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    run_default(home, bus)
    assert len(store(home).records()) == 1

    _, gate, _ = run_default(home, bus)  # the cursor is past the turn: nothing is handled
    assert gate.calls == []
    assert len(store(home).records()) == 1


def test_handling_the_same_turn_under_a_new_consumer_still_leaves_one_candidate(home):
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    run_default(home, bus)

    _, _, writer = run_default(home, bus, consumer="other")  # a second pipeline re-reads it
    assert writer.calls == [], "the candidate is already staged: no second writer call for the turn"
    assert [r["source"]["turn_id"] for r in store(home).records()] == ["x_1"]


# -- crashes and failures never lose a turn and never duplicate a candidate ---------------------

def test_a_crash_after_the_candidate_is_written_leaves_exactly_one(home):
    base = staging_sink_class()

    class CrashAfterWrite(base):  # the candidate is on disk, then the process dies
        def write(self, turn, memories, verdict=None, ref=None):
            super().write(turn, memories, verdict, ref=ref)
            raise Crash("after the staging write")

    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    g, w = engines()
    crashing = Pipeline(bus, Gate(g), Writer(w), CrashAfterWrite(home, embedder=FakeEmbedder()), home=home)
    with pytest.raises(Crash):
        crashing.run(since=0, timeout=0.3)
    assert len(store(home).records()) == 1

    run_default(home, bus)  # the restart handles the turn again
    assert [r["source"]["turn_id"] for r in store(home).records()] == ["x_1"]


def test_a_failed_staging_write_retries_the_turn_and_loses_nothing(home):
    base = staging_sink_class()

    class FailsOnce(base):
        failures = 1

        def write(self, turn, memories, verdict=None, ref=None):
            if self.failures > 0:
                self.failures -= 1
                raise RuntimeError("staging is not ready")
            return super().write(turn, memories, verdict, ref=ref)

    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    clock = Clock(start=time.time() + 60)
    g, w = engines()
    pipe = Pipeline(bus, Gate(g), Writer(w), FailsOnce(home, embedder=FakeEmbedder()), home=home, clock=clock)
    pipe.run(since=0, timeout=0.3)
    assert pipe.stats["failed"] == 1
    assert store(home).records() == []

    clock.advance(3600)  # past the first backoff
    pipe.run(timeout=0.3)
    assert [r["source"]["turn_id"] for r in store(home).records()] == ["x_1"]


# -- the writer's supersede is only a proposal --------------------------------------------------

def test_a_supersede_from_the_writer_is_proposed_and_the_old_memory_stays_active(home):
    old = seed_official_memory(home)
    before = official_bytes(home)

    def writer(system, prompt):
        return json.dumps({"memories": [{"summary": "Redis runs on port 6380 in this repo since the move.",
                                         "category": "observation", "tags": ["redis"],
                                         "supersedes": [old] if old in prompt else []}]})

    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1", ended=time.time() + 3600))
    run_default(home, bus, writer=writer)

    [rec] = store(home).records()
    assert rec["proposed_supersedes"] == [old]
    assert official_bytes(home) == before, "no supersede record is written to the official file"
    active = {h["id"] for h in bound_engine(home, FakeEmbedder()).query_events(OLD_TEXT, top_k=5)}
    assert old in active


# -- the inputs lead and explorer are off by default ----------------------------------------------

def test_lead_and_explorer_turns_stage_nothing_while_their_switches_are_off(home):
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", explorer_turn("x_e"))
    bus.publish("extract", "turn.extracted", lead_turn("x_l"))

    _, gate, _ = run_default(home, bus)

    assert gate.calls == [], "an input that is off is not read at all"
    assert store(home).records() == []


def write_skill_with_explorer_on(home):
    """A copy of the built-in ltm skill under $BLAST_HOME with the explorer input switched on."""
    dest = Path(home) / "pipelines" / "ltm"
    shutil.copytree(BUILTIN_DIR / "ltm", dest)
    cfg = yaml.safe_load((dest / "pipeline.yaml").read_text(encoding="utf-8"))
    cfg["inputs"]["explorer"] = {"enabled": True, "projects": None}
    (dest / "pipeline.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")


def test_an_explorer_turn_is_staged_with_its_task_and_role_once_the_switch_is_on(home):
    write_skill_with_explorer_on(home)
    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", explorer_turn("x_e", ended=time.time() + 3600))  # after the input opens at the first run

    run_default(home, bus)

    [rec] = store(home).records()
    assert rec["source"]["role"] == "explorer" and rec["source"]["task"] == "t9"
    assert rec["source"]["turn_id"] == "x_e"


# -- credentials in the model's output never reach staging ---------------------------------------

def test_a_memory_with_a_credential_is_refused_and_the_rest_of_the_turn_is_staged(home):
    def writer(system, prompt):
        return json.dumps({"memories": [
            {"summary": f"Deploy with {FAKE_KEY} on staging.", "category": "observation"},
            {"summary": "Deploy staging with the make target.", "category": "observation"}]})

    bus = LocalBus(home)
    bus.publish("extract", "turn.extracted", turn("x_1"))
    pipe, _, _ = run_default(home, bus, writer=writer)

    assert pipe.sink.refused == 1
    assert [r["summary"] for r in store(home).records()] == ["Deploy staging with the make target."]
    for p in Path(home).rglob("*"):
        if p.is_file():
            assert FAKE_KEY.encode() not in p.read_bytes(), p
