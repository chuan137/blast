"""The transcript scanner (blast.extract.scan): which Claude Code transcripts it publishes, and when.

Synthetic transcripts in a temporary transcript root. Agent sessions are real board runs (start_run /
finish_run, or the runner for the capture switch); lead sessions are matched by their working directory.
Time comes from the injected clock.
"""
import json
import os
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import pytest
import yaml

from blast.agents import runner
from blast.bus import LocalBus
from blast.pipeline import FunctionEngine, Gate, MemorySink, Pipeline, Writer
from blast.pipeline.skill import BUILTIN_DIR
from blast.setup.projects import init_project, set_env
from fakes import FakeEmbedder, bound_engine

T = 1_800_000_000.0  # 2027-01-15 08:00:00 UTC
MINUTE = 60.0


def scan_once(*args, **kwargs):
    try:
        from blast.extract import scan
    except ImportError as e:
        pytest.fail(f"missing behavior: blast/extract/scan.py (scan_once) does not exist yet: {e}")
    return scan.scan_once(*args, **kwargs)


# -- synthetic transcript records (Claude Code's shape: sessionId, cwd, timestamp, promptSource) ----

def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def prompt(sid, cwd, at, uid, text, source=None, entrypoint=None):
    rec = {"type": "user", "uuid": uid, "sessionId": sid, "cwd": cwd, "timestamp": iso(at),
           "message": {"role": "user", "content": text}}
    if source:
        rec["promptSource"] = source
    if entrypoint:
        rec["entrypoint"] = entrypoint
    return rec


