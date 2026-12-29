"""Pipeline ledger inputs: inputs/roles/prompts/credentials/project boundary/summary."""
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import pytest
import yaml

from blast.bus import LocalBus
from blast.cli import main
from blast.setup.projects import init_project, set_env
from blast.pipeline.skill import BUILTIN_DIR
from blast.pipeline import Ledger, build_pipeline
from fakes import FakeEmbedder, bound_engine

from test_pipeline_ledger import (
    Clock, Crash, Crashing, PROJECT,
    calls, expected_ids, gate_answer, home, make, memory_ids,
    model, tid_of, turn, unit, writer_answer,
)


# -- inputs: pipeline.yaml's switches, the first enable, and what a turn's end time may supersede ----
# The switches are read from the ltm skill in the home (set_inputs writes it); a missing ``inputs`` is all off.
# With any switch on, the pipeline reads only the transcript turns (collector=transcript), which the scanner
# publishes; textstream, turns and runner-collected native turns are not read then.
# Two inputs: ``explorer`` reads the turns of an explorer run (a task and its role), ``lead`` a person's
# conversation (no task). A turn of any other role has no input and is never read.

ON, OFF = True, False
ALLOWED = [PROJECT]


def set_inputs(home, **inputs):
    """The ltm skill in ``home`` (a copy of the built-in one) with these inputs: name=(enabled, projects)."""
    d = home / "pipelines" / "ltm"
    if not d.exists():
        shutil.copytree(BUILTIN_DIR / "ltm", d)
    cfg = yaml.safe_load((d / "pipeline.yaml").read_text(encoding="utf-8"))
    cfg["inputs"] = {name: {"enabled": on, "projects": list(projects)} for name, (on, projects) in inputs.items()}
    (d / "pipeline.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")


def emit(bus, data):
    return bus.publish("extract", "turn.extracted", data)


def explorer_turn(tid, **kw):  # a transcript turn of an explorer run: it has a task and the run's role
    return turn(tid, extractor="native", collector="transcript", task="t9", role="explorer", **kw)


def lead_turn(tid, **kw):  # a transcript turn of a lead conversation: no task
    return turn(tid, extractor="native", collector="transcript", **kw)


def gate_turns(gate):
    return sorted(tid_of(c["prompt"]) for c in gate.calls)


def run_pipe(home, bus, *, clock=None, gate=None, writer=None, since=0):
    gate = gate or model("gate", gate_answer)
    writer = writer or model("writer", writer_answer)
    pipe = make(home, bus, gate=gate, writer=writer, clock=clock or Clock(start=1000.0))
    pipe.run(since=since, timeout=0.3)
    return pipe, gate, writer


def supersedes(target, summary):
    """A writer that retires ``target`` when the prompt shows it as related to the turn."""
    def answer(tid, prompt):
        return json.dumps({"memories": [{"summary": summary, "category": "observation",
                                         "supersedes": [target] if target in prompt else []}]})
    return answer


def says(summary):
    return lambda tid, prompt: json.dumps({"memories": [{"summary": summary, "category": "observation"}]})


def active(eng, text):
    return {h["id"] for h in eng.query_events(text, top_k=5)}


