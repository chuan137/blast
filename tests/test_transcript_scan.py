"""The transcript scanner (blast.extract.scan): which Claude Code transcripts it publishes, and when.

Synthetic transcripts in a temporary transcript root. Agent sessions are real board runs (start_run /
finish_run, or the runner for the capture switch); lead sessions are matched by their working directory.
Time comes from the injected clock.
"""
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import pytest

from blast.agents import runner
from blast.bus import LocalBus
from blast.setup.projects import init_project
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


def scan(home, transcripts, now, *, agent=(), lead=(), floors=None, bus=None):
    inputs = {"agent": list(agent), "lead": list(lead)}
    if floors is None:
        floors = {**{("agent", p): T - 3600 for p in agent}, **{("lead", p): T - 3600 for p in lead}}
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


def board_run(home, project, sid, *, task="t1", item=None, finish=True, **launch):
    """A real board run of ``project`` whose session is ``sid``; ``launch`` adds fields to its start record."""
    eng = bound_engine(home, FakeEmbedder(), project=project)
    eng.declare_task(task, title="Runs")
    started = eng.start_run(task, "explorer", lambda t, ts: {"pid": os.getpid(), "session_id": sid, **launch},
                            timeout=600, author="claude-explorer", item=item)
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

def test_an_agent_turn_is_published_with_its_project_task_and_item(home, transcripts):
    w1 = str(home.parent / "w1")
    board_run(home, "p1", "s-agent", task="t1", item="a")
    write(transcripts, "s-agent", [prompt("s-agent", w1, T, "u-1", "fix it"),
                                   answer("s-agent", w1, T + 5, "a-1", "done", stop="end_turn")], mtime=T + 5)

    scan(home, transcripts, now=T + 3600, agent=["p1"])

    (t,) = published(home)
    assert (t["project"], t["task"], t["item"]) == ("p1", "t1", "a")
    assert (t["extractor"], t["collector"], t["session_id"]) == ("native", "transcript", "s-agent")


def test_an_agent_turn_waits_for_its_run_to_end_and_for_a_quiet_file(home, transcripts):
    w1 = str(home.parent / "w1")
    eng, task, started = board_run(home, "p1", "s-agent", finish=False)
    mtime = T + 100
    write(transcripts, "s-agent", [prompt("s-agent", w1, mtime - 10, "u-1", "fix it"),
                                   answer("s-agent", w1, mtime, "a-1", "done", stop="end_turn")], mtime=mtime)

    scan(home, transcripts, now=mtime + 3600, agent=["p1"])
    assert published(home) == [], "the run has not ended"

    eng.finish_run(task, started["id"], "ok", session_id="s-agent")
    scan(home, transcripts, now=mtime + 5, agent=["p1"])
    assert published(home) == [], "the file was written 5 s ago"

    scan(home, transcripts, now=mtime + 31, agent=["p1"])
    assert len(published(home)) == 1


@pytest.mark.parametrize("shape", ["unknown-session", "buddy-shaped"])
def test_a_session_with_no_board_run_is_not_published_and_is_counted(home, transcripts, shape):
    w1 = str(home.parent / "w1")
    records = [prompt("s-nobody", w1, T, "u-1", "fix it" if shape == "unknown-session" else
                      "<board_snapshot>state</board_snapshot>", "sdk" if shape == "buddy-shaped" else None),
               answer("s-nobody", w1, T + 5, "a-1", "ok", stop="end_turn")]
    write(transcripts, "s-nobody", records, mtime=T + 5)

    counts = scan(home, transcripts, now=T + 3600, agent=["p1"])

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
    counts = scan(home, transcripts, now=T + 3600, agent=["p1"], floors={("agent", "p1"): 0})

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

    scan(home, transcripts, now=time.time() + 3600, agent=["p1"], floors={("agent", "p1"): 0})

    assert published(home) == []