def answer(sid, cwd, at, uid, text, stop=None):
    return {"type": "assistant", "uuid": uid, "sessionId": sid, "cwd": cwd, "timestamp": iso(at),
            "message": {"id": "m-" + uid, "model": "claude-synthetic", "stop_reason": stop,
                        "content": [{"type": "text", "text": text}],
                        "usage": {"input_tokens": 10, "output_tokens": 5,
                                  "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}


def write(root, sid, records, *, mtime, folder="-synthetic"):
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{sid}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def lead_conversation(sid, cwd, start, *, second=None):
    """A lead conversation: one prompt answered and ended; with ``second`` (a tag-only continuation
    prompt, its promptSource and time) a later prompt answered and ended too."""
    records = [prompt(sid, cwd, start, f"{sid}-u1", "fix the port", entrypoint="cli"),
               answer(sid, cwd, start + 10, f"{sid}-a1", "Looking.")]
    last = start + 10
    if second is not None:
        text, source, at = second
        records += [prompt(sid, cwd, at, f"{sid}-u2", text, source),
                    answer(sid, cwd, at + 10, f"{sid}-a2", "Sent.", stop="end_turn")]
        last = at + 10
    else:
        records[-1] = answer(sid, cwd, start + 10, f"{sid}-a1", "Done.", stop="end_turn")
    return records, last


# -- fixtures and helpers -------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    init_project(home, "p1", roots=[str(tmp_path / "w1")])
    init_project(home, "p2", roots=[str(tmp_path / "w2")])
    return home


@pytest.fixture
def transcripts(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    return root


def scan(home, transcripts, now, *, explorer=(), lead=(), floors=None, bus=None):
    inputs = {"explorer": list(explorer), "lead": list(lead)}
    if floors is None:
        floors = {**{("explorer", p): T - 3600 for p in explorer}, **{("lead", p): T - 3600 for p in lead}}
    return scan_once(home, bus or LocalBus(home), inputs, floors, transcripts=transcripts, clock=lambda: now)


def published(home):
    return [e.data for e in LocalBus(home).read("extract", types=["turn.extracted"])[0]]


def skips(counts, project=None):
    """Skip counts by reason: for one project, or all of them together."""
    total = Counter()
    for pid, entry in counts.items():
        if project is None or pid == project:
            total.update(entry.get("skipped", {}))
    return total


def board_run(home, project, sid, *, task="t1", item=None, finish=True, role="explorer", **launch):
    """A real board run of ``role`` in ``project`` whose session is ``sid``; ``launch`` adds fields to its start record."""
    eng = bound_engine(home, FakeEmbedder(), project=project)
    eng.declare_task(task, title="Runs")
    started = eng.start_run(task, role, lambda t, ts: {"pid": os.getpid(), "session_id": sid, **launch},
                            timeout=600, author=f"claude-{role}", item=item)
    if finish:
        eng.finish_run(task, started["id"], "ok", session_id=sid)
    return eng, task, started


# -- the continuation prompt: a tag-only prompt with promptSource opens a new turn -----------------

@pytest.mark.parametrize("has_source", [True, False])
def test_a_tag_only_continuation_prompt_opens_a_turn_only_when_promptsource_is_set(home, transcripts, has_source):
    w1 = str(home.parent / "w1")
    records, _ = lead_conversation("s-lead", w1, T, second=(
        "<person_reply>ok, go ahead</person_reply>", "sdk" if has_source else None, T + 100))
    write(transcripts, "s-lead", records, mtime=T + 110)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert len(published(home)) == (2 if has_source else 1)


# -- agent sessions: a board run, the run's end, and a quiet file ------------------------------------

def test_an_explorer_turn_is_published_with_its_project_role_task_and_item(home, transcripts):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-explorer", task="t1", item="a")
    write(transcripts, "s-explorer", [prompt("s-explorer", w1, T, "u-1", "fix it"),
                                      answer("s-explorer", w1, T + 5, "a-1", "done", stop="end_turn")], mtime=T + 5)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    (t,) = published(home)
    assert (t["project"], t["role"], t["task"], t["item"]) == ("p1", "explorer", "t1", "a")
    assert (t["extractor"], t["collector"], t["session_id"]) == ("native", "transcript", "s-explorer")


def test_only_the_explorer_role_is_published_when_only_explorer_is_on(home, transcripts):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-explorer", task="t1", item="a")
    board_run(home, "p1", "s-impl", task="t2", item="b", role="implementer")
    for sid in ("s-explorer", "s-impl"):
        write(transcripts, sid, [prompt(sid, w1, T, f"{sid}-u", f"ask from {sid}"),
                                 answer(sid, w1, T + 5, f"{sid}-a", "done", stop="end_turn")], mtime=T + 5)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    assert [(t["session_id"], t["role"]) for t in published(home)] == [("s-explorer", "explorer")]


def test_an_explorer_turn_waits_for_its_run_to_end_and_for_a_quiet_file(home, transcripts):
    w1 = str(home.parent / "w1")
    eng, task, started = board_run(home, "p1", "s-explorer", finish=False)
    mtime = T + 100
    write(transcripts, "s-explorer", [prompt("s-explorer", w1, mtime - 10, "u-1", "fix it"),
                                      answer("s-explorer", w1, mtime, "a-1", "done", stop="end_turn")], mtime=mtime)

    scan(home, transcripts, now=mtime + 3600, explorer=["p1"])
    assert published(home) == [], "the run has not ended"

    eng.finish_run(task, started["id"], "ok", session_id="s-explorer")
    scan(home, transcripts, now=mtime + 5, explorer=["p1"])
    assert published(home) == [], "the file was written 5 s ago"

    scan(home, transcripts, now=mtime + 31, explorer=["p1"])
    assert len(published(home)) == 1


@pytest.mark.parametrize("shape", ["unknown-session", "buddy-shaped"])
def test_a_session_with_no_board_run_is_not_published_and_is_counted(home, transcripts, shape):
    w1 = str(home.parent / "w1")
    records = [prompt("s-nobody", w1, T, "u-1", "fix it" if shape == "unknown-session" else
                      "<board_snapshot>state</board_snapshot>", "sdk" if shape == "buddy-shaped" else None),
               answer("s-nobody", w1, T + 5, "a-1", "ok", stop="end_turn")]
    write(transcripts, "s-nobody", records, mtime=T + 5)

    counts = scan(home, transcripts, now=T + 3600, explorer=["p1"])

    assert published(home) == []
    assert sum(skips(counts, "p1").values()) == 1


# -- lead sessions: by directory, one project, thirty quiet minutes ----------------------------------

def test_lead_sessions_go_to_their_directory_project_and_the_rest_are_counted(home, transcripts, tmp_path):
    w1, w2 = str(tmp_path / "w1"), str(tmp_path / "w2")
    ok, _ = lead_conversation("s-ok", w1, T)
    write(transcripts, "s-ok", ok, mtime=T + 10)
    unregistered, _ = lead_conversation("s-unreg", str(tmp_path / "elsewhere"), T)
    write(transcripts, "s-unreg", unregistered, mtime=T + 10)
    cross = [prompt("s-cross", w1, T, "x-u1", "fix it", entrypoint="cli"), answer("s-cross", w1, T + 5, "x-a1", "ok"),
             prompt("s-cross", w2, T + 20, "x-u2", "<person_reply>go</person_reply>", "sdk"),
             answer("s-cross", w2, T + 25, "x-a2", "ok", stop="end_turn")]
    write(transcripts, "s-cross", cross, mtime=T + 25)

    counts = scan(home, transcripts, now=T + 3600, lead=["p1", "p2"])

    assert {t["project"] for t in published(home)} == {"p1"}
    assert len(published(home)) == 1
    reasons = skips(counts)
    assert sum(reasons.values()) == 2 and len(reasons) == 2, "unregistered and cross-project are counted apart"


def test_a_lead_turn_is_published_after_thirty_quiet_minutes(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records, last = lead_conversation("s-lead", w1, T)
    write(transcripts, "s-lead", records, mtime=last)

    scan(home, transcripts, now=last + 29 * MINUTE, lead=["p1"])
    assert published(home) == []

    scan(home, transcripts, now=last + 31 * MINUTE, lead=["p1"])
    (t,) = published(home)
    assert (t["project"], t["collector"], t["extractor"]) == ("p1", "transcript", "native")


# -- state: a crash between publish and save, and files that did not change --------------------------

class Dies(BaseException):
    """A process death: nothing in the scanner catches it."""


class DiesAfterPublish(LocalBus):
    def publish(self, *args, **kwargs):
        event = super().publish(*args, **kwargs)
        raise Dies(event.id)


def two_turn_conversation(sid, cwd):
    return lead_conversation(sid, cwd, T, second=("<person_reply>go on</person_reply>", "sdk", T + 100))


def test_a_turn_published_before_the_state_is_saved_is_published_once(home, transcripts, tmp_path):
    records, last = two_turn_conversation("s-lead", str(tmp_path / "w1"))
    write(transcripts, "s-lead", records, mtime=last)

    with pytest.raises(Dies):
        scan(home, transcripts, now=last + 3600, lead=["p1"], bus=DiesAfterPublish(home))
    scan(home, transcripts, now=last + 3600, lead=["p1"])

    ids = [t["turn_id"] for t in published(home)]
    assert len(ids) == 2 and len(set(ids)) == 2, "each turn is on the bus once"


def test_an_unchanged_file_is_not_read_again(home, transcripts, tmp_path):
    records, last = lead_conversation("s-lead", str(tmp_path / "w1"), T)
    path = write(transcripts, "s-lead", records, mtime=last)
    scan(home, transcripts, now=last + 3600, lead=["p1"])
    assert len(published(home)) == 1

    # Same size and mtime, different turn id: a read would publish it as a new turn.
    path.write_text(path.read_text(encoding="utf-8").replace("s-lead-u1", "s-lead-v1"), encoding="utf-8")
    os.utime(path, (last, last))
    scan(home, transcripts, now=last + 7200, lead=["p1"])

    assert len(published(home)) == 1


# -- floors: a turn that ended before the input was opened is not published -------------------------

def test_a_turn_that_ended_before_the_floor_is_not_published(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records = [prompt("s-lead", w1, T, "u-1", "old question", entrypoint="cli"), answer("s-lead", w1, T + 10, "a-1", "ok"),
               prompt("s-lead", w1, T + 500, "u-2", "<person_reply>new</person_reply>", "sdk"),
               answer("s-lead", w1, T + 510, "a-2", "ok", stop="end_turn")]
    write(transcripts, "s-lead", records, mtime=T + 510)

    scan(home, transcripts, now=T + 3600, lead=["p1"], floors={("lead", "p1"): T + 100})

    (t,) = published(home)
    assert t["ended"] > T + 100


def test_lead_input_publishes_only_cli_sessions_and_counts_the_unlabelled_one(home, transcripts, tmp_path):
    """Only ``entrypoint=cli`` conversations are lead input. A script (sdk-cli) is not published, and a
    session with no entrypoint is counted once under its project. The cli session in the same scan proves
    the scan ran rather than passing over everything."""
    w1 = str(tmp_path / "w1")

    def conversation(sid, entrypoint):
        recs = [prompt(sid, w1, T, f"{sid}-u1", "fix it", entrypoint=entrypoint),
                answer(sid, w1, T + 10, f"{sid}-a1", "Done.", stop="end_turn")]
        for rec in recs:
            if entrypoint is not None:
                rec["entrypoint"] = entrypoint
        return recs

    write(transcripts, "s-cli", conversation("s-cli", "cli"), mtime=T + 10)
    write(transcripts, "s-none", conversation("s-none", None), mtime=T + 10)
    counts = scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert {t["session_id"] for t in published(home)} == {"s-cli"}
    assert sum(skips(counts, "p1").values()) == 1

    write(transcripts, "s-sdk", conversation("s-sdk", "sdk-cli"), mtime=T + 10)
    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert {t["session_id"] for t in published(home)} == {"s-cli"}, "a script's session is never lead input"


# -- sessions the scanner cannot read: counted per project -----------------------------------------

def test_codex_and_isolated_runs_are_counted_per_project_and_publish_nothing(home, transcripts):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "th-1", task="t1", model="codex:gpt-6.2-sol")
    board_run(home, "p1", "s-srt", task="t2", sandbox_policy={"isolation": "srt"})
    write(transcripts, "s-srt", [prompt("s-srt", w1, T, "u-1", "fix it"),
                                 answer("s-srt", w1, T + 5, "a-1", "ok", stop="end_turn")], mtime=T + 5)

    # the runs above end at the real time, so the input was opened before it
    counts = scan(home, transcripts, now=T + 3600, explorer=["p1"], floors={("explorer", "p1"): 0})

    assert published(home) == []
    assert sum(skips(counts, "p1").values()) == 2 and len(skips(counts, "p1")) == 2


# -- BLAST_CAPTURE=off: the run's turns are not collected by the scanner ----------------------------

def test_a_run_with_capture_off_is_not_published(home, transcripts, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(transcripts.parent))
    w1 = str(tmp_path / "w1")
    folder = transcripts / "-synthetic"
    text = "\n".join(json.dumps(r) for r in [prompt("s-off", w1, T, "u-1", "fix it"),
                                             answer("s-off", w1, T + 5, "a-1", "ok", stop="end_turn")]) + "\n"
    code = ("import json, pathlib\n"
            f"d = pathlib.Path({str(folder)!r}); d.mkdir(parents=True, exist_ok=True)\n"
            f"(d / 's-off.jsonl').write_text({text!r})\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-off'}), flush=True)\n")
    eng = bound_engine(home, FakeEmbedder(), project="p1")
    eng.declare_task("t1", title="Runs")
    spec = runner.RoleSpec(name="explorer", author="claude-explorer", command=lambda ctx: [sys.executable, "-c", code],
                           env=lambda ctx: {**os.environ, "BLAST_CAPTURE": "off"}, timeout=60)
    runner.run(home, eng.project.id, runner.RunAssignment(task="t1", cwd=w1, work={"kind": "task"}), spec)

    scan(home, transcripts, now=time.time() + 3600, explorer=["p1"], floors={("explorer", "p1"): 0})

    assert published(home) == []


# -- credentials from a project's env, and a reply that is empty: the scanner's side ----------------
# The env value has no known prefix. The scanner must know it from the project's env, not from a pattern.

ENV_TOKEN = "Qm4x7Lp2Vz9Rt5Wc8Nb3Hd6Jf1Ks0Gy"  # synthetic


def transcript_pipeline(home, kind="lead", projects=("p1",)):
    """A pipeline over the bus of ``home`` that reads the ``kind`` transcripts of ``projects`` (that input switched on)."""
    d = home / "pipelines" / "ltm"
    if not d.exists():
        shutil.copytree(BUILTIN_DIR / "ltm", d)
    cfg = yaml.safe_load((d / "pipeline.yaml").read_text(encoding="utf-8"))
    cfg["inputs"] = {name: {"enabled": name == kind, "projects": list(projects) if name == kind else []}
                     for name in ("explorer", "lead")}
    (d / "pipeline.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    gate = FunctionEngine(lambda system, prompt: '{"keep": true, "reason": "user rule"}', name="gate")
    writer = FunctionEngine(lambda system, prompt: '{"memories": []}', name="writer")
    # The clock is injected: the input counts as opened long before any turn here, which ends now.
    return Pipeline(LocalBus(home), Gate(gate), Writer(writer), MemorySink(home, embedder=FakeEmbedder()),
                    home=home, clock=lambda: 0.0), gate


def test_a_project_env_secret_in_the_cut_middle_of_a_long_reply_flags_the_claude_turn(home, transcripts, tmp_path):
    set_env(home, "p1", "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    w1 = str(tmp_path / "w1")
    reply = "x" * 200_000 + "\nAPI Key\n" + ENV_TOKEN + "\n" + "y" * 200_000
    records = [prompt("s-cut", w1, T, "u-1", "show the setup", entrypoint="cli"),
               answer("s-cut", w1, T + 10, "a-1", reply, stop="end_turn")]
    write(transcripts, "s-cut", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    (t,) = published(home)
    assert t.get("credential") is True, "the turn with the env secret in the cut-off middle is not flagged"
    assert ENV_TOKEN not in json.dumps(published(home)), "the secret text was published"


def test_a_project_env_secret_in_kept_text_is_not_on_the_bus(home, transcripts, tmp_path):
    set_env(home, "p1", "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    w1 = str(tmp_path / "w1")
    secret_turn = [prompt("s-kept", w1, T, "u-1", f"Here is the API Key\n{ENV_TOKEN}\nuse it for the deploy.",
                          entrypoint="cli"), answer("s-kept", w1, T + 10, "a-1", "Done.", stop="end_turn")]
    control = [prompt("s-ok", w1, T, "u-2", "fix the port", entrypoint="cli"),
               answer("s-ok", w1, T + 10, "a-2", "Done.", stop="end_turn")]
    write(transcripts, "s-kept", secret_turn, mtime=T + 10)
    write(transcripts, "s-ok", control, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert "s-ok" in {t["session_id"] for t in published(home)}, "the scan ran and published the control turn"
    bus_events = [e.data for e in LocalBus(home).read("extract")[0]]
    assert ENV_TOKEN not in json.dumps(bus_events), "the bus holds the env secret"


def test_a_claude_turn_with_a_request_and_no_reply_asks_no_model(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records = [prompt("s-quiet", w1, T, "u-1", "check the build", entrypoint="cli"),
               answer("s-quiet", w1, T + 10, "a-1", "   ", stop="end_turn")]
    write(transcripts, "s-quiet", records, mtime=T + 10)
    scan(home, transcripts, now=T + 3600, lead=["p1"])
    assert [t["session_id"] for t in published(home)] == ["s-quiet"], "the turn reaches the pipeline"

    pipe, gate = transcript_pipeline(home)
    pipe.run(since=0, timeout=0.3)

    assert not [c for c in gate.calls if "check the build" in c["prompt"]], "no model is asked about it"
    assert pipe.summary()["skipped"] == {"no_reply": 1}


# -- lead reads only a person's main session; a role named lead is not lead input ------------------

def test_a_subagent_file_of_a_lead_session_publishes_no_turn_and_the_main_turn_does(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records, _ = lead_conversation("s-main", w1, T)
    write(transcripts, "s-main", records, mtime=T + 10)
    sub = transcripts / "-synthetic" / "s-main" / "subagents"
    sub.mkdir(parents=True)
    rows = [prompt("s-main", w1, T + 20, "sub-u1", "subagent ask text", entrypoint="cli"),
            answer("s-main", w1, T + 25, "sub-a1", "subagent reply", stop="end_turn")]
    (sub / "agent-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    os.utime(sub / "agent-1.jsonl", (T + 25, T + 25))

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert [t["user"] for t in published(home)] == ["fix the port"], "only the main session's own turn"


def test_a_sidechain_record_in_a_lead_main_file_publishes_no_turn(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records, _ = lead_conversation("s-main", w1, T)
    side_u = prompt("s-main", w1, T + 50, "side-u1", "sidechain ask text", entrypoint="cli")
    side_a = answer("s-main", w1, T + 55, "side-a1", "sidechain reply", stop="end_turn")
    side_u["isSidechain"] = True
    side_a["isSidechain"] = True
    write(transcripts, "s-main", records + [side_u, side_a], mtime=T + 60)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert [t["user"] for t in published(home)] == ["fix the port"]
    assert "sidechain ask text" not in json.dumps(published(home))


def test_a_board_run_of_a_role_named_lead_is_not_lead_input(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    board_run(home, "p1", "s-role-lead", task="t1", role="lead")
    write(transcripts, "s-role-lead", [prompt("s-role-lead", w1, T, "rl-u1", "lead role ask", entrypoint="cli"),
                                       answer("s-role-lead", w1, T + 5, "rl-a1", "ok", stop="end_turn")], mtime=T + 5)
    records, _ = lead_conversation("s-cli", w1, T)
    write(transcripts, "s-cli", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert [t["session_id"] for t in published(home)] == ["s-cli"], "the run of a role named lead is not lead input"


# -- explorer switched off, then on: the floor decides what is collected --------------------------

def test_a_turn_scanned_while_explorer_was_off_is_collected_only_after_it_opens(home, transcripts):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-explorer", task="t1", item="a")
    before = [prompt("s-explorer", w1, T, "u-1", "asked before opening"),
              answer("s-explorer", w1, T + 10, "a-1", "ok", stop="end_turn")]
    write(transcripts, "s-explorer", before, mtime=T + 10)

    # explorer is off: a lead scan reads the same board's sessions
    scan(home, transcripts, now=T + 600, lead=["p1"])
    assert published(home) == []

    after = [*before, prompt("s-explorer", w1, T + 200, "u-2", "asked after opening"),
             answer("s-explorer", w1, T + 210, "a-2", "ok", stop="end_turn")]
    write(transcripts, "s-explorer", after, mtime=T + 210)
    scan(home, transcripts, now=T + 3600, explorer=["p1"], floors={("explorer", "p1"): T + 100})

    assert [t["user"] for t in published(home)] == ["asked after opening"]


# -- the report body: a successful `blast bb report` call is in the explorer's transcript -------------
# Claude Code's shapes: an assistant record with a tool_use block (name, input, id), then a user record
# with the tool_result (tool_use_id, is_error). The board tool is mcp__blast__board with args and stdin;
# a shell call is Bash with the command. Nothing here is a real credential.

from blast.extract.turns import TRANSCRIPT_CHARS  # the transcript's total limit

REPORT_TITLE = "REPORT-TITLE-ALPHA: the parser drops a trailing comma"
REPORT_POINT = "POINT-BRAVO: the loader reads the stale port"
REPORT_FINDING = "FINDING-CHARLIE: settings.yaml line 12 sets the wrong port"


def report_form(title, points, fields):
    """A report document as an agent writes it for ``blast bb report --form -``: a summary (title, then one
    point per line) and one section per field."""
    summary = "\n".join([title, *(f"- {p}" for p in points)])
    sections = "".join(f"<{name}>\n{text}\n</{name}>\n" for name, text in fields.items())
    return f"<summary>\n{summary}\n</summary>\n{sections}"


def report_call(variant, body):
    """The name and input of a report call: the board tool (``mcp``) or a shell heredoc (``bash``)."""
    if variant == "mcp":
        return "mcp__blast__board", {"args": ["report", "--form", "-"], "stdin": body}
    return "Bash", {"command": "blast bb report --form - <<'EOF'\n" + body + "EOF"}


def tool_call(sid, cwd, at, uid, call_id, name, args):
    rec = answer(sid, cwd, at, uid, "", stop="tool_use")
    rec["message"]["content"] = [{"type": "tool_use", "id": call_id, "name": name, "input": args}]
    return rec


def tool_result(sid, cwd, at, uid, call_id, text, *, error=False):
    return {"type": "user", "uuid": uid, "sessionId": sid, "cwd": cwd, "timestamp": iso(at),
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id,
                                                      "content": text, "is_error": error}]}}


def calls_turn(sid, cwd, start, calls, *, final="Done."):
    """One turn: a prompt, then each (name, input, result text, is_error) as a call and its result, then the
    final reply. The records are in the order Claude Code writes them."""
    records = [prompt(sid, cwd, start, f"{sid}-u", "find the port bug")]
    at = start
    for i, (name, args, text, error) in enumerate(calls):
        at += 5
        records.append(tool_call(sid, cwd, at, f"{sid}-c{i}", f"toolu-{sid}-{i}", name, args))
        at += 1
        records.append(tool_result(sid, cwd, at, f"{sid}-r{i}", f"toolu-{sid}-{i}", text, error=error))
    records.append(answer(sid, cwd, at + 5, f"{sid}-a", final, stop="end_turn"))
    return records


def the_turn(home):
    (t,) = published(home)
    return t


@pytest.mark.parametrize("variant", ["mcp", "bash"])
def test_a_successful_report_call_puts_its_body_in_the_explorer_transcript(home, transcripts, variant):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-rep", task="t1", item="a")
    name, args = report_call(variant, report_form(REPORT_TITLE, [REPORT_POINT], {"findings": REPORT_FINDING}))
    write(transcripts, "s-rep", calls_turn("s-rep", w1, T, [(name, args, "recorded t1.2 REPORT", False)]),
          mtime=T + 20)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    for marker in (REPORT_TITLE, REPORT_POINT, REPORT_FINDING):
        assert marker in t["transcript"], f"{marker!r} is not in the transcript"


REJECTED_ONLY = "REJECTED-ONLY-FOXTROT"  # past the first ~400 characters: outside any failed-call summary


def rejected_form():
    return report_form("REJECTED-TITLE-DELTA: a draft", ["REJECTED-POINT-ECHO"],
                       {"findings": "draft " * 150 + REJECTED_ONLY})


@pytest.mark.parametrize("variant", ["mcp", "bash"])
def test_a_rejected_report_is_a_failed_call_and_only_the_accepted_resubmission_is_the_report(
        home, transcripts, variant):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-rej", task="t1", item="a")
    rejected = report_call(variant, rejected_form())
    accepted = report_call(variant, report_form(REPORT_TITLE, [REPORT_POINT], {"findings": REPORT_FINDING}))
    write(transcripts, "s-rej", calls_turn("s-rej", w1, T, [
        (*rejected, "rejected: findings is empty", True),
        (*accepted, "recorded t1.2 REPORT", False)]), mtime=T + 30)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    assert "[CALL FAILED]" in t["transcript"], "the rejected call is still shown as a failed call"
    assert REJECTED_ONLY not in t["transcript"], "the rejected body was taken for the report"
    # The title can show in the failed call's "recovered by" line, cut; the point and finding cannot.
    for marker in (REPORT_POINT, REPORT_FINDING):
        assert marker in t["transcript"], f"{marker!r} is not in the transcript"


@pytest.mark.parametrize("variant", ["mcp", "bash"])
def test_a_report_that_was_only_rejected_gives_no_report_body(home, transcripts, variant):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-only", task="t1", item="a")
    write(transcripts, "s-only", calls_turn("s-only", w1, T, [
        (*report_call(variant, rejected_form()), "rejected: findings is empty", True)]), mtime=T + 20)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    assert "[CALL FAILED]" in t["transcript"]
    assert REJECTED_ONLY not in t["transcript"], "a rejected report is not a report"


OTHER_ARG = "NONREPORT-ARG-GOLF"


@pytest.mark.parametrize("name, args", [
    ("mcp__blast__board", {"args": ["show", "t1"], "stdin": OTHER_ARG}),
    ("mcp__blast__read", {"path": f"{OTHER_ARG}.py"}),
    ("Bash", {"command": f"blast bb show t1 --notes {OTHER_ARG}"}),
    ("Bash", {"command": f"cat {OTHER_ARG}.txt"}),
], ids=["board-show", "read", "bb-show-shell", "cat"])
def test_a_successful_call_that_is_not_a_report_keeps_its_arguments_out_of_the_transcript(home, transcripts, name, args):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-other", task="t1", item="a")
    write(transcripts, "s-other", calls_turn("s-other", w1, T, [(name, args, "ok", False)]), mtime=T + 20)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    assert OTHER_ARG not in t["transcript"], "a successful call's arguments were kept"


def test_a_long_report_keeps_its_head_and_stays_within_the_transcript_limit(home, transcripts):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-long", task="t1", item="a")
    long_body = report_form("LONG-TITLE-HOTEL: a long run", ["LONG-POINT-JULIET"],
                            {"findings": "FINDING-HEAD-INDIA " + "filler line of evidence " * 15000})
    write(transcripts, "s-long", calls_turn("s-long", w1, T, [(*report_call("mcp", long_body), "recorded", False)]),
          mtime=T + 20)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    assert len(t["transcript"]) <= TRANSCRIPT_CHARS, len(t["transcript"])
    assert "LONG-TITLE-HOTEL" in t["transcript"], "the head of the report is cut"
    assert "FINDING-HEAD-INDIA" in t["transcript"], "the head of the report is cut"


SECRET_IN_BODY = "password=SYNTHETIC-PASS-123456"  # synthetic


@pytest.mark.parametrize("variant", ["mcp", "bash"])
def test_a_credential_in_the_cut_middle_of_a_long_report_flags_the_turn(home, transcripts, variant):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-sec", task="t1", item="a")
    body = report_form(REPORT_TITLE, [REPORT_POINT], {"findings": "x" * 200_000 + " " + SECRET_IN_BODY + " "
                                                      + "y" * 200_000})
    write(transcripts, "s-sec", calls_turn("s-sec", w1, T, [(*report_call(variant, body), "recorded", False)]),
          mtime=T + 20)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    assert t.get("credential") is True, "the turn with a credential in the report body is not flagged"
    assert "SYNTHETIC-PASS-123456" not in json.dumps(published(home)), "the credential text was published"


def test_a_project_env_secret_in_a_report_body_flags_the_turn(home, transcripts, tmp_path):
    set_env(home, "p1", "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-env", task="t1", item="a")
    body = report_form(REPORT_TITLE, [REPORT_POINT], {"findings": "z" * 150_000 + "\nAPI Key\n" + ENV_TOKEN + "\n"
                                                      + "y" * 150_000})
    write(transcripts, "s-env", calls_turn("s-env", w1, T, [(*report_call("mcp", body), "recorded", False)]),
          mtime=T + 20)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    assert t.get("credential") is True, "the env secret in the report body is not flagged"
    assert ENV_TOKEN not in json.dumps(published(home)), "the env secret text was published"


def test_a_lead_session_report_call_is_not_put_in_the_transcript(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    lead_marker = "LEAD-REPORT-MARKER-KILO"
    body = report_form("LEAD-TITLE-LIMA: a lead report", [lead_marker], {"findings": lead_marker})
    records = [prompt("s-lead", w1, T, "u-1", "fix the port", entrypoint="cli"),
               tool_call("s-lead", w1, T + 5, "c-1", "toolu-lead", "Bash",
                         {"command": "blast bb report --form - <<'EOF'\n" + body + "EOF"}),
               tool_result("s-lead", w1, T + 6, "r-1", "toolu-lead", "recorded", error=False),
               answer("s-lead", w1, T + 10, "a-1", "Sent.", stop="end_turn")]
    write(transcripts, "s-lead", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    t = the_turn(home)
    assert lead_marker not in t["transcript"], "a lead session's report body is in the transcript"


# -- background task notices: the CLI writes a user record when a background subagent finishes -----
# Shapes from the real lead transcripts: a user record marked origin.kind=task-notification with
# promptSource=system ("origin"); a queued_command attachment carrying the same text ("queued"); and
# an old record with neither mark, whose whole text is the notice ("bare"). Nothing here is a credential
# except the synthetic one named below.

NOTICE_MARKER = "NOTICE-ECHO-ZULU: the helper agent finished"
NOTICE_RESULT = "NOTICE-RESULT-YANKEE: 12 python files"
NOTICE_BODY = (f"<task-notification>\n<task-id>a5238ea113d3ed3fd</task-id>\n<status>completed</status>\n"
               f"<summary>{NOTICE_MARKER}</summary>\n<result>{NOTICE_RESULT}</result>\n</task-notification>")


def background_label(text):
    """The transcript says the words came from a background task (English or Chinese wording)."""
    return "background" in text.lower() or "后台" in text


def notice(shape, sid, cwd, at, body):
    uid = "n-1"  # the same uuid in every shape: the turn id comes from it
    if shape == "origin":
        rec = prompt(sid, cwd, at, uid, body, "system")
        rec["origin"] = {"kind": "task-notification"}
        return rec
    if shape == "queued":
        return {"type": "attachment", "uuid": uid, "sessionId": sid, "cwd": cwd, "timestamp": iso(at),
                "attachment": {"type": "queued_command", "prompt": body, "origin": {"kind": "task-notification"}}}
    if shape == "ordinary":  # an ordinary prompt with the same text after a line of the person's own
        return prompt(sid, cwd, at, uid, "A note from the operator:\n" + body)
    return prompt(sid, cwd, at, uid, body)  # bare: no origin, no promptSource


def notice_conversation(sid, cwd, shape, body, *, reply=True):
    """A person's prompt answered and ended, then a background notice (at T+100), then the agent's reply."""
    records = [prompt(sid, cwd, T, "h-1", "fix the port", entrypoint="cli"),
               answer(sid, cwd, T + 10, "h-a1", "Done.", stop="end_turn"),
               notice(shape, sid, cwd, T + 100, body)]
    if reply:
        records += [answer(sid, cwd, T + 110, "n-a1", "Looking."),
                    answer(sid, cwd, T + 120, "n-a2", "Sent.", stop="end_turn")]
    return records


@pytest.mark.parametrize("shape", ["origin", "queued", "bare"])
def test_a_background_notice_turn_has_no_user_and_its_body_is_labelled_in_the_transcript(
        home, transcripts, tmp_path, shape):
    w1 = str(tmp_path / "w1")
    write(transcripts, "s-n", notice_conversation("s-n", w1, shape, NOTICE_BODY), mtime=T + 120)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    human, turn = published(home)
    assert human["user"] == "fix the port"
    assert turn["user"] == "", "the notice was taken for something the user said"
    assert NOTICE_MARKER in turn["transcript"], "the notice body is not in the transcript"
    assert NOTICE_RESULT in turn["transcript"], "the notice body is not in the transcript"
    assert background_label(turn["transcript"]), "the transcript does not say the words came from a background task"
    assert "Sent." in turn["transcript"], "the agent's reply after the notice is missing"


def test_a_background_notice_keeps_the_human_turn_and_the_turn_id_it_has_today(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    # Same uuid. The "ordinary" copy is an ordinary prompt, so its turn id is what a notice gets today:
    # the marked copy must keep it.
    write(transcripts, "s-marked", notice_conversation("s-marked", w1, "origin", NOTICE_BODY), mtime=T + 120)
    write(transcripts, "s-plain", notice_conversation("s-plain", w1, "ordinary", NOTICE_BODY), mtime=T + 120)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    by_session = {}
    for t in published(home):
        by_session.setdefault(t["session_id"], []).append(t)
    marked, plain = by_session["s-marked"], by_session["s-plain"]
    assert [t["turn_id"] for t in marked] == [t["turn_id"] for t in plain], "the notice turn id changed"
    for turns in (marked, plain):
        assert turns[0]["user"] == "fix the port"
        assert turns[0]["ended"] == pytest.approx(T + 10), "the human turn's end moved"


@pytest.mark.parametrize("shape", ["origin", "queued", "bare"])
def test_a_background_notice_with_no_reply_is_not_sent_to_the_model(home, transcripts, tmp_path, shape):
    w1 = str(tmp_path / "w1")
    write(transcripts, "s-n", notice_conversation("s-n", w1, shape, NOTICE_BODY, reply=False), mtime=T + 100)

    scan(home, transcripts, now=T + 3 * 3600, lead=["p1"])
    assert [t["user"] for t in published(home)][:1] == ["fix the port"], "the scan did not read the session"

    pipe, gate = transcript_pipeline(home)
    pipe.run(since=0, timeout=0.3)
    assert not [c for c in gate.calls if NOTICE_MARKER in c["prompt"]], "the model was asked about a notice"


def test_a_person_who_mentions_the_notice_tag_is_still_the_user(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    text = "why does the parser choke on the <task-notification> tag? fix it"
    records = [prompt("s-q", w1, T, "q-1", text, entrypoint="cli"),
               answer("s-q", w1, T + 10, "q-a", "Looking.", stop="end_turn")]
    write(transcripts, "s-q", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert [t["user"] for t in published(home)] == [text]


@pytest.mark.parametrize("shape", ["origin", "queued", "bare"])
def test_a_credential_in_a_background_notice_flags_its_turn(home, transcripts, tmp_path, shape):
    w1 = str(tmp_path / "w1")
    body = NOTICE_BODY.replace(NOTICE_RESULT, f"{NOTICE_RESULT} {SECRET_IN_BODY}")
    write(transcripts, "s-cred", notice_conversation("s-cred", w1, shape, body), mtime=T + 120)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    human, turn = published(home)
    assert human["user"] == "fix the port" and turn["user"] == "", "the notice is not a turn of its own"
    assert turn.get("credential") is True, "the notice turn with a credential is not flagged"
    assert "SYNTHETIC-PASS-123456" not in json.dumps(published(home)), "the credential text was published"


# -- a background launch's receipt is not the subagent's report -------------------------------------

ASYNC_RECEIPT = ("Async agent launched successfully. RECEIPT-ECHO-XRAY (internal metadata, do not quote)\n"
                 "agentId: a5238ea113d3ed3fd (internal ID)\nThe agent is working in the background.")


@pytest.mark.parametrize("status, text, kept", [
    ("async_launched", ASYNC_RECEIPT, False),
    ("completed", "FOREGROUND-REPORT-ECHO: the count is 12", True),
], ids=["background-launch", "foreground-report"])
def test_a_subagent_result_is_kept_only_when_it_is_the_subagents_report(home, transcripts, status, text, kept):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-agent", task="t1", item="a")
    result = tool_result("s-agent", w1, T + 6, "r-1", "toolu-agent", text)
    result["toolUseResult"] = {"status": status, "agentId": "a5238ea113d3ed3fd"}
    records = [prompt("s-agent", w1, T, "u-1", "count the files"),
               tool_call("s-agent", w1, T + 5, "c-1", "toolu-agent", "Agent",
                         {"description": "count", "prompt": "count the .py files"}),
               result,
               answer("s-agent", w1, T + 10, "a-1", "Launched.", stop="end_turn")]
    write(transcripts, "s-agent", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, explorer=["p1"])

    t = the_turn(home)
    if kept:
        assert "FOREGROUND-REPORT-ECHO" in t["transcript"], "the foreground subagent's report is missing"
    else:
        assert "RECEIPT-ECHO-XRAY" not in t["transcript"], "the launch receipt was taken for a report"
        assert "a5238ea113d3ed3fd" not in t["transcript"], "the launch receipt's agent id is in the transcript"


# -- slash commands and /loop resends: the field that says what kind of record it is ---------------
# Shapes from refs/t207/command-probe-1-findings.md (the minimal samples; values are synthetic).
#   built-in: no origin, no turnOrigin, body starts with <command-name>; caveat before, stdout after.
#   skill typed by a person: origin.kind=human, turnOrigin=human, body starts with <command-message>.
#   /loop resend: turnOrigin=scheduled with scheduledFireId, preceded by a system scheduled_task_fire record.

def _cmd_text(name, args, message_first):
    message = f"<command-message>{name[1:]}</command-message>"
    tag = f"<command-name>{name}</command-name>"
    body = f"{message}\n{tag}" if message_first else f"{tag}\n{message}"
    return body if args is None else f"{body}\n<command-args>{args}</command-args>"


def builtin_command(sid, cwd, at, uid, name, args=None):
    """A built-in command with the caveat before it and its stdout after it (the caveat opens nothing)."""
    caveat = prompt(sid, cwd, at, uid + "-c", "<local-command-caveat>The command below was run directly in "
                    "Claude Code, …</local-command-caveat>", entrypoint="cli")
    caveat["isMeta"] = True
    return [caveat,
            prompt(sid, cwd, at, uid, _cmd_text(name, args, message_first=False), entrypoint="cli"),
            prompt(sid, cwd, at, uid + "-o", "<local-command-stdout>Done.</local-command-stdout>", entrypoint="cli")]


def typed_skill(sid, cwd, at, uid, name, args=None):
    """A skill a person typed: the command record, then its isMeta body (not in the transcript)."""
    rec = prompt(sid, cwd, at, uid, _cmd_text(name, args, message_first=True), entrypoint="cli")
    rec["origin"] = {"kind": "human"}
    rec["turnOrigin"] = "human"
    body = prompt(sid, cwd, at, uid + "-b", "# /lead — the skill body", entrypoint="cli")
    body["message"]["content"] = [{"type": "text", "text": "# /lead — the skill body"}]
    body["isMeta"], body["turnCompanion"] = True, True
    return [rec, body]


def loop_resend(sid, cwd, at, uid, args="继续 X"):
    """A /loop that the timer re-sent: the system fire record, the command record, then its isMeta body."""
    fire = {"type": "system", "subtype": "scheduled_task_fire", "uuid": uid + "-fire", "sessionId": sid,
            "cwd": cwd, "timestamp": iso(at), "taskId": "task-1", "taskKind": "loop", "cronKind": "loop",
            "prompt": f"/loop {args}", "isMeta": False}
    rec = prompt(sid, cwd, at, uid, _cmd_text("/loop", args, message_first=True), entrypoint="cli")
    rec.update({"turnOrigin": "scheduled", "wakeupSource": "loop_wakeup", "scheduledTaskId": "task-1",
                "scheduledFireId": uid + "-fire", "queuePriority": "later"})
    body = prompt(sid, cwd, at, uid + "-b", "# /loop — schedule", entrypoint="cli")
    body["message"]["content"] = [{"type": "text", "text": "# /loop — schedule …"}]
    body["isMeta"], body["turnCompanion"] = True, True
    return [fire, rec, body]


def human_first(sid, cwd):
    """One person's prompt, answered and ended at T+10: the turn every command case follows."""
    return [prompt(sid, cwd, T, "h-1", "fix the port", entrypoint="cli"),
            answer(sid, cwd, T + 10, "h-a1", "Done.", stop="end_turn")]


def timer_label(text):
    """The transcript says the words came from the timer (English or Chinese wording)."""
    low = text.lower()
    return any(word in low for word in ("timer", "schedul", "定时"))


# 1. /loop resend

def test_a_loop_resend_with_a_reply_has_no_user_and_its_command_text_is_labelled_as_a_timer_fire(
        home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records = human_first("s-loop", w1) + loop_resend("s-loop", w1, T + 100, "l-1") + [
        answer("s-loop", w1, T + 110, "l-a1", "Looking."), answer("s-loop", w1, T + 120, "l-a2", "Sent.", stop="end_turn")]
    write(transcripts, "s-loop", records, mtime=T + 120)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    human, loop = published(home)
    assert human["user"] == "fix the port"
    assert loop["user"] == "", "the timer's resend was taken for something the user said"
    assert "<command-name>/loop</command-name>" in loop["transcript"], "the command text is not in the transcript"
    assert "继续 X" in loop["transcript"], "the command arguments are not in the transcript"
    assert timer_label(loop["transcript"]), "the transcript does not say a timer fired"
    assert "Sent." in loop["transcript"], "the agent's reply after the resend is missing"


def test_a_loop_resend_with_no_reply_is_not_sent_to_the_model(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records = human_first("s-loop", w1) + loop_resend("s-loop", w1, T + 100, "l-1")
    write(transcripts, "s-loop", records, mtime=T + 100)

    scan(home, transcripts, now=T + 3 * 3600, lead=["p1"])
    assert [t["user"] for t in published(home)][:1] == ["fix the port"], "the scan did not read the session"

    pipe, gate = transcript_pipeline(home)
    pipe.run(since=0, timeout=0.3)
    assert not [c for c in gate.calls if "继续 X" in c["prompt"]], "the model was asked about a timer resend"


# 2. the first /loop a person typed keeps its text

def test_a_loop_a_person_typed_first_keeps_slash_name_and_args_as_the_user(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    records = typed_skill("s-first", w1, T, "f-1", "/loop", "继续 X") + [
        answer("s-first", w1, T + 10, "f-a1", "Sent.", stop="end_turn")]
    write(transcripts, "s-first", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert the_turn(home)["user"] == "/loop 继续 X"


# 3. built-in commands: no user; /compact keeps the words after it

@pytest.mark.parametrize("name, args, kept", [
    ("/model", "MODEL-ARG-KILO", ""),
    ("/clear", None, ""),
    ("/compact", "KEEP-ME 之后的话", "KEEP-ME 之后的话"),
], ids=["model-args-dropped", "no-args", "compact-words-kept"])
def test_a_builtin_command_has_no_user_except_the_words_compact_keeps(home, transcripts, tmp_path, name, args, kept):
    w1 = str(tmp_path / "w1")
    records = human_first("s-cmd", w1) + builtin_command("s-cmd", w1, T + 100, "c-1", name, args) + [
        answer("s-cmd", w1, T + 110, "c-a1", "Sent.", stop="end_turn")]
    write(transcripts, "s-cmd", records, mtime=T + 110)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    human, cmd = published(home)
    assert human["user"] == "fix the port"
    assert cmd["user"] == kept
    if args and not kept:
        assert args not in cmd["user"], "the command's argument was kept"
    assert "Sent." in cmd["transcript"], "the reply after the command is missing"


# 4. skills a person typed: no words, no user; with words, /name args stays

@pytest.mark.parametrize("args, expected", [
    ("做 X", "/lead 做 X"),
    ("", ""),
    (None, ""),
], ids=["with-args", "empty-args", "no-args-tag"])
def test_a_skill_a_person_typed_has_a_user_only_when_it_has_words(home, transcripts, tmp_path, args, expected):
    w1 = str(tmp_path / "w1")
    records = typed_skill("s-skill", w1, T, "k-1", "/lead", args) + [
        answer("s-skill", w1, T + 10, "k-a1", "Sent.", stop="end_turn")]
    write(transcripts, "s-skill", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert the_turn(home)["user"] == expected


# 5. anything that matches none of the shapes keeps today's text; a quoted tag is the user's words

def test_a_person_who_quotes_a_command_tag_in_the_text_is_still_the_user(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    text = "为什么 <command-name>/model</command-name> 会失败？"
    records = [prompt("s-quote", w1, T, "q-1", text, entrypoint="cli"),
               answer("s-quote", w1, T + 10, "q-a1", "Looking.", stop="end_turn")]
    write(transcripts, "s-quote", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert [t["user"] for t in published(home)] == [text]


def test_a_command_with_an_unknown_field_combination_keeps_today_s_user(home, transcripts, tmp_path):
    w1 = str(tmp_path / "w1")
    # turnOrigin=scheduled but no scheduledFireId: none of the three shapes, so nothing changes.
    rec = prompt("s-odd", w1, T, "o-1", _cmd_text("/loop", "继续 X", message_first=True), entrypoint="cli")
    rec["turnOrigin"] = "scheduled"
    records = [rec, answer("s-odd", w1, T + 10, "o-a1", "Sent.", stop="end_turn")]
    write(transcripts, "s-odd", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert the_turn(home)["user"] == "/loop 继续 X"


# 6. turn boundaries and turn ids do not move: the command's reply is not part of the person's turn

@pytest.mark.parametrize("shape", ["builtin", "loop-resend"])
def test_a_command_starts_its_own_turn_and_the_persons_turn_id_is_unchanged(home, transcripts, tmp_path, shape):
    w1 = str(tmp_path / "w1")
    command = (builtin_command("s-b", w1, T + 100, "c-1", "/clear") if shape == "builtin"
               else loop_resend("s-b", w1, T + 100, "c-1"))
    records = human_first("s-b", w1) + command + [answer("s-b", w1, T + 110, "c-a1", "Sent.", stop="end_turn")]
    write(transcripts, "s-b", records, mtime=T + 110)
    scan(home, transcripts, now=T + 3600, lead=["p1"])
    human, cmd = published(home)

    home2 = tmp_path / "home2"
    home2.mkdir()
    init_project(home2, "p1", roots=[str(tmp_path / "w1")])
    transcripts2 = tmp_path / "projects2"
    transcripts2.mkdir()
    write(transcripts2, "s-b", human_first("s-b", w1), mtime=T + 10)
    scan(home2, transcripts2, now=T + 3600, lead=["p1"])
    (baseline,) = published(home2)

    assert human["turn_id"] == baseline["turn_id"], "the person's turn id moved when a command followed it"
    assert human["user"] == "fix the port"
    assert "Sent." not in human["transcript"], "the command's reply was merged into the person's turn"
    assert "Sent." in cmd["transcript"], "the reply after the command is missing"