def test_without_inputs_in_pipeline_yaml_explorer_and_lead_turns_are_off(home):
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_a", ended=2000.0))
    emit(bus, lead_turn("x_l", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == [], "an off input asks no model"
    assert pipe.summary()["skipped"] == {"input_off": 2}


@pytest.mark.parametrize("on, read", [("explorer", ["x_a"]), ("lead", ["x_l"])])
def test_each_switch_opens_only_its_own_turns(home, on, read):
    set_inputs(home, explorer=(on == "explorer", ALLOWED), lead=(on == "lead", ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_a", ended=2000.0))
    emit(bus, lead_turn("x_l", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == read
    assert pipe.summary()["skipped"] == {"input_off": 1}


def test_both_switches_on_read_both_kinds_of_turn(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(ON, ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_a", ended=2000.0))
    emit(bus, lead_turn("x_l", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == ["x_a", "x_l"]
    assert "input_off" not in pipe.summary()["skipped"]


@pytest.mark.parametrize("with_task, on", [(True, "explorer"), (False, "lead")])
def test_a_transcript_turn_is_explorer_input_with_a_task_and_lead_input_without(home, with_task, on):
    set_inputs(home, explorer=(on == "explorer", ALLOWED), lead=(on == "lead", ALLOWED))
    bus = LocalBus(home)
    extra = {"task": "t9", "role": "explorer"} if with_task else {}
    emit(bus, turn("x_r", extractor="native", collector="transcript", ended=2000.0, **extra))

    _, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == ["x_r"]


def test_a_transcript_turn_with_a_task_is_not_lead_input(home):
    set_inputs(home, explorer=(OFF, ALLOWED), lead=(ON, ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_a", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == [] and pipe.summary()["skipped"] == {"input_off": 1}


def test_only_transcript_turns_are_read_while_a_switch_is_on(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(OFF, ALLOWED))
    bus = LocalBus(home)
    emit(bus, turn("x_text", task="t9", ended=2000.0))  # textstream
    emit(bus, turn("x_turns", extractor="turns", agent="claude", task="t9", ended=2000.0))
    emit(bus, turn("x_run", extractor="native", collector="runner", task="t9", ended=2000.0))
    emit(bus, explorer_turn("x_tr", ended=2000.0))

    _, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == ["x_tr"]


def test_a_project_outside_the_list_is_project_not_allowed(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(ON, ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_a", project="other", ended=2000.0))
    emit(bus, lead_turn("x_l", project="other", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == []
    assert pipe.summary()["skipped"] == {"project_not_allowed": 2}


def test_textstream_and_codex_turns_without_a_task_are_read_as_before(home):
    bus = LocalBus(home)
    emit(bus, turn("x_t"))
    emit(bus, turn("x_c", extractor="turns", agent="codex"))

    _, gate, _ = run_pipe(home, bus)  # default inputs: all off, so the sources are main's

    assert gate_turns(gate) == ["x_c", "x_t"]


def test_a_turn_that_ended_before_the_first_enabled_run_is_before_enabled(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(OFF, ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_old", ended=500.0))
    emit(bus, explorer_turn("x_new", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus, since=0)  # since=0 is no way around the floor

    assert gate_turns(gate) == ["x_new"]
    assert pipe.summary()["skipped"] == {"before_enabled": 1}


def test_a_turn_without_an_end_is_judged_by_its_place_in_the_channel(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(OFF, ALLOWED))
    bus = LocalBus(home)
    clock = Clock(start=1000.0)
    emit(bus, explorer_turn("x_before"))  # published before the first enabled run

    pipe, gate, _ = run_pipe(home, bus, clock=clock, since=0)
    assert gate_turns(gate) == [] and pipe.summary()["skipped"] == {"before_enabled": 1}

    emit(bus, explorer_turn("x_after"))
    _, gate, _ = run_pipe(home, bus, clock=clock, since=None)
    assert gate_turns(gate) == ["x_after"]


def test_a_reopened_input_counts_from_the_reopening(home):
    bus = LocalBus(home)
    clock = Clock(start=1000.0)
    set_inputs(home, explorer=(ON, ALLOWED), lead=(OFF, ALLOWED))
    run_pipe(home, bus, clock=clock)  # first open at 1000
    set_inputs(home, explorer=(OFF, ALLOWED), lead=(OFF, ALLOWED))
    clock.t = 1500.0
    run_pipe(home, bus, clock=clock)  # switched off at 1500
    emit(bus, explorer_turn("x_mid", ended=1200.0))  # ended after the first open, before the reopening
    set_inputs(home, explorer=(ON, ALLOWED), lead=(OFF, ALLOWED))
    clock.t = 2000.0
    emit(bus, explorer_turn("x_late", ended=2100.0))

    pipe, gate, _ = run_pipe(home, bus, clock=clock)

    assert gate_turns(gate) == ["x_late"]
    assert pipe.summary()["skipped"]["before_enabled"] == 1


# -- roles: each input reads its own role; a turn with no role is not read -----------------------

def test_a_task_turn_with_no_role_is_role_unknown_and_asks_no_model(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(ON, ALLOWED))
    bus = LocalBus(home)
    emit(bus, turn("x_r", extractor="native", collector="transcript", task="t9", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == []
    assert pipe.summary()["skipped"] == {"role_unknown": 1}


@pytest.mark.parametrize("role", ["implementer", "lead"])
def test_a_role_with_no_input_is_input_off_and_asks_no_model(home, role):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(ON, ALLOWED))
    bus = LocalBus(home)
    emit(bus, turn("x_r", extractor="native", collector="transcript", task="t9", role=role, ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == []
    assert pipe.summary()["skipped"] == {"input_off": 1}


def test_only_the_explorer_role_is_read_while_explorer_is_on(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(OFF, ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_e", ended=2000.0))
    emit(bus, turn("x_i", extractor="native", collector="transcript", task="t9", role="implementer", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == ["x_e"]
    assert pipe.summary()["skipped"] == {"input_off": 1}


# -- prompts: each input has its own gate.md and SKILL.md; the root pair serves when all are off -------

ROOT_PROMPTS = ("root gate v1", "root writer v1")
INPUT_PROMPTS = {"lead": ("lead gate v1", "lead writer v1"), "explorer": ("explorer gate v1", "explorer writer v1")}


def prompts_in(home, *, on=(), prompts=INPUT_PROMPTS):
    """The ltm skill in ``home``: the root gate.md and SKILL.md, and inputs/<name>/gate.md and SKILL.md for
    each name in ``prompts``. The inputs named in ``on`` are switched on, the others off."""
    d = home / "pipelines" / "ltm"
    if not d.exists():
        shutil.copytree(BUILTIN_DIR / "ltm", d)
    (d / "gate.md").write_text(ROOT_PROMPTS[0], encoding="utf-8")
    (d / "SKILL.md").write_text(ROOT_PROMPTS[1], encoding="utf-8")
    for name, (gate_text, writer_text) in prompts.items():
        folder = d / "inputs" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "gate.md").write_text(gate_text, encoding="utf-8")
        (folder / "SKILL.md").write_text(writer_text, encoding="utf-8")
    set_inputs(home, explorer=("explorer" in on, ALLOWED), lead=("lead" in on, ALLOWED))


def systems(engine, tid):
    return {c["system"] for c in calls(engine, tid)}


def test_lead_and_explorer_turns_each_use_their_own_prompts(home):
    prompts_in(home, on=("explorer", "lead"))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_e", ended=2000.0))
    emit(bus, lead_turn("x_l", ended=2000.0))

    _, gate, writer = run_pipe(home, bus)

    assert systems(gate, "x_e") == {"explorer gate v1"} and systems(writer, "x_e") == {"explorer writer v1"}
    assert systems(gate, "x_l") == {"lead gate v1"} and systems(writer, "x_l") == {"lead writer v1"}


def test_with_every_input_off_the_root_prompts_are_used(home):
    prompts_in(home, on=())
    bus = LocalBus(home)
    emit(bus, turn("x_t"))  # a textstream turn: read while no input is on

    _, gate, writer = run_pipe(home, bus)

    assert systems(gate, "x_t") == {ROOT_PROMPTS[0]} and systems(writer, "x_t") == {ROOT_PROMPTS[1]}


def _waiting_lead_unit(home):
    """A lead turn whose gate answer is saved while the writer is down: its unit waits. Returns the engines and clock."""
    prompts_in(home, on=("explorer", "lead"))
    bus = LocalBus(home)
    emit(bus, lead_turn("x_l", ended=2000.0))
    clock = Clock(start=1000.0)
    gate = model("gate", gate_answer)
    writer = model("writer", writer_answer, down=lambda tid: tid == "x_l")
    make(home, bus, gate=gate, writer=writer, clock=clock).run(since=0, timeout=0.3)
    assert len(calls(gate, "x_l")) == 1 and len(calls(writer, "x_l")) == 1
    clock.advance(5000)
    return bus, gate, writer, clock


def test_changing_the_explorer_prompt_leaves_a_lead_unit_at_its_saved_gate_answer(home):
    bus, gate, writer, clock = _waiting_lead_unit(home)

    prompts_in(home, on=("explorer", "lead"),
               prompts={**INPUT_PROMPTS, "explorer": ("explorer gate v2", "explorer writer v2")})
    make(home, bus, gate=gate, writer=writer, clock=clock).run(timeout=0.3)

    assert len(calls(gate, "x_l")) == 1, "the explorer prompt changed: the lead unit does not restart at the gate"


def test_changing_the_lead_prompt_sends_a_waiting_lead_unit_back_to_the_gate(home):
    bus, gate, writer, clock = _waiting_lead_unit(home)

    prompts_in(home, on=("explorer", "lead"),
               prompts={**INPUT_PROMPTS, "lead": ("lead gate v2", "lead writer v2")})
    make(home, bus, gate=gate, writer=writer, clock=clock).run(timeout=0.3)

    assert len(calls(gate, "x_l")) == 2, "the lead prompt changed: the lead unit goes back to the gate"


def test_build_pipeline_include_reads_both_inputs_for_a_dry_run_and_still_checks_projects(home):
    from blast.pipeline import build_pipeline

    set_inputs(home, explorer=(OFF, ALLOWED), lead=(OFF, ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_a", ended=1.0))  # before any enable: include ignores the floor
    emit(bus, lead_turn("x_l", project="other", ended=1.0))
    gate, writer, out = model("gate", gate_answer), model("writer", writer_answer), home / "dry.jsonl"

    pipe = build_pipeline(home, bus=bus, gate=gate, writer=writer, embedder=FakeEmbedder(), dry_run=out,
                          include=("explorer", "lead"))
    pipe.run(since=0, timeout=0.3)

    assert gate_turns(gate) == ["x_a"]
    assert pipe.summary()["skipped"] == {"project_not_allowed": 1}
    assert [json.loads(line)["turn_id"] for line in out.read_text().splitlines()] == ["x_a"]


def _exit_code(argv):
    try:
        return main(argv) or 0
    except SystemExit as e:
        return e.code


def test_learn_run_include_is_for_dry_runs_only_and_creates_no_state(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    base = ["--home", str(home), "learn", "run", "--include", "lead,explorer", "--once", "--idle", "0.1"]

    assert _exit_code(base) == 2
    assert not (home / "pipelines-state").exists()
    assert _exit_code([*base, "--dry-run", str(home / "dry.jsonl")]) == 0
    assert not (home / "pipelines-state" / "ltm" / "pipeline" / "units.jsonl").exists(), "the real ledger is untouched"


def test_learn_run_include_refuses_agent_and_names_the_inputs_it_accepts(tmp_path, capfd):
    home = tmp_path / "home"
    home.mkdir()
    argv = ["--home", str(home), "learn", "run", "--include", "agent", "--once", "--idle", "0.1",
            "--dry-run", str(home / "dry.jsonl")]

    assert _exit_code(argv) == 2
    captured = capfd.readouterr()
    text = captured.out + captured.err
    assert "explorer" in text and "lead" in text, f"the error must name the accepted inputs: {text!r}"


# -- supersedes: only a memory whose source ended earlier, judged by the turn's end time ----------

@pytest.mark.parametrize("memory_ended, turn_ended, superseded", [(2000.0, 3000.0, True), (3000.0, 2000.0, False)])
def test_a_memory_is_superseded_only_by_a_turn_that_ended_after_its_source(home, memory_ended, turn_ended, superseded):
    eng = bound_engine(home, FakeEmbedder())
    bus, clock = LocalBus(home), Clock(start=1000.0)
    emit(bus, turn("x_1", ended=memory_ended))
    run_pipe(home, bus, clock=clock, writer=model("writer", says("Redis runs on port 6379 in this repo (x_1)")))
    old = expected_ids(["x_1"])[0]
    emit(bus, turn("x_2", ended=turn_ended))

    _, _, writer = run_pipe(home, bus, clock=clock, since=None,
                            writer=model("writer", supersedes(old, "Redis runs on port 6380 in this repo (x_2)")))

    assert old in calls(writer, "x_2")[0]["prompt"], "the old memory must be related to the new turn"
    assert (old in active(eng, "redis runs on port 6379 in this repo")) == (not superseded)


@pytest.mark.parametrize("offset, superseded", [(3600.0, True), (-3600.0, False)])
def test_a_memory_without_a_source_end_is_compared_by_when_it_was_written(home, offset, superseded):
    eng = bound_engine(home, FakeEmbedder())
    old = eng.push_event("redis runs on port 6379 in this repo", repo=eng.project.repo, project_id=PROJECT)
    bus = LocalBus(home)
    emit(bus, turn("x_2", ended=time.time() + offset))

    _, _, writer = run_pipe(home, bus, clock=Clock(), writer=model("writer", supersedes(old, "Redis runs on port 6380 in this repo (x_2)")))

    assert old in calls(writer, "x_2")[0]["prompt"]
    assert (old in active(eng, "redis runs on port 6379 in this repo")) == (not superseded)


def test_a_turn_without_an_end_writes_but_supersedes_nothing(home):
    eng = bound_engine(home, FakeEmbedder())
    old = eng.push_event("redis runs on port 6379 in this repo", repo=eng.project.repo, project_id=PROJECT)
    bus = LocalBus(home)
    emit(bus, turn("x_2"))  # no end time

    _, _, writer = run_pipe(home, bus, clock=Clock(), writer=model("writer", supersedes(old, "Redis runs on port 6380 in this repo (x_2)")))

    assert old in calls(writer, "x_2")[0]["prompt"]
    assert expected_ids(["x_2"])[0] in memory_ids(home)
    assert old in active(eng, "redis runs on port 6379 in this repo")


def test_a_newer_turn_keeps_its_memory_when_an_older_turn_is_read_after_it(home):
    eng = bound_engine(home, FakeEmbedder())
    bus = LocalBus(home)
    new_id = expected_ids(["x_new"])[0]
    emit(bus, turn("x_new", ended=3000.0))
    emit(bus, turn("x_old", ended=2000.0))

    def answer(tid, prompt):
        if tid == "x_old":
            return json.dumps({"memories": [{"summary": "Redis runs on port 6379 in this repo (x_old)",
                                             "category": "observation",
                                             "supersedes": [new_id] if new_id in prompt else []}]})
        return json.dumps({"memories": [{"summary": "Redis runs on port 6380 in this repo (x_new)",
                                         "category": "observation"}]})

    _, _, writer = run_pipe(home, bus, clock=Clock(), writer=model("writer", answer))

    assert new_id in calls(writer, "x_old")[0]["prompt"], "the newer memory must be related to the older turn"
    assert new_id in active(eng, "redis runs on port 6380 in this repo")


@pytest.mark.parametrize("offset, superseded", [(-3600.0, False), (3600.0, True)])
def test_dry_run_applies_the_same_supersede_limit(home, offset, superseded):
    from blast.pipeline import build_pipeline

    eng = bound_engine(home, FakeEmbedder())
    old = eng.push_event("redis runs on port 6379 in this repo", repo=eng.project.repo, project_id=PROJECT)
    bus = LocalBus(home)
    emit(bus, turn("x_2", ended=time.time() + offset))
    gate, out = model("gate", gate_answer), home / "dry.jsonl"
    writer = model("writer", supersedes(old, "Redis runs on port 6380 in this repo (x_2)"))

    build_pipeline(home, bus=bus, gate=gate, writer=writer, embedder=FakeEmbedder(), dry_run=out).run(since=0, timeout=0.3)

    (rec,) = [json.loads(line) for line in out.read_text().splitlines()]
    assert old in calls(writer, "x_2")[0]["prompt"]
    assert (old in rec["supersedes"]) == superseded


# -- credentials: a turn that carries one is skipped before any model, in every path ---------------
# All secrets here are synthetic. The check is the one textstream redacts with (SECRET), plus [REDACTED].

SECRET_PASS = "password=SYNTHETIC-PASS-123456"
SECRET_TOKEN = "ghp_SYNTHETICTOKEN0000000000000"


def chat(tid, text, transcript=None):
    """A turn whose user asks ``text``; the transcript (default: the same, with a reply) can differ."""
    req = f"Remember: fact {tid} is worth keeping. {text}"
    reply = transcript if transcript is not None else "Noted."
    return turn(tid, user=req, transcript=f"USER: {req}\nASSISTANT: {reply}")


def occurrences(home, needle):
    """How many times ``needle`` appears in any file under ``home``: the bus, the ledger, the channels."""
    return sum(p.read_bytes().count(needle.encode()) for p in Path(home).rglob("*") if p.is_file())


CREDENTIAL_CASES = {
    "user": (chat("x_bad", f"Deploy with {SECRET_PASS}."), SECRET_PASS),
    "transcript": (chat("x_bad", "Routine question about the build.", f"Set {SECRET_TOKEN} in CI."), SECRET_TOKEN),
    "redacted": (chat("x_bad", "Deploy with password=[REDACTED]."), "[REDACTED]"),
}
ORDINARY = [  # ordinary code talk must still be read
    "Read the token with os.environ['API_TOKEN'] before the call.",
    "The secret key lives in the vault, so rotate it every week.",
    "Add a password: str argument to login() and a test for it.",
]


@pytest.mark.parametrize("where", sorted(CREDENTIAL_CASES))
def test_a_formal_run_asks_no_model_about_a_turn_with_a_credential(home, where):
    bad, needle = CREDENTIAL_CASES[where]
    bus = LocalBus(home)
    emit(bus, bad)
    emit(bus, chat("x_ok", ORDINARY[0]))
    before = occurrences(home, needle)

    pipe, gate, writer = run_pipe(home, bus)

    assert calls(gate, "x_bad") == [] and calls(writer, "x_bad") == []
    assert gate_turns(gate) == ["x_ok"], "the turn without a credential is still read"
    assert pipe.summary()["skipped"] == {"credential": 1}
    assert occurrences(home, needle) == before, "the credential is in no bus, ledger or channel record"


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_code_talk_is_not_taken_for_a_credential(home, text):
    bus = LocalBus(home)
    emit(bus, chat("x_ok", text))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == ["x_ok"]
    assert "credential" not in pipe.summary()["skipped"]


def test_a_dry_run_asks_no_model_about_a_turn_with_a_credential(home):
    bad, needle = CREDENTIAL_CASES["user"]
    bus = LocalBus(home)
    emit(bus, bad)
    gate, writer, out = model("gate", gate_answer), model("writer", writer_answer), home / "dry.jsonl"

    pipe = build_pipeline(home, bus=bus, gate=gate, writer=writer, embedder=FakeEmbedder(), dry_run=out)
    pipe.run(since=0, timeout=0.3)

    assert calls(gate) == [] and calls(writer) == []
    assert pipe.summary()["skipped"] == {"credential": 1}
    assert not out.exists() or needle not in out.read_text()


def test_process_asks_no_model_about_a_turn_with_a_credential(home):
    bad, needle = CREDENTIAL_CASES["transcript"]
    bus = LocalBus(home)
    ev = emit(bus, bad)
    gate, writer = model("gate", gate_answer), model("writer", writer_answer)

    res = make(home, bus, gate=gate, writer=writer).process(ev)

    assert res["outcome"] == "skipped" and res["reason"] == "credential"
    assert calls(gate) == [] and calls(writer) == []
    assert needle not in json.dumps(res)


def test_a_unit_sealed_before_the_upgrade_is_skipped_when_it_runs(home):
    """A unit sealed by the old code: its input holds the credential, and no check ran at its seal."""
    bus = LocalBus(home)
    run_pipe(home, bus, since=None)  # the ledger starts here, before the turn exists
    bad, needle = CREDENTIAL_CASES["user"]
    ev = emit(bus, bad)
    before = occurrences(home, needle)
    ledger = Ledger(home / "pipelines-state" / "ltm" / "pipeline")
    ledger.save(unit(ev), "input", {"source": bad})
    ledger.append("SEAL", unit=unit(ev), ref=ev.id, turn_id="x_bad")

    pipe, gate, writer = run_pipe(home, bus, since=None)

    assert calls(gate, "x_bad") == [] and calls(writer, "x_bad") == []
    assert pipe.summary()["skipped"] == {"credential": 1}
    assert occurrences(home, needle) == before, "the run leaves no copy of the credential in the ledger"


# -- credentials from a project's env: the value has no known prefix, so only the env can name it ---
# The value is synthetic and has no known prefix. In a turn it stands alone on its line after "API Key".

ENV_TOKEN = "Qm4x7Lp2Vz9Rt5Wc8Nb3Hd6Jf1Ks0Gy"
ENV_BODY = f"Here is the API Key\n{ENV_TOKEN}\nuse it for the deploy."


def outside_projects(home, needle):
    """How many times ``needle`` is in a file under ``home`` other than a project's own file (its env is there)."""
    return sum(p.read_bytes().count(needle.encode()) for p in Path(home).rglob("*")
               if p.is_file() and "projects" not in p.relative_to(home).parts)


def run_either(home, bus, mode, gate, writer):
    """The formal run (``run``) or a dry run (``dry``) on one bus; returns the pipeline."""
    if mode == "run":
        pipe = make(home, bus, gate=gate, writer=writer, clock=Clock(start=1000.0))
    else:
        pipe = build_pipeline(home, bus=bus, gate=gate, writer=writer, embedder=FakeEmbedder(),
                              dry_run=home / "dry.jsonl")
    pipe.run(since=0, timeout=0.3)
    return pipe


@pytest.mark.parametrize("mode", ["run", "dry"])
@pytest.mark.parametrize("where", ["user", "transcript"])
def test_a_project_env_secret_in_a_turn_asks_no_model(home, mode, where):
    set_env(home, PROJECT, "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    bad = chat("x_bad", ENV_BODY) if where == "user" else chat("x_bad", "Routine question.", ENV_BODY)
    bus = LocalBus(home)
    emit(bus, bad)
    emit(bus, chat("x_ok", ORDINARY[0]))
    before = outside_projects(home, ENV_TOKEN)  # the copies the turns themselves put on the bus
    gate, writer = model("gate", gate_answer), model("writer", writer_answer)

    pipe = run_either(home, bus, mode, gate, writer)

    assert calls(gate, "x_bad") == [] and calls(writer, "x_bad") == []
    assert gate_turns(gate) == ["x_ok"], "the turn without the secret is still read"
    assert pipe.summary()["skipped"] == {"credential": 1}
    assert outside_projects(home, ENV_TOKEN) == before, "the run leaves no new copy of the value in any record"
    assert not (home / "dry.jsonl").exists() or ENV_TOKEN not in (home / "dry.jsonl").read_text()


def test_process_asks_no_model_about_a_turn_with_a_project_env_secret(home):
    set_env(home, PROJECT, "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    bus = LocalBus(home)
    ev = emit(bus, chat("x_bad", ENV_BODY))
    gate, writer = model("gate", gate_answer), model("writer", writer_answer)

    res = make(home, bus, gate=gate, writer=writer).process(ev)

    assert res["outcome"] == "skipped" and res["reason"] == "credential"
    assert calls(gate) == [] and calls(writer) == []
    assert ENV_TOKEN not in json.dumps(res)


def test_a_project_env_secret_of_another_registered_project_also_skips_the_turn(home):
    init_project(home, "other")
    set_env(home, "other", "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    bus = LocalBus(home)
    emit(bus, chat("x_bad", ENV_BODY))
    emit(bus, chat("x_ok", ORDINARY[0]))
    gate, writer = model("gate", gate_answer), model("writer", writer_answer)

    pipe = run_either(home, bus, "run", gate, writer)

    assert calls(gate, "x_bad") == [] and calls(writer, "x_bad") == []
    assert pipe.summary()["skipped"] == {"credential": 1}


def test_a_unit_sealed_before_the_upgrade_with_a_project_env_secret_is_skipped_when_it_runs(home):
    """A unit sealed by the old code: its input holds the env value, and no check ran at its seal."""
    bus = LocalBus(home)
    run_pipe(home, bus, since=None)  # the ledger starts here, before the turn exists
    set_env(home, PROJECT, "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    bad = chat("x_bad", ENV_BODY)
    ev = emit(bus, bad)
    before = outside_projects(home, ENV_TOKEN)  # the copy the turn put on the bus, before the sealed unit exists
    ledger = Ledger(home / "pipelines-state" / "ltm" / "pipeline")
    ledger.save(unit(ev), "input", {"source": bad})
    ledger.append("SEAL", unit=unit(ev), ref=ev.id, turn_id="x_bad")

    pipe, gate, writer = run_pipe(home, bus, since=None)

    assert calls(gate, "x_bad") == [] and calls(writer, "x_bad") == []
    assert pipe.summary()["skipped"] == {"credential": 1}
    assert outside_projects(home, ENV_TOKEN) == before, "the run leaves no copy of the value in the ledger"


ENV_NOT_SECRETS = [  # a value that is only a URL, a model name, a flag or a short word: its turn is read
    ("ANTHROPIC_BASE_URL", "http://127.0.0.1:8080", "Point the client at http://127.0.0.1:8080 for the proxy."),
    ("ANTHROPIC_MODEL", "claude-opus-5-5", "Use claude-opus-5-5 for the review."),
    ("CI_FLAG", "true", "Set the flag to true before the build."),
    ("API_KEY", "test", "Run the test suite before the build."),  # a secret-looking name, a short value
]


@pytest.mark.parametrize("name, value, text", ENV_NOT_SECRETS, ids=[n for n, _, _ in ENV_NOT_SECRETS])
def test_a_project_env_value_that_is_not_a_secret_does_not_skip_the_turn(home, name, value, text):
    set_env(home, PROJECT, name, value)
    bus = LocalBus(home)
    emit(bus, chat("x_ok", text))

    pipe, gate, _ = run_pipe(home, bus)

    assert gate_turns(gate) == ["x_ok"]
    assert "credential" not in pipe.summary()["skipped"]


# -- a turn with a request and no reply: no model, in every path ---------------------------------

QUIET_USER = "Remember: fact x_quiet is worth keeping. Routine question about the build."


@pytest.mark.parametrize("mode", ["run", "dry"])
@pytest.mark.parametrize("reply", ["", " \n\t "], ids=["empty", "blank"])
def test_a_turn_with_a_request_and_no_reply_asks_no_model_and_writes_nothing(home, mode, reply):
    bus = LocalBus(home)
    emit(bus, turn("x_quiet", user=QUIET_USER, transcript=reply))
    emit(bus, chat("x_ok", ORDINARY[0]))
    gate, writer = model("gate", gate_answer), model("writer", writer_answer)

    pipe = run_either(home, bus, mode, gate, writer)

    assert calls(gate, "x_quiet") == [] and calls(writer, "x_quiet") == []
    assert gate_turns(gate) == ["x_ok"]
    assert pipe.summary()["skipped"] == {"no_reply": 1}
    assert expected_ids(["x_quiet"])[0] not in memory_ids(home)
    assert not (home / "dry.jsonl").exists() or "x_quiet" not in (home / "dry.jsonl").read_text()


def test_process_asks_no_model_about_a_turn_with_no_reply(home):
    bus = LocalBus(home)
    ev = emit(bus, turn("x_quiet", user=QUIET_USER, transcript="  \n"))
    gate, writer = model("gate", gate_answer), model("writer", writer_answer)

    res = make(home, bus, gate=gate, writer=writer).process(ev)

    assert res["outcome"] == "skipped" and res["reason"] == "no_reply"
    assert calls(gate) == [] and calls(writer) == []


@pytest.mark.parametrize("user, transcript", [("", ""), ("  ", "\n")], ids=["none", "blank"])
def test_no_request_and_no_reply_is_still_an_empty_turn(home, user, transcript):
    bus = LocalBus(home)
    emit(bus, turn("x_empty", user=user, transcript=transcript))
    gate = model("gate", gate_answer)

    pipe = run_pipe(home, bus)[0]

    assert calls(gate) == []
    assert pipe.summary()["skipped"] == {"empty_turn": 1}


# -- project boundary: memories of another project are neither related nor superseded ------------

def two_projects(tmp_path, repo_test, repo_other):
    """Two registered projects in one home, each with its repos; returns (home, engine_test, engine_other)."""
    home = tmp_path / "home"
    home.mkdir()
    init_project(home, "test", repo=repo_test)
    init_project(home, "other", repo=repo_other)
    return home, bound_engine(home, FakeEmbedder(), project="test"), bound_engine(home, FakeEmbedder(),
                                                                                   project="other")


@pytest.mark.parametrize("repo_test, repo_other", [(None, "shared"), ("shared", "shared")],
                         ids=["covering-has-no-repo", "same-repo-name"])
@pytest.mark.parametrize("mode", ["run", "dry"])
def test_the_writer_sees_only_this_project_and_global_memories(tmp_path, mode, repo_test, repo_other):
    from blast.pipeline import build_pipeline

    home, mine, theirs = two_projects(tmp_path, repo_test, repo_other)
    mine.push_event("Redis runs on port 6379 in this repo for the test project (own-memo)",
                    repo=repo_test, project_id="test")
    theirs.push_event("Redis runs on port 6380 in this repo for the other project (other-memo)",
                      repo=repo_other, project_id="other")
    mine.push_event("Redis runs on port 6381 in this repo for every project (global-memo)", repo=None, project_id=None)
    bus = LocalBus(home)
    emit(bus, turn("x_1", ended=2000.0))
    gate, writer = model("gate", gate_answer), model("writer", writer_answer)

    if mode == "run":
        run_pipe(home, bus, gate=gate, writer=writer, since=0)
    else:
        build_pipeline(home, bus=bus, gate=gate, writer=writer, embedder=FakeEmbedder(),
                       dry_run=home / "dry.jsonl").run(since=0, timeout=0.3)

    prompt = calls(writer, "x_1")[0]["prompt"]
    assert "other-memo" not in prompt, "another project's memory must not be related"
    assert "own-memo" in prompt and "global-memo" in prompt


def test_a_replayed_result_does_not_supersede_another_projects_memory(tmp_path):
    """A result stored before the boundary existed names another project's memory; the replay writes its
    memory but keeps that one active."""
    home, mine, theirs = two_projects(tmp_path, None, "shared")
    foreign = theirs.push_event("Redis runs on port 6381 in this repo for the other project (other-memo)",
                                repo="shared", project_id="other")
    bus, clock = LocalBus(home), Clock(start=1000.0)
    ev = emit(bus, turn("x_1", ended=2000.0))
    gate, writer = model("gate", gate_answer), model("writer", says("Redis runs on port 6380 in this repo (x_1)"))
    crashing = make(home, bus, gate=gate, writer=writer, clock=clock, cls=Crashing)
    crashing.crash_at = "outputs_saved"
    with pytest.raises(Crash):
        crashing.run(since=0, timeout=0.3)
    ledger = Ledger(home / "pipelines-state" / "ltm" / "pipeline")
    res = ledger.load(unit(ev), "result")
    res["outputs"]["memories"][0]["supersedes"] = [foreign]
    ledger.save(unit(ev), "result", res)

    make(home, bus, gate=gate, writer=writer, clock=clock).run(timeout=0.3)

    assert len(calls(writer, "x_1")) == 1, "the stored result is replayed, not asked again"
    assert expected_ids(["x_1"])[0] in memory_ids(home)
    assert foreign in active(theirs, "redis runs on port 6381 in this repo")


# -- summary: counted per project ---------------------------------------------------------------

def test_summary_counts_collected_and_skipped_per_project(home):
    set_inputs(home, explorer=(ON, ALLOWED), lead=(OFF, ALLOWED))
    bus = LocalBus(home)
    emit(bus, explorer_turn("x_a", ended=2000.0))
    emit(bus, explorer_turn("x_o", project="other", ended=2000.0))

    pipe, gate, _ = run_pipe(home, bus)

    projects = pipe.summary()["projects"]
    assert projects[PROJECT]["collected"] == 1
    assert projects["other"]["skipped"] == {"project_not_allowed": 1}
